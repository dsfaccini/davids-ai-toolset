#!/usr/bin/env python3
"""Interactive curses popup TUI and CLI for Antigravity waiting-on-you."""

from __future__ import annotations

import argparse
import curses
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import store  # noqa: E402


def _copy_to_clipboard(text: str) -> str:
    cc_clip = shutil.which("cc-clip")
    if cc_clip is not None:
        try:
            proc = subprocess.run(
                [cc_clip, "copy"],
                input=text,
                text=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
                check=False,
            )
            if proc.returncode == 0:
                return "Copied detail to clipboard (cc-clip)."
        except (OSError, subprocess.SubprocessError):
            pass
    for tool in (["pbcopy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]):
        if shutil.which(tool[0]) is not None:
            try:
                proc = subprocess.run(
                    tool,
                    input=text,
                    text=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                    check=False,
                )
                if proc.returncode == 0:
                    return f"Copied detail ({tool[0]})."
            except (OSError, subprocess.SubprocessError):
                pass
    return "Clipboard helper unavailable."


def _prompt_line(stdscr: curses.window, prompt: str, initial: str = "") -> str | None:
    buf = list(initial)
    curses.curs_set(1)
    stdscr.timeout(-1)
    try:
        while True:
            height, width = stdscr.getmaxyx()
            stdscr.move(height - 1, 0)
            stdscr.clrtoeol()
            prefix = f"{prompt}: "
            avail = max(1, width - len(prefix) - 1)
            shown = "".join(buf)[-avail:]
            stdscr.addnstr(height - 1, 0, prefix + shown, width - 1)
            stdscr.refresh()
            ch = stdscr.get_wch()
            if ch == curses.KEY_RESIZE:
                continue
            if ch in ("\n", "\r", curses.KEY_ENTER):
                return "".join(buf).strip()
            if ch == "\x1b":
                return None
            if ch in (curses.KEY_BACKSPACE, "\x7f", "\b"):
                if buf:
                    buf.pop()
            elif isinstance(ch, str) and ch.isprintable():
                buf.append(ch)
    finally:
        curses.curs_set(0)
        stdscr.timeout(500)


def _draw_tui(
    stdscr: curses.window,
    items: list[store.WaitingItem],
    selected: int,
    notes: dict[str, str],
    *,
    show_all: bool,
    pane_id: str | None,
    flash: str,
) -> None:
    stdscr.erase()
    height, width = stdscr.getmaxyx()
    if height < 6 or width < 24:
        stdscr.addnstr(0, 0, "Terminal too small", max(1, width - 1))
        stdscr.refresh()
        return

    scope = "All panes" if show_all else (f"Pane {pane_id}" if pane_id else "Current session")
    header = f" {store.TITLE} · {scope} ({len(items)} open) "
    try:
        stdscr.attron(curses.color_pair(1) | curses.A_BOLD)
        stdscr.addnstr(0, 0, header.ljust(width - 1), width - 1)
        stdscr.attroff(curses.color_pair(1) | curses.A_BOLD)
    except curses.error:
        pass

    if not items:
        msg = "Nothing waiting on you."
        stdscr.addnstr(2, 2, msg, width - 3, curses.A_DIM)
        hint = "Press [a] for all panes, [q] or [Esc] to close."
        stdscr.addnstr(4, 2, hint, width - 3, curses.A_DIM)
        if flash:
            stdscr.addnstr(height - 1, 1, flash, width - 2, curses.A_DIM)
        stdscr.refresh()
        return

    selected = max(0, min(selected, len(items) - 1))
    list_rows = min(len(items), max(3, (height - 5) // 3))
    y = 2
    scroll_start = max(0, selected - list_rows + 1)
    for idx in range(scroll_start, min(len(items), scroll_start + list_rows)):
        item = items[idx]
        marker = "▸ " if idx == selected else "  "
        pane_tag = f" ({item.pane_id})" if show_all and item.pane_id else ""
        note_tag = " [note]" if notes.get(item.id) else ""
        line = f"{marker}[{item.id}] {item.title}{pane_tag}{note_tag}"
        attr = curses.A_REVERSE | curses.A_BOLD if idx == selected else curses.A_NORMAL
        try:
            stdscr.addnstr(y, 1, line.ljust(width - 2), width - 2, attr)
        except curses.error:
            pass
        y += 1

    try:
        stdscr.addnstr(y, 0, "─" * (width - 1), width - 1, curses.A_DIM)
    except curses.error:
        pass
    y += 1

    current = items[selected]
    max_body_y = height - 3

    def put_wrapped(text: str, attr: int = curses.A_NORMAL, indent: int = 2) -> None:
        nonlocal y
        wrap_width = max(10, width - indent - 2)
        for raw_line in text.splitlines() or [""]:
            chunks = textwrap.wrap(raw_line, width=wrap_width) or [""]
            for chunk in chunks:
                if y >= max_body_y:
                    return
                try:
                    stdscr.addnstr(y, indent, chunk, width - indent - 1, attr)
                except curses.error:
                    pass
                y += 1

    put_wrapped(current.title, curses.A_BOLD)
    if current.detail is not None:
        y += 1
        put_wrapped(current.detail)
    if current.unblocks is not None and y < max_body_y:
        y += 1
        put_wrapped(f"unblocks: {current.unblocks}", curses.A_DIM)

    if y < max_body_y:
        y += 1
        if current.options is not None:
            btn_line = "  ".join(f"[{i + 1}] {opt}" for i, opt in enumerate(current.options))
            put_wrapped(btn_line, curses.color_pair(1) | curses.A_BOLD)
        elif current.text_answer:
            put_wrapped("[Enter / n] Type answer", curses.color_pair(1) | curses.A_BOLD)
        else:
            put_wrapped("[Enter] Done    [n] Add note    [r] Reply with note alone", curses.color_pair(1) | curses.A_BOLD)

    saved_note = notes.get(current.id)
    if saved_note and y < max_body_y:
        y += 1
        put_wrapped(f"Note: {saved_note}", curses.A_DIM)

    if current.options is not None:
        footer = " 1-9: pick · n: note · r: reply note alone · d: dismiss · c: copy · a: all · q: close "
    elif current.text_answer:
        footer = " Enter/n: reply · d: dismiss · c: copy detail · a: all panes · q/Esc: close "
    else:
        footer = " Enter: done · n: note · r: reply alone · d: dismiss · c: copy · a: all · q: close "

    try:
        stdscr.addnstr(height - 2, 0, "─" * (width - 1), width - 1, curses.A_DIM)
        bottom_text = flash if flash else footer
        stdscr.addnstr(height - 1, 0, bottom_text, width - 1, curses.A_DIM)
    except curses.error:
        pass
    stdscr.refresh()


def _run_tui(stdscr: curses.window, *, initial_all: bool) -> None:
    curses.curs_set(0)
    curses.use_default_colors()
    if curses.has_colors():
        curses.init_pair(1, 215 if curses.COLORS >= 256 else curses.COLOR_YELLOW, -1)
    stdscr.timeout(500)

    pane_id, conv_id = store.current_herdr_pane()
    show_all = initial_all or (pane_id is None and conv_id is None)
    selected = 0
    notes: dict[str, str] = {}
    flash = ""
    had_items = False

    while True:
        items = store.list_items(
            pane_id=pane_id,
            conversation_id=conv_id,
            all_panes=show_all,
        )
        if items:
            had_items = True
        elif had_items:
            return
        if not show_all and not items:
            all_items = store.list_items(all_panes=True)
            if all_items and not flash:
                flash = f"{len(all_items)} item(s) in other panes — press [a] to show all."
        if selected >= len(items):
            selected = max(0, len(items) - 1)

        _draw_tui(
            stdscr,
            items,
            selected,
            notes,
            show_all=show_all,
            pane_id=pane_id,
            flash=flash,
        )

        key = stdscr.getch()
        if key in (-1, curses.KEY_RESIZE):
            continue
        flash = ""

        if key in (ord("q"), 27):
            return
        if key == ord("a"):
            show_all = not show_all
            selected = 0
            had_items = False
            continue
        if not items:
            continue
        if key in (curses.KEY_UP, ord("k")):
            selected = (selected - 1) % len(items)
            continue
        if key in (curses.KEY_DOWN, ord("j")):
            selected = (selected + 1) % len(items)
            continue

        current = items[selected]

        if key == ord("c"):
            flash = _copy_to_clipboard(current.detail or current.title)
            continue

        if key == ord("d"):
            store.resolve_item(current.id)
            notes.pop(current.id, None)
            flash = f"Dismissed [{current.id}]."
            continue

        if key == ord("n"):
            label = "Answer" if current.text_answer else "Note"
            entered = _prompt_line(stdscr, label, notes.get(current.id, ""))
            if entered is None:
                continue
            if current.text_answer:
                if not entered:
                    flash = "Answer cannot be empty."
                    continue
                _, _, mode = store.answer_item(current.id, note=entered, note_alone=True)
                notes.pop(current.id, None)
                flash = f"Sent reply [{current.id}] ({mode})."
            else:
                if entered:
                    notes[current.id] = entered
                    flash = f"Saved note for [{current.id}]."
                else:
                    notes.pop(current.id, None)
            continue

        if key == ord("r"):
            entered = notes.get(current.id) or _prompt_line(stdscr, "Reply")
            if not entered:
                continue
            _, _, mode = store.answer_item(current.id, note=entered, note_alone=True)
            notes.pop(current.id, None)
            flash = f"Sent reply [{current.id}] ({mode})."
            continue

        if key in (ord("\n"), ord("\r"), curses.KEY_ENTER):
            if current.text_answer:
                entered = _prompt_line(stdscr, "Answer", notes.get(current.id, ""))
                if not entered:
                    continue
                _, _, mode = store.answer_item(current.id, note=entered, note_alone=True)
                notes.pop(current.id, None)
                flash = f"Sent reply [{current.id}] ({mode})."
            elif current.options is not None:
                choice = current.options[0]
                _, _, mode = store.answer_item(current.id, choice=choice, note=notes.get(current.id))
                notes.pop(current.id, None)
                flash = f'Picked "{choice}" [{current.id}] ({mode}).'
            else:
                _, _, mode = store.answer_item(current.id, note=notes.get(current.id))
                notes.pop(current.id, None)
                flash = f"Marked done [{current.id}] ({mode})."
            continue

        if ord("1") <= key <= ord("9") and current.options is not None:
            idx = key - ord("1")
            if idx < len(current.options):
                choice = current.options[idx]
                _, _, mode = store.answer_item(current.id, choice=choice, note=notes.get(current.id))
                notes.pop(current.id, None)
                flash = f'Picked "{choice}" [{current.id}] ({mode}).'
                continue


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Antigravity waiting-on-you popup TUI & CLI.")
    sub = parser.add_subparsers(dest="cmd")

    parser.add_argument("--all", action="store_true", help="Show items across all panes.")

    list_p = sub.add_parser("list", help="List open waiting-on-you items.")
    list_p.add_argument("--all", action="store_true", help="Show items across all panes.")

    ans_p = sub.add_parser("answer", help="Answer an open item.")
    ans_p.add_argument("id", help="Item id.")
    ans_p.add_argument("--choice", default=None, help="Selected option.")
    ans_p.add_argument("--note", default=None, help="Optional note or text answer.")
    ans_p.add_argument("--reply", action="store_true", help="Send note alone without done.")

    res_p = sub.add_parser("resolve", help="Dismiss an open item without prompting.")
    res_p.add_argument("id", help="Item id.")

    args = parser.parse_args(argv)

    if args.cmd == "list":
        pane_id, conv_id = store.current_herdr_pane()
        items = store.list_items(
            pane_id=pane_id,
            conversation_id=conv_id,
            all_panes=bool(args.all) or (pane_id is None and conv_id is None),
        )
        if not items:
            print("Nothing waiting on you.")
            return 0
        for item in items:
            pane_tag = f" ({item.pane_id})" if item.pane_id else ""
            print(f"[{item.id}] {item.title}{pane_tag}")
            if item.detail:
                print(f"    {item.detail}")
            if item.options:
                print(f"    options: {', '.join(item.options)}")
        return 0

    if args.cmd == "answer":
        try:
            item, _msg, mode = store.answer_item(
                args.id,
                choice=args.choice,
                note=args.note,
                note_alone=bool(args.reply),
            )
        except (KeyError, ValueError) as err:
            print(f"error: {err}", file=sys.stderr)
            return 1
        print(f"Answered [{item.id}] ({mode}).")
        return 0

    if args.cmd == "resolve":
        removed = store.resolve_item(args.id)
        if removed is None:
            print(f"error: no item {args.id}", file=sys.stderr)
            return 1
        print(f"Resolved [{removed.id}].")
        return 0

    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("waiting-on-you popup requires a TTY (use subcommands: list, answer, resolve).", file=sys.stderr)
        return 2

    curses.wrapper(lambda stdscr: _run_tui(stdscr, initial_all=bool(args.all)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
