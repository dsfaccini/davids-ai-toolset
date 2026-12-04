# shell-guards

Compiled PreToolUse hooks that stop a coding agent before a command or file operation does outsized damage. Each guard tells the agent why it was blocked and what to do instead.

## Guards

| Rule | Default | Blocks | Scope |
| --- | --- | --- | --- |
| `force-push` | on | `git push --force`, `-f`, `--force-with-lease`, `--force-if-includes`, `--mirror`, `+refspec`, a `+` refspec in `remote.<name>.push`, and git aliases that expand to any of these | everywhere |
| `busy-loop` | on | `while`/`until` loops that spin a CPU core with no `sleep` or `wait` | everywhere |
| `broad-pkill` | on | `pkill -f`, `killall -m`, an option after the pattern, and `pgrep` output fed to `kill` | everywhere |
| `recursive-delete` | on | `rm -r`/`-R`/`--recursive` unless every target resolves strictly inside an approved root | everywhere |
| `heavy-tests` | on | `make test`/`testcov`/`test-all-python`/`all`, `tox`, `nox`, pytest with xdist or `--cov`, untargeted `coverage run` | `pydantic-ai` and `pydantic-ai-harness` |
| `broad-typecheck` | on | `make typecheck*` and `pyright` with no target files | `pydantic-ai` and `pydantic-ai-harness` |
| `git-grep-ere` | on | `git grep -E` / `--extended-regexp` (use `-P` or `rg`) | everywhere |
| `no-verify` | on | `git commit`/`merge`/`rebase`/`push`/`cherry-pick`/`revert`/`am --no-verify` | everywhere |
| `co-authored-by` | on | `Co-Authored-By` trailers pointing at `noreply@anthropic.com` | everywhere |
| `secret-read` | on | Direct reads of `.env*`, `.dev.vars`, `.zsh_secrets`, or private keys (allows `.example`/`.sample`/`.template`/`.pub`) | everywhere |
| `secret-shell` | on | Shell commands naming secret files outside safe checks (`test -f`, `ls`, `stat`, `openssl ... -noout`) | everywhere |
| `claude-print` | on | Headless `claude -p` / `claude --print` invocations | everywhere |
| `uv-lock-edit` | on | Direct edits or shell writes to `uv.lock` (use `uv lock` / `uv add` / `uv remove`) | everywhere |
| `drizzle-meta` | on | Manual edits to `drizzle/meta/` files (use `drizzle-kit generate`) | everywhere |
| `unshimmed-pm` | opt-in | Package installs bypassing Socket Firewall shims (path-invoked package managers, `PATH=` overrides, `python`/`python3 -m pip install\|download\|wheel`). For this rule alone, see [`sfw-package-manager-guard`](../sfw-package-manager-guard). | everywhere |

The two `pydantic-ai` guards identify the repo by its git remote URLs, so they cover every clone, fork and worktree and stay silent everywhere else.

Every harness calls `hooks/run-guards.sh`, which runs a single compiled Rust binary (`shell-guards`) and returns the first deny.

## Binary resolution

`hooks/run-guards.sh` resolves `shell-guards` in this order:

1. `$SHELL_GUARDS_BIN` (if set and executable)
2. Local build at `<plugin>/target/release/shell-guards`
3. `shell-guards` on `PATH`
4. Cached release binary at `${XDG_CACHE_HOME:-$HOME/.cache}/shell-guards/shell-guards-<version>`
5. Automatic download + SHA-256 verification from GitHub Releases (`dsfaccini/davids-ai-toolset`, macOS arm64/x86_64 and Linux x86_64/arm64)
6. Local `cargo build --release --locked` fallback when running from a source checkout with Rust installed

If no binary can be resolved, the hook fails open so it never blocks work.

## Requirements

`bash` and `git` on `PATH` (plus `curl` + `tar` for automatic binary download, or Rust `cargo` for building from source). macOS or Linux.

## Configure

All configuration uses environment variables in the environment that launches the harness:

```sh
# Approve extra roots for recursive-delete (system temp dirs are always allowed):
export RECURSIVE_DELETE_ROOTS="$HOME/projects:$HOME/scratch"

# Enable opt-in rules (comma-separated):
export SHELL_GUARDS_ENABLE="unshimmed-pm"

# Disable default rules you do not want (comma-separated):
export SHELL_GUARDS_DISABLE="co-authored-by,claude-print"

# Optional: also block `npx` when `unshimmed-pm` is enabled:
export SFW_GUARD_DENY_NPX=1

# Optional: override the Socket Firewall shims directory (default ~/.local/share/sfw-shims):
export SFW_SHIMS_DIR="$HOME/.local/share/sfw-shims"
```

A target equal to an approved root, your home directory, or `/` is never approved by `recursive-delete`.

To run only specific rules, pass `--rule <name>` (repeatable) or legacy guard filenames after `run-guards.sh`, for example `run-guards.sh --rule force-push --rule busy-loop` or `run-guards.sh block-force-push.sh`.

## Install

### Claude Code

```
/plugin install shell-guards --marketplace dsfaccini/davids-ai-toolset
```

### Grok Build

Grok reads this repo's Claude Code marketplace:

```sh
grok plugin marketplace add dsfaccini/davids-ai-toolset
grok plugin install shell-guards --trust
```

### Antigravity (`agy`)

See [`antigravity/shell-guards`](../../../antigravity/shell-guards) for the native Antigravity plugin (`plugin.json` + root `hooks.json`):

```sh
git clone https://github.com/dsfaccini/davids-ai-toolset
ln -s /path/to/davids-ai-toolset/antigravity/shell-guards ~/.gemini/config/plugins/shell-guards
```

### Codex

See [`codex/shell-guards`](../../../codex/shell-guards). Clone the repo and add to `~/.codex/config.toml`:

```toml
[features]
hooks = true

[[hooks.PreToolUse]]
matcher = "Bash"

[[hooks.PreToolUse.hooks]]
type = "command"
command = "bash /path/to/davids-ai-toolset/claude-code/plugins/shell-guards/hooks/run-guards.sh --protocol codex"
timeout = 10
statusMessage = "Checking shell guards"
```

### pi, opencode2, mastracode

Clone this repo somewhere permanent and replace `/path/to/davids-ai-toolset` below:

**pi**, through the [pi adapter](../../../pi/shell-guards):

```sh
pi install /path/to/davids-ai-toolset/pi/shell-guards/shell-guards.ts
```

**opencode2**, through the [opencode adapter](../../../opencode/shell-guards):

```sh
ln -s /path/to/davids-ai-toolset/opencode/shell-guards/shell-guards.ts ~/.config/opencode/plugin/shell-guards.ts
```

**mastracode**, merged into `~/.mastracode/hooks.json` (or a project's `.mastracode/hooks.json`):

```json
{
  "PreToolUse": [
    {
      "type": "command",
      "command": "bash /path/to/davids-ai-toolset/claude-code/plugins/shell-guards/hooks/run-guards.sh",
      "description": "Run compiled shell-guards PreToolUse checks",
      "matcher": { "tool_name": "execute_command" }
    }
  ]
}
```

## How it works

`shell-guards` reads the PreToolUse payload as JSON on stdin across Claude Code (`tool_input.command`), Codex (`tool_input.cmd`), Grok (`toolInput.command`), and Antigravity (`toolCall.args.CommandLine`).

- Default (`--protocol claude`): writes the reason to stderr and `{"decision":"deny","reason":...}` to stdout, and exits 2.
- `--protocol codex`: prints Codex's `hookSpecificOutput` JSON on stdout with exit 0.
- `--protocol antigravity`: prints `{"decision":"allow"}` or `{"decision":"deny","reason":...}` on stdout with exit 0.

## Develop

```sh
cargo test --locked
cargo build --release --locked
for t in hooks/*.test.sh; do bash "$t" || exit 1; done
claude plugin validate .
```
