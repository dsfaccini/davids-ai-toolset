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
import traceback
import unicodedata
from collections.abc import Sequence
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
# After Esc, herdr or the terminal may forward the rest of an arrow-key sequence in later chunks, well after the
# burst window above, at any byte boundary. Waiting this long for each following key keeps a split arrow from
# reading as a lone Esc, which would close the popup; a lone Esc has already waited out ESCDELAY in keypad
# mode, so a genuine Esc press closes about a second later, as it did before ESCDELAY was bounded.
_ESC_FIRST_MS = 1000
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


def _key_log(message: str) -> None:
    # Debug aid for key handling in the field (WAITING_ON_YOU_KEY_LOG=/path/to/log): records list-view keys and
    # escape-sequence parses, so a popup that closes on a keypress can be diagnosed after its pane is gone.
    path = store.clean_text(os.environ.get("WAITING_ON_YOU_KEY_LOG"))
    if path is None:
        return
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%H:%M:%S')} {message}\n")
    except OSError:
        pass


def _escape_sequence(
    stdscr: curses.window, resume_ms: int, first_ms: int = _BURST_MS
) -> str | int | None:
    """What followed an Esc: None for an Esc press on its own, DEL or KEY_BACKSPACE for Option+Backspace, "[200~" and
    the pasted text for a bracketed paste, or the rest of any other sequence. An SS3 sequence (an arrow key sent
    in application-cursor mode) comes back whole as "OA"/"OB"/...; `first_ms` bounds the wait for every following
    key of the sequence, so a sequence forwarded in split chunks still parses whole."""
    first = _key_within(stdscr, first_ms, resume_ms)
    if first == "O":
        final = _key_within(stdscr, first_ms, resume_ms)
        return "O" + final if isinstance(final, str) else "O"
    if first != "[":
        return first
    seq = "["
    while (key := _key_within(stdscr, first_ms, resume_ms)) is not None:
        seq += key if isinstance(key, str) else ""
        if seq == _PASTE_START:
            while not seq.endswith(_PASTE_END) and (key := _key_within(stdscr, -1, resume_ms)) is not None:
                seq += key if isinstance(key, str) else ""
            return seq.removesuffix(_PASTE_END)
        if "@" <= seq[-1] <= "~":
            return seq
    return seq


_SGR_MOUSE_RE = re.compile(r"^\[<(\d+);(\d+);(\d+)([Mm])$")


def _mouse_event_for_escape(seq: str | int | None) -> tuple[str, int, int] | None:
    """Parse an SGR 1006 mouse sequence (after leading Esc) into (kind, col, row) with 0-based coordinates.
    Returns None when seq is not an SGR mouse sequence."""
    if not isinstance(seq, str):
        return None
    match = _SGR_MOUSE_RE.fullmatch(seq)
    if match is None:
        return None
    pb, px, py, final = int(match.group(1)), int(match.group(2)), int(match.group(3)), match.group(4)
    col = max(0, px - 1)
    row = max(0, py - 1)
    if final == "M":
        if pb & 64:
            btn = pb & 3
            if btn == 0:
                return ("wheel_up", col, row)
            if btn == 1:
                return ("wheel_down", col, row)
            return ("ignore", col, row)
        if (pb & 32) == 0 and (pb & 3) == 0 and (pb & 16) == 0:
            return ("click", col, row)
    return ("ignore", col, row)


def _mouse_after_key_mouse(stdscr: curses.window, resume_ms: int) -> tuple[str, int, int] | None:
    """On ncurses 6.4+ (e.g. Linux xterm-256color where kmous=\\E[<), keypad mode consumes \\x1b[< and returns
    KEY_MOUSE while leaving the SGR parameters (Pb;Px;PyM/m) in the input buffer when curses.mousemask is unset.
    Drain the SGR tail and parse it through _mouse_event_for_escape."""
    seq = "[<"
    while len(seq) < 32:
        key = _key_within(stdscr, _ESC_FIRST_MS, resume_ms)
        if not isinstance(key, str):
            break
        seq += key
        if key in ("M", "m"):
            return _mouse_event_for_escape(seq)
        if key not in "0123456789;":
            break
    return None


def _navigation_for_escape(seq: str | int | None) -> str | None:
    """The list/body action an escape sequence names: "up"/"down" for plain arrows (CSI or SS3),
    "scroll_up"/"scroll_down" for Shift+Up/Down, "pgup"/"pgdn" for PageUp/PageDown, None otherwise.
    Keypad translation turns only the sequences in this TERM's terminfo into KEY_* codes (SS3 arrows
    under xterm-256color); normal-mode CSI forms reach the TUI as raw sequences instead."""
    if not isinstance(seq, str):
        return None
    ss3 = re.fullmatch(r"O([A-D])", seq)
    if ss3:
        return {"A": "up", "B": "down"}.get(ss3.group(1))
    csi = re.fullmatch(r"\[(\d*)(?:;([\d:]+))?([A-Za-z~])", seq)
    if csi is None:
        return None
    params, mods, final = csi.groups()
    if final == "~":
        return {"5": "pgup", "6": "pgdn"}.get(params)
    mod_code = mods.split(":", 1)[0] if mods else ""
    if mod_code == "2":
        return {"A": "scroll_up", "B": "scroll_down"}.get(final)
    return {"A": "up", "B": "down"}.get(final)


def _pasted_text(seq: str | int | None) -> str | None:
    if not isinstance(seq, str) or not seq.startswith(_PASTE_START):
        return None
    text = re.sub(r"[\r\n]+", " ", seq.removeprefix(_PASTE_START))
    return "".join(ch for ch in text if ch.isprintable())


_KITTY_WORD_DELETE_RE = re.compile(r"^\[(?:(?:127|8);[35](?::1)?u|119;5(?::1)?u|27;[35];127~|27;5;119~)$")
_KITTY_SHIFT_ENTER_RE = re.compile(r"^\[(?:13;2(?::1)?u|27;2;13~)$")


def _char_width(ch: str) -> int:
    if unicodedata.category(ch) in ("Mn", "Me", "Cf"):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _str_width(text: str) -> int:
    return sum(_char_width(ch) for ch in text)


def _prompt_action_for_escape(seq: str | int | None) -> str | None:
    if not isinstance(seq, str):
        return None
    if seq in ("\x7f", "\b", curses.KEY_BACKSPACE) or _KITTY_WORD_DELETE_RE.match(seq):
        return "delete_word"
    if _KITTY_SHIFT_ENTER_RE.match(seq):
        return "newline"
    if seq == "b":
        return "word_left"
    if seq == "f":
        return "word_right"
    ss3 = re.fullmatch(r"O([A-Z])", seq)
    if ss3:
        return {"D": "left", "C": "right", "H": "home", "F": "end"}.get(ss3.group(1))
    csi = re.fullmatch(r"\[(\d*)(?:;([\d:]+))?([A-Za-z~])", seq)
    if csi is None:
        return None
    params, mods, final = csi.groups()
    if final == "~":
        return {"1": "home", "3": "delete", "4": "end", "7": "home", "8": "end"}.get(params)
    mod_code = mods.split(":", 1)[0] if mods else ""
    if mod_code in ("3", "5", "9"):
        return {"D": "word_left", "C": "word_right"}.get(final)
    if mods:
        return None
    return {"D": "left", "C": "right", "H": "home", "F": "end"}.get(final)


def _word_left(buf: list[str], cursor: int) -> int:
    pos = cursor
    while pos > 0 and buf[pos - 1].isspace():
        pos -= 1
    while pos > 0 and not buf[pos - 1].isspace():
        pos -= 1
    return pos


def _word_right(buf: list[str], cursor: int) -> int:
    pos = cursor
    while pos < len(buf) and buf[pos].isspace():
        pos += 1
    while pos < len(buf) and not buf[pos].isspace():
        pos += 1
    return pos


def _delete_word(buf: list[str], cursor: int) -> int:
    start = _word_left(buf, cursor)
    del buf[start:cursor]
    return start


def _slice_prompt_line(
    buf: list[str], cursor: int, avail: int, view_start: int
) -> tuple[str, int, int]:
    """Slice `buf` (rendering `\\n` as ` ↵ `) to at most `avail` display columns,
    keeping `cursor` visible and never splitting a wide character."""
    rendered: list[tuple[str, int]] = []
    col_offsets: list[int] = []
    total = 0
    for ch in buf:
        col_offsets.append(total)
        text = " ↵ " if ch == "\n" else ch
        w = 3 if ch == "\n" else _char_width(ch)
        rendered.append((text, w))
        total += w
    col_offsets.append(total)

    cursor_col = col_offsets[cursor]
    cursor_w = rendered[cursor][1] if cursor < len(rendered) else 1
    if cursor_col < view_start:
        view_start = cursor_col
    right_need = cursor_col + max(1, cursor_w)
    if right_need > view_start + avail:
        view_start = max(0, right_need - avail)

    pos = 0
    shown_parts: list[str] = []
    shown_start = 0
    shown_w = 0
    started = False
    for text, w in rendered:
        end = pos + w
        if not started:
            if w == 0 or pos < view_start:
                pos = end
                continue
            started = True
            shown_start = pos
        if shown_w + w > avail:
            break
        shown_parts.append(text)
        shown_w += w
        pos = end
    if not started:
        shown_start = total
    return "".join(shown_parts), max(0, cursor_col - shown_start), view_start


def _prompt_line(
    stdscr: curses.window,
    prompt: str,
    initial: str = "",
    *,
    attached_images: list[str] | None = None,
) -> str | None:
    buf = list(initial)
    cursor = len(buf)
    view_start = 0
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
            prefix_w = _str_width(prefix)
            max_cols = max(1, width - 1)
            if prefix_w >= max_cols:
                shown_prefix = ""
                for ch in prefix:
                    if _str_width(shown_prefix) + _char_width(ch) >= max_cols:
                        break
                    shown_prefix += ch
                prefix = shown_prefix
                prefix_w = _str_width(prefix)
            avail = max(1, max_cols - prefix_w)
            shown, cursor_offset, view_start = _slice_prompt_line(buf, cursor, avail, view_start)
            with contextlib.suppress(curses.error):
                stdscr.addnstr(height - 1, 0, prefix + shown, max_cols)
            cursor_x = max(0, min(max_cols, prefix_w + cursor_offset))
            with contextlib.suppress(curses.error):
                stdscr.move(height - 1, cursor_x)
            stdscr.refresh()
            ch = stdscr.get_wch() if following is None else following
            following = None
            if ch == curses.KEY_RESIZE:
                continue
            if ch == curses.KEY_MOUSE:
                _mouse_after_key_mouse(stdscr, -1)
                continue
            if ch in ("\n", "\r", curses.KEY_ENTER):
                following = _key_within(stdscr, _BURST_MS, -1)
                if following is None:
                    return "".join(buf).strip()
                # A line break in a burst is pasted or dictated text the terminal sent unframed, not Enter.
                if cursor > 0 and buf[cursor - 1] != " ":
                    buf.insert(cursor, " ")
                    cursor += 1
                continue
            if ch == "\x17":
                cursor = _delete_word(buf, cursor)
                continue
            if ch == "\x01" or ch == curses.KEY_HOME:
                cursor = 0
                continue
            if ch == "\x05" or ch == curses.KEY_END:
                cursor = len(buf)
                continue
            if ch == "\x02" or ch == curses.KEY_LEFT:
                cursor = max(0, cursor - 1)
                continue
            if ch == "\x06" or ch == curses.KEY_RIGHT:
                cursor = min(len(buf), cursor + 1)
                continue
            if ch == curses.KEY_DC:
                if cursor < len(buf):
                    del buf[cursor]
                continue
            if ch == "\x1b":
                seq = _escape_sequence(stdscr, -1, first_ms=_ESC_FIRST_MS)
                if seq is None:
                    return None
                action = _prompt_action_for_escape(seq)
                if action == "delete_word":
                    cursor = _delete_word(buf, cursor)
                elif action == "newline":
                    buf.insert(cursor, "\n")
                    cursor += 1
                elif action == "left":
                    cursor = max(0, cursor - 1)
                elif action == "right":
                    cursor = min(len(buf), cursor + 1)
                elif action == "home":
                    cursor = 0
                elif action == "end":
                    cursor = len(buf)
                elif action == "delete":
                    if cursor < len(buf):
                        del buf[cursor]
                elif action == "word_left":
                    cursor = _word_left(buf, cursor)
                elif action == "word_right":
                    cursor = _word_right(buf, cursor)
                else:
                    pasted = _pasted_text(seq) or ""
                    if pasted:
                        buf[cursor:cursor] = pasted
                        cursor += len(pasted)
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
                if cursor > 0:
                    del buf[cursor - 1]
                    cursor -= 1
            elif isinstance(ch, str) and ch.isprintable():
                buf.insert(cursor, ch)
                cursor += 1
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
            if key == curses.KEY_MOUSE:
                _mouse_after_key_mouse(stdscr, -1)
                continue
            if key == 27:
                seq = _escape_sequence(stdscr, -1, first_ms=_BURST_MS)
                if _mouse_event_for_escape(seq) is not None:
                    continue
                return False
            return key in (ord("y"), ord("Y"))
    finally:
        stdscr.timeout(500)


# Markdown rendering for items added with markdown=True. Stdlib only, like the
# rest of this file: blocks become styled lines of (text, curses_attr) segments
# the TUI writes out, so bold/code/links keep their marks without ANSI escapes.
_MD_INLINE_RE = re.compile(
    r"(?P<ticks>`+)(?P<code>.+?)(?P=ticks)"
    r"|\\(?P<esc>.)"
    r"|(?P<bang>!)?\[(?P<link>[^\]]*)\]\((?P<url>[^\s)\x00-\x1f\x7f]+)(?:\s+[^)]*)?\)"
    r"|<(?P<auto>https?://[^>\s]+)>"
    r"|\*\*(?P<strong>.+?)\*\*|__(?P<strong2>.+?)__"
    r"|~~(?P<strike>.+?)~~"
    r"|\*(?P<em>[^*]+?)\*|(?<![\w])_(?P<em2>[^_]+?)_(?![\w])",
    re.DOTALL,
)
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_MD_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_MD_HR_RE = re.compile(r"^\s*([-*_])(?:\s*\1\s*){2,}$")
_MD_LIST_RE = re.compile(r"^(\s*)([-*+]|\d+[.)])\s+(.*)$")
_MD_QUOTE_RE = re.compile(r"^\s*>\s?(.*)$")
_MD_TABLE_DELIM_RE = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$")
_MD_STRONG_RE = re.compile(r"\*\*[^*\n]+?\*\*")
_MD_LINK_RE = re.compile(r"\[[^\]]*\]\([^)\s]+")


_MD_BARE_URL_RE = re.compile(r"https?://[^\s<>\"\'\x00-\x1f\x7f]+")


def _find_links(text: str) -> list[tuple[int, int, str]]:
    # Bare URLs in a segment as (start, end, url), trailing sentence punctuation trimmed.
    found: list[tuple[int, int, str]] = []
    for match in _MD_BARE_URL_RE.finditer(text):
        url = match.group()
        while url and url[-1] in ".,;:!?":
            url = url[:-1]
        while url.endswith(")") and url.count(")") > url.count("("):
            url = url[:-1]
        if url:
            found.append((match.start(), match.start() + len(url), url))
    return found


def _sgr_for_attr(attr: int) -> str:
    # The SGR sequence curses would have used for this attr, for the raw link rewrite below.
    codes = ["0"]
    if attr & curses.A_BOLD:
        codes.append("1")
    if attr & curses.A_DIM:
        codes.append("2")
    if getattr(curses, "A_ITALIC", 0) and attr & curses.A_ITALIC:
        codes.append("3")
    if attr & curses.A_UNDERLINE:
        codes.append("4")
    # Mask the sign bit before pair_number: A_ITALIC is 1<<31 on macOS curses, past the C int it parses,
    # and it carries no pair bits, so clearing it cannot change the pair extracted.
    try:
        pair = curses.pair_number(attr & 0x7FFFFFFF)
    except (OverflowError, curses.error):
        pair = 0
    if pair == 1:
        codes.append("38;5;215")
    elif pair == 2:
        codes.append("36")
    return "\x1b[" + ";".join(codes) + "m"


def _emit_link_spans(spans: list[tuple[int, int, str, str, int]], width: int) -> None:
    # Re-draw each link fragment between OSC 8 markers, after curses refreshed: the markers travel in
    # the raw stream (curses would count their bytes as cells and corrupt its own layout), and the
    # terminal keeps the span one link across the wrap, so double-click selects the whole URL.
    out: list[str] = []
    for start, end, url, text, attr in spans:
        # Url and fragment come from item text: no control character from it may reach the raw stream, or a
        # crafted link could end the OSC 8 marker early and smuggle in its own sequence (e.g. OSC 52).
        safe_url = "".join(ch for ch in url if ch > " " and ch not in "\x7f<>\"'")
        if not safe_url:
            continue
        pos = start
        offset = 0
        while pos < end:
            row, col = divmod(pos, width)
            take = min(end - pos, width - col)
            frag = "".join(
                " " if ch == "\t" else ch
                for ch in text[offset:offset + take]
                if ch == "\t" or (ch >= " " and ch != "\x7f")
            )
            out.append(f"\x1b[{row + 1};{col + 1}H\x1b]8;;{safe_url}\x07{_sgr_for_attr(attr)}{frag}\x1b[0m\x1b]8;;\x07")
            pos += take
            offset += take
    sys.stdout.write("".join(out))
    sys.stdout.flush()


_CLOSE_LABEL = "✕ close (ctrl+click)"


def _emit_links_after_refresh(stdscr: curses.window, spans: list[tuple[int, int, str, str, int]], width: int) -> None:
    if not spans or not isinstance(stdscr, curses.window):
        return
    # Link spans are a cosmetic redraw after the refresh; a failure there must never take the TUI down.
    with contextlib.suppress(curses.error, OverflowError, OSError, ValueError):
        _emit_link_spans(spans, width)
    # The raw emission moved the real cursor, but curses still believes it is where refresh left it.
    # Put the real cursor back there, or the next refresh (the note prompt on the bottom line) writes
    # at the wrong row and the screen stays desynced until a resize forces a repaint.
    with contextlib.suppress(curses.error, OSError):
        cursor_y, cursor_x = stdscr.getyx()
        sys.stdout.write(f"\x1b[{cursor_y + 1};{cursor_x + 1}H")
        sys.stdout.flush()


def _md_looks_like(text: str) -> bool:
    # Plain details stay verbatim. A heading, fence, table delimiter, Markdown
    # link, or a **bold** pair means the author wrote Markdown, flag or no flag:
    # sessions started before the flag existed have no way to set it.
    for line in text.splitlines():
        if (
            _MD_HEADING_RE.match(line.strip())
            or _MD_FENCE_RE.match(line)
            or ("|" in line and _MD_TABLE_DELIM_RE.match(line))
            or _MD_LINK_RE.search(line)
            or _MD_STRONG_RE.search(line)
        ):
            return True
    return False


def _md_inline(text: str, base: int = 0) -> list[tuple[str, int]]:
    # One Markdown line as (text, attr) segments, markers stripped.
    segments: list[tuple[str, int]] = []
    pos = 0
    for match in _MD_INLINE_RE.finditer(text):
        if match.start() > pos:
            segments.append((text[pos:match.start()], base))
        if match.group("code") is not None:
            segments.append((match.group("code"), base | curses.color_pair(2)))
        elif match.group("esc") is not None:
            segments.append((match.group("esc"), base))
        elif match.group("url") is not None:
            label = match.group("link") or ""
            url = match.group("url")
            if match.group("bang"):
                segments.append((f"[{label}]", base | curses.A_DIM))
            elif label and label != url:
                segments.append((label, base | curses.A_UNDERLINE | curses.A_BOLD))
                segments.append((f" ({url})", base | curses.A_DIM))
            else:
                segments.append((url, base | curses.A_UNDERLINE))
        elif match.group("auto") is not None:
            segments.append((match.group("auto"), base | curses.A_UNDERLINE))
        elif match.group("strong") is not None or match.group("strong2") is not None:
            inner = match.group("strong") if match.group("strong") is not None else match.group("strong2")
            segments.extend(_md_inline(inner, base | curses.A_BOLD))
        elif match.group("strike") is not None:
            segments.extend(_md_inline(match.group("strike"), base | curses.A_DIM))
        else:
            inner = match.group("em") if match.group("em") is not None else match.group("em2")
            segments.extend(_md_inline(inner, base | getattr(curses, "A_ITALIC", curses.A_DIM)))
        pos = match.end()
    if pos < len(text):
        segments.append((text[pos:], base))
    return [(seg_text, seg_attr) for seg_text, seg_attr in segments if seg_text]


def _md_wrap(
    segments: list[tuple[str, int]], width: int, first: str, rest: str
) -> list[list[tuple[str, int]]]:
    # Word-wrap styled segments; `first`/`rest` are the hanging-indent prefixes.
    words: list[tuple[str, int]] = []
    for seg_text, seg_attr in segments:
        words.extend((word, seg_attr) for word in seg_text.split(" ") if word)
    lines: list[list[tuple[str, int]]] = []
    prefix = first
    current: list[tuple[str, int]] = []
    current_len = len(prefix)

    def flush() -> None:
        nonlocal prefix, current, current_len
        lines.append(([(prefix, curses.A_DIM)] if prefix else []) + current)
        prefix = rest
        current = []
        current_len = len(rest)

    for word, attr in words:
        while True:
            room = max(1, width - current_len - (1 if current else 0))
            if len(word) <= room:
                if current:
                    current.append((" ", curses.A_NORMAL))
                    current_len += 1
                current.append((word, attr))
                current_len += len(word)
                break
            if current:
                flush()
                continue
            # Longer than the line (a URL, a path): keep it whole on its own
            # line. The TUI writes lines with addstr, and curses wraps at the
            # screen edge, so the terminal keeps it one logical line:
            # Cmd-click highlights the whole token and copying it inserts no
            # space or newline mid-token.
            current.append((word, attr))
            current_len += len(word)
            flush()
            break
    if current or not lines:
        flush()
    return lines


def _md_cells(row: str) -> list[str]:
    trimmed = row.strip()
    if trimmed.startswith("|"):
        trimmed = trimmed[1:]
    if trimmed.endswith("|") and not trimmed.endswith("\\|"):
        trimmed = trimmed[:-1]
    return [cell.strip().replace("\\|", "|") for cell in re.split(r"(?<!\\)\|", trimmed)]


def _md_table(lines: list[str], start: int, width: int) -> tuple[list[list[tuple[str, int]]], int]:
    header = _md_cells(lines[start])
    rows: list[list[str]] = []
    end = start + 2
    while end < len(lines) and "|" in lines[end] and lines[end].strip():
        rows.append(_md_cells(lines[end]))
        end += 1
    cols = len(header)

    def plain(cell: str) -> str:
        return "".join(seg_text for seg_text, _attr in _md_inline(cell))

    widths = [
        max([len(plain(header[col]))] + [len(plain(row[col])) if col < len(row) else 0 for row in rows])
        for col in range(cols)
    ]
    out: list[list[tuple[str, int]]] = []
    if sum(widths) + 2 * (cols - 1) <= width:
        for row_index, row in enumerate([header, *rows]):
            segments: list[tuple[str, int]] = []
            for col in range(cols):
                cell = row[col] if col < len(row) else ""
                cell_segments = _md_inline(cell, curses.A_BOLD if row_index == 0 else 0)
                if col:
                    segments.append(("  ", curses.A_NORMAL))
                segments.extend(cell_segments)
                cell_len = sum(len(seg_text) for seg_text, _attr in cell_segments)
                if col < cols - 1 and cell_len < widths[col]:
                    segments.append((" " * (widths[col] - cell_len), curses.A_NORMAL))
            out.append(segments)
    else:
        # Wider than the pane: one bullet per row, like the Claude Code pane.
        for row in rows:
            parts = [
                f"{header[col]}: {row[col]}" if col < len(header) and header[col] else row[col]
                for col in range(cols)
                if col < len(row) and row[col]
            ]
            if parts:
                out.extend(_md_wrap(_md_inline(" · ".join(parts)), width, "- ", "  "))
    return out, end


def _md_lines(text: str, width: int) -> list[list[tuple[str, int]]]:
    # Markdown source as styled lines wrapped to `width`; [] is a blank line.
    width = max(10, width)
    lines = text.splitlines()
    out: list[list[tuple[str, int]]] = []
    fence: str | None = None
    i = 0
    while i < len(lines):
        line = lines[i]
        fence_match = _MD_FENCE_RE.match(line)
        if fence_match is not None and (fence is None or fence_match.group(1)[0] == fence):
            if fence is None:
                fence = fence_match.group(1)[0]
            else:
                fence = None
            i += 1
            continue
        if fence is not None:
            # Whole line as one segment: the TUI's addstr wraps it at the edge.
            out.append([(line, curses.color_pair(2))] if line else [])
            i += 1
            continue
        if not line.strip() or line.strip().startswith("<!--"):
            out.append([])
            i += 1
            continue
        heading = _MD_HEADING_RE.match(line)
        if heading is not None:
            level = len(heading.group(1))
            base = curses.A_BOLD | (curses.color_pair(1) if level == 1 else 0)
            out.extend(_md_wrap(_md_inline(heading.group(2), base), width, "", ""))
            i += 1
            continue
        if _MD_HR_RE.match(line):
            out.append([("─" * width, curses.A_DIM)])
            i += 1
            continue
        if "|" in line and i + 1 < len(lines) and "|" in lines[i + 1] and _MD_TABLE_DELIM_RE.match(lines[i + 1]):
            table_lines, i = _md_table(lines, i, width)
            out.extend(table_lines)
            continue
        list_match = _MD_LIST_RE.match(line)
        if list_match is not None:
            indent = len(list_match.group(1).expandtabs(2))
            marker = list_match.group(2)
            content = list_match.group(3)
            end = i + 1
            while (
                end < len(lines)
                and lines[end].strip()
                and len(lines[end]) - len(lines[end].lstrip()) >= indent + 2
                and _MD_FENCE_RE.match(lines[end]) is None
            ):
                content += " " + lines[end].strip()
                end += 1
            bullet = f"{marker} " if marker[0].isdigit() else "• "
            if content.startswith("[ ] "):
                bullet, content = "☐ ", content[4:]
            elif content[:4].lower() == "[x] ":
                bullet, content = "☑ ", content[4:]
            first = " " * indent + bullet
            out.extend(_md_wrap(_md_inline(content), width, first, " " * len(first)))
            i = end
            continue
        quote_match = _MD_QUOTE_RE.match(line)
        if quote_match is not None:
            parts = [quote_match.group(1)]
            end = i + 1
            while end < len(lines):
                nxt = _MD_QUOTE_RE.match(lines[end])
                if nxt is None:
                    break
                parts.append(nxt.group(1))
                end += 1
            out.extend(_md_wrap(_md_inline(" ".join(part.strip() for part in parts)), width, "│ ", "│ "))
            i = end
            continue
        parts = [line.strip()]
        end = i + 1
        while end < len(lines):
            nxt = lines[end]
            if (
                not nxt.strip()
                or _MD_HEADING_RE.match(nxt)
                or _MD_FENCE_RE.match(nxt)
                or _MD_HR_RE.match(nxt)
                or _MD_LIST_RE.match(nxt)
                or _MD_QUOTE_RE.match(nxt)
                or ("|" in nxt and end + 1 < len(lines) and _MD_TABLE_DELIM_RE.match(lines[end + 1]))
            ):
                break
            parts.append(nxt.strip())
            end += 1
        out.extend(_md_wrap(_md_inline(" ".join(parts)), width, "", ""))
        i = end
    return out


def _body_entry_rows(indent: int, segments: list[tuple[str, int]], width: int) -> int:
    """Exact terminal rows an entry consumes when written from column `indent` on a `width`-column screen."""
    if width <= 0:
        return 1
    rows = 0
    col = indent
    wrote = False
    for seg_text, _attr in segments:
        for ch in seg_text:
            wrote = True
            w = _char_width(ch)
            if w > 0 and col + w > width:
                rows += 1
                col = 0
            col += w
            if col >= width:
                rows += 1
                col = 0
    if not wrote:
        return 1
    return rows + (1 if col > 0 else 0)


def _draw_tui(
    stdscr: curses.window,
    items: list[store.WaitingItem],
    selected: int,
    notes: dict[str, list[str]],
    images: dict[str, list[str]],
    *,
    show_all: bool,
    pane_id: str | None,
    flash: str,
    scroll: int = 0,
    note_pick_idx: int | None = None,
    link_spans_out: list[tuple[int, int, str, str, int]] | None = None,
    layout_out: dict[str, int] | None = None,
    scope_label: str | None = None,
    live_pane_ids: set[str] | None = None,
    selected_choices: dict[str, set[int]] | None = None,
) -> int:
    stdscr.erase()
    height, width = stdscr.getmaxyx()
    if height < 6 or width < 24:
        stdscr.addnstr(0, 0, "Terminal too small", max(1, width - 1))
        stdscr.refresh()
        return scroll

    scope = (
        scope_label
        if scope_label is not None
        else ("All panes" if show_all else (f"Pane {pane_id}" if pane_id else "Current session"))
    )
    header = f" {store.TITLE} · {scope} ({len(items)} open) "
    # The close link leaves mouse reporting off: herdr routes the Ctrl+click on it to herdr-plugin/.
    close_spans: list[tuple[int, int, str, str, int]] = []
    close_col = width - 1 - len(_CLOSE_LABEL)
    if _str_width(header) <= close_col:
        header = header + " " * (close_col - _str_width(header)) + _CLOSE_LABEL
        close_spans.append((close_col, width - 1, "woy:close", _CLOSE_LABEL, curses.color_pair(1) | curses.A_BOLD))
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
        if link_spans_out is not None:
            link_spans_out.extend(close_spans)
        _emit_links_after_refresh(stdscr, close_spans, width)
        return scroll

    selected = max(0, min(selected, len(items) - 1))
    list_rows = min(len(items), max(3, (height - 5) // 3))
    list_start_y = 2
    y = list_start_y
    scroll_start = max(0, selected - list_rows + 1)
    for idx in range(scroll_start, min(len(items), scroll_start + list_rows)):
        item = items[idx]
        marker = "▸ " if idx == selected else "  "
        if show_all and item.pane_id:
            tag = (
                f"{item.herdr_session}:{item.pane_id}"
                if item.herdr_session and item.herdr_session != "default"
                else item.pane_id
            )
            pane_tag = f" ({tag})"
        else:
            pane_tag = ""
        badges: list[str] = []
        if show_all and live_pane_ids:
            item_key = store.item_pane_key(item.pane_id, item.herdr_session)
            if item_key is None:
                badges.append("detached")
            elif item_key not in live_pane_ids:
                badges.append("closed pane")
        if item.markdown or (item.detail is not None and _md_looks_like(item.detail)):
            badges.append("md")
        if item.multi_select:
            picked_for_item = selected_choices.get(item.id) if selected_choices is not None else None
            if picked_for_item:
                badges.append(f"{len(picked_for_item)} picked")
        item_notes = notes.get(item.id)
        if item_notes:
            badges.append("note" if len(item_notes) == 1 else f"{len(item_notes)} notes")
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

    list_end_y = y
    divider_y = y
    y += 1

    current = items[selected]
    max_body_y = height - 3
    md_rendered = current.markdown or (current.detail is not None and _md_looks_like(current.detail))
    body_start = y

    # The selected item's body as buffered lines of (indent, segments), so
    # PgUp/PgDn can scroll a long detail instead of truncating it. Plain items
    # wrap as before; a markdown item's detail comes from _md_lines.
    body: list[tuple[int, list[tuple[str, int]]]] = []

    def put_wrapped(
        text: str,
        attr: int = curses.A_NORMAL,
        indent: int = 2,
        subsequent_indent: str = "",
    ) -> None:
        wrap_width = max(10, width - indent - 2)
        for raw_line in text.splitlines() or [""]:
            # Long tokens stay whole (see _md_wrap): addstr wraps them at the
            # edge, keeping a URL one logical line in the terminal.
            chunks = (
                textwrap.wrap(
                    raw_line,
                    width=wrap_width,
                    subsequent_indent=subsequent_indent,
                    break_long_words=False,
                    break_on_hyphens=False,
                )
                or [""]
            )
            for chunk in chunks:
                body.append((indent, [(chunk, attr)]))

    def put_detail() -> None:
        if current.detail is None:
            return
        if md_rendered:
            for segments in _md_lines(current.detail, max(10, width - 2 - 2)):
                body.append((2, segments))
        else:
            put_wrapped(current.detail)

    created = store.created_line(current)
    if created is not None:
        put_wrapped(created, curses.A_DIM)
    put_wrapped(current.title, curses.A_BOLD)
    if current.detail is not None:
        body.append((2, []))
        put_detail()
    if current.unblocks is not None:
        body.append((2, []))
        put_wrapped(f"unblocks: {current.unblocks}", curses.A_DIM)
    watch_line = store.watch_status_line(current)
    if watch_line is not None:
        body.append((2, []))
        put_wrapped(watch_line, curses.A_DIM)
    if current.route is not None:
        body.append((2, []))
        put_wrapped(f"a pick with no note goes straight to {current.route.agent}", curses.A_DIM)

    saved_notes = notes.get(current.id, [])
    saved_images = images.get(current.id, [])

    body.append((2, []))
    if current.options is not None and current.multi_select:
        picked_indices = selected_choices.get(current.id, set()) if selected_choices is not None else set()
        for i, opt in enumerate(current.options):
            is_picked = i in picked_indices
            box = "[x]" if is_picked else "[ ]"
            prefix = f"[{i + 1}] {box} "
            opt_attr = (curses.color_pair(1) | curses.A_BOLD) if is_picked else curses.color_pair(1)
            put_wrapped(f"{prefix}{opt}", opt_attr, subsequent_indent=" " * len(prefix))
        body.append((2, []))
        if picked_indices:
            put_wrapped(
                f"[Enter] Submit ({len(picked_indices)} selected)",
                curses.color_pair(1) | curses.A_BOLD,
            )
        else:
            opt_limit = min(len(current.options), 9)
            key_range = "1" if opt_limit == 1 else f"1-{opt_limit}"
            put_wrapped(
                f"[{key_range}] Toggle option{'s' if opt_limit > 1 else ''} · [Enter] Submit",
                curses.A_DIM,
            )
    elif current.options is not None:
        for i, opt in enumerate(current.options):
            prefix = f"[{i + 1}] "
            put_wrapped(f"{prefix}{opt}", curses.color_pair(1) | curses.A_BOLD, subsequent_indent=" " * len(prefix))
    elif current.text_answer:
        parts = ["[Enter] Send reply" if (saved_notes or saved_images) else "[Enter] Type answer", "[n] New note"]
        if saved_notes:
            parts.append("[e] Edit note")
        put_wrapped("    ".join(parts), curses.color_pair(1) | curses.A_BOLD)
    else:
        parts = ["[Enter] Done", "[n] New note"]
        if saved_notes:
            parts.append("[e] Edit note")
        parts.append("[r] Reply with note alone")
        put_wrapped("    ".join(parts), curses.color_pair(1) | curses.A_BOLD)

    note_rows: list[tuple[int, int]] = []
    if saved_notes:
        body.append((2, []))
        if len(saved_notes) == 1 and note_pick_idx is None:
            put_wrapped(f"Note: {saved_notes[0]}", curses.A_DIM)
        else:
            put_wrapped("Notes:", curses.A_DIM)
            for idx, entry in enumerate(saved_notes):
                start_row = len(body)
                if note_pick_idx is not None:
                    is_picked = idx == note_pick_idx
                    prefix = "▸ " if is_picked else "  "
                    attr = curses.A_REVERSE | curses.A_BOLD if is_picked else curses.A_NORMAL
                    put_wrapped(f"{prefix}{idx + 1}. {entry}", attr)
                else:
                    put_wrapped(f"{idx + 1}. {entry}", curses.A_DIM)
                note_rows.append((start_row, len(body) - 1))

    if saved_images:
        body.append((2, []))
        put_wrapped("Images: " + ", ".join(Path(p).name for p in saved_images), curses.A_DIM)

    avail = max(0, max_body_y - body_start)
    row_heights = [_body_entry_rows(indent, segs, width) for indent, segs in body]
    max_scroll = 0
    if avail > 0 and body:
        used = 0
        tail_start = len(body)
        for idx in range(len(body) - 1, -1, -1):
            entry_h = row_heights[idx]
            if used + entry_h > avail and tail_start < len(body):
                break
            used += entry_h
            tail_start = idx
            if used >= avail:
                break
        max_scroll = tail_start
    shown_scroll = max(0, min(scroll, max_scroll))
    if note_pick_idx is not None and 0 <= note_pick_idx < len(note_rows) and avail > 0:
        note_start, note_end = note_rows[note_pick_idx]
        if note_start < shown_scroll:
            shown_scroll = note_start
        while shown_scroll < note_start and sum(row_heights[shown_scroll:note_end + 1]) > avail:
            shown_scroll += 1

    # Lines are written with addstr from a moved cursor, not sliced with
    # addnstr: a segment longer than the line (kept whole upstream) then wraps
    # at the screen edge the way terminal text does, so the terminal holds it
    # as one logical line. The next logical line starts below wherever the
    # wrap actually ended. Link spans are recorded by cell index for the
    # OSC 8 pass after the refresh below.
    link_spans: list[tuple[int, int, str, str, int]] = list(close_spans)
    row = body_start
    visible_end = shown_scroll
    for idx in range(shown_scroll, len(body)):
        if row >= max_body_y:
            break
        indent, segments = body[idx]
        entry_h = row_heights[idx]
        if row > body_start and row + entry_h > max_body_y:
            break
        visible_end = idx + 1
        cur_row, cur_col = row, indent
        label_start: int | None = None
        label_end = 0
        label_attr = 0
        label_parts: list[str] = []
        max_cells = max(0, (max_body_y - row) * width - indent)
        written_cells = 0
        try:
            stdscr.move(row, indent)
            for seg_text, seg_attr in segments:
                if not seg_text:
                    continue
                if entry_h > max_body_y - row:
                    clipped = ""
                    for ch in seg_text:
                        w = _char_width(ch)
                        if written_cells + w > max_cells:
                            break
                        clipped += ch
                        written_cells += w
                    if not clipped:
                        break
                    seg_text = clipped
                seg_start = cur_row * width + cur_col
                for span_start, span_end, url in _find_links(seg_text):
                    if (seg_start + span_end - 1) // width < max_body_y:
                        link_spans.append(
                            (seg_start + span_start, seg_start + span_end, url, seg_text[span_start:span_end], seg_attr)
                        )
                if seg_attr & curses.A_UNDERLINE and seg_attr & curses.A_BOLD:
                    if label_start is None:
                        label_start, label_attr, label_parts = seg_start, seg_attr, []
                    label_parts.append(seg_text)
                    label_end = seg_start + len(seg_text)
                elif seg_text == " " and label_start is not None:
                    label_parts.append(seg_text)
                else:
                    if label_start is not None and seg_attr & curses.A_DIM:
                        label_match = re.fullmatch(r" ?\((https?://[^\s)\x00-\x1f\x7f]+)\)", seg_text)
                        if label_match and (label_end - 1) // width < max_body_y:
                            run_text = "".join(label_parts)[:label_end - label_start]
                            link_spans.append((label_start, label_end, label_match.group(1), run_text, label_attr))
                    label_start, label_parts = None, []
                stdscr.addstr(seg_text, seg_attr)
                cur_col += len(seg_text)
                while cur_col >= width:
                    cur_col -= width
                    cur_row += 1
            end_row, end_col = stdscr.getyx()
            row = max(row + entry_h, end_row + (1 if end_col else 0))
        except curses.error:
            row += entry_h

    has_above = shown_scroll > 0
    has_below = visible_end < len(body)
    scrollable = max_scroll > 0 or has_above or has_below
    try:
        stdscr.addnstr(divider_y, 0, "─" * (width - 1), width - 1, curses.A_DIM)
        if scrollable:
            if len(items) == 1:
                if has_above and has_below:
                    scroll_badge = " ↑↓ scroll (wheel / ^U ^D) "
                elif has_above:
                    scroll_badge = " ↑ more above (wheel / ^U) "
                else:
                    scroll_badge = " ↓ more below (wheel / ^D) "
            else:
                if has_above and has_below:
                    scroll_badge = " ↑↓ scroll (^U ^D / J K) "
                elif has_above:
                    scroll_badge = " ↑ more above (^U / K) "
                else:
                    scroll_badge = " ↓ more below (^D / J) "
            badge_w = _str_width(scroll_badge)
            if badge_w < width - 2:
                stdscr.addnstr(
                    divider_y,
                    max(0, width - 1 - badge_w),
                    scroll_badge,
                    width - 1,
                    curses.color_pair(1) | curses.A_BOLD,
                )
    except curses.error:
        pass

    if layout_out is not None:
        layout_out.update(
            {
                "list_start_y": list_start_y,
                "list_end_y": list_end_y,
                "list_scroll_start": scroll_start,
                "body_start_y": body_start,
                "max_scroll": max_scroll,
            }
        )

    if note_pick_idx is not None:
        limit = min(len(saved_notes), 9)
        footer = f" Edit note: 1-{limit} or ↑/↓ + Enter · d: delete · Esc: cancel "
    else:
        edit_hint = " · e: edit" if saved_notes else ""
        scroll_hint = " · ^U/^D: scroll" if scrollable else ""
        if current.options is not None and current.multi_select:
            footer = f" 1-9: toggle · Enter: submit · n: note{edit_hint} · ^V: img · r: reply alone · d: dismiss · c: copy · a: all{scroll_hint} · q: close "
        elif current.options is not None:
            footer = f" 1-9: pick · n: note{edit_hint} · ^V: img · r: reply alone · d: dismiss · c: copy · a: all{scroll_hint} · q: close "
        elif current.text_answer:
            footer = f" Enter: reply · n: note{edit_hint} · ^V: img · d: dismiss · c: copy · a: all{scroll_hint} · q/Esc: close "
        else:
            footer = f" Enter: done · n: note{edit_hint} · ^V: img · r: reply alone · d: dismiss · c: copy · a: all{scroll_hint} · q: close "

    try:
        stdscr.addnstr(height - 2, 0, "─" * (width - 1), width - 1, curses.A_DIM)
        bottom_text = flash if flash else footer
        stdscr.addnstr(height - 1, 0, bottom_text, width - 1, curses.A_DIM)
    except curses.error:
        pass
    stdscr.refresh()
    if link_spans_out is not None:
        link_spans_out.extend(link_spans)
    _emit_links_after_refresh(stdscr, link_spans, width)
    return shown_scroll


def _answer(
    stdscr: curses.window,
    item: store.WaitingItem,
    *,
    choice: str | None = None,
    choices: Sequence[str] = (),
    note: str | None = None,
    notes: Sequence[str] = (),
    note_alone: bool = False,
    images: tuple[str, ...] = (),
) -> tuple[store.WaitingItem, str, str]:
    """`store.answer_item`, saying so while an answer is on its way to an agent (a relay, or a wake of
    the idle agent), then dropping the keys typed meanwhile, which would otherwise answer whichever
    item is selected next."""
    has_notes = note is not None or bool(notes)
    cleaned_choices = tuple(c for c in ([choice, *choices] if choice is not None else list(choices)) if c)
    sending_to = (
        item.route.agent
        if item.route is not None and len(cleaned_choices) == 1 and not has_notes and not images
        else None
    )
    if sending_to is None and item.route is None and store.idle_wake_kind(item.pane_id, herdr_session=item.herdr_session) is not None:
        sending_to = "your agent"
    if sending_to is not None:
        height, width = stdscr.getmaxyx()
        with contextlib.suppress(curses.error):
            stdscr.addnstr(height - 1, 0, f" Sending to {sending_to}…".ljust(width - 1), width - 1, curses.A_DIM)
            stdscr.refresh()
    try:
        return store.answer_item(
            item.id,
            choice=choice,
            choices=choices,
            note=note,
            notes=notes,
            note_alone=note_alone,
            images=images,
        )
    finally:
        with contextlib.suppress(curses.error):
            curses.flushinp()


def _run_tui(stdscr: curses.window, *, initial_all: bool) -> None:
    curses.curs_set(0)
    # Keypad mode (on under curses.wrapper) turns SS3 arrows into KEY_UP/KEY_DOWN. Bound ESCDELAY so a lone Esc
    # reads as one promptly, and a sequence herdr forwards in split chunks reaches _escape_sequence's longer
    # first-key wait instead of closing the popup as a lone Esc.
    keypad = getattr(stdscr, "keypad", None)
    if keypad is not None:
        keypad(True)
    set_escdelay = getattr(curses, "set_escdelay", None)
    if set_escdelay is not None:
        with contextlib.suppress(curses.error):
            set_escdelay(100)
    curses.use_default_colors()
    if curses.has_colors():
        curses.init_pair(1, 215 if curses.COLORS >= 256 else curses.COLOR_YELLOW, -1)
        curses.init_pair(2, curses.COLOR_CYAN, -1)
    stdscr.timeout(500)

    agents_by_session = store._herdr_all_live_agents()
    store.reconcile_herdr_state(agents_by_session=agents_by_session)
    live_pane_ids = store.all_live_herdr_pane_keys(agents_by_session)

    pane_id, conv_id = store.current_herdr_pane()
    herdr_session = store.current_herdr_session()
    if initial_all or (pane_id is None and conv_id is None):
        if live_pane_ids:
            all_initial = store.list_items(all_panes=True)
            has_live_initial = any(
                (k := store.item_pane_key(it.pane_id, it.herdr_session)) is not None and k in live_pane_ids
                for it in all_initial
            )
            scope_mode = "live" if has_live_initial or not all_initial else "all"
        else:
            scope_mode = "all"
    else:
        scope_mode = "pane"
    selected = 0
    saved = store.load_drafts()
    notes: dict[str, list[str]] = {
        item_id: list(draft_notes) for item_id, (draft_notes, _paths) in saved.items() if draft_notes
    }
    images: dict[str, list[str]] = {item_id: list(paths) for item_id, (_notes, paths) in saved.items() if paths}
    saved_choice_drafts = store.load_draft_choices()
    selected_choices: dict[str, set[int]] = {
        item_id: set(indices) for item_id, indices in saved_choice_drafts.items() if indices
    }
    flash = ""
    had_items = False
    scroll = 0
    scroll_id: str | None = None
    layout: dict[str, int] = {}
    last_render_key: object | None = None
    live_pane_ids_key = frozenset(live_pane_ids)

    def draft_snapshot() -> dict[str, tuple[tuple[str, ...], tuple[str, ...]]]:
        # Unsent notes/images by item id: what closing the popup must not lose.
        return {
            item_id: (tuple(notes.get(item_id, ())), tuple(images.get(item_id, ())))
            for item_id in notes.keys() | images.keys()
            if notes.get(item_id) or images.get(item_id)
        }

    def choice_draft_snapshot() -> dict[str, tuple[int, ...]]:
        return {
            item_id: tuple(sorted(indices))
            for item_id, indices in selected_choices.items()
            if indices
        }

    saved_drafts = draft_snapshot()
    saved_choices = choice_draft_snapshot()

    while True:
        orphaned_count = 0
        if scope_mode == "pane":
            items = store.list_items(
                pane_id=pane_id,
                conversation_id=conv_id,
                herdr_session=herdr_session,
                all_panes=False,
            )
        else:
            all_items = store.list_items(all_panes=True)
            if scope_mode == "live" and live_pane_ids:
                items = [
                    it
                    for it in all_items
                    if (k := store.item_pane_key(it.pane_id, it.herdr_session)) is not None and k in live_pane_ids
                ]
                orphaned_count = len(all_items) - len(items)
            else:
                items = all_items
                if live_pane_ids:
                    orphaned_count = sum(
                        1
                        for it in all_items
                        if (k := store.item_pane_key(it.pane_id, it.herdr_session)) is None or k not in live_pane_ids
                    )
        if items:
            had_items = True
        elif had_items:
            _key_log("items empty after had_items -> exit")
            return
        if scope_mode == "pane" and not items:
            all_items = store.list_items(all_panes=True)
            if all_items and not flash:
                if live_pane_ids:
                    live_other = [
                        it
                        for it in all_items
                        if (k := store.item_pane_key(it.pane_id, it.herdr_session)) is not None and k in live_pane_ids
                    ]
                    orphaned_other = len(all_items) - len(live_other)
                    if live_other and orphaned_other:
                        flash = f"{len(live_other)} open in live panes (+{orphaned_other} closed/detached) — press [a]."
                    elif live_other:
                        flash = f"{len(live_other)} item(s) in other live panes — press [a] to show all."
                    else:
                        flash = f"{orphaned_other} item(s) from closed/detached sessions — press [a] to show."
                else:
                    flash = f"{len(all_items)} item(s) in other panes — press [a] to show all."
        if selected >= len(items):
            selected = max(0, len(items) - 1)

        current_drafts = draft_snapshot()
        if current_drafts != saved_drafts:
            for draft_id in saved_drafts.keys() | current_drafts.keys():
                if saved_drafts.get(draft_id) != current_drafts.get(draft_id):
                    draft_notes, draft_images = current_drafts.get(draft_id, ((), ()))
                    store.save_draft(draft_id, draft_notes, draft_images)
            saved_drafts = current_drafts
        current_choices = choice_draft_snapshot()
        if current_choices != saved_choices:
            for draft_id in saved_choices.keys() | current_choices.keys():
                if saved_choices.get(draft_id) != current_choices.get(draft_id):
                    store.save_draft_choices(draft_id, current_choices.get(draft_id, ()))
            saved_choices = current_choices
        if items and items[selected].id != scroll_id:
            scroll = 0
            scroll_id = items[selected].id
        show_all = scope_mode != "pane"
        scope_label: str | None = None
        if scope_mode == "live":
            scope_label = (
                f"All live panes · +{orphaned_count} closed/detached [a]"
                if orphaned_count
                else "All live panes"
            )
        elif scope_mode == "all" and live_pane_ids:
            scope_label = "All panes incl. closed/detached"
        render_key = (
            stdscr.getmaxyx(),
            tuple(items),
            selected,
            current_drafts,
            current_choices,
            show_all,
            pane_id,
            flash,
            scroll,
            scope_label,
            live_pane_ids_key,
        )
        if render_key != last_render_key:
            layout = {}
            scroll = _draw_tui(
                stdscr,
                items,
                selected,
                notes,
                images,
                show_all=show_all,
                pane_id=pane_id,
                flash=flash,
                scroll=scroll,
                layout_out=layout,
                scope_label=scope_label,
                live_pane_ids=live_pane_ids,
                selected_choices=selected_choices,
            )
            last_render_key = (
                stdscr.getmaxyx(),
                tuple(items),
                selected,
                current_drafts,
                current_choices,
                show_all,
                pane_id,
                flash,
                scroll,
                scope_label,
                live_pane_ids_key,
            )

        key = stdscr.getch()
        if key == -1:
            continue
        last_render_key = None
        if key == curses.KEY_RESIZE:
            continue
        _key_log(f"getch={key!r}")
        flash = ""

        page_step = max(1, stdscr.getmaxyx()[0] - 8)
        half_page = max(1, page_step // 2)

        def apply_mouse(mouse: tuple[str, int, int] | None) -> None:
            nonlocal selected, scroll
            if mouse is None or not items:
                return
            kind, _mcol, mrow = mouse
            in_list = layout.get("list_start_y", 0) <= mrow < layout.get("list_end_y", 0)
            if kind == "wheel_up":
                if in_list and len(items) > 1:
                    selected = max(0, selected - 1)
                else:
                    scroll = max(0, scroll - 3)
            elif kind == "wheel_down":
                if in_list and len(items) > 1:
                    selected = min(len(items) - 1, selected + 1)
                else:
                    scroll += 3
            elif kind == "click" and in_list:
                clicked = layout.get("list_scroll_start", 0) + (mrow - layout.get("list_start_y", 0))
                if 0 <= clicked < len(items):
                    selected = clicked

        if key == curses.KEY_MOUSE:
            apply_mouse(_mouse_after_key_mouse(stdscr, 500))
            continue

        if key == 27:
            seq = _escape_sequence(stdscr, 500, first_ms=_ESC_FIRST_MS)
            _key_log(f"esc seq={str(seq)[:80]!r}")
            if seq is None:
                return
            if _pasted_text(seq) is not None:
                flash = "Paste ignored: press [n] first to paste into a note."
            elif items:
                mouse = _mouse_event_for_escape(seq)
                if mouse is not None:
                    apply_mouse(mouse)
                    continue
                action = _navigation_for_escape(seq)
                _key_log(f"esc action={action!r}")
                if action == "up":
                    if len(items) > 1:
                        selected = (selected - 1) % len(items)
                    else:
                        scroll = max(0, scroll - 1)
                elif action == "down":
                    if len(items) > 1:
                        selected = (selected + 1) % len(items)
                    else:
                        scroll += 1
                elif action == "scroll_up":
                    scroll = max(0, scroll - 1)
                elif action == "scroll_down":
                    scroll += 1
                elif action == "pgup":
                    scroll = max(0, scroll - page_step)
                elif action == "pgdn":
                    scroll += page_step
            continue
        if key == ord("q"):
            return
        if key == ord("a"):
            if not live_pane_ids:
                scope_mode = "all" if scope_mode == "pane" else "pane"
            else:
                all_now = store.list_items(all_panes=True)
                has_live = any(
                    (k := store.item_pane_key(it.pane_id, it.herdr_session)) is not None and k in live_pane_ids
                    for it in all_now
                )
                has_orphaned = any(
                    (k := store.item_pane_key(it.pane_id, it.herdr_session)) is None or k not in live_pane_ids
                    for it in all_now
                )
                if scope_mode == "pane":
                    scope_mode = "live" if has_live or not has_orphaned else "all"
                elif scope_mode == "live":
                    scope_mode = "all" if has_orphaned else "pane"
                else:
                    scope_mode = "pane"
            selected = 0
            had_items = False
            scroll = 0
            continue
        if not items:
            continue
        if key in (curses.KEY_UP, ord("k")):
            if len(items) > 1:
                selected = (selected - 1) % len(items)
            else:
                scroll = max(0, scroll - 1)
            continue
        if key in (curses.KEY_DOWN, ord("j")):
            if len(items) > 1:
                selected = (selected + 1) % len(items)
            else:
                scroll += 1
            continue
        if key in (curses.KEY_SR, ord("K")):
            scroll = max(0, scroll - 1)
            continue
        if key in (curses.KEY_SF, ord("J")):
            scroll += 1
            continue
        if key == 21:  # Ctrl+U
            scroll = max(0, scroll - half_page)
            continue
        if key == 4:  # Ctrl+D
            scroll += half_page
            continue
        if key == curses.KEY_PPAGE:
            scroll = max(0, scroll - page_step)
            continue
        if key == curses.KEY_NPAGE:
            scroll += page_step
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
            selected_choices.pop(current.id, None)
            flash = f"Dismissed [{current.id}]." if dismissed is not None else f"[{current.id}] is already gone."
            continue

        if key == ord("n"):
            existing_notes = notes.get(current.id, [])
            label = "New note" if existing_notes else "Note"
            item_images = list(images.get(current.id, ()))
            prev_img_count = len(item_images)
            entered = _prompt_line(stdscr, label, "", attached_images=item_images)
            if entered is None:
                continue
            if entered:
                notes.setdefault(current.id, []).append(entered)
            if item_images:
                images[current.id] = item_images
            else:
                images.pop(current.id, None)
            if entered:
                count = len(notes[current.id])
                flash = f"Saved note {count} for [{current.id}]." if count > 1 else f"Saved note for [{current.id}]."
            elif len(item_images) > prev_img_count:
                flash = f"Attached image for [{current.id}]."
            continue

        if key == ord("e"):
            item_notes = notes.get(current.id, [])
            if not item_notes:
                flash = "No notes to edit — press [n] to add one."
                continue
            pick_idx = 0
            if len(item_notes) > 1:
                picker_flash = ""
                last_picker_key: object | None = None
                while item_notes:
                    pick_idx = max(0, min(pick_idx, len(item_notes) - 1))
                    picker_key = (
                        stdscr.getmaxyx(),
                        tuple(item_notes),
                        pick_idx,
                        picker_flash,
                        scroll,
                    )
                    if picker_key != last_picker_key:
                        scroll = _draw_tui(
                            stdscr,
                            items,
                            selected,
                            notes,
                            images,
                            show_all=show_all,
                            pane_id=pane_id,
                            flash=picker_flash,
                            scroll=scroll,
                            note_pick_idx=pick_idx,
                            selected_choices=selected_choices,
                        )
                        last_picker_key = (
                            stdscr.getmaxyx(),
                            tuple(item_notes),
                            pick_idx,
                            picker_flash,
                            scroll,
                        )
                    pkey = stdscr.getch()
                    if pkey == -1:
                        continue
                    last_picker_key = None
                    if pkey == curses.KEY_RESIZE:
                        continue
                    picker_flash = ""
                    if pkey == curses.KEY_MOUSE:
                        mouse = _mouse_after_key_mouse(stdscr, 500)
                        if mouse is not None:
                            if mouse[0] == "wheel_up":
                                scroll = max(0, scroll - 3)
                            elif mouse[0] == "wheel_down":
                                scroll += 3
                        continue
                    if pkey == 27:
                        seq = _escape_sequence(stdscr, 500, first_ms=_ESC_FIRST_MS)
                        if seq is None:
                            pick_idx = -1
                            break
                        mouse = _mouse_event_for_escape(seq)
                        if mouse is not None:
                            if mouse[0] == "wheel_up":
                                scroll = max(0, scroll - 3)
                            elif mouse[0] == "wheel_down":
                                scroll += 3
                            continue
                        action = _navigation_for_escape(seq)
                        if action == "up":
                            pick_idx = (pick_idx - 1) % len(item_notes)
                        elif action == "down":
                            pick_idx = (pick_idx + 1) % len(item_notes)
                        elif action == "scroll_up":
                            scroll = max(0, scroll - 1)
                        elif action == "scroll_down":
                            scroll += 1
                        elif action == "pgup":
                            scroll = max(0, scroll - page_step)
                        elif action == "pgdn":
                            scroll += page_step
                        continue
                    if pkey == ord("q"):
                        pick_idx = -1
                        break
                    if pkey in (curses.KEY_UP, ord("k")):
                        pick_idx = (pick_idx - 1) % len(item_notes)
                        continue
                    if pkey in (curses.KEY_DOWN, ord("j")):
                        pick_idx = (pick_idx + 1) % len(item_notes)
                        continue
                    if pkey in (curses.KEY_SR, ord("K")):
                        scroll = max(0, scroll - 1)
                        continue
                    if pkey in (curses.KEY_SF, ord("J")):
                        scroll += 1
                        continue
                    if pkey == 21:
                        scroll = max(0, scroll - half_page)
                        continue
                    if pkey == 4:
                        scroll += half_page
                        continue
                    if pkey == curses.KEY_PPAGE:
                        scroll = max(0, scroll - page_step)
                        continue
                    if pkey == curses.KEY_NPAGE:
                        scroll += page_step
                        continue
                    if pkey in (ord("\n"), ord("\r"), curses.KEY_ENTER):
                        break
                    if ord("1") <= pkey <= ord("9"):
                        digit_idx = pkey - ord("1")
                        if digit_idx < len(item_notes):
                            pick_idx = digit_idx
                            break
                        continue
                    if pkey in (ord("d"), curses.KEY_BACKSPACE, curses.KEY_DC, 127, 8):
                        removed_num = pick_idx + 1
                        del item_notes[pick_idx]
                        if not item_notes:
                            notes.pop(current.id, None)
                            flash = f"Removed note {removed_num} for [{current.id}]."
                            pick_idx = -1
                            break
                        picker_flash = f"Removed note {removed_num} ({len(item_notes)} left)."
                        continue
            if pick_idx < 0 or pick_idx >= len(item_notes):
                continue
            was_multi = len(item_notes) > 1
            label = f"Edit note {pick_idx + 1}" if was_multi else "Edit note"
            item_images = list(images.get(current.id, ()))
            entered = _prompt_line(stdscr, label, item_notes[pick_idx], attached_images=item_images)
            if entered is None:
                continue
            if entered:
                item_notes[pick_idx] = entered
                flash = (
                    f"Updated note {pick_idx + 1} for [{current.id}]."
                    if was_multi
                    else f"Updated note for [{current.id}]."
                )
            else:
                del item_notes[pick_idx]
                if not item_notes:
                    notes.pop(current.id, None)
                flash = (
                    f"Removed note {pick_idx + 1} for [{current.id}]."
                    if was_multi
                    else f"Removed note for [{current.id}]."
                )
            if item_images:
                images[current.id] = item_images
            else:
                images.pop(current.id, None)
            continue

        if key == ord("r"):
            item_notes = list(notes.get(current.id, ()))
            item_images = list(images.get(current.id, ()))
            if not item_notes and not item_images:
                entered = _prompt_line(stdscr, "Reply", "", attached_images=item_images)
                if entered is None or (not entered and not item_images):
                    continue
                if entered:
                    item_notes = [entered]
            _, _, mode = _answer(
                stdscr,
                current,
                notes=tuple(item_notes),
                note_alone=True,
                images=tuple(item_images),
            )
            notes.pop(current.id, None)
            images.pop(current.id, None)
            selected_choices.pop(current.id, None)
            flash = f"Sent reply [{current.id}] ({mode})."
            continue

        if key in (ord("\n"), ord("\r"), curses.KEY_ENTER):
            item_notes = list(notes.get(current.id, ()))
            item_images = list(images.get(current.id, ()))
            if current.text_answer:
                if not item_notes and not item_images:
                    entered = _prompt_line(stdscr, "Answer", "", attached_images=item_images)
                    if entered is None or (not entered and not item_images):
                        continue
                    if entered:
                        item_notes = [entered]
                _, _, mode = _answer(
                    stdscr,
                    current,
                    notes=tuple(item_notes),
                    note_alone=True,
                    images=tuple(item_images),
                )
                notes.pop(current.id, None)
                images.pop(current.id, None)
                flash = f"Sent reply [{current.id}] ({mode})."
            elif current.options is not None and current.multi_select:
                picked_indices = sorted(
                    i for i in selected_choices.get(current.id, set()) if 0 <= i < len(current.options)
                )
                if not picked_indices:
                    opt_limit = min(len(current.options), 9)
                    key_range = "1" if opt_limit == 1 else f"1-{opt_limit}"
                    flash = f"Toggle at least one option first ({key_range}), or press [r] to reply alone."
                    continue
                chosen = tuple(current.options[i] for i in picked_indices)
                _, _, mode = _answer(
                    stdscr,
                    current,
                    choices=chosen,
                    notes=tuple(item_notes),
                    images=tuple(item_images),
                )
                notes.pop(current.id, None)
                images.pop(current.id, None)
                selected_choices.pop(current.id, None)
                picked_label = ", ".join(f'"{c}"' for c in chosen)
                flash = f"Picked {picked_label} [{current.id}] ({mode})."
            elif current.options is not None:
                choice = current.options[0]
                _, _, mode = _answer(
                    stdscr,
                    current,
                    choice=choice,
                    notes=tuple(item_notes),
                    images=tuple(item_images),
                )
                notes.pop(current.id, None)
                images.pop(current.id, None)
                flash = f'Picked "{choice}" [{current.id}] ({mode}).'
            else:
                _, _, mode = _answer(
                    stdscr,
                    current,
                    notes=tuple(item_notes),
                    images=tuple(item_images),
                )
                notes.pop(current.id, None)
                images.pop(current.id, None)
                flash = f"Marked done [{current.id}] ({mode})."
            continue

        if ord("1") <= key <= ord("9") and current.options is not None:
            idx = key - ord("1")
            if idx < len(current.options):
                if current.multi_select:
                    picked_set = selected_choices.setdefault(current.id, set())
                    if idx in picked_set:
                        picked_set.remove(idx)
                        if not picked_set:
                            selected_choices.pop(current.id, None)
                    else:
                        picked_set.add(idx)
                    continue
                choice = current.options[idx]
                _, _, mode = _answer(
                    stdscr,
                    current,
                    choice=choice,
                    notes=tuple(notes.get(current.id, ())),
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
    ans_p.add_argument("--choice", action="append", default=[], help="Selected option (repeatable for multi-select).")
    ans_p.add_argument("--note", action="append", default=[], help="Optional note or text answer (repeatable).")
    ans_p.add_argument("--image", action="append", default=[], help="Attach an image file path (repeatable).")
    ans_p.add_argument("--reply", action="store_true", help="Send note or image alone without done.")

    res_p = sub.add_parser("resolve", help="Dismiss an open item without prompting.")
    res_p.add_argument("id", help="Item id.")

    sub.add_parser("reconcile", help="Reconcile moved panes, dead paneSessions, and herdr badges.")

    args = parser.parse_args(argv)

    if args.cmd == "reconcile":
        stats = store.reconcile_herdr_state()
        print(
            f"Reconciled: pruned {stats['pruned_sessions']} stale pane session(s), "
            f"migrated {stats['migrated_items']} item(s), "
            f"synced {stats['synced_panes']} herdr badge(s)."
        )
        return 0

    if args.cmd == "list":
        agents_by_session = store._herdr_all_live_agents()
        store.reconcile_herdr_state(agents_by_session=agents_by_session)
        live_pane_ids = store.all_live_herdr_pane_keys(agents_by_session)
        pane_id, conv_id = store.current_herdr_pane()
        herdr_session = store.current_herdr_session()
        items = store.list_items(
            pane_id=pane_id,
            conversation_id=conv_id,
            herdr_session=herdr_session,
            all_panes=bool(args.all) or (pane_id is None and conv_id is None),
        )
        if not items:
            print("Nothing waiting on you.")
            return 0
        for item in items:
            if item.pane_id:
                tag = (
                    f"{item.herdr_session}:{item.pane_id}"
                    if item.herdr_session and item.herdr_session != "default"
                    else item.pane_id
                )
                pane_tag = f" ({tag})"
            else:
                pane_tag = ""
            if live_pane_ids:
                item_key = store.item_pane_key(item.pane_id, item.herdr_session)
                if item_key is None:
                    pane_tag += " [detached]"
                elif item_key not in live_pane_ids:
                    pane_tag += " [closed pane]"
            created = store.created_line(item)
            md_tag = " (markdown)" if item.markdown else ""
            print(f"{created + ' ' if created else ''}[{item.id}] {item.title}{md_tag}{pane_tag}")
            if item.detail:
                print(f"    {item.detail}")
            if item.options:
                opt_label = "options (multi)" if item.multi_select else "options"
                print(f"    {opt_label}: {', '.join(item.options)}")
            watch_line = store.watch_status_line(item)
            if watch_line is not None:
                print(f"    {watch_line}")
        return 0

    if args.cmd == "answer":
        try:
            item, _msg, mode = store.answer_item(
                args.id,
                choices=tuple(args.choice),
                notes=tuple(args.note),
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
    # Bracketed paste frames pastes so a line break never reads as Enter;
    # alternate scroll (?1007h) routes wheel/trackpad to Up/Down in alternate screen without turning on
    # mouse reporting (?1000h), keeping herdr's native click-drag and double-click URL selection intact.
    sys.stdout.write("\x1b[?2004h\x1b[?1007h")
    sys.stdout.flush()
    try:
        curses.wrapper(lambda stdscr: _run_tui(stdscr, initial_all=bool(args.all)))
    except Exception:
        _key_log("traceback:\n" + traceback.format_exc())
        raise
    finally:
        sys.stdout.write("\x1b[?1007l\x1b[?2004l")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
