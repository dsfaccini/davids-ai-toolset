use super::{CheckContext, ToolCall, ToolKind};
use crate::shell::{basename, cd_directory, command_prefix_re, in_pyai_repo, shell_command_text};
use regex::Regex;
use std::path::PathBuf;
use std::sync::OnceLock;

fn extract_segments(cmd: &str, strip_redirs: bool) -> Vec<String> {
    static REDIR1: OnceLock<Regex> = OnceLock::new();
    static REDIR2: OnceLock<Regex> = OnceLock::new();

    let expanded = shell_command_text(cmd);
    let prefix_re = command_prefix_re();
    let mut segs = Vec::new();
    for line in expanded
        .replace(')', " ")
        .split(|c| matches!(c, '|' | ';' | '&' | '\n'))
    {
        let mut s = prefix_re.replace(line, "").into_owned();
        if strip_redirs {
            let r1 = REDIR1.get_or_init(|| Regex::new(r"\s[0-9]*>>?(\s*[^\s]+)?").unwrap());
            let r2 = REDIR2.get_or_init(|| Regex::new(r"\s[0-9]*>&[0-9]+").unwrap());
            s = r1.replace_all(&s, "").into_owned();
            s = r2.replace_all(&s, "").into_owned();
        }
        segs.push(s);
    }
    segs
}

fn effective_repo_cwd(ctx: &CheckContext) -> Option<PathBuf> {
    let cwd = ctx.cwd.as_ref()?;
    if cwd.is_dir() {
        Some(cwd.clone())
    } else {
        ctx.process_cwd.clone()
    }
}

fn in_scope_segments(segments: &[String], matcher: &Regex, ctx: &CheckContext) -> Vec<String> {
    static CD_RE: OnceLock<Regex> = OnceLock::new();
    let cd_re = CD_RE.get_or_init(|| Regex::new(r"^\s*cd(\s|$)").unwrap());

    let Some(hook_cwd) = effective_repo_cwd(ctx) else {
        return Vec::new();
    };
    let mut dir = hook_cwd.clone();
    let mut matched = Vec::new();
    for seg in segments {
        if cd_re.is_match(seg) {
            dir = cd_directory(&dir, seg, &hook_cwd, &ctx.home);
        } else if matcher.is_match(seg) && in_pyai_repo(&dir) {
            matched.push(seg.clone());
        }
    }
    matched
}

pub fn check_broad_typecheck(call: &ToolCall, ctx: &CheckContext) -> Option<String> {
    if !matches!(call.tool_kind, ToolKind::Bash | ToolKind::Unknown) {
        return None;
    }
    let raw_cmd = call.command.as_deref()?;
    if !raw_cmd.contains("pyright") && !raw_cmd.contains("typecheck") {
        return None;
    }

    static TYPECHECK_CMD_RE: OnceLock<Regex> = OnceLock::new();
    static MAKE_TC_RE: OnceLock<Regex> = OnceLock::new();

    let tc_re = TYPECHECK_CMD_RE.get_or_init(|| {
        Regex::new(r"^\s*(([^\s]+/)?make\s+typecheck(-pyright|-mypy|-both)?|([^\s]+/)?pyright(\s|$))")
            .unwrap()
    });
    let segments = extract_segments(raw_cmd, true);
    if !segments.iter().any(|s| tc_re.is_match(s)) {
        return None;
    }
    let scoped = in_scope_segments(&segments, tc_re, ctx);
    if scoped.is_empty() {
        return None;
    }
    let joined = scoped.join("\n");

    let advice = |what: &str| {
        format!(
            "Blocked: {what} — whole-repo type checking peaks around 3 GB and runs ~10 minutes, and several agents doing it at once fills the machine's RAM.\n\
Typecheck the files you changed instead:\n\
  PYRIGHT_PYTHON_IGNORE_WARNINGS=1 uv run pyright path/to/changed.py tests/test_changed.py\n\
Whole-repo pyright runs in CI's lint job."
        )
    };

    if MAKE_TC_RE
        .get_or_init(|| Regex::new(r"(^|[|;&\s/])make\s+typecheck(-pyright|-mypy|-both)?\b").unwrap())
        .is_match(&joined)
    {
        return Some(advice("make typecheck"));
    }

    for seg in &scoped {
        let words: Vec<&str> = seg.split_whitespace().collect();
        for (i, &w) in words.iter().enumerate() {
            if basename(w) != "pyright" {
                continue;
            }
            let mut targeted = false;
            let mut j = i + 1;
            while j < words.len() {
                let a = words[j];
                if matches!(a, "--version" | "--help" | "-h" | "--createstub") {
                    targeted = true;
                    break;
                }
                if a.starts_with('-') {
                    if !a.contains('=')
                        && matches!(
                            a,
                            "--project"
                                | "--pythonpath"
                                | "--pythonplatform"
                                | "--pythonversion"
                                | "--typeshedpath"
                                | "--venvpath"
                                | "--level"
                                | "--outputformat"
                                | "-p"
                                | "-t"
                                | "-v"
                        )
                    {
                        j += 1;
                    } else if a == "--threads"
                        && j + 1 < words.len()
                        && words[j + 1].bytes().all(|b| b.is_ascii_digit())
                        && !words[j + 1].is_empty()
                    {
                        j += 1;
                    }
                    j += 1;
                    continue;
                }
                targeted = true;
                break;
            }
            if !targeted {
                return Some(advice("pyright with no target files (whole project)"));
            }
        }
    }
    None
}

pub fn check_heavy_tests(call: &ToolCall, ctx: &CheckContext) -> Option<String> {
    if !matches!(call.tool_kind, ToolKind::Bash | ToolKind::Unknown) {
        return None;
    }
    let raw_cmd = call.command.as_deref()?;
    if !raw_cmd.contains("pytest")
        && !raw_cmd.contains("make")
        && !raw_cmd.contains("coverage")
        && !raw_cmd.contains("tox")
        && !raw_cmd.contains("nox")
    {
        return None;
    }

    static HEAVY_CMD_RE: OnceLock<Regex> = OnceLock::new();
    static MAKE_TEST_RE: OnceLock<Regex> = OnceLock::new();
    static TOX_NOX_RE: OnceLock<Regex> = OnceLock::new();
    static XDIST_RE: OnceLock<Regex> = OnceLock::new();
    static COV_RUN_RE: OnceLock<Regex> = OnceLock::new();
    static TARGETED_RE: OnceLock<Regex> = OnceLock::new();
    static PYTEST_RE: OnceLock<Regex> = OnceLock::new();
    static PYTEST_COV_RE: OnceLock<Regex> = OnceLock::new();

    let heavy_re = HEAVY_CMD_RE.get_or_init(|| {
        Regex::new(
            r"^\s*(([^\s]+/)?make\s+(test|testcov|test-all-python|all)(\s|$)|([^\s]+/)?(tox|nox)(\s|$)|(([^\s]+/)?coverage\s+run)|(([^\s]+/)?pytest(\s|$)))"
        ).unwrap()
    });
    let segments = extract_segments(raw_cmd, false);
    if !segments.iter().any(|s| heavy_re.is_match(s)) {
        return None;
    }
    let scoped = in_scope_segments(&segments, heavy_re, ctx);
    if scoped.is_empty() {
        return None;
    }
    let joined = scoped.join("\n");

    let block = |why: &str| {
        format!(
            "Blocked: no full-suite / xdist / multi-python test runs locally — they spawn multi-GB process fleets that overwhelm the machine ({why}).\n\
Run targeted tests instead, e.g.:  uv run pytest tests/<file>.py::<test>   (no -n)\n\
Targeted coverage (no xdist) is allowed:  uv run coverage run -m pytest tests/<file>.py -p no:randomly -q\n\
For full coverage or the 3.10->3.13 matrix, push and let CI run it."
        )
    };

    if MAKE_TEST_RE
        .get_or_init(|| Regex::new(r"(^|[|;&\s/])make\s+(test|testcov|test-all-python|all)\b").unwrap())
        .is_match(&joined)
    {
        return Some(block("make test/testcov/test-all-python/all"));
    }
    if TOX_NOX_RE
        .get_or_init(|| Regex::new(r"(^|[|;&\s/])(tox|nox)\b").unwrap())
        .is_match(&joined)
    {
        return Some(block("tox/nox"));
    }

    let has_xdist = XDIST_RE
        .get_or_init(|| {
            Regex::new(r"(^|\s)(-n[\s=]*(auto|logical|[0-9]+)|--numprocesses\b)").unwrap()
        })
        .is_match(&joined);

    if COV_RUN_RE
        .get_or_init(|| Regex::new(r"(^|[|;&\s/])coverage\s+run\b").unwrap())
        .is_match(&joined)
    {
        if has_xdist {
            return Some(block("coverage run with xdist (-n/--numprocesses)"));
        }
        if !TARGETED_RE
            .get_or_init(|| Regex::new(r"(tests/|\.py\b|::)").unwrap())
            .is_match(&joined)
        {
            return Some(block(
                "coverage run without a targeted tests path (full suite)",
            ));
        }
    }

    if PYTEST_RE
        .get_or_init(|| Regex::new(r"(^|[|;&\s/])pytest\b").unwrap())
        .is_match(&joined)
    {
        if has_xdist {
            return Some(block(
                "pytest -n/--numprocesses (xdist) spawns one heavy worker per core",
            ));
        }
        if PYTEST_COV_RE
            .get_or_init(|| Regex::new(r"(^|\s)--cov\b").unwrap())
            .is_match(&joined)
        {
            return Some(block(
                "pytest --cov runs the suite under coverage instrumentation",
            ));
        }
    }

    None
}
