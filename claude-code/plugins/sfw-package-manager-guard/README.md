# sfw-package-manager-guard

Standalone PreToolUse guard that stops coding agents from bypassing [Socket Firewall (`sfw`)](https://github.com/SocketDev/firewall-free) package-manager shims.

Use this plugin when you want only the package-manager shim guard without the rest of [`shell-guards`](../shell-guards).

## What it blocks

- **Path-invoked package managers**: `/opt/homebrew/bin/npm install ...`, `/usr/local/bin/pip3 install ...`, `/usr/local/bin/uv add ...`, `/usr/local/bin/uvx ...`, etc. (allows shims under `$SFW_SHIMS_DIR`, `.venv/bin/`, `node_modules/.bin/`, and non-resolving commands like `/usr/local/bin/uv run pytest`)
- **`PATH=` overrides and wrappers**: `PATH=/usr/bin npm install ...`, `env PATH=... uv pip install ...`, `command -p npm install ...`
- **`python` / `python3` `-m pip` installs**: `python -m pip install ...`, `python3 -m pip download ...`, `python3 -m pip wheel ...` (including versioned interpreters like `python3.12`, clustered flags like `-um pip` or `-umpip`, pip global options before the subcommand, and `uv run python -m pip install ...`). Read-only or non-resolving commands (`python3 -m pip list`, `--version`, `show`, `uninstall`) and `.venv/bin/python` are allowed.
- **Optional `npx` block**: set `SFW_GUARD_DENY_NPX=1` to steer `npx` to `bunx`.

A quoted command word counts the same as an unquoted one (`"$HOME/.local/bin/uv" add ...`, `"python3" -m pip install ...`), including inside `bash -c` programs and across backslash line continuations.

## Configure

```sh
# Override where your Socket Firewall shims live (default ~/.local/share/sfw-shims):
export SFW_SHIMS_DIR="$HOME/.local/share/sfw-shims"

# Optional: also block `npx` and suggest `bunx`:
export SFW_GUARD_DENY_NPX=1
```

## Binary resolution

`hooks/run-guard.sh` runs the compiled `shell-guards` binary with `--rule unshimmed-pm`, resolving it from `$SHELL_GUARDS_BIN`, a local repo build, `PATH`, or `~/.cache/shell-guards/`, and auto-downloading + SHA-256 verifying from GitHub Releases (`dsfaccini/davids-ai-toolset`) on first run. Fails open if unavailable.

## Install

### Claude Code

```
/plugin install sfw-package-manager-guard --marketplace dsfaccini/davids-ai-toolset
```

### Grok Build

```sh
grok plugin marketplace add dsfaccini/davids-ai-toolset
grok plugin install sfw-package-manager-guard --trust
```

### Antigravity (`agy`)

See [`antigravity/sfw-package-manager-guard`](../../../antigravity/sfw-package-manager-guard):

```sh
git clone https://github.com/dsfaccini/davids-ai-toolset
ln -s /path/to/davids-ai-toolset/antigravity/sfw-package-manager-guard ~/.gemini/config/plugins/sfw-package-manager-guard
```

### Codex

See [`codex/sfw-package-manager-guard`](../../../codex/sfw-package-manager-guard). Add to `~/.codex/config.toml`:

```toml
[features]
hooks = true

[[hooks.PreToolUse]]
matcher = "Bash"

[[hooks.PreToolUse.hooks]]
type = "command"
command = "bash /path/to/davids-ai-toolset/claude-code/plugins/sfw-package-manager-guard/hooks/run-guard.sh --protocol codex"
timeout = 10
statusMessage = "Checking Socket Firewall shims"
```

### mastracode

Merge into `~/.mastracode/hooks.json`:

```json
{
  "PreToolUse": [
    {
      "type": "command",
      "command": "bash /path/to/davids-ai-toolset/claude-code/plugins/sfw-package-manager-guard/hooks/run-guard.sh",
      "description": "Block package installs that bypass Socket Firewall shims",
      "matcher": { "tool_name": "execute_command" }
    }
  ]
}
```

## Develop

```sh
bash hooks/run-guard.test.sh
claude plugin validate .
```
