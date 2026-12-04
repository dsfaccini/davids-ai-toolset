# sfw-package-manager-guard (Antigravity)

Native Antigravity plugin for [`sfw-package-manager-guard`](../../claude-code/plugins/sfw-package-manager-guard): blocks package installs bypassing Socket Firewall (`sfw`) shims, including path-invoked package managers, `PATH=` overrides, and `python`/`python3 -m pip install|download|wheel`.

## Install

Clone this repo and symlink (or copy) this folder into your Antigravity plugins directory:

```sh
git clone https://github.com/dsfaccini/davids-ai-toolset
mkdir -p ~/.gemini/config/plugins
ln -s /path/to/davids-ai-toolset/antigravity/sfw-package-manager-guard ~/.gemini/config/plugins/sfw-package-manager-guard
```

For a single project instead of globally, place or symlink it under `.agents/plugins/sfw-package-manager-guard`.

## Configure

See [`claude-code/plugins/sfw-package-manager-guard/README.md`](../../claude-code/plugins/sfw-package-manager-guard/README.md) for `SFW_SHIMS_DIR` and `SFW_GUARD_DENY_NPX`.
