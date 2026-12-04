use super::{ToolCall, ToolKind};
use crate::shell::{basename, find_heredoc_openers};
use regex::Regex;
use std::sync::OnceLock;

const MESSAGE: &str = "\
Blocked: never run `claude -p` or `claude --print`.
Fan out without spending API usage credits, in one of two ways:
  1. Your harness's subagent tool (Agent in Claude Code). A subagent runs in your own checkout.
  2. Interactive workers in separate tabs (for example, via herdr: https://github.com/herdrdev/herdr)
     when work must run in another directory.";

const WRAPPERS: &[&str] = &[
    "caffeinate",
    "command",
    "doas",
    "env",
    "exec",
    "nice",
    "nohup",
    "stdbuf",
    "sudo",
    "time",
    "timeout",
    "xargs",
];
const SHELLS: &[&str] = &["bash", "dash", "sh", "zsh"];
const KEYWORDS: &[&str] = &[
    "!", "{", "}", "do", "elif", "else", "if", "then", "until", "while",
];

pub fn check(call: &ToolCall) -> Option<String> {
    if !matches!(call.tool_kind, ToolKind::Bash | ToolKind::Unknown) {
        return None;
    }
    let cmd = call.command.as_deref()?;
    if !cmd.contains("claude") {
        return None;
    }
    if holds_claude_print(cmd) {
        Some(MESSAGE.to_string())
    } else {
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
        delimiters = find_heredoc_openers(line)
            .into_iter()
            .map(|(_, _, d)| d)
            .collect();
        kept.push(line);
    }
    kept.join("\n")
}

fn heredoc_scripts(command: &str) -> Vec<String> {
    static SHEBANG_RE: OnceLock<Regex> = OnceLock::new();
    static FEEDS_SHELL_RE: OnceLock<Regex> = OnceLock::new();

    let shebang_re = SHEBANG_RE.get_or_init(|| {
        Regex::new(r"^#!\s*(?:\S*/)?(?:env\s+(?:-\S+\s+)*)?(?:bash|dash|sh|zsh)\b").unwrap()
    });
    let feeds_shell_re = FEEDS_SHELL_RE.get_or_init(|| {
        Regex::new(r"(?:^|[\s;&|(])(?:\S*/)?(?:bash|dash|sh|zsh)(?:\s+-\S+)*\s*$").unwrap()
    });

    let mut scripts = Vec::new();
    let mut pending: Vec<(String, bool)> = Vec::new();
    let mut body: Vec<&str> = Vec::new();

    for line in command.split('\n') {
        if !pending.is_empty() {
            if line.trim() == pending[0].0 {
                let (_, fed) = pending.remove(0);
                if fed || body.first().is_some_and(|first| shebang_re.is_match(first)) {
                    scripts.push(body.join("\n"));
                }
                body.clear();
            } else {
                body.push(line);
            }
            continue;
        }
        pending = find_heredoc_openers(line)
            .into_iter()
            .map(|(start, _, d)| (d, feeds_shell_re.is_match(&line[..start])))
            .collect();
    }
    scripts
}

fn substitution_close(chars: &[char], mut idx: usize) -> Option<usize> {
    let mut depth = 1usize;
    let mut quote: Option<char> = None;
    while idx < chars.len() {
        let ch = chars[idx];
        if ch == '\\' && quote != Some('\'') {
            idx += 2;
            continue;
        } else if (ch == '\'' || ch == '"') && (quote.is_none() || quote == Some(ch)) {
            quote = if quote.is_some() { None } else { Some(ch) };
        } else if quote.is_none() && (ch == '(' || ch == ')') {
            if ch == '(' {
                depth += 1;
            } else {
                depth -= 1;
                if depth == 0 {
                    return Some(idx);
                }
            }
        }
        idx += 1;
    }
    None
}

fn scan(text: &str) -> Option<(Vec<Vec<String>>, Vec<String>)> {
    let chars: Vec<char> = text.chars().collect();
    let len = chars.len();
    let mut commands: Vec<Vec<String>> = Vec::new();
    let mut substitutions: Vec<String> = Vec::new();
    let mut words: Vec<String> = Vec::new();
    let mut word = String::new();
    let mut started = false;
    let mut quote: Option<char> = None;
    let mut idx = 0;

    let end_word = |words: &mut Vec<String>, word: &mut String, started: &mut bool| {
        if *started {
            words.push(std::mem::take(word));
        }
        *started = false;
    };

    while idx < len {
        let ch = chars[idx];
        if quote == Some('\'') {
            if ch == '\'' {
                quote = None;
            } else {
                word.push(ch);
            }
            idx += 1;
            continue;
        }
        if ch == '\\' && idx + 1 < len {
            let following = chars[idx + 1];
            if following != '\n' {
                if quote.is_none() || matches!(following, '"' | '\\' | '$' | '`') {
                    word.push(following);
                } else {
                    word.push(ch);
                    word.push(following);
                }
                started = true;
            }
            idx += 2;
            continue;
        }
        if ch == '$' && idx + 1 < len && chars[idx + 1] == '(' {
            let close = substitution_close(&chars, idx + 2);
            let end = close.map_or(len, |c| c + 1);
            let sub_end = close.unwrap_or(len);
            substitutions.push(chars[idx + 2..sub_end].iter().collect());
            for &c in &chars[idx..end] {
                word.push(c);
            }
            started = true;
            idx = end;
            continue;
        }
        if ch == '`' {
            let mut end = None;
            for j in (idx + 1)..len {
                if chars[j] == '`' {
                    end = Some(j);
                    break;
                }
            }
            let end = end?;
            substitutions.push(chars[idx + 1..end].iter().collect());
            for &c in &chars[idx..=end] {
                word.push(c);
            }
            started = true;
            idx = end + 1;
            continue;
        }
        if quote == Some('"') {
            if ch == '"' {
                quote = None;
            } else {
                word.push(ch);
            }
            idx += 1;
            continue;
        }
        if ch == '\'' || ch == '"' {
            quote = Some(ch);
            started = true;
        } else if ch == '#' && !started {
            while idx < len && chars[idx] != '\n' {
                idx += 1;
            }
            continue;
        } else if matches!(ch, ' ' | '\t' | '\r') {
            end_word(&mut words, &mut word, &mut started);
        } else if matches!(ch, ';' | '&' | '|' | '(' | ')' | '\n') {
            end_word(&mut words, &mut word, &mut started);
            if !words.is_empty() {
                commands.push(std::mem::take(&mut words));
            }
        } else {
            word.push(ch);
            started = true;
        }
        idx += 1;
    }

    if quote.is_some() {
        return None;
    }
    end_word(&mut words, &mut word, &mut started);
    if !words.is_empty() {
        commands.push(words);
    }
    Some((commands, substitutions))
}

fn prints(arguments: &[String]) -> bool {
    static SHORT_FLAGS_RE: OnceLock<Regex> = OnceLock::new();
    let short_flags = SHORT_FLAGS_RE.get_or_init(|| Regex::new(r"^-[A-Za-z]+$").unwrap());

    for arg in arguments {
        if arg == "--" {
            return false;
        }
        if arg == "--print" || arg.starts_with("--print=") {
            return true;
        }
        if short_flags.is_match(arg) && arg[1..].contains('p') {
            return true;
        }
    }
    false
}

fn runs_claude_print(words: &[String]) -> bool {
    static ASSIGN_RE: OnceLock<Regex> = OnceLock::new();
    static DURATION_RE: OnceLock<Regex> = OnceLock::new();
    static SHELL_C_RE: OnceLock<Regex> = OnceLock::new();

    let assign_re = ASSIGN_RE.get_or_init(|| Regex::new(r"^[A-Za-z_][A-Za-z0-9_]*=").unwrap());
    let duration_re = DURATION_RE.get_or_init(|| Regex::new(r"^\d+(?:\.\d+)?[smhd]?$").unwrap());
    let shell_c_re = SHELL_C_RE.get_or_init(|| Regex::new(r"^-[A-Za-z]*c[A-Za-z]*$").unwrap());

    let mut wrapped = false;
    let mut after_option = false;

    for (index, word) in words.iter().enumerate() {
        let name = basename(word);
        if name == "claude" {
            return prints(&words[index + 1..]);
        }
        if SHELLS.contains(&name) {
            let rest = &words[index + 1..];
            if let Some(flag_pos) = rest.iter().position(|v| shell_c_re.is_match(v)) {
                return flag_pos + 1 < rest.len() && holds_claude_print(&rest[flag_pos + 1]);
            }
            return false;
        }
        if KEYWORDS.contains(&word.as_str()) {
            continue;
        }
        if WRAPPERS.contains(&name) {
            wrapped = true;
            after_option = false;
        } else if assign_re.is_match(word) {
            after_option = false;
        } else if wrapped && (word.starts_with('-') || after_option || duration_re.is_match(word))
        {
            after_option = word.starts_with('-') && !word.contains('=');
        } else {
            return false;
        }
    }
    false
}

fn holds_claude_print(command: &str) -> bool {
    let Some((commands, substitutions)) = scan(&strip_heredoc_bodies(command)) else {
        return false;
    };
    commands.iter().any(|w| runs_claude_print(w))
        || substitutions.iter().any(|s| holds_claude_print(s))
        || heredoc_scripts(command)
            .iter()
            .any(|s| holds_claude_print(s))
}
