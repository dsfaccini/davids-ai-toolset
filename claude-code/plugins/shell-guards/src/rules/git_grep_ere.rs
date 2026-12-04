use super::{ToolCall, ToolKind};
use crate::shell::shell_command_text;
use regex::Regex;
use std::sync::OnceLock;

const MSG: &str = "Blocked: git grep in extended-regexp mode (-E, --extended-regexp). Rerun the same command with -P in place of the -E flag: -niE becomes -niP. Keep the pattern and every other flag. Apple Git's -E engine grows memory without bound on alternation patterns.";

pub fn check(call: &ToolCall) -> Option<String> {
    if !matches!(call.tool_kind, ToolKind::Bash | ToolKind::Unknown) {
        return None;
    }
    let raw_cmd = call.command.as_deref()?;
    if !raw_cmd.contains("git") || !raw_cmd.contains("grep") {
        return None;
    }

    let cmd = shell_command_text(raw_cmd);

    static SPLIT_RE: OnceLock<Regex> = OnceLock::new();
    static GIT_GREP_ERE_RE: OnceLock<Regex> = OnceLock::new();

    let split_re = SPLIT_RE.get_or_init(|| Regex::new(r"(\|\||&&|[|;&]|[0-9]?>>?|<)").unwrap());
    let ere_re = GIT_GREP_ERE_RE.get_or_init(|| {
        Regex::new(
            r"(^|\s)([^\s]*/)?git(\s+(-[Cc]|--(git-dir|work-tree|namespace|config-env|attr-source))\s+[^\s]+|\s+-[^\s]*)*\s+grep(\s+[^\s]+)*\s+(--extended-regexp|-[A-Za-z]*E[A-Za-z]*)(\s|$)"
        ).unwrap()
    });

    for seg in split_re.replace_all(&cmd, "\n").lines() {
        if ere_re.is_match(seg) {
            return Some(MSG.to_string());
        }
    }
    None
}
