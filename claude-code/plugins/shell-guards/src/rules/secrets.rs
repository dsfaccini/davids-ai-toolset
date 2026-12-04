use super::{ToolCall, ToolKind};
use crate::shell::basename;
use regex::Regex;
use std::sync::OnceLock;

pub fn check_secret_read(call: &ToolCall) -> Option<String> {
    if call.tool_kind != ToolKind::Read {
        return None;
    }
    let file = call.file_path.as_deref()?;
    let base = basename(file);
    if base.is_empty() {
        return None;
    }

    static SECRET_NAME: OnceLock<Regex> = OnceLock::new();
    static EXAMPLE_EXT: OnceLock<Regex> = OnceLock::new();
    static PRIVATE_KEY: OnceLock<Regex> = OnceLock::new();
    static PUB_OR_EXAMPLE: OnceLock<Regex> = OnceLock::new();

    let example_ext =
        EXAMPLE_EXT.get_or_init(|| Regex::new(r"\.(example|sample|template)$").unwrap());
    let secret_re =
        SECRET_NAME.get_or_init(|| Regex::new(r"^(\.env|\.dev\.vars|\.zsh_secrets$)").unwrap());
    if secret_re.is_match(base) && !example_ext.is_match(base) {
        return Some(format!(
            "Do not read {base} directly — it contains secrets. Inspect variable names without printing values (e.g. test -f or cut -d= -f1)."
        ));
    }

    let private_key = PRIVATE_KEY
        .get_or_init(|| Regex::new(r"\.(pem|p12|pfx|key)$|^id_(rsa|ed25519|ecdsa)").unwrap());
    let pub_or_example =
        PUB_OR_EXAMPLE.get_or_init(|| Regex::new(r"\.(pub|example|sample|template)$").unwrap());
    if private_key.is_match(base) && !pub_or_example.is_match(base) {
        return Some(format!(
            "Do not read {base} — it looks like private key material. Verify it without printing contents (e.g. openssl ... -noout, test -f)."
        ));
    }
    None
}

pub fn check_secret_shell(call: &ToolCall) -> Option<String> {
    if !matches!(call.tool_kind, ToolKind::Bash | ToolKind::Unknown) {
        return None;
    }
    let cmd = call.command.as_deref()?;
    if !cmd.contains(".env")
        && !cmd.contains(".dev.vars")
        && !cmd.contains(".zsh_secrets")
        && !cmd.contains(".pem")
        && !cmd.contains(".p12")
        && !cmd.contains(".pfx")
    {
        return None;
    }

    static EXAMPLE_RE: OnceLock<Regex> = OnceLock::new();
    static NOOUT_RE: OnceLock<Regex> = OnceLock::new();
    static TEST_STRIP_RE: OnceLock<Regex> = OnceLock::new();
    static LS_STAT_STRIP_RE: OnceLock<Regex> = OnceLock::new();
    static SECRET_RE: OnceLock<Regex> = OnceLock::new();

    if EXAMPLE_RE
        .get_or_init(|| Regex::new(r"\.(example|sample|template)\b").unwrap())
        .is_match(cmd)
    {
        return None;
    }
    if NOOUT_RE
        .get_or_init(|| Regex::new(r"-noout\b").unwrap())
        .is_match(cmd)
    {
        return None;
    }

    let test_strip = TEST_STRIP_RE.get_or_init(|| {
        Regex::new(r#"(^|[;&|{!]|&&|\|\||(^|[^A-Za-z0-9_])(if|while|until|then|do|elif|else))\s*(test|\[\[?)\s+(!\s+)?-[a-zA-Z]\s+[^\s;&|<>()`]+"#).unwrap()
    });
    let ls_stat_strip = LS_STAT_STRIP_RE.get_or_init(|| {
        Regex::new(r#"(^|[;&|{!]|&&|\|\||(^|[^A-Za-z0-9_])(if|while|until|then|do|elif|else))\s*(ls|stat)(\s+[^\s;&|<>()`]+)+((\s*[0-9]*(>>?|<)&?\s*[^\s;&|<>()`]+)*)\s*(;|&&|\|\||$)"#).unwrap()
    });
    let secret_re = SECRET_RE.get_or_init(|| {
        Regex::new(r"\.env\b|\.dev\.vars\b|\.zsh_secrets\b|\.pem\b|\.p12\b|\.pfx\b").unwrap()
    });

    let rest_lines: Vec<String> = cmd
        .split('\n')
        .map(|line| {
            let mut s = test_strip.replace_all(line, "").into_owned();
            let mut cursor = 0usize;
            while cursor < s.len() {
                let Some(caps) = ls_stat_strip.captures(&s[cursor..]) else {
                    break;
                };
                let full = caps.get(0).unwrap();
                let redirs = caps.get(6).map_or("", |m| m.as_str());
                let term = caps.get(8).map_or("", |m| m.as_str());
                let mstart = cursor + full.start();
                let mend = cursor + full.end();
                if secret_re.is_match(redirs) {
                    cursor = mend;
                    continue;
                }
                let replacement = format!(";{term}");
                s.replace_range(mstart..mend, &replacement);
                cursor = mstart + replacement.len();
            }
            s
        })
        .collect();
    let rest = rest_lines.join("\n");

    if secret_re.is_match(&rest) {
        return Some(
            "Blocked: this command names a secret file. Check existence or metadata with test -f, ls, or stat; inspect certificates/keys with openssl … -noout; avoid printing secret values."
                .to_string(),
        );
    }
    None
}

pub fn check_drizzle_meta(call: &ToolCall) -> Option<String> {
    let reason =
        "Do not manually edit drizzle migration meta files. Use drizzle-kit generate instead.";
    match call.tool_kind {
        ToolKind::Edit | ToolKind::Write => {
            if call.file_path.as_deref()?.contains("drizzle/meta/") {
                return Some(reason.to_string());
            }
            None
        }
        ToolKind::ApplyPatch => {
            if call.command.as_deref()?.contains("drizzle/meta/") {
                return Some(reason.to_string());
            }
            None
        }
        _ => None,
    }
}

pub fn check_no_verify(call: &ToolCall) -> Option<String> {
    if !matches!(call.tool_kind, ToolKind::Bash | ToolKind::Unknown) {
        return None;
    }
    let cmd = call.command.as_deref()?;
    if !cmd.contains("--no-verify") {
        return None;
    }
    static RE: OnceLock<Regex> = OnceLock::new();
    let re = RE.get_or_init(|| {
        Regex::new(r"git\s+(commit|merge|rebase|push|cherry-pick|revert|am)\b[^|;&]*--no-verify\b")
            .unwrap()
    });
    if re.is_match(cmd) {
        return Some(
            "Do not skip git hooks with --no-verify. If hooks fail, fix the underlying issue (or the hook setup). If you genuinely need to bypass, ask the user first."
                .to_string(),
        );
    }
    None
}

pub fn check_co_authored_by(call: &ToolCall) -> Option<String> {
    if !matches!(call.tool_kind, ToolKind::Bash | ToolKind::Unknown) {
        return None;
    }
    let cmd = call.command.as_deref()?;
    if cmd.contains("noreply@anthropic.com") {
        return Some(
            "Remove the Co-Authored-By signature from the commit command. Do not include any Co-Authored-By line."
                .to_string(),
        );
    }
    None
}
