# sfw-package-manager-guard (Codex)

Codex `PreToolUse` hook configuration for [`sfw-package-manager-guard`](../../claude-code/plugins/sfw-package-manager-guard): blocks package installs bypassing Socket Firewall (`sfw`) shims, including path-invoked package managers, `PATH=` overrides, and `python`/`python3 -m pip install|download|wheel`.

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
command = "bash /path/to/davids-ai-toolset/claude-code/plugins/sfw-package-manager-guard/hooks/run-guard.sh --protocol codex"
timeout = 10
statusMessage = "Checking Socket Firewall shims"
```

## Configure

See [`claude-code/plugins/sfw-package-manager-guard/README.md`](../../claude-code/plugins/sfw-package-manager-guard/README.md) for `SFW_SHIMS_DIR` and `SFW_GUARD_DENY_NPX`.
