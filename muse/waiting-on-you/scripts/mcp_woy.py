#!/usr/bin/env python3
"""Launch the shared woy MCP server bound to this Muse session.

Muse starts plugin MCP servers with a clean environment plus
MUSE_SESSION_ID. The shared server binds items by HERDR_PANE_ID /
ANTIGRAVITY_CONVERSATION_ID, so translate the session id into those before
handing over: the conversation is the session itself, and the pane comes
from the SessionStart hook's record (pane_sessions) matched by session id.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import store


def _pane_context_for_conversation(session_id: str) -> tuple[str | None, str | None]:
    return store.resolve_pane_context_for_conversation(session_id)


def apply_binding_env(environ: dict[str, str]) -> dict[str, str]:
    session_id = store.clean_text(environ.get("MUSE_SESSION_ID"))
    if session_id is not None:
        environ["ANTIGRAVITY_CONVERSATION_ID"] = session_id
        if store.clean_text(environ.get("HERDR_PANE_ID")) is None:
            pane_id, herdr_session = _pane_context_for_conversation(session_id)
            if pane_id is not None:
                environ["HERDR_PANE_ID"] = pane_id
            if herdr_session is not None and store.clean_text(environ.get("HERDR_SESSION")) is None:
                environ["HERDR_SESSION"] = herdr_session
    return environ


def main() -> int:
    apply_binding_env(os.environ)
    import mcp_server

    return mcp_server.main()


if __name__ == "__main__":
    raise SystemExit(main())
