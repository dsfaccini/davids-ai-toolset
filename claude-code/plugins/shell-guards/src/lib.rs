pub mod rules;
pub mod shell;

use rules::{CheckContext, ToolCall, ToolKind};
use serde_json::Value;
use std::env;
use std::path::PathBuf;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Protocol {
    Claude,
    Codex,
    Antigravity,
    Json,
}

impl Protocol {
    pub fn parse(s: &str) -> Option<Self> {
        match s {
            "claude" | "grok" | "mastracode" | "pax" => Some(Self::Claude),
            "codex" => Some(Self::Codex),
            "antigravity" | "agy" => Some(Self::Antigravity),
            "json" => Some(Self::Json),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CwdHint {
    Known(PathBuf),
    ExplicitNone,
    Omitted,
}

fn classify_tool(name: &str) -> ToolKind {
    match name {
        "Bash"
        | "bash"
        | "shell"
        | "execute_command"
        | "exec_command"
        | "run_terminal_command"
        | "run_command" => ToolKind::Bash,
        "Read" | "read" | "read_file" | "view_file" => ToolKind::Read,
        "Grep" | "grep" | "grep_search" => ToolKind::Grep,
        "Edit" | "edit" | "edit_file" | "replace_file_content" | "multi_replace_file_content" => {
            ToolKind::Edit
        }
        "Write" | "write" | "write_file" | "write_to_file" => ToolKind::Write,
        "MultiEdit" | "multi_edit" => ToolKind::MultiEdit,
        "NotebookEdit" | "notebook_edit" => ToolKind::NotebookEdit,
        "apply_patch" | "ApplyPatch" | "patch" => ToolKind::ApplyPatch,
        _ => ToolKind::Unknown,
    }
}

fn extract_str(obj: &serde_json::Map<String, Value>, keys: &[&str]) -> Option<String> {
    for &k in keys {
        if let Some(v) = obj.get(k) {
            if let Some(s) = v.as_str() {
                return Some(s.to_string());
            }
            if let Some(arr) = v.as_array() {
                if arr.iter().all(Value::is_string) {
                    let joined = arr
                        .iter()
                        .filter_map(Value::as_str)
                        .map(shell_quote_word)
                        .collect::<Vec<_>>()
                        .join(" ");
                    return Some(joined);
                }
            }
        }
    }
    None
}

fn shell_quote_word(word: &str) -> String {
    if !word.is_empty()
        && word.bytes().all(|b| {
            b.is_ascii_alphanumeric()
                || matches!(
                    b,
                    b'_' | b'@' | b'%' | b'+' | b'=' | b':' | b',' | b'.' | b'/' | b'-'
                )
        })
    {
        word.to_string()
    } else {
        format!("'{}'", word.replace('\'', "'\"'\"'"))
    }
}

/// Normalize PreToolUse payloads from Claude Code, Codex, Grok Build, MastraCode,
/// OpenCode, pi, Pax, and Antigravity.
pub fn parse_tool_call(payload: &Value) -> (ToolCall, CwdHint) {
    if let Some(tc) = payload.get("toolCall").and_then(Value::as_object) {
        let raw_name = tc
            .get("name")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let tool_kind = classify_tool(&raw_name);
        let args = tc.get("args").and_then(Value::as_object);
        let command = args.and_then(|a| extract_str(a, &["CommandLine", "command", "cmd"]));
        let file_path = args.and_then(|a| {
            extract_str(
                a,
                &[
                    "Path",
                    "TargetFile",
                    "AbsolutePath",
                    "file_path",
                    "path",
                    "notebook_path",
                ],
            )
        });
        let cwd = match payload.get("cwd") {
            Some(Value::Null) => CwdHint::ExplicitNone,
            Some(Value::String(s)) if !s.is_empty() => CwdHint::Known(PathBuf::from(s)),
            _ => CwdHint::Omitted,
        };
        return (
            ToolCall {
                tool_kind,
                raw_tool_name: raw_name,
                command,
                file_path,
            },
            cwd,
        );
    }

    let raw_name = payload
        .get("tool_name")
        .or_else(|| payload.get("toolName"))
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    let tool_kind = classify_tool(&raw_name);

    let input_obj = payload
        .get("tool_input")
        .or_else(|| payload.get("toolInput"))
        .or_else(|| payload.get("input"))
        .or_else(|| payload.get("arguments"))
        .or_else(|| payload.get("params"))
        .and_then(Value::as_object);

    let command = input_obj.and_then(|i| extract_str(i, &["command", "cmd", "patchText"]));
    let file_path =
        input_obj.and_then(|i| extract_str(i, &["file_path", "notebook_path", "path"]));
    let cwd = if let Some(d) = input_obj.and_then(|i| extract_str(i, &["workdir", "cwd"])) {
        if d.is_empty() {
            CwdHint::Omitted
        } else {
            CwdHint::Known(PathBuf::from(d))
        }
    } else {
        match payload.get("cwd") {
            Some(Value::Null) => CwdHint::ExplicitNone,
            Some(Value::String(s)) if !s.is_empty() => CwdHint::Known(PathBuf::from(s)),
            _ => CwdHint::Omitted,
        }
    };

    (
        ToolCall {
            tool_kind,
            raw_tool_name: raw_name,
            command,
            file_path,
        },
        cwd,
    )
}

pub fn build_context(payload_cwd: CwdHint, no_cwd: bool) -> CheckContext {
    let process_cwd = env::current_dir().ok();
    let cwd = if no_cwd {
        None
    } else {
        match payload_cwd {
            CwdHint::ExplicitNone => None,
            CwdHint::Known(p) => Some(if p.is_absolute() {
                p
            } else {
                process_cwd.as_ref().map(|d| d.join(&p)).unwrap_or(p)
            }),
            CwdHint::Omitted => Some(process_cwd.clone().unwrap_or_else(|| PathBuf::from("."))),
        }
    };
    let home = env::var("HOME")
        .ok()
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("/"));
    let tmpdir = env::var("TMPDIR")
        .ok()
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(env::temp_dir);
    let claude_tmpdir = env::var("CLAUDE_CODE_TMPDIR")
        .ok()
        .filter(|s| !s.is_empty())
        .map(PathBuf::from);
    let extra_delete_roots = env::var("RECURSIVE_DELETE_ROOTS")
        .unwrap_or_default()
        .split(':')
        .filter(|s| !s.is_empty())
        .map(|entry| {
            if entry == "~" {
                home.clone()
            } else if let Some(rest) = entry.strip_prefix("~/") {
                home.join(rest)
            } else {
                PathBuf::from(entry)
            }
        })
        .collect();
    let sfw_shims_dir = env::var("SFW_SHIMS_DIR")
        .ok()
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| home.join(".local/share/sfw-shims"));
    let deny_npx = env::var("SFW_GUARD_DENY_NPX")
        .ok()
        .is_some_and(|v| matches!(v.as_str(), "1" | "true" | "yes"));

    CheckContext {
        cwd,
        process_cwd,
        home,
        tmpdir,
        claude_tmpdir,
        extra_delete_roots,
        sfw_shims_dir,
        deny_npx,
    }
}
