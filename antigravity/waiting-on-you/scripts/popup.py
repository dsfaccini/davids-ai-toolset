#!/usr/bin/env python3
"""Interactive curses popup TUI and CLI for Antigravity waiting-on-you."""

from __future__ import annotations

import argparse
import contextlib
import curses
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import textwrap
import time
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


def _paste_clipboard_image(out_dir: Path | None = None) -> tuple[str | None, str]:
    target_dir = out_dir if out_dir is not None else store.images_dir()
    target_dir.mkdir(parents=True, exist_ok=True)

    cc_clip = shutil.which("cc-clip")
    if cc_clip is not None:
        cmd = [cc_clip, "paste"]
        if store.clean_text(os.environ.get("CC_CLIP_OUT_DIR")) is None:
            cmd.extend(["--out-dir", str(target_dir)])
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0:
                pasted = store.clean_text(proc.stdout)
                if pasted is not None:
                    return pasted, f"Attached image ({Path(pasted).name})."
                return None, "cc-clip returned no image path."
            err = store.clean_text(proc.stderr) or store.clean_text(proc.stdout) or "No image in clipboard."
            return None, err
        except (OSError, subprocess.SubprocessError):
            return None, "cc-clip paste failed."

    dest = target_dir / f"paste-{int(time.time())}-{secrets.token_hex(3)}.png"
    pngpaste = shutil.which("pngpaste")
    if pngpaste is not None:
        try:
            proc = subprocess.run(
                [pngpaste, str(dest)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0 and dest.is_file() and dest.stat().st_size > 0:
                return str(dest), f"Attached image ({dest.name})."
            dest.unlink(missing_ok=True)
            return None, "No image in clipboard."
        except (OSError, subprocess.SubprocessError):
            dest.unlink(missing_ok=True)
            return None, "pngpaste failed."

    for tool in (["wl-paste", "--type", "image/png"], ["xclip", "-selection", "clipboard", "-t", "image/png", "-o"]):
        if shutil.which(tool[0]) is not None:
            try:
                proc_bin = subprocess.run(
                    tool,
                    capture_output=True,
                    timeout=5,
                    check=False,
                )
                if proc_bin.returncode == 0 and proc_bin.stdout:
                    dest.write_bytes(proc_bin.stdout)
                    return str(dest), f"Attached image ({dest.name})."
                return None, "No image in clipboard."
            except (OSError, subprocess.SubprocessError):
                return None, f"{tool[0]} paste failed."

    return None, "Image paste unavailable."


# The keys of one escape sequence, paste or dictation burst arrive within this window. A person's next keypress does not.
_BURST_MS = 30
_PASTE_START = "[200~"
_PASTE_END = "\x1b[201~"


def _key_within(stdscr: curses.window, wait_ms: int, resume_ms: int) -> str | int | None:
    stdscr.timeout(wait_ms)
    try:
        return stdscr.get_wch()
    except curses.error:
        return None
    finally:
        stdscr.timeout(resume_ms)


def _escape_sequence(stdscr: curses.window, resume_ms: int) -> str | int | None:
    """What followed an Esc: None for an Esc press on its own, DEL or KEY_BACKSPACE for Option+Backspace, "[200~" and
    the pasted text for a bracketed paste, or the rest of any other sequence."""
    first = _key_within(stdscr, _BURST_MS, resume_ms)
    if first != "[":
        return first
    seq = "["
    while (key := _key_within(stdscr, _BURST_MS, resume_ms)) is not None:
        seq += key if isinstance(key, str) else ""
        if seq == _PASTE_START:
            while not seq.endswith(_PASTE_END) and (key := _key_within(stdscr, -1, resume_ms)) is not None:
                seq += key if isinstance(key, str) else ""
            return seq.removesuffix(_PASTE_END)
        if "@" <= seq[-1] <= "~":
            return seq
    return seq


def _pasted_text(seq: str | int | None) -> str | None:
    if not isinstance(seq, str) or not seq.startswith(_PASTE_START):
        return None
    text = re.sub(r"[\r\n]+", " ", seq.removeprefix(_PASTE_START))
    return "".join(ch for ch in text if ch.isprintable())


_KITTY_WORD_DELETE_RE = re.compile(r"^\[(?:(?:127|8);[35](?::1)?u|119;5(?::1)?u|27;[35];127~|27;5;119~)$")
_KITTY_SHIFT_ENTER_RE = re.compile(r"^\[(?:13;2(?::1)?u|27;2;13~)$")


def _delete_word(buf: list[str]) -> None:
    while buf and buf[-1].isspace():
        buf.pop()
    while buf and not buf[-1].isspace():
        buf.pop()


def _prompt_line(
    stdscr: curses.window,
    prompt: str,
    initial: str = "",
    *,
    attached_images: list[str] | None = None,
) -> str | None:
    buf = list(initial)
    status_note = ""
    following: str | int | None = None
    curses.curs_set(1)
    stdscr.timeout(-1)
    try:
        while True:
            height, width = stdscr.getmaxyx()
            stdscr.move(height - 1, 0)
            stdscr.clrtoeol()
            img_tag = f" [{len(attached_images)} img]" if attached_images else ""
            note_tag = f" ({status_note})" if status_note else ""
            prefix = f"{prompt}{img_tag}{note_tag}: "
            avail = max(1, width - len(prefix) - 1)
            shown = "".join(buf).replace("\n", " ↵ ")[-avail:]
            stdscr.addnstr(height - 1, 0, prefix + shown, width - 1)
            stdscr.refresh()
            ch = stdscr.get_wch() if following is None else following
            following = None
            if ch == curses.KEY_RESIZE:
                continue
            if ch in ("\n", "\r", curses.KEY_ENTER):
                following = _key_within(stdscr, _BURST_MS, -1)
                if following is None:
                    return "".join(buf).strip()
                # A line break in a burst is pasted or dictated text the terminal sent unframed, not Enter.
                if buf and buf[-1] != " ":
                    buf.append(" ")
                continue
            if ch == "\x17":
                _delete_word(buf)
                continue
            if ch == "\x1b":
                seq = _escape_sequence(stdscr, -1)
                if seq is None:
                    return None
                if seq in ("\x7f", "\b", curses.KEY_BACKSPACE) or (
                    isinstance(seq, str) and _KITTY_WORD_DELETE_RE.match(seq)
                ):
                    _delete_word(buf)
                elif isinstance(seq, str) and _KITTY_SHIFT_ENTER_RE.match(seq):
                    buf.append("\n")
                buf.extend(_pasted_text(seq) or "")
                continue
            if ch == "\x16" and attached_images is not None:
                pasted_path, msg = _paste_clipboard_image()
                if pasted_path is not None:
                    attached_images.append(pasted_path)
                    status_note = ""
                else:
                    status_note = msg
                continue
            status_note = ""
            if ch in (curses.KEY_BACKSPACE, "\x7f", "\b"):
                if buf:
                    buf.pop()
            elif isinstance(ch, str) and ch.isprintable():
                buf.append(ch)
    finally:
        curses.curs_set(0)
        stdscr.timeout(500)


def _confirm(stdscr: curses.window, question: str) -> bool:
    """Ask a y/n question on the bottom line; any key but y answers no."""
    stdscr.timeout(-1)
    try:
        while True:
            height, width = stdscr.getmaxyx()
            stdscr.move(height - 1, 0)
            stdscr.clrtoeol()
            stdscr.addnstr(height - 1, 0, f"{question} (y/n)", max(1, width - 1), curses.A_BOLD)
            stdscr.refresh()
            key = stdscr.getch()
            if key in (-1, curses.KEY_RESIZE):
                continue
            return key in (ord("y"), ord("Y"))
    finally:
        stdscr.timeout(500)


def _draw_tui(
    stdscr: curses.window,
    items: list[store.WaitingItem],
    selected: int,
    notes: dict[str, str],
    images: dict[str, list[str]],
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
        badges: list[str] = []
        if notes.get(item.id):
            badges.append("note")
        item_imgs = images.get(item.id)
        if item_imgs:
            badges.append(f"{len(item_imgs)} img")
        badge_tag = f" [{', '.join(badges)}]" if badges else ""
        line = f"{marker}[{item.id}] {item.title}{pane_tag}{badge_tag}"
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

    created = store.created_line(current)
    if created is not None:
        put_wrapped(created, curses.A_DIM)
    put_wrapped(current.title, curses.A_BOLD)
    if current.detail is not None:
        y += 1
        put_wrapped(current.detail)
    if current.unblocks is not None and y < max_body_y:
        y += 1
        put_wrapped(f"unblocks: {current.unblocks}", curses.A_DIM)
    watch_line = store.watch_status_line(current)
    if watch_line is not None and y < max_body_y:
        y += 1
        put_wrapped(watch_line, curses.A_DIM)
    if current.route is not None and y < max_body_y:
        y += 1
        put_wrapped(f"a pick with no note goes straight to {current.route.agent}", curses.A_DIM)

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

    saved_images = images.get(current.id)
    if saved_images and y < max_body_y:
        y += 1
        put_wrapped("Images: " + ", ".join(Path(p).name for p in saved_images), curses.A_DIM)

    if current.options is not None:
        footer = " 1-9: pick · n: note · ^V: img · r: reply alone · d: dismiss · c: copy · a: all · q: close "
    elif current.text_answer:
        footer = " Enter/n: reply · ^V: paste img · d: dismiss · c: copy · a: all · q/Esc: close "
    else:
        footer = " Enter: done · n: note · ^V: img · r: reply alone · d: dismiss · c: copy · a: all · q: close "

    try:
        stdscr.addnstr(height - 2, 0, "─" * (width - 1), width - 1, curses.A_DIM)
        bottom_text = flash if flash else footer
        stdscr.addnstr(height - 1, 0, bottom_text, width - 1, curses.A_DIM)
    except curses.error:
        pass
    stdscr.refresh()


def _answer(
    stdscr: curses.window,
    item: store.WaitingItem,
    *,
    choice: str | None = None,
    note: str | None = None,
    note_alone: bool = False,
    images: tuple[str, ...] = (),
) -> tuple[store.WaitingItem, str, str]:
    """`store.answer_item`, saying so while a routed answer waits on woy-relay, then dropping the keys typed meanwhile,
    which would otherwise answer whichever item is selected next."""
    if item.route is not None and choice is not None and note is None and not images:
        height, width = stdscr.getmaxyx()
        with contextlib.suppress(curses.error):
            stdscr.addnstr(height - 1, 0, f" Sending to {item.route.agent}…".ljust(width - 1), width - 1, curses.A_DIM)
            stdscr.refresh()
    try:
        return store.answer_item(item.id, choice=choice, note=note, note_alone=note_alone, images=images)
    finally:
        with contextlib.suppress(curses.error):
            curses.flushinp()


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
    images: dict[str, list[str]] = {}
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
            images,
            show_all=show_all,
            pane_id=pane_id,
            flash=flash,
        )

        key = stdscr.getch()
        if key in (-1, curses.KEY_RESIZE):
            continue
        flash = ""

        if key == 27:
            seq = _escape_sequence(stdscr, 500)
            if seq is None:
                return
            if _pasted_text(seq) is not None:
                flash = "Paste ignored: press [n] first to paste into a note."
            continue
        if key == ord("q"):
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

        if key == 22:  # Ctrl+V
            pasted_path, msg = _paste_clipboard_image()
            if pasted_path is not None:
                images.setdefault(current.id, []).append(pasted_path)
            flash = msg
            continue

        if key == ord("d"):
            if not _confirm(stdscr, f"Dismiss [{current.id}] without answering?"):
                flash = f"Kept [{current.id}]."
                continue
            dismissed = store.dismiss_item(current.id)
            notes.pop(current.id, None)
            images.pop(current.id, None)
            flash = f"Dismissed [{current.id}]." if dismissed is not None else f"[{current.id}] is already gone."
            continue

        if key == ord("n"):
            label = "Answer" if current.text_answer else "Note"
            item_images = list(images.get(current.id, ()))
            entered = _prompt_line(stdscr, label, notes.get(current.id, ""), attached_images=item_images)
            if entered is None:
                continue
            if current.text_answer:
                if not entered and not item_images:
                    flash = "Answer or image required."
                    continue
                _, _, mode = _answer(
                    stdscr,
                    current,
                    note=entered or None,
                    note_alone=True,
                    images=tuple(item_images),
                )
                notes.pop(current.id, None)
                images.pop(current.id, None)
                flash = f"Sent reply [{current.id}] ({mode})."
            else:
                if entered:
                    notes[current.id] = entered
                else:
                    notes.pop(current.id, None)
                if item_images:
                    images[current.id] = item_images
                else:
                    images.pop(current.id, None)
                if entered or item_images:
                    flash = f"Saved note for [{current.id}]."
            continue

        if key == ord("r"):
            item_images = list(images.get(current.id, ()))
            entered = notes.get(current.id)
            if not entered and not item_images:
                entered = _prompt_line(stdscr, "Reply", "", attached_images=item_images)
                if entered is None or (not entered and not item_images):
                    continue
            _, _, mode = _answer(
                stdscr,
                current,
                note=entered or None,
                note_alone=True,
                images=tuple(item_images),
            )
            notes.pop(current.id, None)
            images.pop(current.id, None)
            flash = f"Sent reply [{current.id}] ({mode})."
            continue

        if key in (ord("\n"), ord("\r"), curses.KEY_ENTER):
            item_images = list(images.get(current.id, ()))
            if current.text_answer:
                entered = _prompt_line(stdscr, "Answer", notes.get(current.id, ""), attached_images=item_images)
                if entered is None or (not entered and not item_images):
                    continue
                _, _, mode = _answer(
                    stdscr,
                    current,
                    note=entered or None,
                    note_alone=True,
                    images=tuple(item_images),
                )
                notes.pop(current.id, None)
                images.pop(current.id, None)
                flash = f"Sent reply [{current.id}] ({mode})."
            elif current.options is not None:
                choice = current.options[0]
                _, _, mode = _answer(
                    stdscr,
                    current,
                    choice=choice,
                    note=notes.get(current.id),
                    images=tuple(item_images),
                )
                notes.pop(current.id, None)
                images.pop(current.id, None)
                flash = f'Picked "{choice}" [{current.id}] ({mode}).'
            else:
                _, _, mode = _answer(
                    stdscr,
                    current,
                    note=notes.get(current.id),
                    images=tuple(item_images),
                )
                notes.pop(current.id, None)
                images.pop(current.id, None)
                flash = f"Marked done [{current.id}] ({mode})."
            continue

        if ord("1") <= key <= ord("9") and current.options is not None:
            idx = key - ord("1")
            if idx < len(current.options):
                choice = current.options[idx]
                _, _, mode = _answer(
                    stdscr,
                    current,
                    choice=choice,
                    note=notes.get(current.id),
                    images=tuple(images.get(current.id, ())),
                )
                notes.pop(current.id, None)
                images.pop(current.id, None)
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
    ans_p.add_argument("--image", action="append", default=[], help="Attach an image file path (repeatable).")
    ans_p.add_argument("--reply", action="store_true", help="Send note or image alone without done.")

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
            created = store.created_line(item)
            print(f"{created + ' ' if created else ''}[{item.id}] {item.title}{pane_tag}")
            if item.detail:
                print(f"    {item.detail}")
            if item.options:
                print(f"    options: {', '.join(item.options)}")
            watch_line = store.watch_status_line(item)
            if watch_line is not None:
                print(f"    {watch_line}")
        return 0

    if args.cmd == "answer":
        try:
            item, _msg, mode = store.answer_item(
                args.id,
                choice=args.choice,
                note=args.note,
                note_alone=bool(args.reply),
                images=tuple(args.image),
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

    # Closing the pane sends SIGHUP. As an exception it lets a routed answer in flight still reach the agent.
    def _exit_on_signal(signum: int, _frame: object) -> None:
        # A second signal must not cut short the write of the first one's answer.
        for ignored in (signal.SIGHUP, signal.SIGTERM):
            signal.signal(ignored, signal.SIG_IGN)
        raise SystemExit(128 + signum)

    for signum in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(signum, _exit_on_signal)
    # Bracketed paste mode makes the terminal frame a paste, so a line break in it never reads as Enter.
    sys.stdout.write("\x1b[?2004h")
    sys.stdout.flush()
    try:
        curses.wrapper(lambda stdscr: _run_tui(stdscr, initial_all=bool(args.all)))
    finally:
        sys.stdout.write("\x1b[?2004l")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
