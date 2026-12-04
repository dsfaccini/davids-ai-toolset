# shell-guards (Codex)

Codex `PreToolUse` hook configuration for [`shell-guards`](../../claude-code/plugins/shell-guards).

## Install

Clone this repo somewhere permanent:

```sh
git clone https://github.com/dsfaccini/davids-ai-toolset
```

Add to `~/.codex/config.toml` (replacing `/path/to/davids-ai-toolset` with your clone path):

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

## Configure

See [`claude-code/plugins/shell-guards/README.md`](../../claude-code/plugins/shell-guards/README.md) for the rule list, `SHELL_GUARDS_ENABLE`, `SHELL_GUARDS_DISABLE`, and `RECURSIVE_DELETE_ROOTS`.
