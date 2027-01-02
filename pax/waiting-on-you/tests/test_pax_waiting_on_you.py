#!/usr/bin/env python3
"""Unit and integration tests for Pax waiting-on-you plugin."""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

PLUGIN_DIR = Path(__file__).resolve().parent.parent
STORE_DIR = PLUGIN_DIR.parents[1] / "antigravity" / "waiting-on-you" / "scripts"
sys.path.insert(0, str(STORE_DIR))
import store  # noqa: E402

HAS_REAL_PAX = importlib.util.find_spec("pydantic_ai_pax") is not None


def _install_stubs() -> None:
    """Install minimal stubs for pydantic_ai/pydantic_ai_pax when running outside a Pax venv (e.g. CI)."""
    pydantic_ai_mod = ModuleType("pydantic_ai")

    @dataclass
    class _RunContext:
        conversation_id: str | None = None

    setattr(pydantic_ai_mod, "RunContext", _RunContext)
    sys.modules["pydantic_ai"] = pydantic_ai_mod

    cap_mod = ModuleType("pydantic_ai.capabilities")

    class _AbstractCapability:
        def __class_getitem__(cls, _item: object) -> type[_AbstractCapability]:
            return cls

    setattr(cap_mod, "AbstractCapability", _AbstractCapability)
    setattr(cap_mod, "AgentCapability", _AbstractCapability)
    sys.modules["pydantic_ai.capabilities"] = cap_mod

    msg_mod = ModuleType("pydantic_ai.messages")

    @dataclass(frozen=True)
    class _BinaryContent:
        data: bytes
        media_type: str

        @classmethod
        def from_path(cls, path: Path) -> _BinaryContent:
            return cls(data=Path(path).read_bytes(), media_type="image/png")

    setattr(msg_mod, "BinaryContent", _BinaryContent)
    sys.modules["pydantic_ai.messages"] = msg_mod

    ts_mod = ModuleType("pydantic_ai.toolsets")

    class _AbstractToolset:
        def __class_getitem__(cls, _item: object) -> type[_AbstractToolset]:
            return cls

    class _FunctionToolset(_AbstractToolset):
        def __init__(self) -> None:
            self.tools: dict[str, Callable[..., str]] = {}

        def add_function(self, fn: Callable[..., str]) -> None:
            self.tools[fn.__name__] = fn

    setattr(ts_mod, "AbstractToolset", _AbstractToolset)
    setattr(ts_mod, "FunctionToolset", _FunctionToolset)
    sys.modules["pydantic_ai.toolsets"] = ts_mod

    pax_mod = ModuleType("pydantic_ai_pax")
    sys.modules["pydantic_ai_pax"] = pax_mod

    cmd_mod = ModuleType("pydantic_ai_pax.commands")

    @dataclass(frozen=True, kw_only=True)
    class _Command:
        name: str
        description: str
        handler: Callable[[list[str]], str]
        during_turn: bool = False
        args_during_turn: bool = False

    setattr(cmd_mod, "Command", _Command)
    sys.modules["pydantic_ai_pax.commands"] = cmd_mod

    ui_mod = ModuleType("pydantic_ai_pax.ui")
    ren_mod = ModuleType("pydantic_ai_pax.ui.rendering")
    status_mod = ModuleType("pydantic_ai_pax.ui.rendering.status")
    setattr(status_mod, "StatusSegment", Callable[[], str])
    sys.modules["pydantic_ai_pax.ui"] = ui_mod
    sys.modules["pydantic_ai_pax.ui.rendering"] = ren_mod
    sys.modules["pydantic_ai_pax.ui.rendering.status"] = status_mod

    plugins_mod = ModuleType("pydantic_ai_pax.plugins")

    @dataclass(kw_only=True)
    class _NoSettings:
        pass

    @dataclass(kw_only=True)
    class _Transcript:
        conversation_id: str = "conv-default"

    @dataclass(kw_only=True)
    class _SessionStart:
        agent: object = None

    @dataclass(kw_only=True)
    class _SessionEnd:
        reason: str = "exit"

    @dataclass(kw_only=True)
    class _TurnEnd:
        text: str = ""
        outcome: str = "completed"

    @dataclass(kw_only=True)
    class _ConversationChanged:
        conversation_id: str
        title: str | None = None

    @dataclass(kw_only=True)
    class _ConversationDeleted:
        conversation_id: str
        reason: str = "deleted"

    class _Console:
        def __init__(self, *, force_terminal: bool = False) -> None:
            self.is_terminal = force_terminal

    class _PluginHost:
        def __class_getitem__(cls, _item: object) -> type[_PluginHost]:
            return cls

        def __init__(
            self,
            *,
            name: str,
            console: _Console,
            settings: dict[str, object],
            conversation: _Transcript,
            workspace: Callable[[], Path],
            send_input: Callable[[str, Sequence[_BinaryContent]], None] | None = None,
            wake: Callable[[], bool] | None = None,
            can_wake: Callable[[], bool] | None = None,
        ) -> None:
            self.name = name
            self.console = console
            self._settings = settings
            self.conversation = conversation
            self._workspace = workspace
            self._send_input = send_input
            self._wake = wake
            self._can_wake = can_wake

        @property
        def workspace(self) -> Path:
            return self._workspace()

        @property
        def can_wake(self) -> bool:
            return self._wake is not None and (self._can_wake is None or self._can_wake())

        def send_input(self, text: str, /, *, images: Sequence[_BinaryContent] = ()) -> None:
            if self._send_input is None:
                raise RuntimeError("no prompt")
            self._send_input(text, images)

    class _Plugin:
        def __class_getitem__(cls, _item: object) -> type[_Plugin]:
            return cls

        def __init__(self, host: _PluginHost, settings: _NoSettings) -> None:
            self.host = host
            self._settings = settings

        @classmethod
        def from_host(cls, host: _PluginHost) -> _Plugin:
            return cls(host, _NoSettings())

    for attr, val in (
        ("ConversationChanged", _ConversationChanged),
        ("ConversationDeleted", _ConversationDeleted),
        ("NoSettings", _NoSettings),
        ("Plugin", _Plugin),
        ("PluginHost", _PluginHost),
        ("SessionEnd", _SessionEnd),
        ("SessionStart", _SessionStart),
        ("Transcript", _Transcript),
        ("TurnEnd", _TurnEnd),
        ("Console", _Console),
    ):
        setattr(plugins_mod, attr, val)
    sys.modules["pydantic_ai_pax.plugins"] = plugins_mod


if not HAS_REAL_PAX:
    _install_stubs()

sys.path.insert(0, str(PLUGIN_DIR))
import waiting_on_you  # noqa: E402
from pydantic_ai_pax.plugins import (  # noqa: E402
    ConversationChanged,
    ConversationDeleted,
    PluginHost,
    SessionEnd,
    SessionStart,
    Transcript,
)

if HAS_REAL_PAX:
    from pydantic_ai import Agent, RunContext
    from pydantic_ai.capabilities import LocalWorkspace, WrapperCapability
    from pydantic_ai.messages import (
        BinaryContent,
        ModelMessage,
        ModelRequest,
        ModelResponse,
        TextPart,
        ToolCallPart,
        ToolReturnPart,
        UserPromptPart,
    )
    from pydantic_ai.models.function import AgentInfo, FunctionModel
    from pydantic_ai.models.test import TestModel
    from pydantic_ai_harness import Shell
    from pydantic_ai.usage import RunUsage
    from pydantic_ai_pax.plugins import load_plugin
    from rich.console import Console
else:
    from pydantic_ai import RunContext  # type: ignore[assignment]
    from pydantic_ai.messages import BinaryContent  # type: ignore[assignment]
    from pydantic_ai_pax.plugins import Console  # type: ignore[attr-defined]


class PaxWaitingOnYouTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.state_file = self.tmp / "state.json"
        self.old_env = dict(os.environ)
        os.environ["WAITING_ON_YOU_STATE_FILE"] = str(self.state_file)
        os.environ["WAITING_ON_YOU_SKIP_HERDR"] = "1"
        os.environ["HERDR_PANE_ID"] = "w1:p5"
        os.environ["PYDANTIC_AI_NO_BANNER"] = "1"
        self.plugins: list[waiting_on_you.WaitingOnYouPlugin] = []

    def tearDown(self) -> None:
        for plugin in self.plugins:
            if plugin._watch_poller is not None:
                plugin._watch_poller.close()
        os.environ.clear()
        os.environ.update(self.old_env)
        self.tmpdir.cleanup()

    def _make_host(
        self,
        *,
        conversation_id: str = "pax-conv-1",
        interactive: bool = True,
        is_terminal: bool = True,
    ) -> tuple[PluginHost[None], list[tuple[str, list[BinaryContent]]]]:
        received: list[tuple[str, list[BinaryContent]]] = []

        def on_send(text: str, images: Sequence[BinaryContent]) -> None:
            received.append((text, list(images)))

        console = Console(force_terminal=is_terminal)
        transcript = Transcript(conversation_id=conversation_id)
        host = PluginHost(
            name="waiting_on_you",
            console=console,
            settings={},
            conversation=transcript,
            workspace=lambda: self.tmp,
            send_input=on_send if interactive else None,
            wake=(lambda: True) if interactive else None,
            can_wake=(lambda: True) if interactive else None,
        )
        return host, received

    def test_tools_status_segment_and_native_image_delivery(self) -> None:
        host, received = self._make_host()
        plugin = waiting_on_you.WaitingOnYouPlugin.from_host(host)

        if HAS_REAL_PAX:
            loaded = load_plugin(waiting_on_you.WaitingOnYouPlugin, host)
            self.assertEqual(
                loaded.tool_names(),
                ["waiting_on_you_add", "waiting_on_you_resolve", "waiting_on_you_list"],
            )

        caps = plugin.get_capabilities()
        self.assertEqual(len(caps), 1)
        toolset = caps[0].get_toolset()
        assert toolset is not None

        if HAS_REAL_PAX:
            add_fn = toolset.tools["waiting_on_you_add"].function
            list_fn = toolset.tools["waiting_on_you_list"].function
            resolve_fn = toolset.tools["waiting_on_you_resolve"].function
        else:
            add_fn = toolset.tools["waiting_on_you_add"]
            list_fn = toolset.tools["waiting_on_you_list"]
            resolve_fn = toolset.tools["waiting_on_you_resolve"]

        # Status segment is hidden when empty.
        segment = plugin.get_status_segments()[0]
        self.assertEqual(segment(), "")

        # Add an item through the agent tool.
        added_msg = add_fn(title="Confirm screenshot", options=["Looks good", "Fix layout"])
        self.assertIn("Added as ", added_msg)
        item_id = added_msg.split("Added as ")[1].split(".")[0]

        # Status segment displays open count, title, and shortcut (ASCII-only).
        seg_text = segment()
        self.assertIn("1 waiting on you", seg_text)
        self.assertIn("Confirm screenshot", seg_text)
        self.assertIn("prefix+y", seg_text)
        self.assertTrue(seg_text.isascii())

        # List shows the open item.
        self.assertIn(item_id, list_fn())

        # External answer (e.g. from herdr popup.py) with an attached image delivers via send_input + BinaryContent.
        img = self.tmp / "screenshot.png"
        img.write_bytes(b"\x89PNG\r\n\x1a\nfake-png-bytes")
        _, _, mode = store.answer_item(item_id, choice="Fix layout", note="see top bar", images=(str(img),))
        self.assertEqual(mode, "queued")

        plugin._sync_from_disk(force=True)
        self.assertEqual(len(received), 1)
        sent_text, sent_images = received[0]
        self.assertIn('The user picked "Fix layout"', sent_text)
        self.assertIn("Note: see top bar", sent_text)
        self.assertIn(f"Image: {img}", sent_text)
        self.assertEqual(len(sent_images), 1)
        self.assertEqual(sent_images[0].data, b"\x89PNG\r\n\x1a\nfake-png-bytes")
        self.assertEqual(segment(), "")

        # Resolve tool works on open items.
        added2 = add_fn(title="Temporary ask")
        item2_id = added2.split("Added as ")[1].split(".")[0]
        self.assertEqual(resolve_fn(id=item2_id), f"Removed {item2_id}.")
        self.assertEqual(segment(), "")

    def test_woy_command_list_answer_and_resolve(self) -> None:
        host, received = self._make_host()
        plugin = waiting_on_you.WaitingOnYouPlugin.from_host(host)
        cmd = plugin.get_commands()[0]
        self.assertEqual(cmd.name, "woy")
        self.assertTrue(cmd.during_turn)
        self.assertTrue(cmd.args_during_turn)

        self.assertEqual(cmd.handler([]), "Nothing waiting on you.")

        item = store.add_item(
            title="Pick environment",
            options=("staging", "prod"),
            pane_id="w1:p5",
            conversation_id="pax-conv-1",
        )
        listed = cmd.handler(["list"])
        self.assertIn(f"{store.created_line(item)} [{item.id}] Pick environment", listed)
        self.assertIn("staging, prod", listed)

        img = self.tmp / "env.png"
        img.write_bytes(b"\x89PNG\r\n\x1a\nenv")
        answered = asyncio.run(
            cmd.handler(["answer", item.id, "--choice", "staging", "--note", "looks safe", "--image", str(img)])
        )
        self.assertEqual(answered, f"Answered [{item.id}].")
        self.assertEqual(len(received), 1)
        self.assertIn('The user picked "staging"', received[0][0])
        self.assertEqual(len(received[0][1]), 1)

        item2 = store.add_item(title="Drop me", pane_id="w1:p5", conversation_id="pax-conv-1")
        self.assertEqual(cmd.handler(["resolve", item2.id]), f"Resolved [{item2.id}].")
        self.assertEqual(store.list_items(conversation_id="pax-conv-1"), [])

    def test_headless_omits_capabilities_and_subagent_excluded(self) -> None:
        headless_host, _ = self._make_host(interactive=False)
        headless_plugin = waiting_on_you.WaitingOnYouPlugin.from_host(headless_host)
        self.assertEqual(headless_plugin.get_capabilities(), ())

        host, _ = self._make_host(conversation_id="main-conv")
        plugin = waiting_on_you.WaitingOnYouPlugin.from_host(host)
        cap = plugin.get_capabilities()[0]

        async def _check() -> None:
            if HAS_REAL_PAX:
                main_ctx = RunContext(deps=None, model=TestModel(), usage=RunUsage(), conversation_id="main-conv")
                sub_ctx = RunContext(deps=None, model=TestModel(), usage=RunUsage(), conversation_id="sub-conv")
            else:
                main_ctx = RunContext(conversation_id="main-conv")
                sub_ctx = RunContext(conversation_id="sub-conv")
            main_cap = await cap.for_run(main_ctx)
            sub_cap = await cap.for_run(sub_ctx)
            self.assertIsNotNone(main_cap.get_toolset())
            self.assertIsNotNone(main_cap.get_instructions())
            self.assertIsNone(sub_cap.get_toolset())
            self.assertIsNone(sub_cap.get_instructions())

        asyncio.run(_check())

    def test_session_lifecycle_watcher_and_conversation_deletion(self) -> None:
        host, received = self._make_host(conversation_id="conv-watch")
        plugin = waiting_on_you.WaitingOnYouPlugin.from_host(host)

        async def _exercise() -> None:
            await plugin.on_session_start(SessionStart(agent=None))  # type: ignore[arg-type]
            try:
                item = store.add_item(
                    title="Background answer test",
                    pane_id="w1:p5",
                    conversation_id="conv-watch",
                )
                store.answer_item(item.id, note="all set")
                # Wait up to 2s for watcher to pick up the queued answer.
                for _ in range(40):
                    if received:
                        break
                    await asyncio.sleep(0.05)
                self.assertEqual(len(received), 1)
                self.assertIn("Note: all set", received[0][0])

                # Switching conversations records the new conversation on the pane.
                await plugin.on_conversation_changed(ConversationChanged(conversation_id="conv-next", title=None))
                orphan = store.add_item(
                    title="To be deleted",
                    pane_id="w1:p5",
                    conversation_id="conv-next",
                )
                await plugin.on_conversation_deleted(ConversationDeleted(conversation_id="conv-next"))
                self.assertEqual(store.list_items(conversation_id="conv-next"), [])
                self.assertIsNone(store.resolve_item(orphan.id))
            finally:
                await plugin.on_session_end(SessionEnd(reason="exit"))

        asyncio.run(_exercise())

    def _plugin(self, **host_kwargs: object) -> tuple[waiting_on_you.WaitingOnYouPlugin, list[tuple[str, list[BinaryContent]]]]:
        host, received = self._make_host(**host_kwargs)  # type: ignore[arg-type]
        plugin = waiting_on_you.WaitingOnYouPlugin.from_host(host)
        self.plugins.append(plugin)
        return plugin, received

    def _tool(self, plugin: waiting_on_you.WaitingOnYouPlugin, name: str) -> Callable[..., str]:
        toolset = plugin.get_capabilities()[0].get_toolset()
        assert toolset is not None
        tool = toolset.tools[name]
        return tool.function if HAS_REAL_PAX else tool

    def _wait_for(self, condition: Callable[[], bool], timeout: float = 10.0) -> None:
        deadline = time.monotonic() + timeout
        while not condition():
            if time.monotonic() > deadline:
                self.fail("condition not met in time")
            time.sleep(0.05)

    async def _enqueued_by_next_request(self, cap: object, conversation_id: str) -> list[str]:
        """What the capability adds to the next model request of a run in `conversation_id`."""

        class _Ctx:
            def __init__(self) -> None:
                self.conversation_id = conversation_id
                self.enqueued: list[str] = []

            def enqueue(self, *content: str) -> None:
                self.enqueued.extend(content)

        ctx = _Ctx()
        run_cap = await cap.for_run(ctx)  # type: ignore[attr-defined]
        marker = object()
        self.assertIs(await run_cap.before_model_request(ctx, marker), marker)
        return ctx.enqueued

    def _status_file(self, job: str, pid: int, exit_code: int | None) -> Path:
        """Write a status file the way the harness shell's job wrapper does."""
        path = self.tmp / ".pydantic-ai-harness" / "shell" / job / "status.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"pid": pid, "exit_code": exit_code}), encoding="utf-8")
        return path

    def _dead_pid(self) -> int:
        process = subprocess.Popen(["true"])
        process.wait()
        return process.pid

    def _poll(self, plugin: waiting_on_you.WaitingOnYouPlugin) -> None:
        assert plugin._watch_poller is not None
        plugin._watch_poller.poll()  # type: ignore[attr-defined]

    def test_markdown_flag_reaches_the_store(self) -> None:
        plugin, _received = self._plugin()
        add_fn = self._tool(plugin, "waiting_on_you_add")
        self.assertIn("Added as ", add_fn(title="Doc", detail="# Hi", markdown=True))
        self.assertIn("Added as ", add_fn(title="Plain", detail="run make"))
        by_title = {item.title: item.markdown for item in store.list_items(all_panes=True)}
        self.assertEqual(by_title, {"Doc": True, "Plain": False})

    def test_routed_add_and_a_routed_answer_goes_through_woy_relay(self) -> None:
        plugin, received = self._plugin()
        add_fn = self._tool(plugin, "waiting_on_you_add")
        self.assertIn("Not added", add_fn(title="X", route={"agent": "gates-mgr", "ref": "r"}))
        added = add_fn(title="Enqueue #42?", options=["yes", "no"], route={"agent": "gates-mgr", "ref": "enqueue #42?"})
        item_id = added.split("Added as ")[1].split(".")[0]

        log = self.tmp / "relay.log"
        relay = self.tmp / "bin" / "woy-relay"
        relay.parent.mkdir()
        relay.write_text(f'#!/usr/bin/env bash\nprintf "%s\\n" "$1" > "{log}"\n', encoding="utf-8")
        relay.chmod(0o755)
        os.environ["PATH"] = f"{relay.parent}:{os.environ.get('PATH', '')}"

        cmd = plugin.get_commands()[0]
        self.assertEqual(asyncio.run(cmd.handler(["answer", item_id, "--choice", "yes"])), f"Answered [{item_id}].")
        self.assertEqual(received, [])
        payload = json.loads(bytes.fromhex(log.read_text(encoding="utf-8").strip()))
        self.assertEqual((payload["agent"], payload["choice"], payload["pane"]), ("gates-mgr", "yes", "w1:p5"))
        self.assertEqual(
            [n.text for n in store.drain_notices(conversation_id="pax-conv-1")],
            [f'The user picked "yes" on the "Waiting on you" pane: Enqueue #42? [{item_id}]; '
             "woy-relay delivered it to gates-mgr"],
        )

    def test_watch_clears_item_and_the_notice_rides_the_next_request(self) -> None:
        plugin, received = self._plugin()
        add_fn = self._tool(plugin, "waiting_on_you_add")
        status = self._status_file("merge", os.getpid(), None)
        for bad in (
            {"watch": "gh pr checks 42 --watch"},
            {"watch": str(self.tmp / "missing" / "status.json")},
            {"watch": str(status), "dismiss_on": [300]},
            {"dismiss_on": [0]},
        ):
            self.assertIn("Not added", add_fn(title="X", **bad), bad)

        added = add_fn(title="Merge PR", watch=str(status), dismiss_on=[0])
        self.assertIn("watching its command", added)
        item_id = added.split("Added as ")[1].split(",")[0]
        self._poll(plugin)
        self.assertEqual([i.id for i in store.list_items(conversation_id="pax-conv-1")], [item_id])

        status.write_text(json.dumps({"pid": os.getpid(), "exit_code": 0}), encoding="utf-8")
        self._poll(plugin)
        self.assertEqual(store.list_items(conversation_id="pax-conv-1"), [])

        # Nothing goes through send_input, which would start a turn.
        plugin._sync_from_disk(force=True)
        self.assertEqual(received, [])
        cap = plugin.get_capabilities()[0]
        notice = f'Watch exited with code 0; the item left the "Waiting on you" pane: Merge PR [{item_id}]'
        if HAS_REAL_PAX:

            async def _run() -> list[str]:
                # Pax's loader wraps each plugin capability (PluginGuard is a WrapperCapability).
                agent = Agent(TestModel(call_tools=[]), capabilities=[WrapperCapability(cap)])
                result = await agent.run("next prompt", conversation_id="pax-conv-1")
                return [
                    part.content
                    for message in result.all_messages()
                    if isinstance(message, ModelRequest)
                    for part in message.parts
                    if isinstance(part, UserPromptPart) and isinstance(part.content, str)
                ]

            self.assertIn(notice, asyncio.run(_run()))
        else:
            self.assertEqual(asyncio.run(self._enqueued_by_next_request(cap, "pax-conv-1")), [notice])
        self.assertEqual(asyncio.run(self._enqueued_by_next_request(cap, "pax-conv-1")), [])

    @unittest.skipUnless(HAS_REAL_PAX, "needs the harness shell")
    def test_watch_binds_to_a_real_background_shell_command(self) -> None:
        def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            if any(isinstance(part, ToolReturnPart) for part in messages[-1].parts):
                return ModelResponse(parts=[TextPart("started")])
            return ModelResponse(parts=[ToolCallPart("shell", {"command": "sleep 0.5; exit 3", "mode": "background"})])

        async def _start() -> str:
            agent = Agent(FunctionModel(model), capabilities=[LocalWorkspace(self.tmp), Shell(tools=["shell"])])
            result = await agent.run("start it")
            returned = next(
                part.content
                for message in result.all_messages()
                for part in getattr(message, "parts", [])
                if isinstance(part, ToolReturnPart)
            )
            return next(line[len("Status: ") :] for line in str(returned).splitlines() if line.startswith("Status: "))

        status_path = asyncio.run(_start())
        plugin, _ = self._plugin()
        added = self._tool(plugin, "waiting_on_you_add")(title="Checks", watch=status_path, dismiss_on=[0])
        item_id = added.split("Added as ")[1].split(",")[0]
        self._wait_for(
            lambda: [(i.id, i.watch_state, i.watch_exit_code) for i in store.list_items(conversation_id="pax-conv-1")]
            == [(item_id, "exited", 3)]
        )

    def test_sub_agent_requests_leave_notices_for_the_main_conversation(self) -> None:
        plugin, _ = self._plugin()
        item = store.add_item(title="Dismissed", pane_id="w1:p5", conversation_id="pax-conv-1")
        store.dismiss_item(item.id)
        cap = plugin.get_capabilities()[0]
        self.assertEqual(asyncio.run(self._enqueued_by_next_request(cap, "sub-conv")), [])
        self.assertEqual(
            asyncio.run(self._enqueued_by_next_request(cap, "pax-conv-1")),
            [f'The user dismissed without answering on the "Waiting on you" pane: Dismissed [{item.id}]'],
        )

    def test_unlisted_exit_stays_killed_or_session_end_stops(self) -> None:
        plugin, _ = self._plugin()
        add_fn = self._tool(plugin, "waiting_on_you_add")
        cmd = plugin.get_commands()[0]

        def add(title: str, status: Path, **kwargs: object) -> str:
            return add_fn(title=title, watch=str(status), **kwargs).split("Added as ")[1].split(",")[0]

        exited = add("Approve passkey", self._status_file("a", os.getpid(), 3), dismiss_on=[0, 2])
        killed = add("Killed job", self._status_file("b", self._dead_pid(), None))
        terminated = add("Terminated job", self._status_file("c", os.getpid(), 143))
        running = add("Long job", self._status_file("d", os.getpid(), None))
        self.assertIn("clears itself when its watch ends", cmd.handler(["list"]))
        self._poll(plugin)
        self.assertIn("watch exited 3", cmd.handler(["list"]))

        asyncio.run(plugin.on_session_end(SessionEnd(reason="exit")))
        states = {i.id: i.watch_state for i in store.list_items(conversation_id="pax-conv-1")}
        self.assertEqual(
            states, {exited: "exited", killed: "stopped", terminated: "stopped", running: "stopped"}
        )
        self.assertIn("watch stopped", cmd.handler(["list"]))

    def test_multi_select_add_route_rejection_and_woy_answer(self) -> None:
        plugin, received = self._plugin()
        add_fn = self._tool(plugin, "waiting_on_you_add")
        cmd = plugin.get_commands()[0]

        rejected = add_fn(
            title="Pick regions",
            options=["fsn1", "hel1"],
            multi_select=True,
            route={"agent": "ops", "ref": "pick regions"},
        )
        self.assertIn("Not added:", rejected)
        self.assertIn("multiSelect", rejected)

        added = add_fn(title="Pick regions", options=["fsn1", "hel1", "nbg1"], multi_select=True)
        item_id = added.split("Added as ")[1].split(".")[0]
        self.assertIn("options (multi): fsn1, hel1, nbg1", cmd.handler(["list"]))

        ans = asyncio.run(
            cmd.handler(["answer", item_id, "--choice", "fsn1", "--choice", "nbg1", "--note", "EU"])
        )
        self.assertIn(f"Answered [{item_id}]", ans)
        self.assertEqual(len(received), 1)
        self.assertEqual(
            received[0][0],
            f'The user picked "fsn1", "nbg1" on the "Waiting on you" pane: Pick regions [{item_id}]\nNote: EU',
        )

    def test_list_all_duplicate_detection_and_scoped_resolve(self) -> None:
        peer = store.add_item(
            title="Approve scro PR #88",
            detail="https://github.com/dsfaccini/scro/pull/88",
            pane_id="w2:p9",
            conversation_id="peer-conv-1",
            use_environment=False,
        )
        plugin, _ = self._plugin(conversation_id="pax-conv-1")
        add_fn = self._tool(plugin, "waiting_on_you_add")
        list_fn = self._tool(plugin, "waiting_on_you_list")
        resolve_fn = self._tool(plugin, "waiting_on_you_resolve")
        cmd = plugin.get_commands()[0]

        # Default list stays scoped to this session.
        self.assertEqual(list_fn(), "Nothing waiting on you.")
        self.assertEqual(list_fn(all=False), "Nothing waiting on you.")

        # all=True returns peer items with owner metadata.
        all_out = list_fn(all=True)
        self.assertIn(peer.id, all_out)
        self.assertIn("pane: w2:p9", all_out)
        self.assertIn("session: peer-conv-1", all_out)
        self.assertIn(peer.id, cmd.handler(["list", "--all"]))

        # Duplicate add is rejected with structured warning; distinct add and allow_duplicate=True succeed.
        dup = add_fn(title="Merge PR #88")
        self.assertIn("Not added: possible duplicate", dup)
        self.assertIn(peer.id, dup)
        self.assertIn("allow_duplicate=True", dup)

        distinct = add_fn(title="Merge PR #89")
        self.assertIn("Added as ", distinct)

        override = add_fn(title="Merge PR #88", allow_duplicate=True)
        self.assertIn("Added as ", override)

        # Resolve refuses peer item and keeps it open.
        denied = resolve_fn(id=peer.id)
        self.assertIn("belongs to another session", denied)
        self.assertEqual(len(store.list_items(conversation_id="peer-conv-1")), 1)

if __name__ == "__main__":
    unittest.main()
