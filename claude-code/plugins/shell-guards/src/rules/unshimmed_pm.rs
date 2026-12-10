use super::{CheckContext, ToolCall, ToolKind};
use crate::shell::{basename, find_heredoc_openers};
use regex::Regex;
use std::sync::OnceLock;

const PM_NAMES: &[&str] = &[
    "npm", "pnpm", "bun", "yarn", "yarnpkg", "corepack", "pip", "pip3", "uv", "npx", "bunx",
    "pnpx", "uvx",
];

pub fn check(call: &ToolCall, ctx: &CheckContext) -> Option<String> {
    if !matches!(call.tool_kind, ToolKind::Bash | ToolKind::Unknown) {
        return None;
    }
    let raw_cmd = call.command.as_deref()?;
    if !PM_NAMES.iter().any(|pm| raw_cmd.contains(pm)) {
        return None;
    }

    let stripped = strip_pm(raw_cmd);

    static SPLIT_RE: OnceLock<Regex> = OnceLock::new();
    static REDIRECT_RE: OnceLock<Regex> = OnceLock::new();
    static SFW_RE: OnceLock<Regex> = OnceLock::new();
    static ASSIGN_RE: OnceLock<Regex> = OnceLock::new();
    static VERB_RE: OnceLock<Regex> = OnceLock::new();

    // A redirect and its target are dropped, so the target of `> npx` is never read as a command word. Digits
    // name a file descriptor only as a whole word, so `python3.12>log` keeps its digits.
    let redirect_re = REDIRECT_RE
        .get_or_init(|| Regex::new(r"(?:(^|\s)[0-9]+)?(?:>\||>>?|<<?<?)&?[ \t]*[^\s;&|<>()]*").unwrap());
    let split_re = SPLIT_RE.get_or_init(|| Regex::new(r"(\|\||&&|[|;&])").unwrap());
    let sfw_re = SFW_RE.get_or_init(|| Regex::new(r"(^|\s)sfw\s").unwrap());
    let assign_re =
        ASSIGN_RE.get_or_init(|| Regex::new(r"^[A-Za-z_][A-Za-z0-9_]*=[^\s]*\s*").unwrap());
    let verb_re = VERB_RE.get_or_init(|| {
        Regex::new(r"(^|\s)(add|audit|ci|create|dedupe|deploy|dlx|exec|fetch|i|import|install|install-ci-test|install-test|licenses|link|ln|outdated|pack|patch|prune|publish|rb|rebuild|remove|rm|setup|store|un|uninstall|unlink|up|update|upgrade|upgrade-interactive|wheel|download|x)(\s|$)").unwrap()
    });

    let shims_prefix = format!("{}/", ctx.sfw_shims_dir.to_string_lossy().trim_end_matches('/'));

    let unredirected = redirect_re.replace_all(&stripped, "${1} ");
    for seg in split_re.replace_all(&unredirected, "\n").lines() {
        if seg.is_empty() || sfw_re.is_match(seg) {
            continue;
        }
        let mut rest = seg.trim_start();
        let mut path_override = false;
        loop {
            let mut progressed = false;
            while let Some(m) = assign_re.find(rest) {
                if rest.starts_with("PATH=") {
                    path_override = true;
                }
                rest = &rest[m.end()..];
                progressed = true;
            }
            let Some(first) = rest.split_whitespace().next() else {
                break;
            };
            let first_base = basename(first);
            if first_base == "env" {
                let mut after = rest[first.len()..].trim_start();
                while let Some(tok) = after.split_whitespace().next() {
                    if tok == "--" {
                        after = after[tok.len()..].trim_start();
                        break;
                    }
                    if tok == "-" || tok == "--ignore-environment" {
                        path_override = true;
                        after = after[tok.len()..].trim_start();
                        continue;
                    }
                    if let Some(var) = tok.strip_prefix("--unset=") {
                        if var == "PATH" {
                            path_override = true;
                        }
                        after = after[tok.len()..].trim_start();
                        continue;
                    }
                    if tok == "--unset" {
                        after = after[tok.len()..].trim_start();
                        if let Some(arg) = after.split_whitespace().next() {
                            if arg == "PATH" {
                                path_override = true;
                            }
                            after = after[arg.len()..].trim_start();
                        }
                        continue;
                    }
                    if tok == "--chdir" || tok == "--split-string" {
                        after = after[tok.len()..].trim_start();
                        if let Some(arg) = after.split_whitespace().next() {
                            after = after[arg.len()..].trim_start();
                        }
                        continue;
                    }
                    if tok.starts_with("--") {
                        after = after[tok.len()..].trim_start();
                        continue;
                    }
                    if tok.starts_with('-') {
                        let bytes = tok.as_bytes();
                        let mut consume_next = false;
                        let mut check_unset_next = false;
                        for pos in 1..bytes.len() {
                            match bytes[pos] {
                                b'i' => path_override = true,
                                b'P' => {
                                    path_override = true;
                                    if pos + 1 == bytes.len() {
                                        consume_next = true;
                                    }
                                    break;
                                }
                                b'u' => {
                                    let tail = &tok[pos + 1..];
                                    if !tail.is_empty() {
                                        if tail == "PATH" {
                                            path_override = true;
                                        }
                                    } else {
                                        consume_next = true;
                                        check_unset_next = true;
                                    }
                                    break;
                                }
                                b'C' | b'S' => {
                                    if pos + 1 == bytes.len() {
                                        consume_next = true;
                                    }
                                    break;
                                }
                                _ => {}
                            }
                        }
                        after = after[tok.len()..].trim_start();
                        if consume_next {
                            if let Some(arg) = after.split_whitespace().next() {
                                if check_unset_next && arg == "PATH" {
                                    path_override = true;
                                }
                                after = after[arg.len()..].trim_start();
                            }
                        }
                        continue;
                    }
                    if assign_re.is_match(after) {
                        if after.starts_with("PATH=") {
                            path_override = true;
                        }
                        if let Some(m) = assign_re.find(after) {
                            after = &after[m.end()..];
                            continue;
                        }
                    }
                    break;
                }
                rest = after;
                progressed = true;
            } else if first_base == "command" {
                let mut after = rest[first.len()..].trim_start();
                while let Some(tok) = after.split_whitespace().next() {
                    if tok == "--" {
                        after = after[tok.len()..].trim_start();
                        break;
                    }
                    if tok.starts_with('-') {
                        if !tok.starts_with("--") && tok.contains('p') {
                            path_override = true;
                        }
                        if !tok.starts_with("--") && (tok.contains('v') || tok.contains('V')) {
                            after = "";
                            break;
                        }
                        after = after[tok.len()..].trim_start();
                        continue;
                    }
                    break;
                }
                rest = after;
                progressed = true;
            } else if first_base == "exec" {
                let mut after = rest[first.len()..].trim_start();
                while let Some(tok) = after.split_whitespace().next() {
                    if tok == "--" {
                        after = after[tok.len()..].trim_start();
                        break;
                    }
                    if tok.starts_with('-') && !tok.starts_with("--") && tok != "-" {
                        let bytes = tok.as_bytes();
                        let mut consume_next = false;
                        for pos in 1..bytes.len() {
                            match bytes[pos] {
                                b'c' => path_override = true,
                                b'a' => {
                                    if pos + 1 == bytes.len() {
                                        consume_next = true;
                                    }
                                    break;
                                }
                                _ => {}
                            }
                        }
                        after = after[tok.len()..].trim_start();
                        if consume_next {
                            if let Some(arg) = after.split_whitespace().next() {
                                after = after[arg.len()..].trim_start();
                            }
                        }
                        continue;
                    }
                    break;
                }
                rest = after;
                progressed = true;
            } else if first_base == "nohup" {
                rest = rest[first.len()..].trim_start();
                progressed = true;
            }
            if !progressed {
                break;
            }
        }
        let Some(word) = rest.split_whitespace().next() else {
            continue;
        };
        let base = basename(word);
        if is_python_name(base) {
            if let Some(pip_args) = python_module_pip_args(rest) {
                if is_pip_resolving_subcommand(&pip_args) && !is_venv_path(word) {
                    return Some(format!(
                        "Package install via '{word} -m pip' blocked: invoking pip as a Python module bypasses Socket Firewall shims. Call 'pip' or 'pip3' by bare name (or 'uv pip install') instead."
                    ));
                }
            }
            continue;
        }
        if base == "uv" {
            if let Some(pip_reason) = check_uv_run_pip_module(rest) {
                return Some(pip_reason);
            }
            if !is_uv_resolving_command(rest) {
                continue;
            }
        } else {
            if !PM_NAMES.contains(&base) {
                continue;
            }
            if base == "npx" && ctx.deny_npx {
                return Some("Use bunx instead of npx.".to_string());
            }
            let is_runner = matches!(base, "npx" | "bunx" | "pnpx" | "uvx");
            if !is_runner && !verb_re.is_match(rest) {
                continue;
            }
        }
        if path_override {
            return Some(format!(
                "Package install with a PATH override blocked: '{base}' would miss the Socket Firewall shims. Drop the PATH= prefix and call '{base}' by bare name."
            ));
        }
        if !word.contains('/') {
            continue;
        }
        if word.starts_with(&shims_prefix) || word.contains("/sfw-shims/") {
            continue;
        }
        if is_venv_path(word)
            || word.starts_with("node_modules/.bin/")
            || word.contains("/node_modules/.bin/")
        {
            continue;
        }
        return Some(format!(
            "Package install by path blocked: '{word}' bypasses the Socket Firewall shims. Call '{base}' by bare name so PATH resolves it through the shims."
        ));
    }
    None
}

fn is_python_name(name: &str) -> bool {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^python(?:\d+(?:\.\d+)?)?$").unwrap())
        .is_match(name)
}

fn is_venv_path(word: &str) -> bool {
    word.starts_with(".venv/bin/")
        || word.starts_with("venv/bin/")
        || word.contains("/.venv/bin/")
        || word.contains("/venv/bin/")
}

fn is_uv_top_value_opt(tok: &str) -> bool {
    matches!(
        tok,
        "--cache-dir"
            | "--python-preference"
            | "--directory"
            | "--project"
            | "--config-file"
            | "--color"
            | "--preview-features"
            | "--index"
            | "--default-index"
            | "--index-url"
            | "-i"
            | "--extra-index-url"
            | "--find-links"
            | "-f"
            | "--exclude-newer"
            | "--exclude-newer-package"
            | "--allow-insecure-host"
            | "--python"
            | "-p"
            | "--config-setting"
            | "-C"
            | "--config-settings-package"
            | "--fork-strategy"
            | "--link-mode"
            | "--no-build-package"
            | "--no-sources-package"
            | "--prerelease-package"
            | "--upgrade-group"
    )
}

fn is_uv_run_value_opt(tok: &str) -> bool {
    is_uv_top_value_opt(tok)
        || matches!(
            tok,
            "--extra"
                | "--no-extra"
                | "--group"
                | "--no-group"
                | "--only-group"
                | "--no-editable-package"
                | "--env-file"
                | "--package"
                | "--index-strategy"
                | "--keyring-provider"
                | "--resolution"
                | "--prerelease"
                | "--python-platform"
                | "--refresh-package"
                | "--upgrade-package"
                | "-P"
                | "--reinstall-package"
                | "--no-build-isolation-package"
                | "--no-binary-package"
                | "--only-binary-package"
                | "-w"
                | "--with"
                | "--with-requirements"
                | "--with-editable"
        )
}

fn scan_uv_run_short_flags(w: &str) -> (bool, bool, bool) {
    if !w.starts_with('-') || w.starts_with("--") || w == "-" {
        return (false, false, false);
    }
    let bytes = w.as_bytes();
    let mut has_with = false;
    let mut has_module = false;
    let mut consumes_next = false;
    for pos in 1..bytes.len() {
        match bytes[pos] {
            b'w' => {
                has_with = true;
                if pos + 1 == bytes.len() {
                    consumes_next = true;
                }
                break;
            }
            b'm' => has_module = true,
            b'i' | b'f' | b'P' | b'C' | b'p' => {
                if pos + 1 == bytes.len() {
                    consumes_next = true;
                }
                break;
            }
            _ => {}
        }
    }
    (has_with, has_module, consumes_next)
}

fn is_uv_resolving_command(rest: &str) -> bool {
    let words: Vec<&str> = rest.split_whitespace().collect();
    let mut i = 1;
    while i < words.len() {
        let w = words[i];
        if !w.starts_with('-') {
            break;
        }
        if !w.contains('=') && is_uv_top_value_opt(w) {
            i += 2;
        } else {
            i += 1;
        }
    }
    let Some(&sub) = words.get(i) else {
        return false;
    };
    i += 1;
    match sub {
        "add" | "sync" | "lock" => true,
        "pip" => {
            while i < words.len() {
                let w = words[i];
                if !w.starts_with('-') {
                    return matches!(w, "install" | "sync" | "compile");
                }
                if !w.contains('=') && (w == "--cert" || is_uv_top_value_opt(w)) {
                    i += 2;
                } else {
                    i += 1;
                }
            }
            false
        }
        "tool" => {
            while i < words.len() {
                let w = words[i];
                if !w.starts_with('-') {
                    return matches!(w, "install" | "run" | "upgrade");
                }
                if !w.contains('=') && is_uv_top_value_opt(w) {
                    i += 2;
                } else {
                    i += 1;
                }
            }
            false
        }
        "run" => {
            let mut saw_module = false;
            while i < words.len() {
                let w = words[i];
                if w == "--" {
                    i += 1;
                    break;
                }
                if !w.starts_with('-') {
                    break;
                }
                if matches!(w, "--with" | "--with-requirements" | "--with-editable")
                    || w.starts_with("--with=")
                    || w.starts_with("--with-requirements=")
                    || w.starts_with("--with-editable=")
                {
                    return true;
                }
                if w == "--module" {
                    saw_module = true;
                    i += 1;
                    continue;
                }
                if !w.starts_with("--") {
                    let (has_with, has_module, consumes_next) = scan_uv_run_short_flags(w);
                    if has_with {
                        return true;
                    }
                    if has_module {
                        saw_module = true;
                    }
                    i += if consumes_next { 2 } else { 1 };
                    continue;
                }
                if !w.contains('=') && is_uv_run_value_opt(w) {
                    i += 2;
                } else {
                    i += 1;
                }
            }
            if saw_module {
                if let Some(&target) = words.get(i) {
                    if target == "pip" || target.starts_with("pip.") {
                        return is_pip_resolving_subcommand(&words[i + 1..]);
                    }
                }
            }
            false
        }
        _ => false,
    }
}

fn check_uv_run_pip_module(rest: &str) -> Option<String> {
    let first = rest.split_whitespace().next()?;
    if basename(first) != "uv" {
        return None;
    }
    let mut after = rest[first.len()..].trim_start();
    while let Some(tok) = after.split_whitespace().next() {
        if !tok.starts_with('-') {
            break;
        }
        after = after[tok.len()..].trim_start();
        if !tok.contains('=') && is_uv_top_value_opt(tok) {
            if let Some(arg) = after.split_whitespace().next() {
                after = after[arg.len()..].trim_start();
            }
        }
    }
    let sub = after.split_whitespace().next()?;
    if sub != "run" {
        return None;
    }
    after = after[sub.len()..].trim_start();
    let mut saw_module = false;
    while let Some(tok) = after.split_whitespace().next() {
        if tok == "--" {
            after = after[tok.len()..].trim_start();
            break;
        }
        if !tok.starts_with('-') {
            break;
        }
        let mut consumes_next = false;
        if tok == "--module" {
            saw_module = true;
        } else if !tok.starts_with("--") {
            let (_, has_module, c_next) = scan_uv_run_short_flags(tok);
            if has_module {
                saw_module = true;
            }
            consumes_next = c_next;
        } else if !tok.contains('=') && is_uv_run_value_opt(tok) {
            consumes_next = true;
        }
        after = after[tok.len()..].trim_start();
        if consumes_next {
            if let Some(arg) = after.split_whitespace().next() {
                after = after[arg.len()..].trim_start();
            }
        }
    }
    let next_word = after.split_whitespace().next()?;
    if saw_module && (next_word == "pip" || next_word.starts_with("pip.")) {
        let pip_args: Vec<&str> = after[next_word.len()..].split_whitespace().collect();
        if is_pip_resolving_subcommand(&pip_args) {
            return Some(
                "Package install via 'uv run -m pip' blocked: invoking pip as a Python module bypasses Socket Firewall shims. Call 'pip' or 'pip3' by bare name (or 'uv pip install') instead."
                    .to_string(),
            );
        }
        return None;
    }
    if is_python_name(basename(next_word)) {
        if let Some(pip_args) = python_module_pip_args(after) {
            if is_pip_resolving_subcommand(&pip_args) && !is_venv_path(next_word) {
                return Some(format!(
                    "Package install via '{next_word} -m pip' blocked: invoking pip as a Python module bypasses Socket Firewall shims. Call 'pip' or 'pip3' by bare name (or 'uv pip install') instead."
                ));
            }
        }
    }
    None
}

fn python_module_pip_args(rest: &str) -> Option<Vec<&str>> {
    let words: Vec<&str> = rest.split_whitespace().collect();
    let mut i = 1;
    while i < words.len() {
        let w = words[i];
        if w == "--" || !w.starts_with('-') || w == "-" {
            return None;
        }
        if w.starts_with("--") {
            if matches!(w, "--check-hash-based-pycs") {
                i += 2;
            } else {
                i += 1;
            }
            continue;
        }
        let bytes = w.as_bytes();
        let mut advance = 1;
        for pos in 1..bytes.len() {
            match bytes[pos] {
                b'm' => {
                    let tail = &w[pos + 1..];
                    let (module, arg_start) = if !tail.is_empty() {
                        (tail, i + 1)
                    } else {
                        (*words.get(i + 1)?, i + 2)
                    };
                    if module == "pip" || module.starts_with("pip.") {
                        return Some(words[arg_start..].to_vec());
                    }
                    return None;
                }
                b'c' => return None,
                b'W' | b'X' => {
                    if pos + 1 == bytes.len() {
                        advance = 2;
                    }
                    break;
                }
                _ => {}
            }
        }
        i += advance;
    }
    None
}

fn is_pip_resolving_subcommand(args: &[&str]) -> bool {
    let mut i = 0;
    while i < args.len() {
        let a = args[i];
        if !a.starts_with('-') {
            return matches!(a, "install" | "download" | "wheel");
        }
        if !a.contains('=')
            && matches!(
                a,
                "--python"
                    | "--log"
                    | "--log-file"
                    | "--keyring-provider"
                    | "--proxy"
                    | "--retries"
                    | "--timeout"
                    | "--default-timeout"
                    | "--exists-action"
                    | "--trusted-host"
                    | "--cert"
                    | "--client-cert"
                    | "--cache-dir"
                    | "--use-feature"
                    | "--use-deprecated"
                    | "--resume-retries"
            )
        {
            i += 2;
        } else {
            i += 1;
        }
    }
    false
}

/// The text of a quoted word that names a package manager or a Python interpreter, by path or by bare name, and
/// where that word ends, as in `"$HOME/.local/bin/uv"` or `"python3"`. That word is a command, not data, so the rule
/// reads it as it reads the same word without quotes. Any other quoted text gives `None`.
fn quoted_command_word(
    chars: &[char],
    start: usize,
    quote: char,
    ansi: bool,
) -> Option<(String, usize)> {
    let mut inner = String::new();
    let mut i = start + 1;
    while i < chars.len() {
        let c = chars[i];
        if c == quote {
            let mut words = inner.split_whitespace();
            let word = words.next()?;
            let base = basename(word);
            let is_command = words.next().is_none()
                && !word.contains(|ch: char| {
                    matches!(ch, ';' | '|' | '&' | '(' | ')' | '<' | '>' | '`')
                })
                && (PM_NAMES.contains(&base) || is_python_name(base));
            return is_command.then_some((inner, i + 1));
        }
        if c == '\\' && (quote == '"' || ansi) {
            i += 1;
            if i >= chars.len() {
                return None;
            }
        }
        inner.push(c);
        i += 1;
    }
    None
}

fn strip_pm(text: &str) -> String {
    static NESTED_RE: OnceLock<Regex> = OnceLock::new();
    let nested_re = NESTED_RE.get_or_init(|| {
        Regex::new(r"(^|[\s/])(bash|sh|zsh|dash)(\s+(-[^\s]*|[a-z]+))*\s+(-[A-Za-z]*c[A-Za-z]*|--command)\s*$").unwrap()
    });

    let mut out = String::with_capacity(text.len());
    let mut q: Option<char> = None;
    let mut ansi = false;
    let mut delim: Option<String> = None;
    let mut nested = false;
    let mut body = String::new();
    let mut body_skips_newline = false;

    for line in text.split('\n') {
        if let Some(ref d) = delim {
            if line.trim_start() == d {
                delim = None;
            }
            continue;
        }
        let chars: Vec<char> = line.chars().collect();
        let len = chars.len();
        let mut i = 0;
        while i < len {
            let c = chars[i];
            if let Some(quote) = q {
                if c == quote {
                    q = None;
                    ansi = false;
                    if nested {
                        out.push_str(" ; ");
                        out.push_str(&strip_pm(&body));
                        out.push_str(" ; ");
                        body.clear();
                        nested = false;
                    }
                    i += 1;
                    continue;
                }
                if c == '\\' && (quote == '"' || ansi) {
                    // In a program in double quotes, \" is a quote and \\ a backslash. The program is checked as the
                    // shell reads it, so the backslash before either stays out.
                    if nested && !(quote == '"' && i + 1 < len && matches!(chars[i + 1], '"' | '\\')) {
                        body.push(c);
                    }
                    i += 1;
                    if i < len {
                        if nested {
                            body.push(chars[i]);
                        }
                        i += 1;
                    } else if nested && quote == '"' {
                        // A backslash that ends the line continues the program on the next one.
                        body.pop();
                        body_skips_newline = true;
                    }
                    continue;
                }
                if nested {
                    body.push(c);
                }
                i += 1;
                continue;
            }

            if c == '\\' {
                out.push(c);
                if i + 1 < len {
                    out.push(chars[i + 1]);
                    i += 2;
                } else {
                    i += 1;
                }
                continue;
            }

            if c == '#'
                && (i == 0
                    || chars[i - 1].is_whitespace()
                    || matches!(chars[i - 1], ';' | '&' | '|' | '(' | ')'))
            {
                break;
            }

            if c == '<'
                && i + 1 < len
                && chars[i + 1] == '<'
                && (i == 0 || chars[i - 1] != '<')
                && (i + 2 >= len || chars[i + 2] != '<')
            {
                let rest_str: String = chars[i..].iter().collect();
                if let Some((0, end_bytes, d)) = find_heredoc_openers(&rest_str).into_iter().next()
                {
                    delim = Some(d);
                    out.push_str("<<");
                    let consumed_chars = rest_str[..end_bytes].chars().count();
                    i += consumed_chars;
                    continue;
                }
            }

            if c == '\'' || c == '"' {
                q = Some(c);
                ansi = c == '\'' && i > 0 && chars[i - 1] == '$';
                let seg = match out.rfind(|ch: char| matches!(ch, ';' | '|' | '&' | '\n' | '(')) {
                    Some(pos) => &out[pos + 1..],
                    None => &out,
                };
                if nested_re.is_match(seg) {
                    nested = true;
                    body.clear();
                } else if let Some((word, end)) = quoted_command_word(&chars, i, c, ansi) {
                    // `$"python3"` and `$'python3'` run the bare word.
                    if out.ends_with('$') {
                        out.pop();
                    }
                    out.push_str(&word);
                    i = end;
                    q = None;
                    ansi = false;
                    continue;
                } else {
                    out.push_str("__literal__");
                }
                i += 1;
                continue;
            }

            out.push(c);
            i += 1;
        }
        if nested && q.is_some() && !body_skips_newline {
            body.push('\n');
        }
        body_skips_newline = false;
        if q.is_some() {
            // A newline inside quoted text is data and ends no command.
            out.push(' ');
        } else if ends_with_continuation(&out) {
            // The shell drops a backslash and the newline after it, so one line runs on.
            out.pop();
        } else {
            out.push('\n');
        }
    }
    out
}

/// True when `out` ends with a backslash that escapes its newline, which joins two lines. A line that ends in two
/// backslashes ends there: the shell keeps one.
fn ends_with_continuation(out: &str) -> bool {
    out.chars().rev().take_while(|ch| *ch == '\\').count() % 2 == 1
}
