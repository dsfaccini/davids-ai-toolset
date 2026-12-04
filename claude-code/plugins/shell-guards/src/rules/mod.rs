pub mod broad_pkill;
pub mod busy_loop;
pub mod claude_print;
pub mod force_push;
pub mod git_grep_ere;
pub mod pyai_guards;
pub mod recursive_delete;
pub mod secrets;
pub mod unshimmed_pm;
pub mod uv_lock_edit;

use std::path::PathBuf;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ToolKind {
    Bash,
    Read,
    Grep,
    Edit,
    Write,
    MultiEdit,
    NotebookEdit,
    ApplyPatch,
    Unknown,
}

#[derive(Debug, Clone)]
pub struct ToolCall {
    pub tool_kind: ToolKind,
    pub raw_tool_name: String,
    pub command: Option<String>,
    pub file_path: Option<String>,
}

#[derive(Debug, Clone)]
pub struct CheckContext {
    pub cwd: Option<PathBuf>,
    pub process_cwd: Option<PathBuf>,
    pub home: PathBuf,
    pub tmpdir: PathBuf,
    pub claude_tmpdir: Option<PathBuf>,
    pub extra_delete_roots: Vec<PathBuf>,
    pub sfw_shims_dir: PathBuf,
    pub deny_npx: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum RuleName {
    SecretRead,
    SecretShell,
    ForcePush,
    GitGrepEre,
    NoVerify,
    CoAuthoredBy,
    RecursiveDelete,
    BroadTypecheck,
    HeavyTests,
    BusyLoop,
    BroadPkill,
    ClaudePrint,
    UvLockEdit,
    DrizzleMeta,
    UnshimmedPm,
}

impl RuleName {
    pub fn parse(s: &str) -> Option<Self> {
        let trimmed = s.rsplit('/').next().unwrap_or(s);
        match trimmed {
            "secret-read" => Some(Self::SecretRead),
            "secret-shell" => Some(Self::SecretShell),
            "force-push" | "block-force-push.sh" | "block-force-push" => Some(Self::ForcePush),
            "git-grep-ere" | "block-git-grep-ere.sh" | "block-git-grep-ere" => {
                Some(Self::GitGrepEre)
            }
            "no-verify" => Some(Self::NoVerify),
            "co-authored-by" => Some(Self::CoAuthoredBy),
            "recursive-delete" | "disallow-recursive-delete.py" | "disallow-recursive-delete" => {
                Some(Self::RecursiveDelete)
            }
            "broad-typecheck" | "block-broad-typecheck.sh" | "block-broad-typecheck" => {
                Some(Self::BroadTypecheck)
            }
            "heavy-tests" | "block-heavy-tests.sh" | "block-heavy-tests" => Some(Self::HeavyTests),
            "busy-loop" | "block-busy-loop.sh" | "block-busy-loop" => Some(Self::BusyLoop),
            "broad-pkill" | "block-broad-pkill.sh" | "block-broad-pkill" => Some(Self::BroadPkill),
            "claude-print" | "block-claude-print.py" | "block-claude-print" => {
                Some(Self::ClaudePrint)
            }
            "uv-lock-edit" | "block-uv-lock-edit.py" | "block-uv-lock-edit" => {
                Some(Self::UvLockEdit)
            }
            "drizzle-meta" => Some(Self::DrizzleMeta),
            "unshimmed-pm"
            | "block-unshimmed-package-manager.sh"
            | "block-unshimmed-package-manager" => Some(Self::UnshimmedPm),
            _ => None,
        }
    }
}

pub fn default_rules(tool_kind: ToolKind) -> Vec<RuleName> {
    match tool_kind {
        ToolKind::Read => vec![RuleName::SecretRead],
        ToolKind::Grep => vec![],
        ToolKind::Edit | ToolKind::Write => vec![RuleName::UvLockEdit, RuleName::DrizzleMeta],
        ToolKind::MultiEdit | ToolKind::NotebookEdit => vec![RuleName::UvLockEdit],
        ToolKind::ApplyPatch => vec![RuleName::UvLockEdit, RuleName::DrizzleMeta],
        ToolKind::Bash | ToolKind::Unknown => vec![
            RuleName::SecretShell,
            RuleName::ForcePush,
            RuleName::GitGrepEre,
            RuleName::NoVerify,
            RuleName::CoAuthoredBy,
            RuleName::RecursiveDelete,
            RuleName::BroadTypecheck,
            RuleName::HeavyTests,
            RuleName::BusyLoop,
            RuleName::BroadPkill,
            RuleName::ClaudePrint,
            RuleName::UvLockEdit,
        ],
    }
}

pub fn check_rule(rule: RuleName, call: &ToolCall, ctx: &CheckContext) -> Option<String> {
    match rule {
        RuleName::SecretRead => secrets::check_secret_read(call),
        RuleName::SecretShell => secrets::check_secret_shell(call),
        RuleName::ForcePush => force_push::check(call, ctx),
        RuleName::GitGrepEre => git_grep_ere::check(call),
        RuleName::NoVerify => secrets::check_no_verify(call),
        RuleName::CoAuthoredBy => secrets::check_co_authored_by(call),
        RuleName::RecursiveDelete => recursive_delete::check(call, ctx),
        RuleName::BroadTypecheck => pyai_guards::check_broad_typecheck(call, ctx),
        RuleName::HeavyTests => pyai_guards::check_heavy_tests(call, ctx),
        RuleName::BusyLoop => busy_loop::check(call),
        RuleName::BroadPkill => broad_pkill::check(call),
        RuleName::ClaudePrint => claude_print::check(call),
        RuleName::UvLockEdit => uv_lock_edit::check(call),
        RuleName::DrizzleMeta => secrets::check_drizzle_meta(call),
        RuleName::UnshimmedPm => unshimmed_pm::check(call, ctx),
    }
}

pub fn check_rules(rules: &[RuleName], call: &ToolCall, ctx: &CheckContext) -> Option<String> {
    for &rule in rules {
        if let Some(reason) = check_rule(rule, call, ctx) {
            return Some(reason);
        }
    }
    None
}
