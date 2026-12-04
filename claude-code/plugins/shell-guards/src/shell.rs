use regex::Regex;
use std::path::{Component, Path, PathBuf};
use std::process::Command;
use std::sync::OnceLock;

/// Find heredoc delimiters opened on a single line (`<<EOF`, `<<-EOF`, `<< 'EOF'`, `<<"EOF"`).
/// Ignores `<<<` here-strings. Returns `(match_start, match_end, delimiter)`.
pub fn find_heredoc_openers(line: &str) -> Vec<(usize, usize, String)> {
    let bytes = line.as_bytes();
    let len = bytes.len();
    let mut out = Vec::new();
    let mut i = 0;
    while i + 1 < len {
        if bytes[i] == b'<'
            && bytes[i + 1] == b'<'
            && (i == 0 || bytes[i - 1] != b'<')
            && (i + 2 >= len || bytes[i + 2] != b'<')
        {
            let mut j = i + 2;
            if j < len && bytes[j] == b'-' {
                j += 1;
            }
            while j < len && (bytes[j] == b' ' || bytes[j] == b'\t') {
                j += 1;
            }
            let quote = if j < len && (bytes[j] == b'\'' || bytes[j] == b'"') {
                let q = bytes[j];
                j += 1;
                Some(q)
            } else {
                None
            };
            let dstart = j;
            if j < len && (bytes[j].is_ascii_alphabetic() || bytes[j] == b'_') {
                j += 1;
                while j < len && (bytes[j].is_ascii_alphanumeric() || bytes[j] == b'_') {
                    j += 1;
                }
                let dend = j;
                let closed = match quote {
                    Some(q) => {
                        if j < len && bytes[j] == q {
                            j += 1;
                            true
                        } else {
                            false
                        }
                    }
                    None => true,
                };
                if closed && dend > dstart {
                    out.push((i, j, line[dstart..dend].to_string()));
                    i = j;
                    continue;
                }
            }
        }
        i += 1;
    }
    out
}

/// Remove backslash-newline continuations, preserving escaped backslashes (`\\` before `\n`).
pub fn strip_line_continuations(text: &str) -> String {
    let bytes = text.as_bytes();
    let len = bytes.len();
    let mut out = String::with_capacity(len);
    let mut i = 0;
    while i < len {
        if bytes[i] == b'\\' {
            let start = i;
            while i < len && bytes[i] == b'\\' {
                i += 1;
            }
            let count = i - start;
            if i < len && bytes[i] == b'\n' && count % 2 == 1 {
                for _ in 0..(count - 1) {
                    out.push('\\');
                }
                i += 1; // skip the '\n'
            } else {
                for _ in 0..count {
                    out.push('\\');
                }
            }
        } else {
            let ch = text[i..].chars().next().unwrap();
            out.push(ch);
            i += ch.len_utf8();
        }
    }
    out
}

const WRAPPER_ARG: &str = r"-[^\s]*|[0-9][^\s]*";
const OPTION_VALUE: &str = r"\s+[^\s]+";
const UV_VALUE_OPTION: &str = r"(--(extra|no-extra|group|no-group|only-group|upgrade-group|env-file|with(-editable|-requirements)?|package|python(-platform)?|(default-|extra-)?index(-url|-strategy)?|find-links|keyring-provider|resolution|prerelease|fork-strategy|exclude-newer|link-mode|config-(setting|file)|cache-dir|color|allow-insecure-host|directory|project|[a-z-]+-package)|-[wifPCp])";

pub fn command_prefix_pattern() -> String {
    let uv_args = format!(r"(\s+({UV_VALUE_OPTION}{OPTION_VALUE}|{WRAPPER_ARG}))*");
    format!(
        concat!(
            r"(([A-Za-z_][A-Za-z0-9_]*=[^\s]*|if|then|else|elif|while|until|do|!|\{{|([^\s]+/)?(",
            r"(nice|nohup|caffeinate)(\s+({WRAPPER_ARG}))*|",
            r"env(\s+(-[uCP]{OPTION_VALUE}|{WRAPPER_ARG}))*|",
            r"g?timeout(\s+(-s{OPTION_VALUE}|{WRAPPER_ARG}))*|",
            r"time(\s+(-[of]{OPTION_VALUE}|{WRAPPER_ARG}))*|",
            r"exec(\s+(-a{OPTION_VALUE}|{WRAPPER_ARG}))*|",
            r"g?stdbuf(\s+(-[ioe]{OPTION_VALUE}|{WRAPPER_ARG}))*|",
            r"xargs(\s+(-[EIJad]{OPTION_VALUE}|{WRAPPER_ARG}))*|",
            r"arch(\s+(-(arch|d|e){OPTION_VALUE}|{WRAPPER_ARG}))*|",
            r"command(\s+-p)?|",
            r"uv{uv_args}\s+run{uv_args}|",
            r"python[0-9.]*(\s+(-[WX]{OPTION_VALUE}|-[^\s]*))*\s+-m))\s+|\(\s*)*"
        ),
        WRAPPER_ARG = WRAPPER_ARG,
        OPTION_VALUE = OPTION_VALUE,
        uv_args = uv_args,
    )
}

pub fn command_prefix_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(&format!(r"^\s*{}", command_prefix_pattern())).unwrap())
}

fn nested_shell_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(&format!(
            r"^\s*{}(?:bash|sh|zsh|dash)\s+(?:-[A-Za-z]*c[A-Za-z]*|--command)\s*$",
            command_prefix_pattern()
        ))
        .unwrap()
    })
}

/// Drop heredoc bodies, replace quoted text with `__literal__`, drop `#` comments,
/// and append the program of nested `bash -c '...'`, `$(...)`, and backtick substitutions.
/// Mirrors `shell_command_text` from `block-heavy-tests.sh` / `block-force-push.sh`.
pub fn shell_command_text(text: &str) -> String {
    let mut output = String::with_capacity(text.len());
    let mut code_text = String::with_capacity(text.len());
    let mut quote: Option<char> = None;
    let mut nested_text = String::new();
    let mut capture_nested = false;
    let mut heredoc_delimiter: Option<String> = None;
    let mut heredoc_strip_tabs = false;

    for line in text.split('\n') {
        if let Some(ref delim) = heredoc_delimiter {
            let candidate = if heredoc_strip_tabs {
                line.trim_start_matches('\t')
            } else {
                line
            };
            if candidate == delim {
                heredoc_delimiter = None;
            }
            continue;
        }
        code_text.push_str(line);
        code_text.push('\n');

        let chars: Vec<char> = line.chars().collect();
        let len = chars.len();
        let mut idx = 0;
        while idx < len {
            let ch = chars[idx];
            if let Some(q) = quote {
                if ch == q {
                    quote = None;
                    if capture_nested {
                        output.push_str(" ; ");
                        output.push_str(&shell_command_text(&nested_text));
                        nested_text.clear();
                        capture_nested = false;
                    }
                } else if capture_nested {
                    nested_text.push(ch);
                }
                idx += 1;
                continue;
            }

            if ch == '\'' || ch == '"' {
                let seg = current_segment_tail(&output);
                if nested_shell_re().is_match(seg) {
                    capture_nested = true;
                    nested_text.clear();
                } else {
                    output.push_str("__literal__");
                }
                quote = Some(ch);
                idx += 1;
                continue;
            }

            if ch == '\\' {
                output.push('\\');
                if idx + 1 < len {
                    output.push(chars[idx + 1]);
                    idx += 2;
                } else {
                    idx += 1;
                }
                continue;
            }

            if ch == '#' && (idx == 0 || chars[idx - 1].is_whitespace()) {
                break;
            }

            if ch == '<' && idx + 1 < len && chars[idx + 1] == '<' {
                let mut hi = idx + 2;
                let mut strip_tabs = false;
                if hi < len && chars[hi] == '-' {
                    strip_tabs = true;
                    hi += 1;
                }
                while hi < len && chars[hi].is_whitespace() {
                    hi += 1;
                }
                let hq = if hi < len && (chars[hi] == '\'' || chars[hi] == '"') {
                    let q = chars[hi];
                    hi += 1;
                    Some(q)
                } else {
                    None
                };
                let mut delim = String::new();
                while hi < len {
                    let hc = chars[hi];
                    if let Some(q) = hq {
                        if hc == q {
                            hi += 1;
                            break;
                        }
                    } else if hc.is_whitespace() || matches!(hc, ';' | '|' | '&' | '<' | '>') {
                        break;
                    }
                    delim.push(hc);
                    hi += 1;
                }
                if !delim.is_empty() {
                    heredoc_delimiter = Some(delim);
                    heredoc_strip_tabs = strip_tabs;
                }
                idx = hi;
                continue;
            }

            output.push(ch);
            idx += 1;
        }
        output.push('\n');
    }

    output.push_str(&command_substitution_text(&code_text));
    output
}

fn current_segment_tail(output: &str) -> &str {
    match output.rfind(|c: char| matches!(c, ';' | '|' | '&' | '\n')) {
        Some(pos) => &output[pos + 1..],
        None => output,
    }
}

fn command_substitution_end(chars: &[char], mut idx: usize) -> Option<usize> {
    let mut quote: Option<char> = None;
    let mut depth = 1usize;
    while idx < chars.len() {
        let ch = chars[idx];
        if let Some(q) = quote {
            if ch == '\\' && q == '"' {
                idx += 2;
                continue;
            }
            if ch == q {
                quote = None;
            }
            idx += 1;
            continue;
        }
        if ch == '\\' {
            idx += 2;
            continue;
        }
        if ch == '\'' || ch == '"' {
            quote = Some(ch);
        } else if ch == '(' {
            depth += 1;
        } else if ch == ')' {
            depth -= 1;
            if depth == 0 {
                return Some(idx);
            }
        }
        idx += 1;
    }
    None
}

fn command_substitution_text(text: &str) -> String {
    let chars: Vec<char> = text.chars().collect();
    let len = chars.len();
    let mut output = String::new();
    let mut quote: Option<char> = None;
    let mut idx = 0;

    while idx < len {
        let ch = chars[idx];
        if quote == Some('\'') {
            if ch == '\'' {
                quote = None;
            }
            idx += 1;
            continue;
        }
        if quote == Some('"') {
            if ch == '\\' {
                idx += 2;
                continue;
            }
            if ch == '"' {
                quote = None;
                idx += 1;
                continue;
            }
        } else {
            if ch == '\\' {
                idx += 2;
                continue;
            }
            if ch == '\'' || ch == '"' {
                quote = Some(ch);
                idx += 1;
                continue;
            }
        }

        if ch == '$' && idx + 1 < len && chars[idx + 1] == '(' {
            let start = idx + 2;
            if let Some(end) = command_substitution_end(&chars, start) {
                let nested: String = chars[start..end].iter().collect();
                output.push_str(" ; ");
                output.push_str(&shell_command_text(&nested));
                idx = end + 1;
            } else {
                let nested: String = chars[start..].iter().collect();
                output.push_str(" ; ");
                output.push_str(&shell_command_text(&nested));
                break;
            }
        } else if ch == '`' {
            let start = idx + 1;
            let mut ni = start;
            while ni < len {
                if chars[ni] == '\\' {
                    ni += 2;
                    continue;
                }
                if chars[ni] == '`' {
                    break;
                }
                ni += 1;
            }
            if ni < len {
                let nested: String = chars[start..ni].iter().collect();
                output.push_str(" ; ");
                output.push_str(&shell_command_text(&nested));
                idx = ni + 1;
            } else {
                let nested: String = chars[start..].iter().collect();
                output.push_str(" ; ");
                output.push_str(&shell_command_text(&nested));
                break;
            }
        } else {
            idx += 1;
        }
    }
    output
}

/// Faithful POSIX `shlex.shlex(text, posix=True, punctuation_chars=punct)` with
/// `whitespace=" \t\r"`, `whitespace_split=True`, `commenters=""`.
/// Returns `None` on unclosed quote or trailing dangling escape.
pub fn shlex_posix(text: &str, punct: &str) -> Option<Vec<String>> {
    let chars: Vec<char> = text.chars().collect();
    let len = chars.len();
    let mut tokens = Vec::new();
    let mut token = String::new();
    let mut state: char = ' '; // ' ', 'a' (word), 'c' (punct), '\'' or '"'
    let mut quoted = false;
    let mut idx = 0;

    while idx < len {
        let ch = chars[idx];
        idx += 1;

        match state {
            ' ' => {
                if ch == ' ' || ch == '\t' || ch == '\r' {
                    continue;
                } else if ch == '\\' {
                    if idx >= len {
                        return None;
                    }
                    let next = chars[idx];
                    idx += 1;
                    token.push(next);
                    state = 'a';
                } else if ch == '\'' || ch == '"' {
                    state = ch;
                    quoted = true;
                } else if punct.contains(ch) {
                    token.push(ch);
                    state = 'c';
                } else {
                    token.push(ch);
                    state = 'a';
                }
            }
            '\'' => {
                if ch == '\'' {
                    state = 'a';
                } else {
                    token.push(ch);
                }
            }
            '"' => {
                if ch == '"' {
                    state = 'a';
                } else if ch == '\\' {
                    if idx >= len {
                        return None;
                    }
                    let next = chars[idx];
                    idx += 1;
                    if next == '"' || next == '\\' {
                        token.push(next);
                    } else {
                        token.push('\\');
                        token.push(next);
                    }
                } else {
                    token.push(ch);
                }
            }
            'a' => {
                if ch == ' ' || ch == '\t' || ch == '\r' {
                    tokens.push(std::mem::take(&mut token));
                    quoted = false;
                    state = ' ';
                } else if ch == '\\' {
                    if idx >= len {
                        return None;
                    }
                    let next = chars[idx];
                    idx += 1;
                    token.push(next);
                } else if ch == '\'' || ch == '"' {
                    state = ch;
                    quoted = true;
                } else if punct.contains(ch) {
                    tokens.push(std::mem::take(&mut token));
                    quoted = false;
                    token.push(ch);
                    state = 'c';
                } else {
                    token.push(ch);
                }
            }
            'c' => {
                if punct.contains(ch) {
                    token.push(ch);
                } else {
                    tokens.push(std::mem::take(&mut token));
                    quoted = false;
                    idx -= 1;
                    state = ' ';
                }
            }
            _ => unreachable!(),
        }
    }

    if state == '\'' || state == '"' {
        return None;
    }
    if !token.is_empty() || quoted {
        tokens.push(token);
    }
    Some(tokens)
}

/// Lexical path normalization (matches Python `os.path.normpath`).
pub fn normpath(path: &Path) -> PathBuf {
    let mut parts: Vec<Component<'_>> = Vec::new();
    let is_abs = path.is_absolute();
    for comp in path.components() {
        match comp {
            Component::CurDir => {}
            Component::ParentDir => {
                if let Some(last) = parts.last() {
                    match last {
                        Component::Normal(_) => {
                            parts.pop();
                        }
                        Component::RootDir => {}
                        Component::ParentDir => parts.push(comp),
                        _ => {}
                    }
                } else if !is_abs {
                    parts.push(comp);
                }
            }
            other => parts.push(other),
        }
    }
    if parts.is_empty() {
        return if is_abs {
            PathBuf::from("/")
        } else {
            PathBuf::from(".")
        };
    }
    let mut out = PathBuf::new();
    for p in parts {
        out.push(p.as_os_str());
    }
    out
}

/// Resolve symlinks like Python's `Path.resolve(strict=False)`:
/// canonicalize the longest existing prefix, then append normalized remaining components.
pub fn resolve_non_strict(path: &Path) -> PathBuf {
    let abs = normpath(path);
    if let Ok(canon) = std::fs::canonicalize(&abs) {
        return canon;
    }
    let mut tail: Vec<std::ffi::OsString> = Vec::new();
    let mut cur = abs.as_path();
    loop {
        if let Ok(canon) = std::fs::canonicalize(cur) {
            let mut out = canon;
            for part in tail.into_iter().rev() {
                out.push(part);
            }
            return normpath(&out);
        }
        match (cur.parent(), cur.file_name()) {
            (Some(parent), Some(name)) if parent != cur => {
                tail.push(name.to_os_string());
                cur = parent;
            }
            _ => return abs,
        }
    }
}

/// Check whether `dir` is inside a `pydantic-ai` or `pydantic-ai-harness` git repo.
pub fn in_pyai_repo(dir: &Path) -> bool {
    let Ok(output) = Command::new("git")
        .args(["-C"])
        .arg(dir)
        .args(["config", "--local", "--get-regexp", r"^remote\..*\.url"])
        .output()
    else {
        return false;
    };
    if !output.status.success() {
        return false;
    }
    let stdout = String::from_utf8_lossy(&output.stdout);
    for line in stdout.lines() {
        let Some(url) = line.split_whitespace().nth(1) else {
            continue;
        };
        let tail = url
            .rsplit(|c| c == '/' || c == ':')
            .next()
            .unwrap_or("")
            .trim_end_matches(".git");
        if tail == "pydantic-ai" || tail == "pydantic-ai-harness" {
            return true;
        }
    }
    false
}

/// Compute target directory for a `cd` segment (mirrors `cd_directory` in `block-heavy-tests.sh`).
pub fn cd_directory(dir: &Path, segment: &str, hook_cwd: &Path, home: &Path) -> PathBuf {
    let words: Vec<&str> = segment.split_whitespace().collect();
    let mut target = "";
    for &w in words.iter().skip(1) {
        if w == "--"
            || (w.starts_with('-')
                && w.len() > 1
                && w[1..].chars().all(|c| matches!(c, 'L' | 'P' | 'e' | '@')))
        {
            continue;
        }
        target = w;
        break;
    }
    let mut path = if target.is_empty() {
        home.to_path_buf()
    } else if target == "-"
        || target.contains("__literal__")
        || target.contains('$')
        || target.contains('`')
        || target.contains('*')
        || target.contains('?')
        || target.contains('[')
    {
        hook_cwd.to_path_buf()
    } else if target == "~" {
        home.to_path_buf()
    } else if let Some(rest) = target.strip_prefix("~/") {
        home.join(rest)
    } else if target.starts_with('/') {
        PathBuf::from(target)
    } else {
        dir.join(target)
    };
    while !path.is_dir() {
        match path.parent() {
            Some(p) if p != path => path = p.to_path_buf(),
            _ => break,
        }
    }
    path
}

pub fn basename(path: &str) -> &str {
    let trimmed = path.trim_end_matches('/');
    trimmed.rsplit('/').next().unwrap_or("")
}
