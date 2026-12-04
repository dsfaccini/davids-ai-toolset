use super::{ToolCall, ToolKind};
use crate::shell::{basename, find_heredoc_openers, shlex_posix};
use regex::Regex;
use std::sync::OnceLock;

const LOCK: &str = "uv.lock";
const MESSAGE: &str = "Do not edit uv.lock by hand: uv generates it. \
Run `uv add` or `uv remove` to change a dependency in pyproject.toml. \
Run `uv lock --upgrade-package <name>` to move one locked version, or `uv lock` to regenerate the lock. \
For a merge conflict in uv.lock, run `git checkout --theirs uv.lock && uv lock`. \
To restore a committed uv.lock, run `git checkout <ref> -- uv.lock`.";

const WRAPPERS: &[&str] = &[
    "command", "doas", "env", "exec", "nice", "nohup", "stdbuf", "sudo", "time", "timeout",
];
const SHELLS: &[&str] = &["bash", "dash", "sh", "zsh"];
const CHECKED: &[&str] = &[
    "sed", "perl", "tee", "cp", "mv", "install", "bash", "dash", "sh", "zsh",
];

fn is_lock(path: &str) -> bool {
    basename(path) == LOCK
}

fn is_python_name(name: &str) -> bool {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^python(?:\d+(?:\.\d+)?)?$").unwrap())
        .is_match(name)
}

fn patch_writes_lock(patch: &str) -> bool {
    static RE: OnceLock<Regex> = OnceLock::new();
    let re = RE.get_or_init(|| {
        Regex::new(r"(?m)^\*\*\* (?:Add File|Update File|Move to): (.+?)\s*$").unwrap()
    });
    re.captures_iter(patch).any(|c| is_lock(&c[1]))
}

pub fn check(call: &ToolCall) -> Option<String> {
    let blocked = match call.tool_kind {
        ToolKind::Edit | ToolKind::Write | ToolKind::MultiEdit | ToolKind::NotebookEdit => {
            call.file_path.as_deref().is_some_and(is_lock)
        }
        ToolKind::ApplyPatch => call
            .command
            .as_deref()
            .is_some_and(|c| c.contains(LOCK) && patch_writes_lock(c)),
        ToolKind::Bash | ToolKind::Unknown => {
            let Some(cmd) = call.command.as_deref() else {
                return None;
            };
            if !cmd.contains(LOCK) {
                return None;
            }
            if cmd.trim_start().starts_with("*** Begin Patch") {
                patch_writes_lock(cmd)
            } else {
                shell_writes_lock(cmd)
            }
        }
        _ => false,
    };

    if blocked {
        Some(MESSAGE.to_string())
    } else {
        None
    }
}

fn split_heredocs(command: &str) -> (String, Vec<(String, String)>) {
    let mut kept = Vec::new();
    let mut bodies = Vec::new();
    let mut pending: Vec<String> = Vec::new();
    let mut opener = String::new();
    let mut body: Vec<&str> = Vec::new();

    for line in command.split('\n') {
        if !pending.is_empty() {
            if line.trim() == pending[0] {
                bodies.push((opener.clone(), body.join("\n")));
                pending.remove(0);
                body.clear();
            } else {
                body.push(line);
            }
            continue;
        }
        pending = find_heredoc_openers(line)
            .into_iter()
            .map(|(_, _, d)| d)
            .collect();
        opener = line.to_string();
        kept.push(line);
    }
    (kept.join("\n"), bodies)
}

fn simple_commands(words: &[String]) -> Vec<(Vec<String>, Vec<String>)> {
    static REDIR_RE: OnceLock<Regex> = OnceLock::new();
    let redir_re = REDIR_RE.get_or_init(|| Regex::new(r"^[;&|()\n]*[<>][<>&|;()\n]*$").unwrap());

    let mut commands = Vec::new();
    let mut argv: Vec<String> = Vec::new();
    let mut targets: Vec<String> = Vec::new();
    let mut idx = 0;

    while idx < words.len() {
        let word = &words[idx];
        if redir_re.is_match(word) {
            if word.chars().any(|c| matches!(c, ';' | '(' | ')' | '\n'))
                && (!argv.is_empty() || !targets.is_empty())
            {
                commands.push((std::mem::take(&mut argv), std::mem::take(&mut targets)));
            }
            let operand = words.get(idx + 1).cloned().unwrap_or_default();
            if word.contains('>') {
                targets.push(operand);
            }
            if argv
                .last()
                .is_some_and(|w| !w.is_empty() && w.bytes().all(|b| b.is_ascii_digit()))
            {
                argv.pop();
            }
            idx += 2;
            continue;
        }
        if !word.is_empty() && word.chars().all(|c| matches!(c, ';' | '&' | '|' | '(' | ')' | '\n')) {
            if !argv.is_empty() || !targets.is_empty() {
                commands.push((std::mem::take(&mut argv), std::mem::take(&mut targets)));
            }
        } else {
            argv.push(word.clone());
        }
        idx += 1;
    }
    if !argv.is_empty() || !targets.is_empty() {
        commands.push((argv, targets));
    }
    commands
}

fn program(argv: &[String]) -> (&str, &[String]) {
    static ASSIGN_RE: OnceLock<Regex> = OnceLock::new();
    static DUR_RE: OnceLock<Regex> = OnceLock::new();
    let assign_re = ASSIGN_RE.get_or_init(|| Regex::new(r"^[A-Za-z_][A-Za-z0-9_]*=").unwrap());
    let dur_re = DUR_RE.get_or_init(|| Regex::new(r"^\d+(?:\.\d+)?[smhd]?$").unwrap());

    for (idx, word) in argv.iter().enumerate() {
        if assign_re.is_match(word) || word.starts_with('-') || WRAPPERS.contains(&word.as_str()) {
            continue;
        }
        if idx > 0 && argv[idx - 1] == "timeout" && dur_re.is_match(word) {
            continue;
        }
        return (basename(word), &argv[idx + 1..]);
    }
    ("", &[])
}

fn in_place_files<'a>(args: &'a [String], script_flags: &str) -> Option<Vec<&'a str>> {
    let mut in_place = false;
    let mut script_given = false;
    let mut operands: Vec<&'a str> = Vec::new();
    let mut idx = 0;

    while idx < args.len() {
        let arg = &args[idx];
        idx += 1;
        if arg == "--" {
            for a in &args[idx..] {
                operands.push(a.as_str());
            }
            break;
        }
        if arg.starts_with("--") {
            if arg.starts_with("--in-place") {
                in_place = true;
            }
            if arg == "--expression" || arg == "--file" {
                script_given = true;
                idx += 1;
            }
            if arg.starts_with("--expression=") || arg.starts_with("--file=") {
                script_given = true;
            }
            continue;
        }
        if !arg.starts_with('-') || arg == "-" {
            operands.push(arg.as_str());
            continue;
        }
        let chars: Vec<char> = arg[1..].chars().collect();
        for (pos, &flag) in chars.iter().enumerate() {
            if flag == 'i' {
                in_place = true;
                break;
            }
            if script_flags.contains(flag) {
                script_given = true;
                if pos + 1 == chars.len() {
                    idx += 1;
                }
                break;
            }
        }
    }
    if !in_place {
        return None;
    }
    if script_given {
        Some(operands)
    } else if operands.is_empty() {
        Some(Vec::new())
    } else {
        Some(operands[1..].to_vec())
    }
}

fn python_script_writes_lock(script: &str) -> bool {
    if !script.contains(LOCK) {
        return false;
    }
    static WRITE_DOT_RE: OnceLock<Regex> = OnceLock::new();
    static OTHER_WRITE_RE: OnceLock<Regex> = OnceLock::new();

    let write_dot = WRITE_DOT_RE.get_or_init(|| Regex::new(r"\.write(?:_text|_bytes)?\(").unwrap());
    for m in write_dot.find_iter(script) {
        let prefix = &script[..m.start()];
        if !prefix.ends_with("stdout") && !prefix.ends_with("stderr") {
            return true;
        }
    }

    let other_write = OTHER_WRITE_RE.get_or_init(|| {
        Regex::new(
            r#"open\([^,)]*,\s*(?:mode\s*=\s*)?['"][rbt]*[wax+]|\.open\(\s*(?:mode\s*=\s*)?['"][rbt]*[wax+]|shutil\.(?:copy|move)|os\.(?:replace|rename)"#
        ).unwrap()
    });
    other_write.is_match(script)
}

fn command_writes_lock(argv: &[String], targets: &[String]) -> bool {
    if targets.iter().any(|t| is_lock(t)) {
        return true;
    }
    let (name, args) = program(argv);
    if name == "git" {
        return false;
    }
    if name == "uv" {
        if args.first().map(String::as_str) == Some("run") {
            let start = args.iter().position(|arg| {
                let b = basename(arg);
                CHECKED.contains(&b) || is_python_name(b)
            });
            return start.is_some_and(|i| command_writes_lock(&args[i..], &[]));
        }
        return false;
    }
    if name == "sed" || name == "perl" {
        let script_flags = if name == "sed" { "ef" } else { "eE" };
        if let Some(files) = in_place_files(args, script_flags) {
            return files.into_iter().any(is_lock);
        }
        return false;
    }
    if name == "tee" {
        return args.iter().any(|a| !a.starts_with('-') && is_lock(a));
    }
    if matches!(name, "cp" | "mv" | "install") {
        let operands: Vec<&str> = args
            .iter()
            .filter(|a| !a.starts_with('-'))
            .map(String::as_str)
            .collect();
        if operands.len() < 2 {
            return false;
        }
        let destination = operands[operands.len() - 1];
        let sources = &operands[..operands.len() - 1];
        let into_dir = destination == "."
            || destination == ".."
            || (destination.ends_with('/')
                && !destination.starts_with('/')
                && !destination.starts_with('~')
                && !destination.starts_with('$'));
        return is_lock(destination) || (into_dir && sources.iter().any(|s| is_lock(s)));
    }
    if is_python_name(name) {
        if args.len() >= 2 {
            if let Some(pos) = args[..args.len() - 1].iter().position(|a| a == "-c") {
                return python_script_writes_lock(&args[pos + 1]);
            }
        }
        return false;
    }
    if SHELLS.contains(&name) {
        static SHELL_C_RE: OnceLock<Regex> = OnceLock::new();
        let shell_c = SHELL_C_RE.get_or_init(|| Regex::new(r"^-[A-Za-z]*c[A-Za-z]*$").unwrap());
        if args.len() >= 2 {
            if let Some(pos) = args[..args.len() - 1]
                .iter()
                .position(|a| shell_c.is_match(a))
            {
                return shell_writes_lock(&args[pos + 1]);
            }
        }
        return false;
    }
    false
}

fn shell_writes_lock(command: &str) -> bool {
    if !command.contains(LOCK) {
        return false;
    }
    static APPLY_PATCH_RE: OnceLock<Regex> = OnceLock::new();
    static PY_OPENER_RE: OnceLock<Regex> = OnceLock::new();
    static SH_OPENER_RE: OnceLock<Regex> = OnceLock::new();

    if APPLY_PATCH_RE
        .get_or_init(|| Regex::new(r"\bapply_patch\b").unwrap())
        .is_match(command)
        && patch_writes_lock(command)
    {
        return true;
    }

    let (text, heredocs) = split_heredocs(command);
    let py_opener = PY_OPENER_RE.get_or_init(|| {
        Regex::new(r"(?:^|[\s;&|(])(?:\S*/)?python(?:\d+(?:\.\d+)?)?\b").unwrap()
    });
    let sh_opener =
        SH_OPENER_RE.get_or_init(|| Regex::new(r"(?:^|[\s;&|(])(?:\S*/)?(?:bash|dash|sh|zsh)\b").unwrap());

    for (opener, body) in heredocs {
        if py_opener.is_match(&opener) && python_script_writes_lock(&body) {
            return true;
        }
        if sh_opener.is_match(&opener) && shell_writes_lock(&body) {
            return true;
        }
    }

    let cleaned = text.replace("\\\n", "");
    let Some(words) = shlex_posix(&cleaned, ";&|()<>\n") else {
        return false;
    };
    simple_commands(&words)
        .into_iter()
        .any(|(argv, targets)| command_writes_lock(&argv, &targets))
}
