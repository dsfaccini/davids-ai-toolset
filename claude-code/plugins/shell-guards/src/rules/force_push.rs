use super::{CheckContext, ToolCall, ToolKind};
use crate::shell::shell_command_text;
use regex::Regex;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::OnceLock;

fn effective_repo_cwd(ctx: &CheckContext) -> Option<PathBuf> {
    let cwd = ctx.cwd.as_ref()?;
    if cwd.is_dir() {
        Some(cwd.clone())
    } else {
        ctx.process_cwd.clone()
    }
}

pub fn check(call: &ToolCall, ctx: &CheckContext) -> Option<String> {
    if !matches!(call.tool_kind, ToolKind::Bash | ToolKind::Unknown) {
        return None;
    }
    let raw_cmd = call.command.as_deref()?;
    if !raw_cmd.contains("git") {
        return None;
    }

    let mut cmd = shell_command_text(raw_cmd);
    let repo_cwd = effective_repo_cwd(ctx);

    static ALIAS_RE: OnceLock<Regex> = OnceLock::new();
    static NORM_PUSH_RE: OnceLock<Regex> = OnceLock::new();
    static GIT_PUSH_RE: OnceLock<Regex> = OnceLock::new();
    static SPLIT_RE: OnceLock<Regex> = OnceLock::new();
    static SEG_PUSH_RE: OnceLock<Regex> = OnceLock::new();
    static FORCE_FLAG_RE: OnceLock<Regex> = OnceLock::new();
    static PLUS_REFSPEC_RE: OnceLock<Regex> = OnceLock::new();
    static CTRL_TOKEN_RE: OnceLock<Regex> = OnceLock::new();

    let alias_re =
        ALIAS_RE.get_or_init(|| Regex::new(r"(^|[|;&\s])git\s+([A-Za-z0-9_.-]+)").unwrap());
    if let (Some(cwd), Some(caps)) = (repo_cwd.as_deref(), alias_re.captures(&cmd)) {
        let alias_name = caps.get(2).unwrap().as_str().to_string();
        if alias_name != "push" && !is_git_builtin(&alias_name) {
            if let Some(body) =
                git_stdout(cwd, &["config", "--get", &format!("alias.{alias_name}")])
            {
                let norm = body.trim_start();
                let norm = if let Some(rest) = norm.strip_prefix("!git") {
                    if rest.starts_with(char::is_whitespace) {
                        rest.trim_start()
                    } else {
                        norm
                    }
                } else {
                    norm
                };
                if NORM_PUSH_RE
                    .get_or_init(|| Regex::new(r"^push\b").unwrap())
                    .is_match(norm)
                {
                    let pat = format!(
                        r"(^|[|;&\s])git\s+{}(\s|;|\||&|$)",
                        regex::escape(&alias_name)
                    );
                    if let Ok(re) = Regex::new(&pat) {
                        cmd = re
                            .replace_all(&cmd, format!("${{1}}git {norm}${{2}}"))
                            .into_owned();
                    }
                }
            }
        }
    }

    let git_push_re = GIT_PUSH_RE.get_or_init(|| Regex::new(r"(^|[|;&\s])git\s+push\b").unwrap());
    if !git_push_re.is_match(&cmd) {
        return None;
    }

    let split_re = SPLIT_RE.get_or_init(|| Regex::new(r"(\|\||&&|[|;&]|[0-9]?>>?|<)").unwrap());
    let seg_push_re = SEG_PUSH_RE.get_or_init(|| Regex::new(r"(^|\s)git\s+push\b").unwrap());
    let push_segs: Vec<String> = split_re
        .replace_all(&cmd, "\n")
        .lines()
        .filter(|l| seg_push_re.is_match(l))
        .map(String::from)
        .collect();
    let push_seg = push_segs.join("\n");

    let force_flag_re = FORCE_FLAG_RE.get_or_init(|| {
        Regex::new(r"(--force(-with-lease|-if-includes)?\b|(^|\s)-[A-Za-z]*f[A-Za-z]*\b|--mirror\b)")
            .unwrap()
    });
    if force_flag_re.is_match(&push_seg) {
        return Some(
            "Force push blocked: --force / -f / --force-with-lease / --force-if-includes / --mirror detected."
                .to_string(),
        );
    }

    let plus_refspec_re = PLUS_REFSPEC_RE.get_or_init(|| {
        Regex::new(r"(^|\s)\+[A-Za-z0-9._/*-]+(:[A-Za-z0-9._/*-]+)?(\b|$)").unwrap()
    });
    if plus_refspec_re.is_match(&push_seg) {
        return Some(
            "Force push blocked: refspec begins with `+` (forces non-fast-forward).".to_string(),
        );
    }

    let Some(cwd) = repo_cwd.as_deref() else {
        return None;
    };
    let ctrl_token_re = CTRL_TOKEN_RE
        .get_or_init(|| Regex::new(r"^(\|\|?|;|&&?|<|>>?|2>>?|2>&[0-9]+|>&[0-9]+)$").unwrap());
    let mut remote = String::new();
    'outer: for line in cmd.lines() {
        let mut found = false;
        for tok in line.split_whitespace() {
            if ctrl_token_re.is_match(tok) {
                break;
            }
            if !found && tok == "push" {
                found = true;
                continue;
            }
            if found && !tok.starts_with('-') {
                remote = tok.to_string();
                break 'outer;
            }
        }
    }

    let remotes: Vec<String> = git_stdout(cwd, &["remote"])
        .map(|s| s.lines().map(String::from).collect())
        .unwrap_or_default();

    if !remote.is_empty() && !remotes.iter().any(|r| r == &remote) {
        remote.clear();
    }

    if remote.is_empty() {
        if let Some(push_ref) = git_stdout(cwd, &["rev-parse", "--abbrev-ref", "@{push}"]) {
            if let Some(first) = push_ref.lines().next() {
                remote = first.split('/').next().unwrap_or("").to_string();
            }
        }
    }

    if !remote.is_empty() {
        return check_remote(cwd, &remote);
    }

    if let Some(head) = git_stdout(cwd, &["symbolic-ref", "--short", "HEAD"]) {
        let head_branch = head.trim();
        if !head_branch.is_empty() {
            for r in &remotes {
                if let Some(specs) =
                    git_stdout(cwd, &["config", "--get-all", &format!("remote.{r}.push")])
                {
                    for spec in specs.lines().filter(|s| s.starts_with('+')) {
                        let src = spec.trim_start_matches('+').split(':').next().unwrap_or("");
                        if src == head_branch
                            || src == "HEAD"
                            || src == format!("refs/heads/{head_branch}")
                        {
                            if let Some(msg) = check_remote(cwd, r) {
                                return Some(msg);
                            }
                        }
                    }
                }
            }
        }
    }

    None
}

fn check_remote(cwd: &Path, remote: &str) -> Option<String> {
    let specs = git_stdout(
        cwd,
        &["config", "--get-all", &format!("remote.{remote}.push")],
    )?;
    let offending = specs.lines().find(|l| l.starts_with('+'))?;
    Some(format!(
        "Force push blocked: remote.{remote}.push is configured with a refspec that begins with +, which forces non-fast-forward on every push (silent force). Offending entry: {offending}. Inspect: git config --get-all remote.{remote}.push. Fix: re-set the refspec without the leading +, or push to a different remote."
    ))
}

fn is_git_builtin(name: &str) -> bool {
    matches!(
        name,
        "add"
            | "am"
            | "apply"
            | "archive"
            | "bisect"
            | "blame"
            | "branch"
            | "bundle"
            | "cat-file"
            | "check-attr"
            | "check-ignore"
            | "checkout"
            | "cherry-pick"
            | "clean"
            | "clone"
            | "commit"
            | "config"
            | "describe"
            | "diff"
            | "fetch"
            | "format-patch"
            | "gc"
            | "grep"
            | "hash-object"
            | "help"
            | "hook"
            | "init"
            | "log"
            | "ls-files"
            | "ls-remote"
            | "ls-tree"
            | "merge"
            | "merge-base"
            | "mv"
            | "notes"
            | "pull"
            | "range-diff"
            | "rebase"
            | "reflog"
            | "remote"
            | "reset"
            | "restore"
            | "rev-list"
            | "rev-parse"
            | "revert"
            | "rm"
            | "shortlog"
            | "show"
            | "show-ref"
            | "sparse-checkout"
            | "stash"
            | "status"
            | "submodule"
            | "switch"
            | "symbolic-ref"
            | "tag"
            | "update-index"
            | "update-ref"
            | "whatchanged"
            | "worktree"
    )
}

fn git_stdout(cwd: &Path, args: &[&str]) -> Option<String> {
    let out = Command::new("git").arg("-C").arg(cwd).args(args).output().ok()?;
    if !out.status.success() {
        return None;
    }
    let s = String::from_utf8_lossy(&out.stdout).trim().to_string();
    if s.is_empty() { None } else { Some(s) }
}
