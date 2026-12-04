use super::{ToolCall, ToolKind};
use crate::shell::shell_command_text;
use regex::Regex;
use std::sync::OnceLock;

const REASON: &str = "\
Blocked: busy-wait loop pins a CPU core (spins with no sleep). This is the exact
pattern that ran a zsh at 100% for hours.
  - To wait on a background job/PID, use: wait <pid>
  - To poll for a condition, put a `sleep 1` (or more) inside the loop body.
  - To wait for a background task YOU started via the Bash tool: don't poll at all —
    the harness re-invokes you with a completion notification when it finishes.";

pub fn check(call: &ToolCall) -> Option<String> {
    if !matches!(call.tool_kind, ToolKind::Bash | ToolKind::Unknown) {
        return None;
    }
    let raw_cmd = call.command.as_deref()?;
    if !raw_cmd.contains("while") && !raw_cmd.contains("until") {
        return None;
    }

    let cmd = shell_command_text(raw_cmd);

    static LOOP_RE: OnceLock<Regex> = OnceLock::new();
    static SLEEP_RE: OnceLock<Regex> = OnceLock::new();
    static READ_RE: OnceLock<Regex> = OnceLock::new();
    static NOOP_RE: OnceLock<Regex> = OnceLock::new();
    static POLL_RE: OnceLock<Regex> = OnceLock::new();

    if !LOOP_RE
        .get_or_init(|| Regex::new(r"(^|[|;&\s])(while|until)\b").unwrap())
        .is_match(&cmd)
    {
        return None;
    }
    if SLEEP_RE
        .get_or_init(|| Regex::new(r"(^|[|;&\s])(sleep|wait)\b").unwrap())
        .is_match(&cmd)
    {
        return None;
    }
    if READ_RE
        .get_or_init(|| {
            Regex::new(r"(while|until)\s+(([A-Za-z_][A-Za-z0-9_]*=[^\s]*\s+)*read\b|.*\|\s*read\b)")
                .unwrap()
        })
        .is_match(&cmd)
    {
        return None;
    }
    if NOOP_RE
        .get_or_init(|| Regex::new(r";\s*do\s+(:|true)\s*;").unwrap())
        .is_match(&cmd)
    {
        return Some(REASON.to_string());
    }
    if POLL_RE
        .get_or_init(|| {
            Regex::new(
                r"(while|until)\s[^;]*\b(kill\s+-0|pgrep|pkill\s+-0|ps\s+-p|test\s+-|\[\s+-[ef])\b",
            )
            .unwrap()
        })
        .is_match(&cmd)
    {
        return Some(REASON.to_string());
    }
    None
}
