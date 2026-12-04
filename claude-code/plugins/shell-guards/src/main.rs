use serde_json::{Value, json};
use shell_guards::rules::{RuleName, check_rules, default_rules};
use shell_guards::{Protocol, build_context, parse_tool_call};
use std::collections::HashSet;
use std::env;
use std::io::{self, Read};
use std::process::ExitCode;

fn read_stdin_json() -> Option<Value> {
    let mut buf = String::new();
    io::stdin().read_to_string(&mut buf).ok()?;
    if buf.trim().is_empty() {
        return None;
    }
    serde_json::from_str(&buf).ok()
}

fn emit_result(protocol: Protocol, reason: Option<String>) -> ExitCode {
    match (protocol, reason) {
        (Protocol::Antigravity, None) => {
            println!("{}", json!({ "decision": "allow" }));
            ExitCode::SUCCESS
        }
        (Protocol::Antigravity, Some(msg)) => {
            println!("{}", json!({ "decision": "deny", "reason": msg }));
            ExitCode::SUCCESS
        }
        (Protocol::Codex, None) => ExitCode::SUCCESS,
        (Protocol::Codex, Some(msg)) => {
            println!(
                "{}",
                json!({
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": msg
                    }
                })
            );
            ExitCode::SUCCESS
        }
        (Protocol::Json, None) => ExitCode::SUCCESS,
        (Protocol::Json, Some(msg)) => {
            println!("{}", json!({ "decision": "deny", "reason": msg }));
            ExitCode::SUCCESS
        }
        (Protocol::Claude, None) => ExitCode::SUCCESS,
        (Protocol::Claude, Some(msg)) => {
            eprintln!("{msg}");
            println!("{}", json!({ "decision": "deny", "reason": msg }));
            ExitCode::from(2)
        }
    }
}

fn parse_csv_rules(raw: &str) -> Vec<RuleName> {
    raw.split(',')
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .filter_map(RuleName::parse)
        .collect()
}

fn main() -> ExitCode {
    let args: Vec<String> = env::args().skip(1).collect();

    if args.first().map(String::as_str) == Some("--version") {
        println!("shell-guards {}", env!("CARGO_PKG_VERSION"));
        return ExitCode::SUCCESS;
    }

    let mut protocol = Protocol::Claude;
    let mut no_cwd = false;
    let mut explicit_rules: Vec<RuleName> = Vec::new();
    let mut had_explicit_selector = false;
    let mut enable_rules: Vec<RuleName> = Vec::new();
    let mut disable_rules: HashSet<RuleName> = HashSet::new();

    if let Ok(raw) = env::var("SHELL_GUARDS_ENABLE") {
        enable_rules.extend(parse_csv_rules(&raw));
    }
    if let Ok(raw) = env::var("SHELL_GUARDS_DISABLE") {
        disable_rules.extend(parse_csv_rules(&raw));
    }

    let mut i = 0;
    // Allow optional `pre-tool-use` subcommand for parity with CLI conventions.
    if args.first().map(String::as_str) == Some("pre-tool-use") {
        i = 1;
    }

    while i < args.len() {
        match args[i].as_str() {
            "--protocol" => {
                if let Some(p) = args.get(i + 1).and_then(|s| Protocol::parse(s)) {
                    protocol = p;
                }
                i += 2;
            }
            "--no-cwd" => {
                no_cwd = true;
                i += 1;
            }
            "--rule" => {
                had_explicit_selector = true;
                if let Some(r) = args.get(i + 1).and_then(|s| RuleName::parse(s)) {
                    explicit_rules.push(r);
                }
                i += 2;
            }
            "--enable" => {
                if let Some(r) = args.get(i + 1).and_then(|s| RuleName::parse(s)) {
                    enable_rules.push(r);
                }
                i += 2;
            }
            "--disable" => {
                if let Some(r) = args.get(i + 1).and_then(|s| RuleName::parse(s)) {
                    disable_rules.insert(r);
                }
                i += 2;
            }
            other if !other.starts_with('-') => {
                // Legacy positional guard filename (e.g. `block-force-push.sh`, `no-such-guard.sh`).
                had_explicit_selector = true;
                if let Some(r) = RuleName::parse(other) {
                    explicit_rules.push(r);
                }
                i += 1;
            }
            _ => {
                i += 1;
            }
        }
    }

    let Some(payload) = read_stdin_json() else {
        return emit_result(protocol, None);
    };
    if payload.get("toolCall").is_some() && protocol == Protocol::Claude {
        protocol = Protocol::Antigravity;
    }

    let (call, payload_cwd) = parse_tool_call(&payload);
    let ctx = build_context(payload_cwd, no_cwd);

    let selected: Vec<RuleName> = if had_explicit_selector {
        explicit_rules
    } else {
        let mut list = default_rules(call.tool_kind);
        for r in enable_rules {
            if !list.contains(&r) {
                list.push(r);
            }
        }
        list.into_iter()
            .filter(|r| !disable_rules.contains(r))
            .collect()
    };

    let reason = check_rules(&selected, &call, &ctx);
    emit_result(protocol, reason)
}
