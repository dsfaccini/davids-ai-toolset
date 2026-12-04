use super::{ToolCall, ToolKind};
use crate::shell::find_heredoc_openers;
use regex::Regex;
use std::sync::OnceLock;

const REASON: &str = "\
Blocked: this command can signal far more processes than you intend.
  - pkill -f matches the pattern against every process's full command line.
    A short pattern such as \"cat\" matches every path under /Applications.
  - killall -m matches the name as a regular expression, with the same reach.
  - pkill stops reading options at the pattern. An option after the pattern becomes
    another pattern: `pkill -f cat -P $$` ignores -P and matches \"-P\" and the PID.
  - pgrep has the same rules when its output feeds kill.
  - pkill or killall by a dev server's name (vite, wrangler, workerd, miniflare, uvicorn) stops
    every session's servers, unless -P <ppid> comes first.
Do this instead:
  - A background task you started: stop it by its id with your harness's task-stop tool
    (TaskStop in Claude Code).
  - A process that holds a port: killport <port>. Where your shell lacks that function,
    run kill $(lsof -ti tcp:<port>).
  - Any other process: list the candidates in a separate command (pgrep -lf <pattern>),
    then kill only the PIDs you started (kill <pid>).
To kill by exact process name, put every option first: pkill -P <ppid> -x <name>";

const CAPTURED: &str = "@CAPTURED@";

pub fn check(call: &ToolCall) -> Option<String> {
    if !matches!(call.tool_kind, ToolKind::Bash | ToolKind::Unknown) {
        return None;
    }
    let raw_cmd = call.command.as_deref()?;
    if !raw_cmd.contains("pkill") && !raw_cmd.contains("pgrep") && !raw_cmd.contains("killall") {
        return None;
    }

    let cmd = strip_heredoc_bodies_simple(raw_cmd);

    static MENTIONS_RE: OnceLock<Regex> = OnceLock::new();
    static KILL_RE: OnceLock<Regex> = OnceLock::new();
    static XARGS_RE: OnceLock<Regex> = OnceLock::new();
    static CAPTURE_RE: OnceLock<Regex> = OnceLock::new();
    static REDIR_RE: OnceLock<Regex> = OnceLock::new();

    if !MENTIONS_RE
        .get_or_init(|| Regex::new(r"(^|[^A-Za-z0-9_.-])(pkill|pgrep|killall)(\s|$)").unwrap())
        .is_match(&cmd)
    {
        return None;
    }
    let feeds_kill = KILL_RE
        .get_or_init(|| Regex::new(r"(^|[^A-Za-z0-9_.-])kill(\s|$)").unwrap())
        .is_match(&cmd);

    let no_quotes: String = cmd.chars().filter(|&c| c != '"' && c != '\'').collect();
    let s1 = XARGS_RE
        .get_or_init(|| Regex::new(r"\|[ \t]*xargs").unwrap())
        .replace_all(&no_quotes, format!(" {CAPTURED}\nxargs"));
    let s2 = CAPTURE_RE
        .get_or_init(|| Regex::new(r"(\$\(|`)").unwrap())
        .replace_all(&s1, format!("\n{CAPTURED} "));
    let s3 = REDIR_RE
        .get_or_init(|| Regex::new(r"[0-9]?>>?").unwrap())
        .replace_all(&s2, "\n");

    for segment in s3.split(|c: char| matches!(c, '|' | ';' | '&' | '(' | ')' | '{' | '}' | '<' | '\n')) {
        let words: Vec<&str> = segment.split_whitespace().collect();
        let mut i = 0;
        while i < words.len() {
            let w = words[i];
            let skip = w.contains('=')
                || w.starts_with('-')
                || w.as_bytes().first().is_some_and(|b| b.is_ascii_digit())
                || matches!(
                    w,
                    CAPTURED
                        | "sudo"
                        | "doas"
                        | "command"
                        | "exec"
                        | "nohup"
                        | "time"
                        | "env"
                        | "xargs"
                        | "timeout"
                        | "nice"
                );
            if skip {
                i += 1;
            } else {
                break;
            }
        }
        if i >= words.len() {
            continue;
        }
        let name = words[i].rsplit('/').next().unwrap_or("");
        let args = &words[i + 1..];
        let blocked = match name {
            "pkill" => check_words("pkill", args),
            "killall" => check_words("killall", args),
            "pgrep" => feeds_kill && words.contains(&CAPTURED) && check_words("pgrep", args),
            _ => false,
        };
        if blocked {
            return Some(REASON.to_string());
        }
    }
    None
}

fn strip_heredoc_bodies_simple(command: &str) -> String {
    let mut kept = Vec::new();
    let mut delim: Option<String> = None;
    for line in command.split('\n') {
        if let Some(ref d) = delim {
            if line.trim_start() == d {
                delim = None;
            }
            continue;
        }
        if let Some((_, _, d)) = find_heredoc_openers(line).into_iter().next() {
            delim = Some(d);
        }
        kept.push(line);
    }
    kept.join("\n")
}

fn check_words(kind: &str, args: &[&str]) -> bool {
    static DEV_SERVER_RE: OnceLock<Regex> = OnceLock::new();
    static KILLALL_M_RE: OnceLock<Regex> = OnceLock::new();
    static SIGNAL_RE: OnceLock<Regex> = OnceLock::new();

    let dev_server = DEV_SERVER_RE.get_or_init(|| {
        Regex::new(r"(^|[^A-Za-z0-9_])(wrangler|vite|uvicorn|workerd|miniflare)([^A-Za-z0-9_]|$)")
            .unwrap()
    });
    let killall_m = KILLALL_M_RE.get_or_init(|| Regex::new(r"^-[a-z]*m[a-z]*$").unwrap());
    let signal_re = SIGNAL_RE.get_or_init(|| Regex::new(r"^-([0-9]+|[A-Z][A-Z0-9]+)$").unwrap());

    let mut operand_seen = false;
    let mut parent_set = false;
    let mut idx = 0;
    while idx < args.len() {
        let w = args[idx];
        idx += 1;
        if w == "--" {
            return false;
        }
        if !w.starts_with('-') || w.len() < 2 {
            operand_seen = true;
            if kind != "pgrep" && !parent_set && dev_server.is_match(w) {
                return true;
            }
            continue;
        }
        if operand_seen && kind != "killall" {
            return true;
        }
        if kind == "killall" {
            if killall_m.is_match(w) {
                return true;
            }
            continue;
        }
        if w == "--full" {
            return true;
        }
        if signal_re.is_match(w) {
            continue;
        }
        let opts: Vec<char> = w[1..].chars().collect();
        for (k, &c) in opts.iter().enumerate() {
            if c == 'f' {
                return true;
            }
            if c == 'P' {
                parent_set = true;
            }
            if matches!(c, 'F' | 'G' | 'J' | 'M' | 'N' | 'P' | 'U' | 'g' | 's' | 't' | 'u') {
                if k + 1 == opts.len() && idx < args.len() {
                    idx += 1;
                }
                break;
            }
        }
    }
    false
}
