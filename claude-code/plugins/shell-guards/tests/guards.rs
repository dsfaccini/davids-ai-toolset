use serde_json::{Value, json};
use shell_guards::rules::{CheckContext, RuleName, check_rule, check_rules, default_rules};
use shell_guards::{CwdHint, parse_tool_call};
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

fn base_ctx() -> CheckContext {
    CheckContext {
        cwd: Some(PathBuf::from("/fixture-home/code")),
        process_cwd: Some(PathBuf::from("/fixture-home/code")),
        home: PathBuf::from("/fixture-home"),
        tmpdir: PathBuf::from("/fixture-tmp"),
        claude_tmpdir: None,
        extra_delete_roots: vec![
            PathBuf::from("/fixture-home/code"),
            PathBuf::from("/fixture-home/scratch"),
        ],
        sfw_shims_dir: PathBuf::from("/fixture-home/.local/share/sfw-shims"),
        deny_npx: false,
    }
}

fn hooks_dir() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("hooks")
}

fn eval_rule(rule: RuleName, payload: Value, ctx: &CheckContext) -> Option<String> {
    let (call, _) = parse_tool_call(&payload);
    check_rule(rule, &call, ctx)
}

fn load_cases(filename: &str) -> Vec<Value> {
    let path = hooks_dir().join(filename);
    let raw = fs::read_to_string(&path).expect("read cases file");
    let v: Value = serde_json::from_str(&raw).expect("parse cases json");
    v.get("cases")
        .and_then(Value::as_array)
        .expect("cases array")
        .clone()
}

fn make_temp_repo(prefix: &str, remote_url: Option<&str>) -> PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "shell-guards-test-{prefix}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    fs::create_dir_all(&dir).unwrap();
    let status = Command::new("git")
        .args(["init", "-q"])
        .current_dir(&dir)
        .status()
        .unwrap();
    assert!(status.success());
    let _ = Command::new("git")
        .args(["symbolic-ref", "HEAD", "refs/heads/main"])
        .current_dir(&dir)
        .status();
    if let Some(url) = remote_url {
        let status = Command::new("git")
            .args(["remote", "add", "origin", url])
            .current_dir(&dir)
            .status()
            .unwrap();
        assert!(status.success());
    }
    dir
}

#[test]
fn force_push_cases() {
    let repo = make_temp_repo("fp", None);
    let mut ctx = base_ctx();
    ctx.cwd = Some(repo.clone());
    ctx.process_cwd = Some(repo.clone());
    for case in load_cases("block-force-push.cases.json") {
        let cmd = case["command"].as_str().unwrap();
        let want = case["blocked"].as_bool().unwrap();
        let got = eval_rule(
            RuleName::ForcePush,
            json!({"tool_name": "Bash", "tool_input": {"command": cmd}}),
            &ctx,
        )
        .is_some();
        assert_eq!(got, want, "force-push failed for: {cmd}");
    }
    let _ = fs::remove_dir_all(&repo);
}

#[test]
fn busy_loop_cases() {
    let ctx = base_ctx();
    for case in load_cases("block-busy-loop.cases.json") {
        let cmd = case["command"].as_str().unwrap();
        let want = case["blocked"].as_bool().unwrap();
        let got = eval_rule(
            RuleName::BusyLoop,
            json!({"tool_name": "Bash", "tool_input": {"command": cmd}}),
            &ctx,
        )
        .is_some();
        assert_eq!(got, want, "busy-loop failed for: {cmd}");
    }
}

#[test]
fn broad_pkill_cases() {
    let ctx = base_ctx();
    for case in load_cases("block-broad-pkill.cases.json") {
        let cmd = case["command"].as_str().unwrap();
        let want = case["blocked"].as_bool().unwrap();
        let got = eval_rule(
            RuleName::BroadPkill,
            json!({"tool_name": "Bash", "tool_input": {"command": cmd}}),
            &ctx,
        )
        .is_some();
        assert_eq!(got, want, "broad-pkill failed for: {cmd}");
    }
}

#[test]
fn heavy_tests_cases() {
    let pyai = make_temp_repo("pyai-ht", Some("https://github.com/pydantic/pydantic-ai.git"));
    let other = make_temp_repo("other-ht", Some("https://github.com/example/other.git"));
    for case in load_cases("block-heavy-tests.cases.json") {
        let cmd = case["command"].as_str().unwrap();
        let want = case["blocked"].as_bool().unwrap();
        let in_scope = case.get("in_scope").and_then(Value::as_bool).unwrap_or(true);
        let dir = if in_scope { &pyai } else { &other };
        let mut ctx = base_ctx();
        ctx.cwd = Some(dir.clone());
        ctx.process_cwd = Some(dir.clone());
        let got = eval_rule(
            RuleName::HeavyTests,
            json!({"tool_name": "Bash", "tool_input": {"command": cmd}}),
            &ctx,
        )
        .is_some();
        assert_eq!(got, want, "heavy-tests failed for: {cmd} (in_scope={in_scope})");
    }
    let _ = fs::remove_dir_all(&pyai);
    let _ = fs::remove_dir_all(&other);
}

#[test]
fn broad_typecheck_cases() {
    let pyai = make_temp_repo("pyai-tc", Some("https://github.com/pydantic/pydantic-ai.git"));
    let other = make_temp_repo("other-tc", Some("https://github.com/example/other.git"));
    for case in load_cases("block-broad-typecheck.cases.json") {
        let cmd = case["command"].as_str().unwrap();
        let want = case["blocked"].as_bool().unwrap();
        let in_scope = case.get("in_scope").and_then(Value::as_bool).unwrap_or(true);
        let dir = if in_scope { &pyai } else { &other };
        let mut ctx = base_ctx();
        ctx.cwd = Some(dir.clone());
        ctx.process_cwd = Some(dir.clone());
        let got = eval_rule(
            RuleName::BroadTypecheck,
            json!({"tool_name": "Bash", "tool_input": {"command": cmd}}),
            &ctx,
        )
        .is_some();
        assert_eq!(got, want, "broad-typecheck failed for: {cmd} (in_scope={in_scope})");
    }
    let _ = fs::remove_dir_all(&pyai);
    let _ = fs::remove_dir_all(&other);
}

#[test]
fn recursive_delete_cases() {
    for case in load_cases("disallow-recursive-delete.cases.json") {
        let cmd = case["command"].as_str().unwrap();
        let want = case["blocked"].as_bool().unwrap();
        let cwd = case["cwd"].as_str().unwrap_or("/fixture-home/code");
        let mut ctx = base_ctx();
        ctx.cwd = Some(PathBuf::from(cwd));
        let got = eval_rule(
            RuleName::RecursiveDelete,
            json!({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": cwd}),
            &ctx,
        )
        .is_some();
        assert_eq!(got, want, "recursive-delete failed for: {cmd} (cwd={cwd})");
    }
}

#[test]
fn unshimmed_pm_and_python_pip_cases() {
    let ctx = base_ctx();
    let blocked = [
        "/opt/homebrew/bin/npm install lodash",
        "/usr/local/bin/pip3 install requests",
        "/usr/local/bin/uv add httpx",
        "/usr/local/bin/uv pip install requests",
        "/usr/local/bin/uv run --with httpx python -c 'import httpx'",
        "/usr/local/bin/uv run -whttpx python -c 'pass'",
        "/usr/local/bin/uv run -qw httpx python -c 'pass'",
        "/usr/local/bin/uv run --link-mode copy --with httpx python -c 'pass'",
        "uv run -m pip install requests",
        "uv run --module pip install requests",
        "env -P /usr/local/bin uv add httpx",
        "env -u PATH uv add httpx",
        "exec -c uv add httpx",
        "\"$HOME/.local/bin/uv\" add httpx",
        "'/usr/local/bin/uv' add httpx",
        "\"/usr/bin/python3\" -m pip install requests",
        "\"python3\" -m pip install requests",
        "$'python3' -m pip install requests",
        "/usr/local/bin/npm install > log.txt 2>&1",
        "python3.12>/dev/null -m pip install x",
        "\"/usr/local/bin/uv\">log add x",
        "cd web && \"/usr/local/bin/npm\" install left-pad",
        "bash -c \"\\\"/usr/local/bin/uv\\\" add httpx\"",
        "\"/usr/local/bin/uv\" \\\n  add httpx",
        "/usr/local/bin/uvx ruff check .",
        "PATH=/usr/bin npm install foo",
        "PATH=/usr/bin uv add httpx",
        "env PATH=/opt/homebrew/bin npm install foo",
        "env PATH=/opt/homebrew/bin uv pip install requests",
        "command -p pip3 install requests",
        "python -m pip install requests",
        "python3 -m pip install -r requirements.txt",
        "python3.12 -m pip download httpx",
        "python3 -m pip wheel .",
        "python3 -u -m pip install foo",
        "python3 -um pip install foo",
        "python3 -umpip install foo",
        "python3 -m pip --quiet install foo",
        "python3 -m pip --debug install foo",
        "python3 -m pip --timeout 30 install foo",
        "/opt/homebrew/bin/python3 -m pip install foo",
        "uv run python -m pip install foo",
        "echo ok && python3 -m pip install bar",
    ];
    for cmd in blocked {
        assert!(
            eval_rule(
                RuleName::UnshimmedPm,
                json!({"tool_name": "Bash", "tool_input": {"command": cmd}}),
                &ctx,
            )
            .is_some(),
            "expected block for: {cmd}"
        );
    }

    let allowed = [
        "npm install lodash",
        "uv add httpx",
        "env --chdir=/tmp uv add httpx",
        "uv run -m pip list",
        "\"uv\" add httpx",
        "echo \"/usr/local/bin/uv\" add httpx",
        "echo \"python3\" -m pip install requests",
        "echo x > \"/usr/local/bin/npm\"",
        "echo x >| /usr/local/bin/npm",
        "echo \"a\nb\" \"python3\" -m pip install x",
        "\"/usr/local/bin/uv\" run pytest tests/",
        "rm -f \\\n  \"/usr/local/bin/bunx\"",
        "uvx ruff check .",
        "/usr/local/bin/uv --version",
        "/usr/local/bin/uv run pytest tests/",
        "/usr/local/bin/uv pip list",
        "pip install requests",
        "npx vitest",
        "python3 -m pip --version",
        "python3 -m pip list",
        "python3 -m pip freeze",
        "python3 -m pip show requests",
        "python3 -m pip uninstall -y requests",
        "python3 -m pytest tests/",
        "python3 -c 'print(\"python -m pip install foo\")'",
        "echo 'python3 -m pip install requests'",
        "git commit -m 'block python -m pip install'",
        "/fixture-home/.local/share/sfw-shims/npm install lodash",
    ];
    for cmd in allowed {
        assert!(
            eval_rule(
                RuleName::UnshimmedPm,
                json!({"tool_name": "Bash", "tool_input": {"command": cmd}}),
                &ctx,
            )
            .is_none(),
            "expected allow for: {cmd}"
        );
    }

    let mut deny_npx_ctx = base_ctx();
    deny_npx_ctx.deny_npx = true;
    assert!(
        eval_rule(
            RuleName::UnshimmedPm,
            json!({"tool_name": "Bash", "tool_input": {"command": "npx vitest"}}),
            &deny_npx_ctx,
        )
        .is_some()
    );
}

#[test]
fn extra_default_rules() {
    let ctx = base_ctx();

    assert!(
        eval_rule(
            RuleName::GitGrepEre,
            json!({"tool_name": "Bash", "tool_input": {"command": "git grep -E 'foo|bar'"}}),
            &ctx,
        )
        .is_some()
    );
    assert!(
        eval_rule(
            RuleName::GitGrepEre,
            json!({"tool_name": "Bash", "tool_input": {"command": "git grep -P 'foo|bar'"}}),
            &ctx,
        )
        .is_none()
    );

    assert!(
        eval_rule(
            RuleName::NoVerify,
            json!({"tool_name": "Bash", "tool_input": {"command": "git commit --no-verify -m x"}}),
            &ctx,
        )
        .is_some()
    );
    assert!(
        eval_rule(
            RuleName::CoAuthoredBy,
            json!({"tool_name": "Bash", "tool_input": {"command": "git commit -m 'Co-Authored-By: Claude <noreply@anthropic.com>'"}}),
            &ctx,
        )
        .is_some()
    );
    assert!(
        eval_rule(
            RuleName::ClaudePrint,
            json!({"tool_name": "Bash", "tool_input": {"command": "claude -p 'hello'"}}),
            &ctx,
        )
        .is_some()
    );

    assert!(
        eval_rule(
            RuleName::SecretRead,
            json!({"tool_name": "Read", "tool_input": {"file_path": "/repo/.env"}}),
            &ctx,
        )
        .is_some()
    );
    assert!(
        eval_rule(
            RuleName::SecretRead,
            json!({"tool_name": "Read", "tool_input": {"file_path": "/repo/.env.example"}}),
            &ctx,
        )
        .is_none()
    );

    assert!(
        eval_rule(
            RuleName::UvLockEdit,
            json!({"tool_name": "Edit", "tool_input": {"file_path": "/repo/uv.lock"}}),
            &ctx,
        )
        .is_some()
    );
    assert!(
        eval_rule(
            RuleName::DrizzleMeta,
            json!({"tool_name": "Write", "tool_input": {"file_path": "/repo/drizzle/meta/_journal.json"}}),
            &ctx,
        )
        .is_some()
    );
}

#[test]
fn explicit_null_cwd_fails_open_on_cwd_dependent_rules() {
    let payload = json!({
        "tool_name": "Bash",
        "tool_input": {"command": "rm -rf relative/dir"},
        "cwd": Value::Null
    });
    let (call, hint) = parse_tool_call(&payload);
    assert_eq!(hint, CwdHint::ExplicitNone);
    let mut ctx = base_ctx();
    ctx.cwd = None;
    let rules = default_rules(call.tool_kind);
    assert!(check_rules(&rules, &call, &ctx).is_none());
}

#[test]
fn cli_protocols_and_enable_disable() {
    let bin = env!("CARGO_BIN_EXE_shell-guards");

    // Antigravity allow
    let out = run_cli(
        bin,
        &["--protocol", "antigravity"],
        &[],
        r#"{"toolCall":{"name":"run_command","args":{"CommandLine":"echo hi"}}}"#,
    );
    assert_eq!(out.status.code(), Some(0));
    let v: Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(v["decision"], "allow");

    // Antigravity deny with unshimmed-pm rule
    let out = run_cli(
        bin,
        &["--protocol", "antigravity", "--rule", "unshimmed-pm"],
        &[],
        r#"{"toolCall":{"name":"run_command","args":{"CommandLine":"python3 -m pip install requests"}}}"#,
    );
    assert_eq!(out.status.code(), Some(0));
    let v: Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(v["decision"], "deny");

    // SHELL_GUARDS_ENABLE enables opt-in unshimmed-pm
    let out = run_cli(
        bin,
        &["--protocol", "codex"],
        &[("SHELL_GUARDS_ENABLE", "unshimmed-pm")],
        r#"{"tool_name":"exec_command","tool_input":{"cmd":"python3 -m pip install requests"}}"#,
    );
    assert_eq!(out.status.code(), Some(0));
    let v: Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(v["hookSpecificOutput"]["permissionDecision"], "deny");

    // SHELL_GUARDS_DISABLE disables a default rule
    let out = run_cli(
        bin,
        &[],
        &[("SHELL_GUARDS_DISABLE", "force-push")],
        r#"{"tool_name":"Bash","tool_input":{"command":"git push --force"}}"#,
    );
    assert_eq!(out.status.code(), Some(0));
}

fn run_cli(
    bin: &str,
    args: &[&str],
    envs: &[(&str, &str)],
    stdin_str: &str,
) -> std::process::Output {
    let mut cmd = Command::new(bin);
    cmd.args(args)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    for &(k, v) in envs {
        cmd.env(k, v);
    }
    let mut child = cmd.spawn().unwrap();
    use std::io::Write;
    child
        .stdin
        .as_mut()
        .unwrap()
        .write_all(stdin_str.as_bytes())
        .unwrap();
    child.wait_with_output().unwrap()
}
