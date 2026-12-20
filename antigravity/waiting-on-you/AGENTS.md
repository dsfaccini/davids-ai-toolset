# waiting-on-you (Antigravity) — verifying a pane-reported TUI bug before fixing the popup

A popup that misbehaves in one herdr pane may be a popup bug, a pane/terminal-state bug, or the item
content on that pane. Verify which one it is before changing `scripts/popup.py` — fixes made on a wrong
diagnosis have broken working paths before (raw-sequence arrow handling, OSC 8 link emission).

## 1. Get the exit code and the traceback

- `~/.config/herdr/herdr-server.log`: `pane.exit … ExitStatus` for the popup pane. `code: 0` means a clean
  return in `_run_tui` (`q`, a lone Esc, or items-empty after `had_items`); `code: 1` means an uncaught
  traceback; a signal means it was killed.
- A `type = "pane"` temporary pane discards its output on exit, traceback included. Capture it by running
  the same command in a split pane wrapped in a shell: `python3 …/popup.py; echo EXITED-$?; sleep 300`,
  then `herdr pane read <split-pane>`.

## 2. Reproduce in isolation, at real size, with the real items

- PTY (`pty.openpty`, `TERM=xterm-256color`, `WAITING_ON_YOU_SKIP_HERDR=1`,
  `WAITING_ON_YOU_STATE_FILE` pointing at a copy of the state) driving `popup.py` with raw bytes
  (SS3 `ESC O B`, CSI `ESC [ B`, split sequences, plain keys). Reproduces in a PTY → popup bug.
- Use the exact item content (title/detail/options/markdown copied read-only from the real store) and the
  real tab size (rows × cols from the herdr log's `pane.spawn` line). Draw paths past the fold — and the
  bugs in them — only render at full height; small test items and small PTYs miss them.
- Only reproduces via the physical keyboard in one pane → suspect pane/terminal state, not the popup.

## 3. Pane/terminal-state checks

- Slave termios: `herdr pane process-info --pane <id>` gives the shell pid; `ps -o tty= -p <pid>` its
  device; compare `stty -f /dev/ttysNN -a` against a healthy pane's. (Identical termios clears the PTY.)
- Herdr's per-pane virtual terminal state (mouse reporting, bracketed paste, focus tracking, application
  cursor) persists across app restarts in that pane. An app that exits without emitting its resets leaves
  modes stuck: mouse events get forwarded to the shell/app instead of selecting text, and key encodings
  can differ. Reset by exiting the app, emitting the resets from the shell
  (`printf '\033[?1000l\033[?1002l\033[?1003l\033[?1006l\033[?1015l\033[?1004l\033[?2004l'`), then resuming.
- The popup itself is a fresh temporary pane with fresh terminal state; the underlying pane's modes do
  not transfer to it, except through what herdr forwards for the focused pane.

## 4. Key-path capture

`WAITING_ON_YOU_KEY_LOG=/path/log` (env-gated in `popup.py`) records list-view `getch` values,
escape-sequence parses and their navigation actions, and tracebacks from `main`. Set it in a split-pane
run command to capture a physical keypress without touching the herdr binding. Remember the popup relies
on two key paths: terminfo keypad translation (SS3 → `KEY_*` under xterm-256color, via `curses.wrapper`)
and its own raw CSI/SS3 parser for everything else, with `_ESC_FIRST_MS` per following byte so sequences
forwarded in split chunks don't read as a lone Esc.

## 5. Raw-write desync

Anything written to stdout outside curses after a refresh (the OSC 8 link redraw) moves the real cursor
and changes real cell attributes while curses' believed state is unchanged. After such a write, restore
the real cursor to `stdscr.getyx()` or the next refresh (e.g. the note prompt on the bottom line) lands
on the wrong row and the screen stays broken until a resize forces a repaint.

## 6. Fix, test, load

- Add a regression test: the fake-window tests cover key logic; draw/placement paths curses hides need a
  PTY probe (raw stream assertions) in addition. Run `bash run-tests.test.sh`.
- `popup.py` changes load on the next `prefix+y` (herdr spawns a fresh `python3` per press; the plugin
  dir is symlinked). `store.py` / `mcp_server.py` changes only load in new agy sessions.
