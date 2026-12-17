# last-message-time for Muse

On session start, when the last recorded activity in the resumed session is over
15 minutes old, one context line reports it:

```
Last message: Fri 9 Oct, 14:32 · 3d ago
```

Muse plugins cannot draw a live line above the prompt or tick while the session sits
idle, so unlike the Claude Code mod this shows once, at session start, and does not
update while you wait. The age comes from the last `recorded_at` in the session log
under `~/.local/share/muse/sessions/` (or `$XDG_DATA_HOME/muse/sessions/`).

## Install

```sh
muse plugins install ~/projects/davids-ai-toolset/muse/last-message-time --scope user
muse plugins approve last-message-time
```
