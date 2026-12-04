use super::{CheckContext, ToolCall, ToolKind};
use crate::shell::{
    basename, find_heredoc_openers, normpath, resolve_non_strict, shlex_posix,
    strip_line_continuations,
};
use regex::Regex;
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

const UNPARSED_REASON: &str = "This command holds `rm` with a recursive flag where the guard cannot parse it, such as after an unmatched quote or after a `#` it reads as a comment, so its targets cannot be checked. Run the recursive delete as its own command, or remove the comment that names it. Text that only mentions it passes inside a heredoc body.";

const ANSI_C_REASON: &str = "This command holds `rm` and ANSI-C quoting (`$'...'`), which the guard cannot parse, so its targets cannot be checked. Write the command with plain quotes.";

const NO_TARGET_REASON: &str = "Recursive deletion without an explicit target is blocked. Name each target after `rm -r` as a literal path.";

const DIRECTORY_WRAPPERS: &[&str] = &["builtin", "command"];
const CONTROL_WORDS: &[&str] = &[
    "if", "then", "elif", "else", "while", "until", "for", "do", "case", "select", "function",
    "{", "!",
];

fn is_shell_op_char(c: char) -> bool {
    matches!(c, ';' | '&' | '|' | '(' | ')' | '\n')
}

fn is_word_break(b: u8) -> bool {
    matches!(
        b,
        b' ' | b'\t' | b'\n' | b';' | b'&' | b'|' | b'(' | b')' | b'<' | b'>'
    )
}

fn is_word_char(c: char) -> bool {
    c.is_alphanumeric() || c == '_'
}

fn approved_roots(ctx: &CheckContext, tmpdir: &Path) -> Vec<PathBuf> {
    let mut roots = vec![
        tmpdir.to_path_buf(),
        PathBuf::from("/tmp"),
        PathBuf::from("/private/tmp"),
    ];
    if let Some(ref ct) = ctx.claude_tmpdir {
        roots.push(ct.clone());
    }
    for extra in &ctx.extra_delete_roots {
        roots.push(extra.clone());
    }
    roots
}

fn outside_roots_reason(roots: &[PathBuf]) -> String {
    let mut unique: Vec<String> = Vec::new();
    for r in roots {
        let s = r.to_string_lossy().into_owned();
        if !unique.contains(&s) {
            unique.push(s);
        }
    }
    format!(
        "Recursive deletion is allowed only for targets strictly inside approved roots ({}). Add your own roots to RECURSIVE_DELETE_ROOTS (colon-separated), name each target as a literal path (absolute after a cd), or remove tracked files with `git rm -r`.",
        unique.join(", ")
    )
}

pub fn check(call: &ToolCall, ctx: &CheckContext) -> Option<String> {
    if !matches!(call.tool_kind, ToolKind::Bash | ToolKind::Unknown) {
        return None;
    }
    let command = call.command.as_deref()?;

    static RM_WORD_RE: OnceLock<Regex> = OnceLock::new();
    let rm_word_re = RM_WORD_RE.get_or_init(|| Regex::new(r"\brm\b").unwrap());

    if !rm_word_re.is_match(command) && !rm_word_re.is_match(&without_quoting(command)) {
        return None;
    }

    let (shell_text, comments) = shell_text_and_comments(command);
    let tokens = tokenize(&shell_text);

    if let Some(ref toks) = tokens {
        for c in &comments {
            if let Some(reason) = unparsed_delete_reason(c) {
                return Some(reason.to_string());
            }
        }
        let Some(ref raw_cwd) = ctx.cwd else {
            return None;
        };
        let home = resolve_non_strict(&ctx.home);
        let tmpdir = resolve_non_strict(&ctx.tmpdir);
        let cwd = normpath(raw_cwd);
        let mut variables: HashMap<String, Option<String>> = HashMap::new();
        variables.insert(
            "HOME".to_string(),
            Some(home.to_string_lossy().into_owned()),
        );
        variables.insert(
            "TMPDIR".to_string(),
            Some(tmpdir.to_string_lossy().into_owned()),
        );
        variables.insert("PWD".to_string(), Some(cwd.to_string_lossy().into_owned()));
        if let Some(ref ct) = ctx.claude_tmpdir {
            variables.insert(
                "CLAUDE_CODE_TMPDIR".to_string(),
                Some(ct.to_string_lossy().into_owned()),
            );
        }

        let Some(targets) = recursive_rm_targets(toks, command, &mut variables, &home) else {
            return Some(NO_TARGET_REASON.to_string());
        };
        let roots = approved_roots(ctx, &tmpdir);
        if !targets
            .iter()
            .all(|t| target_is_safe(t.as_deref(), &cwd, &home, &roots))
        {
            return Some(outside_roots_reason(&roots));
        }
        None
    } else {
        for c in comments.iter().chain(std::iter::once(&shell_text)) {
            if let Some(reason) = unparsed_delete_reason(c) {
                return Some(reason.to_string());
            }
        }
        None
    }
}

fn strip_heredoc_bodies(command: &str) -> String {
    let mut kept = Vec::new();
    let mut delimiters: Vec<String> = Vec::new();
    for line in command.split('\n') {
        if !delimiters.is_empty() {
            if line.trim() == delimiters[0] {
                delimiters.remove(0);
            }
            continue;
        }
        let (no_comments, _) = strip_comments(line, false);
        delimiters = find_heredoc_openers(&no_comments)
            .into_iter()
            .map(|(_, _, d)| d)
            .collect();
        kept.push(line);
    }
    kept.join("\n")
}

fn span_end(text: &str, start: usize) -> usize {
    let bytes = text.as_bytes();
    let len = bytes.len();
    if start >= len {
        return len;
    }
    let b0 = bytes[start];
    let b1 = bytes.get(start + 1).copied();

    if b0 == b'\\' {
        if start + 1 >= len {
            return len;
        }
        let ch_len = text[start + 1..].chars().next().map_or(0, char::len_utf8);
        return (start + 1 + ch_len).min(len);
    }

    if (b0 == b'$' && b1 == Some(b'\'')) || matches!(b0, b'\'' | b'"' | b'`') {
        let is_ansi = b0 == b'$' && b1 == Some(b'\'');
        let quote = if is_ansi { b'\'' } else { b0 };
        let mut idx = if is_ansi { start + 2 } else { start + 1 };
        while idx < len && bytes[idx] != quote {
            if bytes[idx] == b'\\' && b0 != b'\'' {
                if idx + 1 < len {
                    let ch_len = text[idx + 1..].chars().next().map_or(0, char::len_utf8);
                    idx += 1 + ch_len;
                } else {
                    idx += 1;
                }
            } else {
                let ch_len = text[idx..].chars().next().map_or(1, char::len_utf8);
                idx += ch_len;
            }
        }
        return (idx + 1).min(len);
    }

    if b0 == b'$' && b1 == Some(b'{') {
        let mut idx = start + 2;
        while idx < len && bytes[idx] != b'}' {
            idx = span_end(text, idx);
        }
        return (idx + 1).min(len);
    }

    if b0 == b'(' && b1 == Some(b'(') {
        let mut depth = 2usize;
        let mut idx = start + 2;
        while idx < len && depth > 0 {
            if bytes[idx] == b'(' {
                depth += 1;
                idx += 1;
            } else if bytes[idx] == b')' {
                depth -= 1;
                idx += 1;
            } else {
                idx = span_end(text, idx);
            }
        }
        return idx;
    }

    let ch_len = text[start..].chars().next().map_or(1, char::len_utf8);
    start + ch_len
}

fn strip_comments(text: &str, keep_misreadable: bool) -> (String, Vec<String>) {
    static UNMODELED_RE: OnceLock<Regex> = OnceLock::new();
    let unmodeled_re = UNMODELED_RE.get_or_init(|| Regex::new(r"\$\(|[<>]\(|`|\$\{|\[\[").unwrap());

    let bytes = text.as_bytes();
    let len = bytes.len();
    let mut kept = String::with_capacity(len);
    let mut comments = Vec::new();
    let mut idx = 0;
    let mut word_start = true;

    while idx < len {
        if word_start && bytes[idx] == b'#' {
            let end = text[idx..].find('\n').map_or(len, |off| idx + off);
            let misreadable = unmodeled_re.is_match(&text[..idx]);
            let line_start = text[..idx].rfind('\n').map_or(0, |p| p + 1);
            let after_code = !text[line_start..idx].trim().is_empty();
            let comment_slice = &text[idx..end];
            let separated = after_code
                && (comment_slice.contains(';')
                    || comment_slice.contains('&')
                    || comment_slice.contains('|')
                    || comment_slice.contains("<<"));
            if misreadable || separated {
                comments.push(text[idx..].to_string());
            } else {
                comments.push(comment_slice.to_string());
            }
            if misreadable && keep_misreadable {
                kept.push_str(comment_slice);
            }
            idx = end;
            continue;
        }
        let end = span_end(text, idx);
        let span = &text[idx..end];
        kept.push_str(span);
        if span != "\\\n" {
            word_start = span.len() == 1 && is_word_break(span.as_bytes()[0]);
        }
        idx = end;
    }
    (kept, comments)
}

fn shell_text_and_comments(command: &str) -> (String, Vec<String>) {
    let (text, comments) = strip_comments(&strip_heredoc_bodies(command), false);
    (strip_line_continuations(&text), comments)
}

fn without_quoting(text: &str) -> String {
    let joined = strip_line_continuations(text);
    let bytes = joined.as_bytes();
    let len = bytes.len();
    let mut out = String::with_capacity(len);
    let mut i = 0;
    while i < len {
        if bytes[i] == b'$' && i + 1 < len && (bytes[i + 1] == b'\'' || bytes[i + 1] == b'"') {
            i += 2;
        } else if bytes[i] == b'\'' || bytes[i] == b'"' {
            i += 1;
        } else if bytes[i] == b'\\' && (i + 1 >= len || bytes[i + 1] != b'\n') {
            i += 1;
        } else {
            let ch = joined[i..].chars().next().unwrap();
            out.push(ch);
            i += ch.len_utf8();
        }
    }
    out
}

fn holds_ansi_c_quoting(text: &str) -> bool {
    let bytes = text.as_bytes();
    let len = bytes.len();
    let mut i = 0;
    while i < len {
        if bytes[i] == b'$' && i + 1 < len && bytes[i + 1] == b'\'' {
            return true;
        }
        if bytes[i] == b'\\' {
            if i + 1 < len {
                let ch_len = text[i + 1..].chars().next().map_or(0, char::len_utf8);
                i += 1 + ch_len;
            } else {
                i += 1;
            }
        } else if bytes[i] == b'\'' {
            i += 1;
            while i < len && bytes[i] != b'\'' {
                i += 1;
            }
            if i < len {
                i += 1;
            }
        } else if bytes[i] == b'"' {
            i += 1;
            while i < len && bytes[i] != b'"' {
                if bytes[i] == b'\\' && i + 1 < len {
                    let ch_len = text[i + 1..].chars().next().map_or(0, char::len_utf8);
                    i += 1 + ch_len;
                } else {
                    let ch_len = text[i..].chars().next().map_or(1, char::len_utf8);
                    i += ch_len;
                }
            }
            if i < len {
                i += 1;
            }
        } else {
            let ch_len = text[i..].chars().next().map_or(1, char::len_utf8);
            i += ch_len;
        }
    }
    false
}

fn strip_quoted_keep_escapes(text: &str) -> String {
    let bytes = text.as_bytes();
    let len = bytes.len();
    let mut out = String::with_capacity(len);
    let mut i = 0;
    while i < len {
        if bytes[i] == b'$' && i + 1 < len && bytes[i + 1] == b'\'' {
            i += 2;
            while i < len && bytes[i] != b'\'' {
                if bytes[i] == b'\\' && i + 1 < len {
                    let ch_len = text[i + 1..].chars().next().map_or(0, char::len_utf8);
                    i += 1 + ch_len;
                } else {
                    let ch_len = text[i..].chars().next().map_or(1, char::len_utf8);
                    i += ch_len;
                }
            }
            if i < len {
                i += 1;
            }
        } else if bytes[i] == b'\\' {
            if i + 1 < len {
                let ch_len = text[i + 1..].chars().next().map_or(0, char::len_utf8);
                out.push_str(&text[i..i + 1 + ch_len]);
                i += 1 + ch_len;
            } else {
                out.push('\\');
                i += 1;
            }
        } else if bytes[i] == b'\'' {
            let start = i;
            i += 1;
            while i < len && bytes[i] != b'\'' {
                i += 1;
            }
            if i < len {
                i += 1;
            } else {
                out.push_str(&text[start..]);
            }
        } else if bytes[i] == b'"' {
            let start = i;
            i += 1;
            while i < len && bytes[i] != b'"' {
                if bytes[i] == b'\\' && i + 1 < len {
                    let ch_len = text[i + 1..].chars().next().map_or(0, char::len_utf8);
                    i += 1 + ch_len;
                } else {
                    let ch_len = text[i..].chars().next().map_or(1, char::len_utf8);
                    i += ch_len;
                }
            }
            if i < len {
                i += 1;
            } else {
                out.push_str(&text[start..]);
            }
        } else {
            let ch = text[i..].chars().next().unwrap();
            out.push(ch);
            i += ch.len_utf8();
        }
    }
    out
}

fn has_rm_command_word(text: &str) -> bool {
    static RE: OnceLock<Regex> = OnceLock::new();
    let re = RE.get_or_init(|| Regex::new(r"\brm\b").unwrap());
    for m in re.find_iter(text) {
        let prev = text[..m.start()].chars().next_back();
        if !prev.is_some_and(|c| is_word_char(c) || c == '-') {
            return true;
        }
    }
    false
}

fn has_recursive_rm(text: &str) -> bool {
    static RE: OnceLock<Regex> = OnceLock::new();
    let re = RE.get_or_init(|| {
        Regex::new(r"\brm\b(?:[^;&|\n]|\\\n)*?\s['\x22]?(?:-[A-Za-z]*[rR]|--recursive\b)").unwrap()
    });
    for m in re.find_iter(text) {
        let prev = text[..m.start()].chars().next_back();
        if !prev.is_some_and(|c| is_word_char(c) || c == '-') {
            return true;
        }
    }
    false
}

fn unparsed_delete_reason(text: &str) -> Option<&'static str> {
    let recursive = has_recursive_rm(text) || has_recursive_rm(&without_quoting(text));
    if holds_ansi_c_quoting(text) {
        let outside = without_quoting(&strip_quoted_keep_escapes(text));
        if recursive || has_rm_command_word(&outside) {
            return Some(ANSI_C_REASON);
        }
        return None;
    }
    if recursive {
        Some(UNPARSED_REASON)
    } else {
        None
    }
}

fn tokenize(text: &str) -> Option<Vec<String>> {
    if holds_ansi_c_quoting(text) {
        return None;
    }
    shlex_posix(text, ";&|()\n")
}

fn has_quoted_operator(text: &str) -> bool {
    let bytes = text.as_bytes();
    let len = bytes.len();
    let mut i = 0;
    while i < len {
        if bytes[i] == b'\\' {
            if i + 1 < len {
                if matches!(bytes[i + 1], b';' | b'&' | b'|' | b'(' | b')') {
                    return true;
                }
                let ch_len = text[i + 1..].chars().next().map_or(0, char::len_utf8);
                i += 1 + ch_len;
            } else {
                i += 1;
            }
        } else if bytes[i] == b'\'' {
            let start = i + 1;
            i += 1;
            while i < len && bytes[i] != b'\'' {
                i += 1;
            }
            if i < len {
                let inner = &text[start..i];
                if !inner.is_empty() && inner.chars().all(is_shell_op_char) {
                    return true;
                }
                i += 1;
            }
        } else if bytes[i] == b'"' {
            let start = i + 1;
            i += 1;
            let mut has_escaped_op = false;
            while i < len && bytes[i] != b'"' {
                if bytes[i] == b'\\' && i + 1 < len {
                    if matches!(bytes[i + 1], b';' | b'&' | b'|' | b'(' | b')') {
                        has_escaped_op = true;
                    }
                    let ch_len = text[i + 1..].chars().next().map_or(0, char::len_utf8);
                    i += 1 + ch_len;
                } else {
                    let ch_len = text[i..].chars().next().map_or(1, char::len_utf8);
                    i += ch_len;
                }
            }
            if i < len {
                let inner = &text[start..i];
                if has_escaped_op || (!inner.is_empty() && inner.chars().all(is_shell_op_char)) {
                    return true;
                }
                i += 1;
            }
        } else {
            let ch_len = text[i..].chars().next().map_or(1, char::len_utf8);
            i += ch_len;
        }
    }
    false
}

fn count_bare_bindings(name: &str, text: &str) -> usize {
    let mut count = 0;
    let mut offset = 0;
    while let Some(pos) = text[offset..].find(name) {
        let start = offset + pos;
        let end = start + name.len();
        let before = &text[..start];
        let after = &text[end..];
        let prev_ok = !before
            .chars()
            .next_back()
            .is_some_and(|c| is_word_char(c) || c == '$')
            && !before.ends_with("${");
        let next_ok = !after.chars().next().is_some_and(is_word_char);
        if prev_ok && next_ok {
            count += 1;
        }
        offset = start + 1;
    }
    count
}

fn is_recursive(options: &[&str]) -> bool {
    options.iter().any(|&opt| {
        opt == "--recursive"
            || (opt.starts_with('-')
                && !opt.starts_with("--")
                && opt[1..].chars().any(|c| c == 'r' || c == 'R'))
    })
}

fn expand(word: &str, variables: &HashMap<String, Option<String>>, home: &Path) -> Option<String> {
    static VAR_RE: OnceLock<Regex> = OnceLock::new();
    let var_re = VAR_RE.get_or_init(|| {
        Regex::new(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))").unwrap()
    });

    let mut out = String::with_capacity(word.len());
    let mut last = 0;
    for caps in var_re.captures_iter(word) {
        let m = caps.get(0).unwrap();
        out.push_str(&word[last..m.start()]);
        let name = caps.get(1).or_else(|| caps.get(2)).unwrap().as_str();
        let val = variables.get(name).and_then(|v| v.as_deref())?;
        out.push_str(val);
        last = m.end();
    }
    out.push_str(&word[last..]);

    let expanded = if let Some(rest) = out.strip_prefix('~') {
        format!("{}{rest}", home.to_string_lossy())
    } else {
        out
    };
    if expanded
        .chars()
        .any(|c| matches!(c, '$' | '`' | '*' | '?' | '[' | ']' | '{' | '}'))
    {
        return None;
    }
    Some(expanded)
}

fn is_strictly_below(target: &Path, root: &Path) -> bool {
    target != root && target.starts_with(root)
}

fn target_is_safe(target: Option<&str>, cwd: &Path, home: &Path, roots: &[PathBuf]) -> bool {
    let Some(target) = target else {
        return false;
    };
    let candidate = {
        let p = Path::new(target);
        if p.is_absolute() {
            p.to_path_buf()
        } else {
            cwd.join(p)
        }
    };
    let lexical = normpath(&candidate);
    let resolved = resolve_non_strict(&candidate);
    if resolved == Path::new("/") || resolved == home || home.starts_with(&resolved) {
        return false;
    }
    roots.iter().any(|root| {
        is_strictly_below(&resolved, &resolve_non_strict(root)) || is_strictly_below(&lexical, root)
    })
}

fn separator(op: &str) -> String {
    op.replace('\n', "")
        .trim_matches(|c| c == '(' || c == ')')
        .to_string()
}

fn recursive_rm_targets(
    tokens: &[String],
    command_text: &str,
    variables: &mut HashMap<String, Option<String>>,
    home: &Path,
) -> Option<Vec<Option<String>>> {
    static ASSIGN_RE: OnceLock<Regex> = OnceLock::new();
    static REDIR_RE: OnceLock<Regex> = OnceLock::new();
    let assign_re = ASSIGN_RE.get_or_init(|| Regex::new(r"^[A-Za-z_][A-Za-z0-9_]*=").unwrap());
    let redir_re = REDIR_RE.get_or_init(|| Regex::new(r"^\d*(?:>>?|<)(.*)$").unwrap());

    let mut commands: Vec<(String, Vec<String>, String, i32)> = Vec::new();
    let mut segment: Vec<String> = Vec::new();
    let mut before = String::new();
    let mut depth: i32 = 0;

    for token in tokens.iter().map(Some).chain(std::iter::once(None)) {
        let is_op = match token {
            None => true,
            Some(t) => !t.is_empty() && t.chars().all(is_shell_op_char),
        };
        if is_op {
            let op = token.map_or("", String::as_str);
            if !segment.is_empty() {
                commands.push((
                    before.clone(),
                    std::mem::take(&mut segment),
                    op.to_string(),
                    depth,
                ));
            }
            before = op.to_string();
            let opens = op.chars().filter(|&c| c == '(').count() as i32;
            let closes = op.chars().filter(|&c| c == ')').count() as i32;
            depth += opens - closes;
        } else if let Some(t) = token {
            segment.push(t.clone());
        }
    }

    let mut recursive_targets: Vec<Option<String>> = Vec::new();
    let mut after_control_word = false;
    let mut moved_at: Option<i32> = None;
    let original_pwd = variables.get("PWD").cloned().flatten();
    let operators_quoted = has_quoted_operator(&shell_text_and_comments(command_text).0);
    let binding_text = strip_comments(command_text, true).0;

    for (before_op, command, after_op, d) in commands {
        if let Some(m) = moved_at {
            if d < m && !operators_quoted {
                moved_at = None;
                variables.insert("PWD".to_string(), original_pwd.clone());
            }
        }
        if CONTROL_WORDS.contains(&command[0].as_str()) {
            after_control_word = true;
        }
        let is_export = command[0] == "export";
        let assignments = if is_export {
            &command[1..]
        } else {
            &command[..]
        };
        if !assignments.is_empty() && assignments.iter().all(|w| assign_re.is_match(w)) {
            let before_sep = separator(&before_op);
            let after_sep = separator(&after_op);
            let runs_here = !after_control_word
                && !operators_quoted
                && d == 0
                && matches!(before_sep.as_str(), "" | ";")
                && matches!(after_sep.as_str(), "" | ";" | "&&" | "||");
            let snapshot = if is_export {
                Some(variables.clone())
            } else {
                None
            };
            for word in assignments {
                let Some((name, value)) = word.split_once('=') else {
                    continue;
                };
                let bound_once = count_bare_bindings(name, &binding_text) == 1;
                let expanded = if runs_here && bound_once {
                    let scope = snapshot.as_ref().unwrap_or(variables);
                    expand(value, scope, home)
                } else {
                    None
                };
                let final_val = match expanded {
                    Some(v) if !v.chars().any(char::is_whitespace) => Some(v),
                    _ => None,
                };
                variables.insert(name.to_string(), final_val);
            }
            continue;
        }

        let dir_word = command
            .iter()
            .find(|w| {
                !CONTROL_WORDS.contains(&w.as_str())
                    && !DIRECTORY_WRAPPERS.contains(&w.as_str())
                    && !assign_re.is_match(w)
            })
            .map(String::as_str)
            .unwrap_or("");
        if matches!(dir_word, "cd" | "pushd" | "popd") {
            moved_at = Some(moved_at.map_or(d, |m| m.min(d)));
            variables.insert("PWD".to_string(), None);
            continue;
        }

        let program = command
            .iter()
            .find(|w| !assign_re.is_match(w))
            .map(String::as_str)
            .unwrap_or("");
        if basename(program) == "git" {
            continue;
        }

        let Some(rm_index) = command.iter().position(|w| basename(w) == "rm") else {
            continue;
        };
        let mut options: Vec<&str> = Vec::new();
        let mut targets: Vec<&str> = Vec::new();
        let mut options_done = false;
        let mut redirected = false;

        for word in &command[rm_index + 1..] {
            if let Some(caps) = redir_re.captures(word) {
                redirected = caps.get(1).is_none_or(|m| m.as_str().is_empty());
            } else if redirected {
                redirected = false;
            } else if !options_done && word == "--" {
                options_done = true;
            } else if !options_done && word.starts_with('-') {
                options.push(word.as_str());
            } else {
                targets.push(word.as_str());
            }
        }

        if is_recursive(&options) {
            if targets.is_empty() {
                return None;
            }
            for target in targets {
                let expanded = expand(target, variables, home);
                let relative = expanded
                    .as_deref()
                    .is_some_and(|p| !Path::new(p).is_absolute());
                if moved_at.is_some() && relative {
                    recursive_targets.push(None);
                } else {
                    recursive_targets.push(expanded);
                }
            }
        }
    }
    Some(recursive_targets)
}
