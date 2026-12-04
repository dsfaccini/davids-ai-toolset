# shell-guards (Antigravity)

Native Antigravity plugin for [`shell-guards`](../../claude-code/plugins/shell-guards).

## Install

Clone this repo and symlink (or copy) this folder into your Antigravity plugins directory:

```sh
git clone https://github.com/dsfaccini/davids-ai-toolset
mkdir -p ~/.gemini/config/plugins
ln -s /path/to/davids-ai-toolset/antigravity/shell-guards ~/.gemini/config/plugins/shell-guards
```

For a single project instead of globally, place or symlink it under `.agents/plugins/shell-guards`.

## Configure

All rule controls are read from environment variables (`RECURSIVE_DELETE_ROOTS`, `SHELL_GUARDS_ENABLE`, `SHELL_GUARDS_DISABLE`, `SFW_SHIMS_DIR`, `SFW_GUARD_DENY_NPX`). See [`claude-code/plugins/shell-guards/README.md`](../../claude-code/plugins/shell-guards/README.md) for the full rule list and binary resolution order.
