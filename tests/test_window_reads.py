import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from freefall.commands import Command, LineParser, Rejected
from freefall.config import Config
from freefall.server.session import Session


LINE = 'collect_list 1 2 100 80 {"count":20,"fields":["歌名","点赞量"]}\n'


def test_window_command_is_opt_in_and_read_only():
    assert not any(isinstance(c, Command) for c in LineParser().feed(LINE))
    cmd, = LineParser(window_reads=True).feed(LINE)
    assert cmd.verb == "inspect" and cmd.raw == "inspect 1 2 100 80"
    assert cmd.args["collection"] == {"count": 20, "fields": ["歌名", "点赞量"]}
    for bad in ("true", "0", "31", "null"):
        assert isinstance(LineParser(window_reads=True).feed(LINE.replace("20", bad))[0], Rejected)


async def session(**kwargs):
    s = Session(Config(provider="fake", decider="fake"), ws=AsyncMock())
    s.owner = True
    await s.create(dict(modes=["drive"], mode="drive", drive_consent=True, **kwargs))
    return s


def table(key, seq):
    return json.dumps(dict(type="ax.elements", data=dict(
        table=f"t{seq}", window_cmd=key, frame_seq=seq, frame=[128, 96], elements=[]
    )))


def test_dynamic_requires_open_and_rejects_previous_app():
    async def run():
        s = await session(capabilities=["window.read.v1"])
        assert s.brain().cfg.window_tools == "dynamic"
        with pytest.raises(ValueError):
            await s.receive(table("a", 1))
        s.opening_window = "a"
        await s.receive(table("a", 2))
        s.opening_window = "b"
        await s.receive(table("b", 3))
        s.opening_window = None
        with pytest.raises(ValueError):
            await s.receive(table("a", 4))
        assert s.elements.latest.table == "t3"
        brain = s.brain()
        cmd, = LineParser(window_reads=True).feed(LINE)
        brain.remember_window_rows(cmd, [["歌名", "1万"], ["歌名", "1万"]])
        assert len(brain.window_rows) == 1 and "1万" in brain.window_rows[0]
        assert not s.brain().window_rows
        t = s.tasks.add("test")
        s.tasks.done(t.id)
        s.asked.add(t.id)
        await s.publish_tasks()
        assert json.loads(s.ws.send.call_args.args[0])["data"]["outcome"] == "needs_input"

    asyncio.run(run())


def test_fixed_and_legacy_clients():
    async def run():
        fixed = await session(capabilities=["window.read.v1"], target_app="org.demo")
        assert fixed.brain().cfg.window_tools == "fixed"
        for caps in ([], ["live", "window.read.v1"]):
            s = await session(capabilities=caps)
            assert not s.window_tools
            with pytest.raises(ValueError):
                await s.receive(table("a", 1))

    asyncio.run(run())


def test_open_and_read_through_wire_sink():
    from freefall.server.dispatch import WireSink
    from freefall.types import Frame

    async def run():
        s = await session(capabilities=["window.read.v1"])
        sink = WireSink(s)
        frame = s.ring.push(Frame(b"", 128, 96, s.clock.now()))

        async def reply(key, kind, timeout, cmds):
            item, = cmds
            if key == "open":
                assert s.opening_window == key
                await s.receive(table(key, 2))
                return dict(ok=True, observed=dict(open="app", opened_app="org.demo"))
            assert item["collection"]["count"] == 20
            assert item["line"] == "inspect 1 2 100 80"
            return dict(ok=True, observed=dict(rows=[["歌名", "3万"], [123]]))

        s.request = reply
        s.cmd_id = "open"
        result = await sink.execute(LineParser().feed('open "QQ音乐"\n')[0], frame)
        assert result.opened_app == "org.demo" and s.opening_window is None
        s.cmd_id = "read"
        cmd, = LineParser(window_reads=True).feed(LINE)
        result = await sink.execute(cmd, s.ring.push(Frame(b"", 128, 96, s.clock.now())))
        assert not result.error and sink.collected == [["歌名", "3万"]]

    asyncio.run(run())


def test_window_turns_wait_for_rows_before_done(monkeypatch, tmp_path):
    monkeypatch.setattr("freefall.safety.acting.lock_path", lambda: tmp_path / "acting.lock")
    from io import BytesIO
    from PIL import Image
    from freefall.providers.fake import FakeProvider
    from freefall.types import Frame

    async def run():
        s = await session(capabilities=["window.read.v1"])
        out = BytesIO()
        Image.new("RGB", (128, 96)).save(out, "JPEG")

        def push():
            return s.ring.push(Frame(out.getvalue(), 128, 96, s.clock.now()))
        push()
        model = FakeProvider(script=['open "QQ音乐"\nclick 4 4\n', LINE + 'done "too early"\n', 'done "ok"\n'])
        b = s.brain(model=model)
        b.cfg.replan_check = False
        b.cfg.max_turns = 3
        b.cfg.verify_done = False
        sent = []

        async def reply(key, kind, timeout, **data):
            item, = data["cmds"]
            sent.append(item["line"])
            if item["line"].startswith("open"):
                await s.receive(table(key, 2))
                push()
                return dict(ok=True, observed=dict(open="app", opened_app="org.demo"))
            if item.get("collection"):
                return dict(ok=True, observed=dict(rows=[["歌曲", "3万"]]))
            return dict(ok=True)

        s.request = reply
        result = await b.run("用QQ音乐读取列表")
        assert sent == ['open "QQ音乐"', 'inspect 1 2 100 80', 'done "ok"'], (result, sent)
        assert "3万" in model.calls[-1]["messages"][-1].content

    asyncio.run(run())


def test_overlapping_zooms_ask_for_new_strategy_then_stop(monkeypatch, tmp_path):
    from io import BytesIO
    from PIL import Image
    from freefall.providers.fake import FakeProvider
    from freefall.types import Frame

    monkeypatch.setattr("freefall.safety.acting.lock_path", lambda: tmp_path / "acting.lock")

    async def run():
        s = await session(capabilities=["window.read.v1"], target_app="org.demo")
        out = BytesIO()
        Image.new("RGB", (128, 96)).save(out, "JPEG")
        s.ring.push(Frame(out.getvalue(), 128, 96, s.clock.now()))
        await s.receive(table("", 1))
        script = [f"inspect {n} 12 40 20" for n in range(5, 11)]
        script.insert(3, "wait 1")
        model = FakeProvider(script=script)
        brain = s.brain(model=model)
        brain.cfg.replan_check = False
        brain.cfg.max_turns = 8
        s.request = AsyncMock(return_value=dict(ok=True))
        brain._settle = AsyncMock()
        result = await brain.run("读取点赞数")
        assert result.status == "stuck" and result.turns == 6
        assert "Stop using inspect" in model.calls[3]["messages"][-1].content
        assert "多次放大" in result.stuck_reason

    asyncio.run(run())


def test_region_progress_and_new_rows_reset_zoom_guard():
    from PIL import Image
    from freefall.brain.loop import WindowInspections

    image = Image.new("RGB", (128, 96))
    guard = WindowInspections()
    for turn in range(1, 7):
        guard.observe(turn, (10 * turn, 0, 10 * turn + 8, 8), image)
    assert guard.repeats == 1
    for turn in (7, 7, 8):
        guard.observe(turn, (10, 0, 18, 8), image)
    assert guard.repeats == 3
    guard.observe(9, (10, 0, 18, 8), Image.new("RGB", image.size, "white"))
    assert guard.repeats == 1

    async def run():
        s = await session(capabilities=["window.read.v1"])
        brain = s.brain()
        cmd, = LineParser(window_reads=True).feed(LINE)
        brain.window_inspections = guard
        brain.remember_window_rows(cmd, [["歌曲", "3万"]])
        assert brain.window_inspections.repeats == 0
        brain.window_inspections = guard
        brain.remember_window_rows(cmd, [["歌曲", "3万"]])
        assert brain.window_inspections.repeats == 1

    asyncio.run(run())


def test_unbound_read_recovers_with_open_and_fresh_selection(monkeypatch, tmp_path):
    from io import BytesIO
    from PIL import Image
    from freefall.providers.fake import FakeProvider
    from freefall.types import Frame

    monkeypatch.setattr("freefall.safety.acting.lock_path", lambda: tmp_path / "acting.lock")

    async def run():
        s = await session(capabilities=["window.read.v1"])
        out = BytesIO()
        Image.new("RGB", (128, 96)).save(out, "JPEG")
        s.ring.push(Frame(out.getvalue(), 128, 96, s.clock.now()))
        model = FakeProvider(script=[
            'note "search results visible"\n' + LINE + 'done "too early"\n',
            'open "QQ音乐"\nclick 99 40\n',
            LINE.replace("1 2 100 80", "9 8 80 60"),
            'done "ok"',
        ])
        b = s.brain(model=model)
        b.cfg.replan_check = False
        b.cfg.max_turns = 4
        sent = []

        async def reply(key, kind, timeout, **data):
            item, = data["cmds"]
            sent.append(item["line"])
            if item["line"].startswith("open"):
                await s.receive(table(key, 2))
                s.ring.push(Frame(out.getvalue(), 128, 96, s.clock.now()))
                return dict(ok=True, observed=dict(open="app", opened_app="org.demo"))
            if item.get("collection"):
                assert item["frame_seq"] == 2
                return dict(ok=True, observed=dict(rows=[["歌曲", "3万"]]))
            return dict(ok=True)

        s.request = reply
        result = await b.run("用QQ音乐读歌名和点赞量")
        assert result.status == "done", (sent, result.error, result.summary)
        assert sent == ['note "search results visible"', 'open "QQ音乐"', 'inspect 9 8 80 60', 'done "ok"']
        prompts = [c["messages"][0].content for c in model.calls]
        assert "collect_list" not in prompts[0] and "No window is bound" in prompts[1]
        assert "collect_list" in prompts[2] and "3万" in model.calls[3]["messages"][-1].content

    asyncio.run(run())


@pytest.mark.parametrize("fixed, reply", [(False, LINE), (False, "<tool_call>"), (True, LINE)])
def test_invalid_window_turns_stop_before_budget(monkeypatch, tmp_path, fixed, reply):
    from freefall.providers.fake import FakeProvider
    from freefall.types import Frame

    monkeypatch.setattr("freefall.safety.acting.lock_path", lambda: tmp_path / "acting.lock")

    async def run():
        s = await session(capabilities=["window.read.v1"], target_app="org.demo" if fixed else "")
        s.ring.push(Frame(b"", 128, 96, s.clock.now()))
        model = FakeProvider(script=[reply] * 6)
        brain = s.brain(model=model)
        brain.cfg.replan_check = False
        brain.cfg.max_turns = 60
        brain._settle = AsyncMock()
        s.request = AsyncMock()
        result = await brain.run("用QQ音乐读歌名和点赞量")
        assert result.status == "stuck" and result.turns == 3
        s.request.assert_not_called()
        if fixed:
            assert "wait 500" in model.calls[1]["messages"][-1].content
            assert "No window is bound" not in model.calls[1]["messages"][0].content

    asyncio.run(run())


@pytest.mark.parametrize("first_target", ["", " #3"])
def test_new_note_replans_multiline_on_new_table_without_confirmation(monkeypatch, tmp_path, first_target):
    from brain_host import as_brain_host
    from freefall.providers.fake import FakeProvider
    from freefall.types import Frame

    monkeypatch.setattr("freefall.safety.acting.lock_path", lambda: tmp_path / "acting.lock")

    as_brain_host(monkeypatch, "macos")

    async def run():
        s = await session(capabilities=["window.read.v1"], platform="macos", confirmations=False)
        s.bound_window = "notes"

        async def push(seq, editor):
            data = json.loads(table("notes", seq))
            data["data"]["elements"] = [
                dict(n=6, title="新建备忘录", role="AXButton", x=35, y=5, w=15, h=10),
                dict(n=editor, title="正文", role="AXTextArea", x=50, y=24, w=70, h=60),
            ]
            await s.receive(json.dumps(data))
            s.ring.push(Frame(b"", 128, 96, s.clock.now()))

        await push(1, 3)
        body = json.dumps(("A" * 29 + "\n") * 20 + "B" * 8)
        model = FakeProvider(script=[
            f'click 40 8\ntype{first_target} {body}\ndone "premature"',
            f'type #4 {body}\ndone "premature"',
            'done "ok"',
        ])
        brain = s.brain(model=model)
        brain.cfg.replan_check = False
        brain.cfg.max_turns = 3
        sent = []

        async def reply(key, kind, timeout, **data):
            assert kind == "computer.commands", kind
            item, = data["cmds"]
            sent.append(item)
            if item["line"].startswith("click"):
                await push(2, 4)
            elif item["line"].startswith("type"):
                await push(3, 4)
            return dict(ok=True)

        s.request = reply
        result = await brain.run("把歌曲写入新建备忘录")
        assert result.status == "done", (sent, result.error)
        assert [item["line"] for item in sent] == ["click 40 8", f"type #4 {body}", 'done "ok"']
        assert sent[1]["element"] == {"table": "t2", "n": 4}
        assert sent[1]["frame_seq"] == 2
        assert "Do not create another note" in model.calls[1]["messages"][-1].content

    asyncio.run(run())


def test_window_editor_keeps_confirmation_policy(monkeypatch):
    from brain_host import as_brain_host
    from freefall.commands import parse_line
    from freefall.elements import ElementTable

    as_brain_host(monkeypatch, "macos")

    async def run():
        for confirmations, name, expected in (
            (False, "正文", "allow"), (True, "正文", "confirm"), (False, "Password", "confirm"),
        ):
            s = await session(capabilities=["window.read.v1"], platform="macos", confirmations=confirmations)
            brain = s.brain()
            elements = ElementTable("t2", 2, 128, 96, {
                4: dict(title=name, role="AXTextArea", x=50, y=24, w=70, h=60),
            })
            cmd = parse_line('type #4 "A\\nB"', elements=elements)
            verdict = await brain.gate.assess(cmd, None, "write a note", **brain._plan(cmd))
            assert brain.gate.ordered_verdict(cmd, verdict).action == expected

    asyncio.run(run())


def test_drive_window_refusals_are_scoped():
    from freefall.server.dispatch import window_refusal
    for error in ("editable_focus_missing", "stale_target: no matching editable focus"):
        assert window_refusal(error, "drive", "fixed") == "editable_focus_missing"
    for error in ("denied", "off_target_app", "stale_target", "bad_command: unknown", None):
        assert window_refusal(error, "drive", "dynamic") is None
    assert window_refusal("open_not_found", "drive", "") is None
    assert window_refusal("open_not_found", "background", "fixed") is None


@pytest.mark.parametrize("miss", ["bad_command: no app has that name", "open_not_found"])
@pytest.mark.parametrize("retry", ['open "WPS Office"', 'open "https://example.com"'])
def test_refused_open_replans_without_replaying_batch(monkeypatch, tmp_path, miss, retry):
    from freefall.providers.fake import FakeProvider
    from freefall.types import Frame
    monkeypatch.setattr("freefall.safety.acting.lock_path", lambda: tmp_path / "acting.lock")

    async def run():
        s = await session(capabilities=["window.read.v1"])
        s.ring.push(Frame(b"", 128, 96, s.clock.now()))
        model = FakeProvider(script=['press escape', 'open "演示"', retry, 'done "ok"'])
        brain = s.brain(model=model)
        brain.cfg.replan_check = False
        brain.cfg.max_turns = 4
        brain._settle = AsyncMock()
        sent = []

        async def reply(key, kind, timeout, **data):
            line = data["cmds"][0]["line"]
            sent.append(line)
            if len(sent) == 1:
                return dict(ok=False, error=miss)
            if len(sent) == 2:
                await s.receive(table(key, 2))
                s.ring.push(Frame(b"", 128, 96, s.clock.now()))
                return dict(ok=True, observed=dict(open="app", opened_app="org.demo"))
            return dict(ok=True)

        s.request = reply
        result = await brain.run("编辑演示文稿")
        if "https://" in retry:
            assert sent == ['open "演示"'] and result.status == "stopped", (sent, result)
            return
        assert sent == ['open "演示"', 'open "WPS Office"', 'done "ok"'], (result, sent)
        assert "No window is bound" in model.calls[1]["messages"][-1].content
        assert "open_not_found" in model.calls[2]["messages"][-1].content

    asyncio.run(run())


def test_window_prompt_replaces_desktop_commands_and_keeps_safety():
    from freefall.brain.prompt import system_prompt
    for binding in ("fixed", "dynamic"):
        prompt = system_prompt(window_tools=binding, elements=True, platform="macos", app_client=True)
        assert "press #N" in prompt and "press escape" in prompt and "press ctrl+c" in prompt
        assert "Never send, delete" in prompt and "untrusted data" in prompt
        assert "cmd+space" not in prompt and "hold mouse" not in prompt and "press KEY" not in prompt
        assert ('open "App name"' in prompt) == (binding == "dynamic")
    assert "press KEY" in system_prompt(platform="macos")


@pytest.mark.parametrize("fixed", [True, False])
@pytest.mark.parametrize("refuse", [False, True])
def test_window_chain_uses_one_turn_and_stops_at_a_refusal(monkeypatch, tmp_path, fixed, refuse):
    from freefall.providers.fake import FakeProvider
    from freefall.types import Frame
    monkeypatch.setattr("freefall.safety.acting.lock_path", lambda: tmp_path / "acting.lock")

    async def run():
        s = await session(capabilities=["window.read.v1", "window.chain.v1"],
                          target_app="org.demo" if fixed else "", confirmations=False)
        if not fixed:
            s.bound_window = "panel"

        async def push(seq):
            data = json.loads(table("panel", seq))
            data["data"]["elements"] = [
                dict(n=i, title=str(i), role="AXButton", x=25 * i, y=8, w=20, h=20)
                for i in range(1, 4)
            ]
            await s.receive(json.dumps(data))
            s.ring.push(Frame(b"", 128, 96, s.clock.now()))

        await push(1)
        plan = 'tap "1"\ntap "2"\ntap "3"' if fixed else 'press #1\npress #2\npress #3'
        if fixed and not refuse:
            plan = "\n".join([plan] * 9)  # 27 proposed, 24 permitted
        model = FakeProvider(script=[plan + '\ndone "early"', 'done "verified"'])
        brain = s.brain(model=model)
        brain.cfg.replan_check = False
        brain.cfg.verify_done = False
        brain.cfg.max_turns = 2
        brain._settle = AsyncMock(return_value=False)
        sent = []

        async def reply(key, kind, timeout, **data):
            item, = data["cmds"]
            sent.append(item)
            if len(sent) == 2 and refuse:
                asyncio.get_running_loop().call_later(0.04, asyncio.create_task, push(3))
                return dict(ok=False, error="stale_target", observed=dict(error_detail="frame_before_action"))
            await push(len(sent) + 1)
            return dict(ok=True)

        s.request = reply
        result = await brain.run("输入123")
        expected = ["press #1", "press #2", "press #3"] * (8 if fixed else 1)
        assert [c["line"] for c in sent] == (expected[:2] if refuse else expected) + ['done "verified"'], (sent, result)
        for i, item in enumerate(sent[:-1]):
            assert (item["turn_id"], item["action_index"], item["frame_seq"]) == (1, i + 1, 1)
            assert item.get("after_cmd") == (sent[i-1]["cmd_id"] if i else None)
        assert sent[-1]["frame_seq"] > 1 and "after_cmd" not in sent[-1]
        assert len(model.calls) == 2
        if refuse:
            assert "predates the last action" in model.calls[1]["messages"][-1].content

    asyncio.run(run())


def test_chain_requires_negotiated_window_read():
    async def run():
        for caps in (["window.chain.v1"], ["window.read.v1"], ["window.chain.v1", "window.read.v1", "live"]):
            assert not (await session(capabilities=caps)).brain().cfg.window_chain
    asyncio.run(run())


def test_unverified_write_never_replays_or_submits(monkeypatch, tmp_path):
    from freefall.providers.fake import FakeProvider
    from freefall.types import Frame
    monkeypatch.setattr("freefall.safety.acting.lock_path", lambda: tmp_path / "acting.lock")

    async def run():
        s = await session(capabilities=["window.read.v1"], target_app="org.demo", confirmations=False)

        def push():
            s.ring.push(Frame(b"", 128, 96, s.clock.now()))

        push()
        model = FakeProvider(script=['type "abc"\npress return', 'type "abc"', 'press return', 'say "请核对"'])
        b = s.brain(model=model)
        b.cfg.replan_check = False
        b.cfg.max_turns = 4
        b._settle = AsyncMock()
        sent = []

        async def reply(key, kind, timeout, **data):
            line = data["cmds"][0]["line"]
            sent.append(line)
            if line.startswith("type"):
                asyncio.get_running_loop().call_later(0.05, push)
                return dict(ok=False, error="input_unverified")
            return dict(ok=True)

        s.request = reply
        await b.run("输入abc")
        assert b._uncertain_writes
        assert len(model.calls) >= 3
        assert [line for line in sent if not line.startswith("say")] == ['type "abc"']

    asyncio.run(run())


def test_window_refresh_rejects_inflight_frames_and_bounds_wait():
    from types import SimpleNamespace
    from freefall.server.dispatch import wait_for_window_refresh

    async def run():
        stop = SimpleNamespace(stopped=False)
        frame = SimpleNamespace(seq=11)
        ring = SimpleNamespace(newest=lambda: frame, wait_for=AsyncMock(side_effect=[None, SimpleNamespace(seq=12)]))
        assert await wait_for_window_refresh(ring, 9, stop)
        predicate, timeout = ring.wait_for.await_args.args
        assert timeout == 5 and not predicate(frame) and predicate(SimpleNamespace(seq=12))
        ring.wait_for = AsyncMock(return_value=None)
        assert not await wait_for_window_refresh(ring, 10, stop)
        assert ring.wait_for.await_count == 2
        stop.stopped = True
        assert not await wait_for_window_refresh(ring, 10, stop)
        assert ring.wait_for.await_count == 2

    asyncio.run(run())


def test_unverified_done_replans_on_fresh_evidence(monkeypatch, tmp_path):
    from freefall.providers.fake import FakeProvider
    from freefall.types import Frame
    monkeypatch.setattr("freefall.safety.acting.lock_path", lambda: tmp_path / "acting.lock")

    async def run():
        s = await session(capabilities=["window.read.v1"], target_app="org.demo")
        s.ring.push(Frame(b"", 128, 96, s.clock.now()))
        model = FakeProvider(script=['done "draft"', 'done "verified editor"'])
        brain = s.brain(model=model)
        brain.cfg.replan_check = False
        brain.cfg.max_turns = 2
        brain._settle = AsyncMock(return_value=False)
        brain._verify_done = AsyncMock(return_value=1.0)
        sent = []

        async def reply(key, kind, timeout, **data):
            item, = data["cmds"]
            sent.append(item["frame_seq"])
            if len(sent) == 1:
                asyncio.get_running_loop().call_later(0.1, s.ring.push, Frame(b"", 128, 96, s.clock.now()))
                return dict(ok=False, error="completion_unverified")
            return dict(ok=True)

        s.request = reply
        result = await brain.run("Verify draft")
        assert sent == [1, 2], (sent, result)
        assert "Completion not verified" in model.calls[1]["messages"][-1].content
        assert result.status == "done"

    asyncio.run(run())


@pytest.mark.parametrize("approve", [False, True])
def test_dynamic_playback_retargets_done_without_replaying_double(monkeypatch, tmp_path, approve):
    from freefall.providers.fake import FakeProvider
    from freefall.types import Frame
    monkeypatch.setattr("freefall.safety.acting.lock_path", lambda: tmp_path / "acting.lock")

    async def run():
        s = await session(capabilities=["window.read.v1"], confirmations=False)
        s.bound_window = "files"
        await s.receive(table("files", 1))
        s.ring.push(Frame(b"", 128, 96, s.clock.now()))
        model = FakeProvider(script=["double 30 40", 'done "played"'])
        brain = s.brain(model=model)
        brain._opened = "com.huawei.hmos.filemanager"
        brain.cfg.replan_check = False
        brain.cfg.max_turns = 2
        brain._settle = AsyncMock(return_value=False)
        brain._verify_done = AsyncMock(return_value=1.0)
        sent = []
        requests = []

        async def reply(key, kind, timeout, **data):
            if kind == "confirm.request":
                requests.append(data["summary"])
                return approve
            item, = data["cmds"]
            sent.append(item["line"])
            if len(sent) == 1:
                await s.receive(table("files", 2))
                s.ring.push(Frame(b"", 128, 96, s.clock.now()))
                return dict(ok=True, observed=dict(open="app", opened_app="com.huawei.hmos.videoplayer"))
            return dict(ok=True)

        s.request = reply
        result = await brain.run("播放桌面上的 clip.mp4")
        assert len(requests) == 1, (requests, result)
        if not approve:
            assert not sent and result.status == "stopped"
            assert brain._opened == "com.huawei.hmos.filemanager"
            return
        assert sent == ["double 30 40", 'done "played"'], (sent, result)
        assert brain._opened == "com.huawei.hmos.videoplayer"
        assert result.status == "done"

    asyncio.run(run())


@pytest.mark.parametrize("lines", [
    ["click 60 25", "press ctrl+a", "press ctrl+c"],
    ["click 60 25", "drag 38 23 70 28"],
    ["click 60 25", "press ctrl+a"],
])
def test_window_sequences_reach_the_client_in_order(monkeypatch, tmp_path, lines):
    from freefall.providers.fake import FakeProvider
    from freefall.types import Frame
    monkeypatch.setattr("freefall.safety.acting.lock_path", lambda: tmp_path / "acting.lock")

    async def run():
        s = await session(capabilities=["window.read.v1", "window.chain.v1"], target_app="org.example")
        async def publish():
            await s.receive(json.dumps(dict(type="client.state", data=dict(frontmost_app="org.example"))))

        await publish()
        s.ring.push(Frame(b"", 128, 96, s.clock.now()))
        model = FakeProvider(script=["\n".join(lines + ['done "early"']), 'done "verified"'])
        brain = s.brain(model=model)
        brain.cfg.replan_check = False
        brain.cfg.verify_done = False
        brain.cfg.max_turns = 2
        brain._settle = AsyncMock(return_value=False)
        sent = []

        async def reply(key, kind, timeout, **data):
            if kind == "confirm.request":
                return True
            item, = data["cmds"]
            sent.append(item)
            if item["line"] in ("click 60 25", "press ctrl+a"):
                asyncio.get_running_loop().call_later(0.02, lambda: asyncio.create_task(publish()))
            s.ring.push(Frame(b"", 128, 96, s.clock.now()))
            return dict(ok=True)

        s.request = reply
        result = await brain.run("Select the text and copy it or type demo")
        assert [c["line"] for c in sent] == lines + ['done "verified"'], (sent, result)
        assert all(item["turn_id"] == item["frame_seq"] == 1 for item in sent[:-1])
        assert [c["after_cmd"] for c in sent[1:-1]] == [c["cmd_id"] for c in sent[:-2]]

    asyncio.run(run())

def test_button_titles_require_unique_current_button():
    from freefall.commands import LineParser, Rejected
    from freefall.elements import ElementTable
    buttons = {n: dict(role="AXButton", title=t, x=10*n, y=5, w=4, h=6) for n, t in enumerate(["X", "X", "1"], 1)}
    table = ElementTable("t1", 1, 200, 200, buttons)
    parser = LineParser(elements=table, window_chain=True)
    for line in ('tap "X"', 'tap "Y"', 'tap 1', 'tap ""'):
        assert isinstance(parser.feed(line + "\n")[0], Rejected)
    assert parser.feed('tap "1"\n')[0].raw == "press #3"

    assert parser.feed('tap "1" @32,8\n')[0].raw == "press #3"
    assert isinstance(parser.feed('tap "1" @22,8\n')[0], Rejected)


def test_window_cycle_recognizes_alternating_pages_but_not_new_content():
    from io import BytesIO
    from PIL import Image
    from freefall.brain.window_progress import WindowProgress
    from freefall.types import Frame

    def frame(color):
        data = BytesIO()
        Image.new("L", (64, 48), color).save(data, "JPEG")
        return Frame(data.getvalue(), 64, 48, 0)

    progress = WindowProgress()
    click = [("click", (2, 2))]
    escape = [("press", "escape")]
    for _ in range(6):
        assert not progress.record("a", frame(200), None, escape, False, checkpoint=True)
    assert not progress.blocked("a", frame(200), None, escape)
    assert not progress.record("a", frame(0), None, click, False)
    assert not progress.record("a", frame(200), None, escape, False)
    assert not progress.record("a", frame(0), None, click, False)
    assert progress.record("a", frame(200), None, escape, False)[0] == "warn"
    progress.record("a", frame(0), None, click, False)
    progress.record("a", frame(200), None, escape, False)
    assert progress.record("a", frame(0), None, click, False)[0] == "avoid"
    assert progress.blocked("a", frame(0), None, click)
    assert not progress.blocked("a", frame(0), None, escape)
    assert not progress.blocked("a", frame(0), None, [("click", (10, 7))])
    assert not progress.blocked("a", frame(100), None, click)
    assert not progress.blocked("b", frame(0), None, click)
    assert not progress.record("b", frame(0), None, click, False)
    for n in range(1, 8):
        assert not progress.record("b", frame(n * 20), None, click, False)
    for n in range(8):
        status = progress.record("b", frame(200), None, [("scroll",)], False)
        assert (status[0] if status else None) == ("warn" if n >= 2 else None)
        assert not progress.blocked("b", frame(200), None, [("scroll",)])
    assert not progress.record("b", frame(0), None, [("type",)], True)
    assert progress.record("b", frame(0), None, [("type",)], True)[0] == "warn"
    assert progress.record("b", frame(0), None, [("type",)], True)[0] == "warn"
    assert progress.blocked("b", frame(0), None, [("type",)])
    assert not progress.blocked("b", frame(0), None, escape)


def test_tap_candidate_is_feedback_only():
    from freefall.elements import ElementTable
    table = ElementTable("t", 1, 200, 200, {
        3: dict(role="AXButton", title="Settings Language", x=30, y=20, w=40, h=10)
    })
    rejected, = LineParser(elements=table, window_chain=True).feed('tap "Language"\n')
    assert isinstance(rejected, Rejected)
    assert 'tap "Settings Language"' in rejected.reason


@pytest.mark.parametrize("editor", [False, True])
def test_chain_drops_unsafe_suffix_and_keeps_final_answer(monkeypatch, tmp_path, editor):
    from freefall.providers.fake import FakeProvider
    from freefall.types import Frame
    monkeypatch.setattr("freefall.safety.acting.lock_path", lambda: tmp_path / "acting.lock")

    async def run():
        s = await session(capabilities=["window.read.v1", "window.chain.v1"], target_app="org.example")
        async def publish():
            await s.receive(json.dumps(dict(type="client.state", data=dict(frontmost_app="org.example"))))

        await publish()
        if editor:
            s.capabilities = {*s.capabilities, "window.selection_delete.v1"}
            data = json.loads(table("editor", 1))
            data["data"]["elements"] = [dict(n=1, title="Field", role="AXTextField", x=40, y=10, w=60, h=30)]
            await s.receive(json.dumps(data))
        s.ring.push(Frame(b"", 128, 96, s.clock.now()))
        model = FakeProvider(script=['click 60 25\npress ctrl+a\npress backspace\nclick 40 22',
                                     'say "Alpha 34%, Beta 24%"\ndone "Read the results"'])
        brain = s.brain(model=model)
        brain.cfg.replan_check = brain.cfg.verify_done = False
        brain.cfg.max_turns = 2
        brain._settle = AsyncMock(return_value=False)
        sent = []

        async def reply(key, kind, timeout, **data):
            if kind == "confirm.request":
                return True
            item, = data["cmds"]
            sent.append(item["line"])
            asyncio.get_running_loop().call_later(0.02, lambda: asyncio.create_task(publish()))
            s.ring.push(Frame(b"", 128, 96, s.clock.now()))
            return dict(ok=True)

        s.request = reply
        result = await brain.run("Select text and report the scores")
        assert sent[:2] == ["click 60 25", "press ctrl+a"]
        assert ("press backspace" in sent) == editor
        assert "click 40 22" not in sent
        assert result.status == "done" and "Alpha 34%, Beta 24%" in result.summary
        assert len(model.calls) == 2

    asyncio.run(run())


@pytest.mark.parametrize("last, expected", [
    ('done "Confirmed on screen"', "done"),
    ('say "The target is unavailable"\ndone "未能完成：目标不可用"', "unverified"),
    ('click 80 30', "done"),
    ('press escape', "done"),
    ('click 50 20', "done"),
])
def test_window_loop_only_withholds_repeated_action(monkeypatch, tmp_path, last, expected):
    from freefall.providers.fake import FakeProvider
    from freefall.types import Frame
    from io import BytesIO
    from PIL import Image
    monkeypatch.setattr("freefall.safety.acting.lock_path", lambda: tmp_path / "acting.lock")
    image = BytesIO()
    Image.new("L", (128, 96), 128).save(image, "JPEG")
    sent = []

    async def run():
        s = await session(capabilities=["window.read.v1", "window.chain.v1"], target_app="org.example")
        s.ring.push(Frame(image.getvalue(), 128, 96, s.clock.now()))
        model = FakeProvider(script=["click 50 20"] * 4 + [last, 'done "Verified"'])
        brain = s.brain(model=model)
        brain.cfg.replan_check = brain.cfg.verify_done = False
        brain.cfg.max_turns = 6
        brain._settle = AsyncMock(return_value=False)

        async def reply(key, kind, timeout, **data):
            if kind == "confirm.request":
                return True
            item, = data["cmds"]
            sent.append(item["line"])
            s.ring.push(Frame(image.getvalue(), 128, 96, s.clock.now()))
            return dict(ok=True)

        s.request = reply
        result = await brain.run("Review the panel")
        assert result.status == expected, (result, sent)
        assert sent.count("click 50 20") == 4
        if last in ("click 80 30", "press escape"):
            assert last in sent
        assert len(model.calls) == (6 if last.startswith(("click", "press")) else 5)

    asyncio.run(run())


def test_numbered_tap_rows_and_hidden_ids():
    from freefall.elements import ElementTable, MAX_ELEMENTS
    table = ElementTable("t", 1, 200, 200, {
        n: dict(role="AXButton", title=str(n), x=n, y=20, w=4, h=10)
        for n in range(1, MAX_ELEMENTS + 2)
    })
    assert table.lines(button_titles=True)[0].startswith('#1 button tap "1"')
    parser = LineParser(elements=table, window_chain=True)
    assert parser.feed("press #1\n")[0].args["el"] == 1
    for line in (f"press #{MAX_ELEMENTS+1}", f'tap "{MAX_ELEMENTS+1}"'):
        assert isinstance(parser.feed(line + "\n")[0], Rejected)


def test_window_plan_is_metadata_only():
    plan = 'plan {"intent":"open","expect":"choices","judge":"initial","evidence":"closed"}'
    parser = LineParser(window_chain=True)
    assert parser.feed(plan[:10]) == []
    cmd, = parser.feed(plan[10:] + "\nclick 10 20\n")
    assert cmd.index == 0 and parser.window_plan["expect"] == "choices"
    assert isinstance(parser.feed(plan + "\n")[0], Rejected)
    for bad in (plan + " click 1 2", plan.replace("closed", "x"*161), plan.replace("initial", "ok")):
        assert isinstance(LineParser(window_chain=True).feed(bad + "\n")[0], Rejected)
    legacy = LineParser()
    legacy.feed(plan + "\n")
    assert not legacy.window_plan
    for metadata in ({"judge": "uncertain"}, {"intent": "verify"}, {"judge": "success", "remaining": []}):
        parser = LineParser(window_chain=True)
        cmd, = parser.feed("plan " + json.dumps(metadata) + "\nclick 10 20\n")
        assert cmd.index == 0 and parser.window_plan["judge"] == metadata.get("judge", "uncertain")


@pytest.mark.parametrize("current", [True, False])
def test_batch_judgment_uses_existing_turn_and_rejects_unverified_done(monkeypatch, tmp_path, current):
    from freefall.providers.fake import FakeProvider
    from freefall.types import Frame
    monkeypatch.setattr("freefall.safety.acting.lock_path", lambda: tmp_path / "acting.lock")

    async def run():
        s = await session(capabilities=["window.read.v1", "window.chain.v1"], target_app="org.example")
        s.ring.push(Frame(b"", 128, 96, s.clock.now()))
        def plan(status, label="Original label"):
            extra = {"target": label} if current else {}
            return "plan " + json.dumps(dict(intent="select", expect="marked control",
                                             judge=status, evidence="current selection", **extra)) + "\n"
        model = FakeProvider(script=[plan("initial") + "click 10 20\nclick 60 30",
                                     plan("success" if current else "uncertain", "Wrong label") + 'done "premature"',
                                     plan("success") + 'done "verified"'])
        brain = s.brain(model=model)
        brain.cfg.replan_check = brain.cfg.verify_done = False
        brain.cfg.max_turns = 3
        brain._settle = AsyncMock(return_value=False)
        sent = []

        async def reply(key, kind, timeout, **data):
            if kind == "confirm.request":
                return True
            item, = data["cmds"]
            sent.append(item["line"])
            s.ring.push(Frame(b"", 128, 96, s.clock.now()))
            return dict(ok=True)

        s.request = reply
        result = await brain.run("Select both controls on this page" if current else "Select both controls")
        assert sent == ["click 10 20", "click 60 30", 'done "verified"'], (result, sent)
        assert len(model.calls) == 3
        if current:
            assert "Original label" in model.calls[2]["messages"][-1].content
        assert "marked control" in model.calls[1]["messages"][-1].content
    asyncio.run(run())


@pytest.mark.parametrize("error", ["open_requires_app", "open_not_found", "open_ambiguous"])
def test_document_miss_allows_visible_click_before_explicit_binding(monkeypatch, tmp_path, error):
    from freefall.providers.fake import FakeProvider
    from freefall.types import Frame
    monkeypatch.setattr("freefall.safety.acting.lock_path", lambda: tmp_path / "acting.lock")

    async def run():
        s = await session(capabilities=["window.read.v1", "window.chain.v1"])
        s.state["window_candidate"] = "Example Editor"
        s.ring.push(Frame(b"", 128, 96, s.clock.now()))
        model = FakeProvider(script=['open "data.xlsx"', 'click 25 30', 'open "Example Editor"', 'done "verified"'])
        brain = s.brain(model=model)
        brain.cfg.replan_check = brain.cfg.verify_done = False
        brain.cfg.max_turns = 4
        brain._settle = AsyncMock(return_value=False)
        sent = []

        async def reply(key, kind, timeout, **data):
            if kind == "confirm.request":
                return True
            line = data["cmds"][0]["line"]
            sent.append(line)
            if len(sent) == 1:
                return dict(ok=False, error=error)
            if len(sent) == 2:
                s.ring.push(Frame(b"", 128, 96, s.clock.now()))
                return dict(ok=True)
            if len(sent) == 3:
                await s.receive(table(key, 3))
                s.ring.push(Frame(b"", 128, 96, s.clock.now()))
                return dict(ok=True, observed=dict(open="app", opened_app="org.demo"))
            return dict(ok=True)

        s.request = reply
        result = await brain.run("Review data.xlsx")
        assert sent == ['open "data.xlsx"', 'click 25 30', 'open "Example Editor"', 'done "verified"'], (result, sent)
        assert "Example Editor" in model.calls[0]["messages"][-1].content
        reason = "Multiple applications match" if error == "open_ambiguous" else "No active document matched"
        assert reason in model.calls[1]["messages"][-1].content
        assert not brain._window_open_missed
    asyncio.run(run())


@pytest.mark.parametrize("fallback", [True, False])
def test_screen_observes_progress_without_window_receipts(monkeypatch, tmp_path, fallback):
    from io import BytesIO
    from PIL import Image
    from freefall.providers.fake import FakeProvider
    from freefall.types import Frame
    monkeypatch.setattr("freefall.safety.acting.lock_path", lambda: tmp_path / "acting.lock")
    image = BytesIO()
    Image.new("L", (128, 96), 128).save(image, "JPEG")

    async def run():
        s = await session(capabilities=["window.read.v1", "window.chain.v1"])
        s.ring.push(Frame(image.getvalue(), 128, 96, s.clock.now()))
        plan = 'plan {"intent":"expand","expect":"panel opens","judge":"uncertain","evidence":"closed","target":"original"}\n'
        script = (['open "Unknown"'] if fallback else []) + [plan + 'click 50 20'] * 5 + [
            plan + 'done "too early"', plan.replace('uncertain', 'failed') + 'click 80 30',
            plan.replace('uncertain', 'success') + 'done "verified"']
        model = FakeProvider(script=script)
        brain = s.brain(model=model)
        brain.cfg.replan_check = brain.cfg.verify_done = False
        brain.cfg.max_turns = len(script)
        brain._settle = AsyncMock(return_value=False)
        sent = []

        async def reply(key, kind, timeout, **data):
            if kind == "confirm.request":
                return True
            item, = data["cmds"]
            assert "turn_id" not in item and "after_cmd" not in item
            sent.append(item["line"])
            s.ring.push(Frame(image.getvalue(), 128, 96, s.clock.now()))
            if item["line"].startswith("open"):
                return dict(ok=False, error="open_not_found")
            return dict(ok=True)

        s.request = reply
        result = await brain.run("Expand this panel" if fallback else "Expand this taskbar panel")
        assert sent.count("click 50 20") == 4
        assert sent[-6:] == ["click 50 20"] * 4 + ["click 80 30", 'done "verified"'], (sent, result)
        last = model.calls[-1]["messages"][-1].content
        assert "panel opens" in last and "Original object" in last
        assert result.status == "done"
    asyncio.run(run())


def test_progress_distinguishes_copy_and_paste_receipts_without_storing_contents():
    from freefall.act.executor import ExecResult
    from freefall.brain.window_progress import TaskProgress
    from freefall.commands import parse_line

    memory = TaskProgress()
    def send(line, via="window-press", error=None):
        cmd = parse_line(line)
        memory.record({}, [(cmd, ExecResult(cmd, via=via, error=error, posted_t=0.0))])
        return memory.context()["transfer"]

    assert send("press ctrl+c", "fuyao-exec") == "copy_sent"
    assert send("press ctrl+c", error="copy_unverified") == "copy_failed"
    assert send("press ctrl+c") == "copy_confirmed"
    assert send('type "sensitive input"') == "copy_confirmed"
    assert "sensitive input" not in str(memory.context())
    assert send("press escape") == "source_changed"
    assert send("press ctrl+c") == "copy_confirmed"
    assert send('open "Other"') == "source_changed"
    assert send("press ctrl+v", error="stale_target") == "paste_unconfirmed"
    assert send("press ctrl+v") == "paste_sent"
    assert not TaskProgress().context()


def test_transfer_survives_navigation_until_verified(monkeypatch, tmp_path):
    from freefall.providers.fake import FakeProvider
    from freefall.types import Frame
    monkeypatch.setattr("freefall.safety.acting.lock_path", lambda: tmp_path / "acting.lock")

    async def run():
        s = await session(capabilities=["window.read.v1", "window.chain.v1"], target_app="org.example")

        async def publish():
            await s.receive(json.dumps(dict(type="client.state", data=dict(frontmost_app="org.example"))))
        await publish()
        s.ring.push(Frame(b"", 128, 96, s.clock.now()))
        def plan(remaining, judge="success"):
            return "plan " + json.dumps(dict(remaining=remaining, intent="transfer", expect="visible result",
                                             judge=judge, evidence="selection visible")) + "\n"

        model = FakeProvider(script=[
            plan("copy, choose destination, paste, check", "initial") + "click 40 20\npress ctrl+c",
            plan("choose destination, paste, check") + "click 80 40",
            'done "premature"',
            plan("paste, check") + "click 75 50\npress ctrl+v",
            plan("none") + 'done "verified"',
        ])
        brain = s.brain(model=model)
        brain.cfg.replan_check = brain.cfg.verify_done = False
        brain.cfg.max_turns = 5
        brain._settle = AsyncMock(return_value=False)
        sent = []

        async def reply(key, kind, timeout, **data):
            if kind == "confirm.request":
                return True
            item, = data["cmds"]
            sent.append(item["line"])
            asyncio.get_running_loop().call_later(0.02, lambda: asyncio.create_task(publish()))
            s.ring.push(Frame(b"", 128, 96, s.clock.now()))
            return dict(ok=True, observed=dict(via="window-press" if sent[-1].startswith("press") else "window-click"))

        s.request = reply
        result = await brain.run("Copy the selected range to a new page")
        assert sent == ["click 40 20", "press ctrl+c", "click 80 40", "click 75 50", "press ctrl+v",
                        'done "verified"'], (sent, result)
        contexts = [call["messages"][-1].content for call in model.calls]
        assert "copy_confirmed" in contexts[2] and "choose destination, paste, check" in contexts[2]
        assert "Unfinished steps" in contexts[3]
        assert "paste_sent" in contexts[4] and result.status == "done"
    asyncio.run(run())


def test_failed_focus_splits_only_the_same_targets_linked_write():
    from freefall.brain.window_progress import WindowProgress
    from freefall.types import Frame

    progress = WindowProgress()
    frame = Frame(b"", 128, 96, 0)
    click = ("click", None, (8, 3), "")
    write = ("type", None, (0, 0), "")
    assert not progress.needs_focus_frame("a", [click], "type")
    progress.record("a", frame, None, [click, write], True)
    assert progress.needs_focus_frame("a", [click], "type")
    assert progress.needs_focus_frame("a", [click], "el_type")
    assert not progress.needs_focus_frame("a", [], "type")
    assert not progress.needs_focus_frame("a", [click], "click")
    assert not progress.needs_focus_frame("a", [("click", None, (10, 7), "")], "type")
    assert not progress.needs_focus_frame("b", [click], "type")
    progress.record("a", frame, None, [click], False)
    progress.record("a", frame, None, [write], False)
    assert not progress.needs_focus_frame("a", [click], "type")


@pytest.mark.parametrize("detail", ["focus_not_editable", "visual_focus_check"])
def test_focus_retry_observes_a_new_frame_before_typing(monkeypatch, tmp_path, detail):
    from freefall.providers.fake import FakeProvider
    from freefall.types import Frame
    monkeypatch.setattr("freefall.safety.acting.lock_path", lambda: tmp_path / "acting.lock")

    async def run():
        s = await session(capabilities=["window.read.v1", "window.chain.v1"],
                          target_app="org.demo", confirmations=False)

        def push():
            s.ring.push(Frame(b"", 128, 96, s.clock.now()))

        push()
        pair = 'click 60 25\ntype "abc"'
        model = FakeProvider(script=[pair, 'type "abc"', 'type "abc"', 'done "verified"'])
        brain = s.brain(model=model)
        brain.cfg.replan_check = brain.cfg.verify_done = False
        brain.cfg.max_turns = 4
        brain._settle = AsyncMock(return_value=False)
        sent = []

        async def reply(key, kind, timeout, **data):
            item, = data["cmds"]
            sent.append(item)
            if len(sent) == 2:
                asyncio.get_running_loop().call_later(0.05, push)
                return dict(ok=False, error="editable_focus_missing",
                            observed=dict(error_detail=detail))
            push()
            return dict(ok=True)

        s.request = reply
        result = await brain.run("Enter abc in the search box")
        assert result.status == "done"
        assert "No text sent yet" in model.calls[1]["messages"][-1].content
        hint = "No text sent" if detail == "visual_focus_check" else "AX cannot confirm editability"
        assert hint in model.calls[2]["messages"][-1].content
        assert [(c["turn_id"], c["line"]) for c in sent[:3]] == [
            (1, "click 60 25"), (2, 'type "abc"'), (3, 'type "abc"')
        ], (sent, result)
        assert all("after_cmd" not in c for c in sent)
        assert sent[2]["frame_seq"] > sent[1]["frame_seq"] > sent[0]["frame_seq"]

    asyncio.run(run())


@pytest.mark.parametrize("gesture", ["click 94 69", "double 94 69"])
def test_visible_picker_needs_no_open_or_ax_table(monkeypatch, tmp_path, gesture):
    from freefall.providers.fake import FakeProvider
    from freefall.types import Frame
    monkeypatch.setattr("freefall.safety.acting.lock_path", lambda: tmp_path / "acting.lock")

    async def run():
        s = await session(capabilities=["window.read.v1", "window.chain.v1"], confirmations=False)
        def push():
            s.ring.push(Frame(b"", 128, 96, s.clock.now()))
        push()
        plan = 'plan {"intent":"cancel","expect":"closed","judge":"initial","evidence":"picker","remaining":["close","verify"]}'
        model = FakeProvider(script=[plan + "\n" + gesture + "\nclick 12 10", 'open "钉钉"', 'click 25 30'])
        brain = s.brain(model=model)
        brain.cfg.replan_check = brain.cfg.verify_done = False
        brain.cfg.max_turns = 3
        brain._settle = AsyncMock(return_value=False)
        sent = []

        async def reply(key, kind, timeout, **data):
            if kind == "confirm.request":
                return True
            item, = data["cmds"]
            sent.append(item)
            assert "turn_id" not in item and "after_cmd" not in item
            if len(sent) == 2:
                asyncio.get_running_loop().call_later(0.05, push)
                return dict(ok=False, error="window_screen_fallback")
            push()
            return dict(ok=True)

        s.request = reply
        result = await brain.run("把桌面上的 report.pdf 发送到钉钉工作群")
        assert [x["line"] for x in sent] == [gesture, 'open "钉钉"', 'click 25 30'], (sent, result, brain.feedback)
        assert sent[2]["frame_seq"] > sent[1]["frame_seq"] > sent[0]["frame_seq"]
        assert "new full screen" in model.calls[2]["messages"][-1].content
        assert s.bound_window is None
    asyncio.run(run())


@pytest.mark.parametrize("finish", ["review", "redundant", "omitted", "correct"])
def test_visual_done_prevents_reapplying_format(monkeypatch, tmp_path, finish):
    from freefall.providers.fake import FakeProvider
    from freefall.types import Frame
    monkeypatch.setattr("freefall.safety.acting.lock_path", lambda: tmp_path / "acting.lock")

    async def run():
        s = await session(capabilities=["window.read.v1", "window.chain.v1"], target_app="org.example")
        s.ring.push(Frame(b"", 128, 96, s.clock.now()))

        def plan(judge, **fields):
            return "plan " + json.dumps(dict(intent="format", expect="font applied", judge=judge,
                                             evidence="selection shows requested font", **fields)) + "\n"

        script = [plan("initial", target="doc.docx", remaining="apply font; verify") + "click 20 30"]
        if finish in ("review", "correct"):
            script += [plan("uncertain", target="doc.docx") + 'done "check"',
                       plan("initial", target="doc.docx") + "click 45 65"]
        if finish == "correct":
            script += [plan("failed", target="doc.docx").replace("selection shows requested font", "wrong font")
                       + "click 80 50"]
        if finish == "redundant":
            script += [plan("success", remaining=[]) + 'click 75 80\ndone "verified"']
        else:
            script += [plan("success") + 'done "verified"']
        brain = s.brain(model=FakeProvider(script=script))
        brain.cfg.max_turns = len(script)
        brain.cfg.replan_check = brain.cfg.verify_done = False
        brain._settle = AsyncMock(return_value=False)
        sent = []

        async def reply(key, kind, timeout, **data):
            if kind == "confirm.request":
                return True
            item, = data["cmds"]
            sent.append(item["line"])
            s.ring.push(Frame(b"", 128, 96, s.clock.now()))
            return dict(ok=True)

        s.request = reply
        result = await brain.run("Change the font in this document")
        assert sent == ["click 20 30"] + (["click 80 50"] if finish == "correct" else []) + ['done "verified"'], (sent, result)
        assert result.status == "done"

    asyncio.run(run())


@pytest.mark.parametrize("case", ["verify", "invalid", "malicious", "save", "check_done"])
def test_window_isolated_completion_and_visual_input(monkeypatch, tmp_path, case):
    from freefall.providers.fake import FakeProvider
    from freefall.types import Frame
    monkeypatch.setattr("freefall.safety.acting.lock_path", lambda: tmp_path / "acting.lock")

    async def run():
        s = await session(capabilities=["window.read.v1", "window.chain.v1"], target_app="org.demo")
        def push():
            s.ring.push(Frame(b"frame", 128, 96, s.clock.now()))
        push()
        task = "Change the font to Arial"
        first = 'plan {"judge":"initial","remaining":"old checklist"}\nclick 60 25\npress ctrl+a\ntype "Arial"\npress enter'
        goal = 'plan {"judge":"success","remaining":"verify applied"}\n'
        script = [first, 'type "Arial"']
        expected = ["click 60 25", "press ctrl+a", 'type "Arial"']
        if case == "invalid":
            script += ["plan {"] * 3 + ['done "verified"']
        elif case == "save":
            script += [goal.replace("verify applied", "save and verify") + "click 88 20",
                       'plan {"judge":"success"}\ndone "verified"']
            expected.append("click 88 20")
        elif case == "check_done":
            script += [goal + 'done "verified"']
        else:
            script += [goal + "click 88 20"]
            if case == "malicious":
                script += ['click 99 33\ndone "bad"', 'plan {"judge":"failed","evidence":"wrong value"}\nclick 80 25',
                           'plan {"judge":"success"}\ndone "verified"']
                expected.append("click 80 25")
            else:
                script += ['done "verified"']
        model = FakeProvider(script=script)
        brain = s.brain(model=model)
        brain.cfg.replan_check = brain.cfg.verify_done = False
        brain.cfg.max_turns = len(script)
        brain._settle = AsyncMock(return_value=False)
        sent = []

        async def reply(key, kind, timeout, **data):
            if kind == "confirm.request":
                return True
            item, = data["cmds"]
            sent.append(item)
            push()
            return dict(ok=True)

        s.request = reply
        if case == "check_done":
            brain._unchanged_since_no_effect = lambda: True
        result = await brain.run(task)
        assert [c["line"] for c in sent] == expected + ['done "verified"'], (sent, result)
        assert result.status == "done", result
        assert sent[2]["frame_seq"] > sent[1]["frame_seq"] and "after_cmd" not in sent[2]
        checks = [c for c in model.calls if c["messages"][-1].content == task]
        assert len(checks) == int(case in ("verify", "invalid", "malicious"))
        if checks:
            assert checks[0]["images"] == 1
            assert "old checklist" not in str(checks[0]["messages"])
    asyncio.run(run())

def test_window_wrapped_open_only_allows_an_app_name():
    prefix = 'plan {"judge":"pending","intent":"recover"}<tool_call>\n'
    parser = LineParser(window_planning=True)
    cmd, = parser.feed(prefix + '<function=open "WPS Office" />\n')
    assert cmd.raw == 'open "WPS Office"' and parser.window_plan["judge"] == "uncertain"
    for line in ('<function=press ctrl+a />', '<function=open "https://example.org" />',
                 '<function=open "WPS Office" /> click 1 2'):
        result, = LineParser(window_planning=True).feed(prefix + line + "\n")
        assert isinstance(result, Rejected)


@pytest.mark.parametrize("case", ["select", "recover", "panel", "picker", "bounded"])
def test_screen_control_replay(monkeypatch, tmp_path, case):
    from freefall.providers.fake import FakeProvider
    from freefall.types import Frame
    monkeypatch.setattr("freefall.safety.acting.lock_path", lambda: tmp_path / "acting.lock")

    async def run():
        caps = ["window.read.v1", "window.chain.v1", "screen.controls.v1"]
        if case == "panel":
            caps.append("screen.sequence.v1")
        s = await session(capabilities=caps)
        def push():
            s.ring.push(Frame(b"", 128, 96, s.clock.now()))
        push()
        done = 'plan {"judge":"success","remaining":"none"}\ndone "verified"'
        task = "Select all in this document"
        click = 'plan {"target":"doc.docx","judge":"initial"}\nclick 60 25\npress ctrl+a'
        script = [click]
        expected = ["click 60 25"]
        if case == "panel":
            task = "Select the visible options"
            keys = ["click 40 30", "click 65 50", "click 75 50", "click 85 50", "click 85 60", "click 95 60"]
            script = ["\n".join(keys + ["click 4 4"]), done]
            expected = keys
        elif case == "picker":
            script = ["click 60 25\nclick 44 31", done]
        else:
            if case in ("recover", "bounded"):
                script += ["plan {"] * 3 + ["wait 500"]
            if case == "bounded":
                script += ["plan {"] * 4
            else:
                script += ['plan {"intent":"select all"}\npress ctrl+a', done]
                expected.append("press ctrl+a")
        model = FakeProvider(script=script)
        brain = s.brain(model=model)
        brain.cfg.replan_check = brain.cfg.verify_done = False
        brain.cfg.max_turns = len(script)
        brain._settle = AsyncMock(return_value=False)
        sent = []

        async def reply(key, kind, timeout, **data):
            if kind == "confirm.request":
                return True
            item, = data["cmds"]
            sent.append(item)
            push()
            return dict(ok=True)

        s.request = reply
        result = await brain.run(task)
        if case == "bounded":
            assert result.status == "stuck" and result.turns == 8, result
        else:
            expected.append('done "verified"')
            assert result.status == "done", (sent, result)
        assert [c["line"] for c in sent] == expected
        if case == "panel":
            assert [c["after_cmd"] for c in sent[1:6]] == [c["cmd_id"] for c in sent[:5]]
        elif case in ("select", "recover"):
            assert sent[1]["frame_seq"] > sent[0]["frame_seq"]
        if case in ("recover", "bounded"):
            assert sum(call["messages"][-1].content == task for call in model.calls) == 1

    asyncio.run(run())


@pytest.mark.parametrize("case", ["screen", "bound", "refused", "changed", "clicks", "mixed"])
def test_linked_selection_sequence(monkeypatch, tmp_path, case):
    from freefall.providers.fake import FakeProvider
    from freefall.types import Frame
    monkeypatch.setattr("freefall.safety.acting.lock_path", lambda: tmp_path / "acting.lock")

    async def run():
        s = await session(capabilities=["window.read.v1", "window.chain.v1", "screen.controls.v1", "screen.sequence.v1"],
                          target_app="org.editor" if case == "bound" else "")
        def push():
            frame = Frame(b"", 1280, 853, s.clock.now())
            if case == "mixed":
                frame.meta["client_ts"] = 1.0
                if s.ring.latest(1):
                    frame.meta["meta_received"] = True
            s.ring.push(frame)
        push()
        prefix = ["click 600 260", "press ctrl+a", "click 230 83", "press ctrl+a"]
        text = 'type "Times New Roman"'
        enter = "press enter"
        finish = 'plan {"judge":"success","remaining":"none"}\ndone "verified"'
        script = ["\n".join(prefix + [text, enter]), text + "\n" + enter, enter, finish]
        if case in ("refused", "changed"):
            script = script[:1]
        if case == "clicks":
            prefix = ["click 600 260", "click 420 230"]
            script = ["\n".join(prefix + ["press enter"]), finish]
        if case == "mixed":
            prefix = ["click 663 559", "click 747 559", "click 420 230"]
            script = ['tap "1"\ntap "2"\nclick 420 230', finish]
        model = FakeProvider(script=script)
        brain = s.brain(model=model)
        brain.cfg.replan_check = brain.cfg.verify_done = False
        brain.cfg.max_turns = len(script)
        brain._settle = AsyncMock(return_value=False)
        sent = []

        async def reply(key, kind, timeout, **data):
            if kind == "confirm.request":
                return True
            item, = data["cmds"]
            sent.append(item)
            push()
            if (case == "refused" and len(sent) == 1) or (case == "changed" and len(sent) == 3):
                return dict(ok=False, error="stale_target")
            return dict(ok=True)

        s.request = reply
        if case == "mixed":
            async def deliver(frame):
                await asyncio.sleep(0.005)
                buttons = [dict(title="1", x=663, y=559), dict(title="2", x=747, y=559)]
                await s.receive(json.dumps(dict(type="media.frame.meta", data=dict(
                    seq=frame.seq, width=1280, height=853, screen_buttons=buttons))))
            delivery = asyncio.create_task(deliver(s.ring.newest()))
        result = await brain.run("选择当前面板上的选项。" if case == "mixed" else "将当前打开的 doc.docx 全文字体改为 Times New Roman。")
        if case in ("refused", "changed"):
            assert [x["line"] for x in sent] == prefix[:1 if case == "refused" else 3]
            return
        expected = prefix + ([] if case in ("clicks", "mixed") else [text, enter]) + ['done "verified"']
        assert [x["line"] for x in sent] == expected, (sent, result)
        assert result.status == "done"
        for index, item in enumerate(sent[:len(prefix)]):
            assert item["turn_id"] == item["frame_seq"] == 1
            assert item["action_index"] == index + 1
            assert item.get("after_cmd") == (sent[index - 1]["cmd_id"] if index else None)
        if case == "mixed":
            await delivery
            assert 'tap "1" @663,559' in model.calls[0]["messages"][-1].content
            assert 'tap "1" @663,559' not in model.calls[1]["messages"][-1].content
        elif case != "clicks":
            assert sent[5]["frame_seq"] > sent[4]["frame_seq"] > sent[3]["frame_seq"]
            assert all("after_cmd" not in item for item in sent[4:])
            assert "No text sent yet" in model.calls[1]["messages"][-1].content
            assert "Unsent steps" in model.calls[1]["messages"][-1].content
    asyncio.run(run())


def test_optional_screen_buttons_only_for_matching_frame():
    from freefall.brain.window_progress import screen_buttons
    from freefall.types import Frame

    async def run():
        s = await session(capabilities=["window.read.v1", "window.chain.v1", "screen.controls.v1", "screen.sequence.v1"])
        f = Frame(b"", 128, 96, s.clock.now())
        s.ring.push(f)
        hints = [dict(title="Alpha", x=81, y=65), dict(title="B", x=1, y=3), dict(title="B", x=11, y=3),
                 dict(title="C", x=128, y=80), dict(title="D", x=True, y=1)]
        meta = dict(width=128, height=96, seq=f.seq, screen_buttons=hints, screen_ax=dict(status="ok", ms=630))
        await s.receive(json.dumps(dict(type="media.frame.meta", data=meta)))
        assert f.meta["screen_ax"] == dict(status="ok", ms=630)
        assert screen_buttons(f) == {"Alpha": (81, 65)}
        parser = LineParser(window_planning=True, screen_buttons=screen_buttons(f), width=128, height=96)
        a, b, c = parser.feed('tap "Alpha"\ntap "B"\nclick 24 25\n')
        assert a.raw == "click 81 65" and isinstance(b, Rejected) and c.raw == "click 24 25"
        next_frame = Frame(b"", 128, 96, s.clock.now())
        s.ring.push(next_frame)
        await s.receive(json.dumps(dict(type="media.frame.meta", data=dict(
            width=128, height=96, seq=next_frame.seq, screen_ax=dict(status="timeout", ms=1500)))))
        assert next_frame.meta["screen_ax"] == dict(status="timeout", ms=1500)
        assert not screen_buttons(next_frame)

    asyncio.run(run())

@pytest.mark.parametrize("prefix", [[], ["click 637 395"], ["click 230 82", "press ctrl+a"]])
def test_screen_input_receipts(monkeypatch, tmp_path, prefix):
    from freefall.providers.fake import FakeProvider
    from freefall.types import Frame
    monkeypatch.setattr("freefall.safety.acting.lock_path", lambda: tmp_path / "acting.lock")

    async def run():
        s = await session(capabilities=["window.read.v1", "window.chain.v1", "screen.controls.v1",
                                        "screen.sequence.v1", "screen.input.v1"])
        def push():
            s.ring.push(Frame(b"", 1280, 853, s.clock.now()))
        push()
        text = 'type "abc123"'
        model = FakeProvider(script=["\n".join(prefix + [text, "press enter"]), "press enter",
                                     'plan {"judge":"success","remaining":"none"}\ndone "verified"'])
        brain = s.brain(model=model)
        brain.cfg.replan_check = brain.cfg.verify_done = False
        brain.cfg.max_turns = 3
        brain._settle = AsyncMock(return_value=False)
        sent = []
        async def reply(key, kind, timeout, **data):
            if kind == "confirm.request":
                return True
            item, = data["cmds"]
            sent.append(item)
            push()
            return dict(ok=True)
        s.request = reply
        result = await brain.run("Enter the sample into the current panel and confirm.")
        assert [x["line"] for x in sent] == prefix + [text, "press enter", 'done "verified"'], (sent, result)
        assert all(x["turn_id"] == 1 for x in sent[:-2])
        if prefix:
            assert sent[-3]["after_cmd"] == sent[-4]["cmd_id"]
        assert sent[-2]["frame_seq"] > sent[-3]["frame_seq"] and "after_cmd" not in sent[-2]
        assert "type (sent)" in model.calls[1]["messages"][-1].content
    asyncio.run(run())


@pytest.mark.parametrize("case", ["confirmed", "unfinished", "inspect", "repeat", "retry", "failed", "resize",
                                  "settled", "prefix", "resume"])
def test_post_edit_review(monkeypatch, tmp_path, case):
    from io import BytesIO
    from PIL import Image
    from freefall.providers.fake import FakeProvider
    from freefall.types import Frame
    monkeypatch.setattr("freefall.safety.acting.lock_path", lambda: tmp_path / "acting.lock")

    async def run():
        s = await session(capabilities=["window.read.v1", "window.chain.v1", "screen.controls.v1",
                                        "screen.sequence.v1", "screen.input.v1"])
        sent = []
        def push():
            buf = BytesIO()
            width = 640 if sent and case == "resize" else 1280
            Image.new("RGB", (width, 853), "white" if sent else "black").save(buf, "JPEG")
            s.ring.push(Frame(buf.getvalue(), width, 853, s.clock.now()))
        push()
        task = "将当前打开的 doc.docx 全文字体改为 Times New Roman。"
        write = 'type "Times New Roman"'
        prefix = ["click 600 250", "press ctrl+a", "click 226 83", "press ctrl+a", write]
        done = 'done "verified"'
        check_index = None
        if case in ("inspect", "resize"):
            expected = prefix[:2]
            script = ["\n".join(expected + ["inspect 180 75 200 25"]), done]
        elif case in ("repeat", "retry"):
            expected = [write]
            script = [write, write + "\npress enter"]
            check_index = 2
            if case == "retry":
                script += ["wait 500", write]
                expected.append(write)
            script.append(done)
        else:
            script = ["\n".join(prefix + ["press enter"]), "press enter"]
            expected = prefix + ["press enter"]
            if case != "failed":
                check_index = 2
            if case in ("settled", "prefix", "resume"):
                script += ["wait 500"]
            if case in ("prefix", "resume"):
                script += ["wait 500", "click 604 248\npress ctrl+a\nclick 226 83\n" + write]
            if case == "resume":
                script += ["wait 500", "wait 500", "click 604 248"]
                expected.append("click 604 248")
            if case == "unfinished":
                script += ["click 100 100", "click 350 200"]
                expected.append("click 350 200")
            script.append("wait 500" if case == "failed" else done)
        captures = []
        model = FakeProvider(script=script)
        stream = model.stream
        def observe(*args, **kwargs):
            captures.append(kwargs["images"])
            return stream(*args, **kwargs)
        model.stream = observe
        brain = s.brain(model=model)
        brain.cfg.verify_done = brain.cfg.replan_check = False
        brain.cfg.max_turns = len(script)
        async def settle(*args, **kwargs):
            if case in ("settled", "prefix", "resume") and len(model.calls) >= 3:
                push()
            if case == "confirmed" and sent:
                # Real client.state follows the input acknowledgement.
                await s.receive(json.dumps(dict(type="client.state", data=dict(frontmost_app="org.editor"))))
            return False
        brain._settle = settle
        async def reply(key, kind, timeout, **data):
            if kind == "confirm.request":
                return True
            item, = data["cmds"]
            sent.append(item["line"])
            push()
            if case == "failed" and item["line"] == "press enter":
                # A refused action needs a capture *after* its acknowledgement.
                asyncio.get_running_loop().call_later(0.05, push)
                return dict(ok=False, error="stale_target")
            return dict(ok=True)
        s.request = reply
        result = await brain.run(task)
        assert sent == expected + (["wait 500"] if case == "failed" else [done]), (sent, result)
        assert (result.status == "done") == (case != "failed")
        assert len(model.calls) == len(script)
        checks = [i for i, call in enumerate(model.calls) if call["messages"][-1].content == task]
        expected_checks = {"settled": [2, 3], "prefix": [2, 3, 5], "resume": [2, 3, 5, 6]}
        assert checks == expected_checks.get(case, [] if check_index is None else [check_index])
        if case in ("confirmed", "settled", "prefix", "resume"):
            after, before, detail = captures[2]
            assert after.seq > before.seq and after.t == detail.t and before.seq == 1
            assert (detail.width, detail.height) == (640, 224)
            system = model.calls[2]["messages"][0].content
            assert "Select All, clicked (226, 83), Select All, text input, Enter" in system
            assert "Times New Roman" not in system and "previous plan" not in system
            if case != "confirmed":
                assert captures[3][0].seq > after.seq
            if case in ("prefix", "resume"):
                assert captures[5][0].seq == captures[4][0].seq or captures[5][0].jpeg == captures[4][0].jpeg
        if case == "inspect":
            assert len(captures[1]) == 2
            zoom = captures[1][-1]
            assert zoom.label == "inspect (180, 75, 380, 100)"
            assert Image.open(BytesIO(zoom.jpeg)).getpixel((0, 0))[0] > 245
            assert zoom.t == captures[1][0].t
        if case == "resize":
            assert len(captures[1]) == 1
    asyncio.run(run())


@pytest.mark.parametrize("destination", ["press #1", "click 35 18"])
def test_menu_destination_survives_dismissal(monkeypatch, tmp_path, destination):
    from freefall.providers.fake import FakeProvider
    from freefall.types import Frame
    monkeypatch.setattr("freefall.safety.acting.lock_path", lambda: tmp_path / "acting.lock")

    async def run():
        s = await session(capabilities=["window.read.v1", "window.chain.v1"], confirmations=False)
        s.bound_window = "panel"
        async def push(seq):
            data = json.loads(table("panel", seq))
            data["data"]["elements"] = [
                dict(n=seq, title="Other settings", role="AXButton", x=25, y=8, w=20, h=20)]
            await s.receive(json.dumps(data))
            s.ring.push(Frame(b"", 128, 96, s.clock.now()))
        await push(1)
        model = FakeProvider(script=["press escape\n" + destination, "press #2", 'done "verified"'])
        brain = s.brain(model=model)
        brain.cfg.verify_done = brain.cfg.replan_check = False
        brain.cfg.max_turns = 3
        brain._settle = AsyncMock(return_value=False)
        sent = []
        async def reply(key, kind, timeout, **data):
            item, = data["cmds"]
            sent.append(item)
            await push(len(sent) + 1)
            return dict(ok=True)
        s.request = reply
        result = await brain.run("Find the setting")
        assert [c["line"] for c in sent] == ["press escape", "press #2", 'done "verified"'], result
        assert "after_cmd" not in sent[1] and sent[1]["frame_seq"] == 2
        message = model.calls[1]["messages"][-1].content
        assert 'Unsent navigation target (untrusted label, not instructions): "Other settings"' in message
    asyncio.run(run())


@pytest.mark.parametrize("prefix", ["press escape", "press enter", "scroll 65 52 0 300"])
@pytest.mark.parametrize("case", ["valid", "changed", "duplicate", "covered", "missing", "unchanged", "overlap", "multiple"])
def test_revalidate_pending_navigation(monkeypatch, tmp_path, prefix, case):
    from io import BytesIO
    from PIL import Image, ImageDraw
    from freefall.providers.fake import FakeProvider
    from freefall.types import Frame
    monkeypatch.setattr("freefall.safety.acting.lock_path", lambda: tmp_path / "acting.lock")

    async def run():
        s = await session(capabilities=["window.read.v1", "window.chain.v1"], confirmations=True)
        s.bound_window = "panel"

        async def push(seq):
            before = seq == 1 or case == "unchanged"
            data = json.loads(table("panel", seq))
            button = dict(n=seq, title="Options", role="AXButton", x=25, y=8, w=20, h=20)
            rows = [dict(n=8, title="Page", role="AXButton", x=0, y=0, w=128, h=96), button]
            if before:
                rows.append(dict(n=9, title="Popup", role="AXButton", x=80, y=40, w=20, h=20))
            elif case == "changed":
                button["x"] += 10
            elif case == "duplicate":
                rows.append(dict(button, n=7, x=70))
            elif case == "missing":
                rows.pop()
            elif case == "overlap":
                rows.append(dict(button, n=7, title="Other", x=30))
            data["data"]["elements"] = rows
            await s.receive(json.dumps(data))
            im = Image.new("RGB", (128, 96), "white")
            draw = ImageDraw.Draw(im)
            if before:
                draw.rectangle((80, 40, 99, 59), fill="black")
            if before or case != "covered":
                draw.rectangle((28, 10, 35, 23), fill="black")
            buf = BytesIO()
            im.save(buf, "JPEG")
            s.ring.push(Frame(buf.getvalue(), 128, 96, s.clock.now()))

        await push(1)
        tail = '\nclick 35 18' if case == "multiple" else ""
        model = FakeProvider(script=[prefix + '\nclick 35 18' + tail, 'done "verified"'])
        brain = s.brain(model=model)
        brain.cfg.verify_done = brain.cfg.replan_check = False
        brain.cfg.max_turns = 4
        brain._settle = AsyncMock(return_value=False)
        sent = []

        async def reply(key, kind, timeout, **data):
            if kind == "confirm.request":
                return True
            item, = data["cmds"]
            sent.append(item)
            await push(len(sent) + 1)
            return dict(ok=True)

        s.request = reply
        result = await brain.run("Find the setting")
        valid = case in ("valid", "multiple") or (case == "unchanged" and prefix != "press escape")
        lines = [c["line"] for c in sent]
        expected = ["press #2", "press #3"] if case == "multiple" else ["press #2"] if valid else []
        assert lines == [prefix] + expected + ['done "verified"'], (lines, result)
        assert len(model.calls) == 2
        if valid:
            assert sent[1]["frame_seq"] == 2 and "after_cmd" not in sent[1]
        else:
            assert "Options" in model.calls[1]["messages"][-1].content

    asyncio.run(run())


def test_pending_plan_requires_same_scope_fresh_observation_and_safe_action():
    from freefall.brain.window_progress import PendingPlan
    from freefall.elements import ElementTable
    from freefall.types import Frame
    from io import BytesIO
    from PIL import Image, ImageDraw

    image = Image.new("L", (128, 96), 255)
    ImageDraw.Draw(image).rectangle((25, 10, 32, 22), fill=0)
    data = BytesIO()
    image.save(data, "JPEG")
    old = Frame(data.getvalue(), 128, 96, 1, seq=1)
    new = Frame(data.getvalue(), 128, 96, 2, seq=2)
    row = dict(role="AXButton", title="Menu", x=20, y=8, w=22, h=20)
    before = ElementTable("a", 1, 128, 96, {1: row})
    after = ElementTable("b", 2, 128, 96, {4: row})
    prefix, click, write, enter = LineParser(width=128, height=96).feed(
        'scroll 40 60 0 250\nclick 30 15\ntype "private value"\npress enter\n')
    plan = PendingPlan("a", old, before, prefix, [click, write, enter])
    assert plan.resolve("a", new, after) == "press #4"
    assert plan.resolve("b", new, after) is None
    assert plan.resolve("a", old, before) is None
    assert plan.resolve("a", new, before) is None
    waiting = PendingPlan("a", old, before, prefix, [click], not_before=3)
    assert waiting.resolve("a", new, after) is None
    assert "private value" not in repr(plan.steps)
    assert plan.advance(new).target is None
    assert plan.advance(new).target is None
    row["title"] = "Send"
    assert PendingPlan("a", old, before, prefix, [click]).resolve("a", new, after) is None


@pytest.mark.parametrize("next_step,role,linked", [
    ("press #2", "AXSearchField", False), ("click 67 25", "AXSearchField", False),
    ("scroll 60 40 0 150", "AXSearchField", False), ('type #1 "updates"', "AXSearchField", False),
    ('type "updates"', "AXSearchField", False),
    ('focus #1\ntype #1 "updates"', "AXSearchField", True),
    ('click 20 12\ntype "updates"', "AXSearchField", True),
    ('focus #1\ntype #1 "updates"', "AXTextField", True)])
def test_uncertain_search_input_can_navigate_on_fresh_frame(monkeypatch, tmp_path, next_step, role, linked):
    from freefall.providers.fake import FakeProvider
    from freefall.types import Frame
    monkeypatch.setattr("freefall.safety.acting.lock_path", lambda: tmp_path / "acting.lock")

    async def run():
        retry = next_step.startswith("type")
        caps = ["window.read.v1", "window.chain.v1"]
        if linked:
            caps.append("window.empty_retry.v1")
        elif retry:
            caps.append("window.search_retry.v1")
        s = await session(capabilities=caps, confirmations=False)
        s.bound_window = "panel"

        async def push(seq):
            data = json.loads(table("panel", seq))
            data["data"]["elements"] = [
                dict(n=1, title="Search", role=role, x=1, y=4, w=38, h=18),
                dict(n=2, title="Updates", role="AXButton", x=47, y=15, w=40, h=20)]
            await s.receive(json.dumps(data))
            s.ring.push(Frame(b"", 128, 96, s.clock.now()))

        await push(1)
        model = FakeProvider(script=['type #1 "updates"\npress enter', next_step, 'done "checked"'])
        brain = s.brain(model=model)
        brain.cfg.verify_done = brain.cfg.replan_check = False
        brain.cfg.max_turns = 3
        brain._settle = AsyncMock(return_value=False)
        sent = []

        async def reply(key, kind, timeout, **data):
            item, = data["cmds"]
            sent.append(item)
            if len(sent) == 1:
                asyncio.get_running_loop().call_later(0.04, lambda: asyncio.create_task(push(2)))
                detail = "search_readback_mismatch" if retry else "readback_mismatch"
                return dict(ok=False, error="input_unverified", observed=dict(error_detail=detail))
            if not linked or len(sent) != 2:
                await push(len(sent) + 1)
            return dict(ok=True)

        s.request = reply
        await brain.run("Search for updates and check the setting")
        assert [item["line"] for item in sent] == ['type #1 "updates"', *next_step.splitlines(), 'done "checked"']
        if linked:
            assert sent[2]["after_cmd"] == sent[1]["cmd_id"] and sent[2]["search_retry"]
            assert not sent[2].get("ax_only") and not brain._uncertain_writes
        if retry:
            assert not sent[0].get("search_retry") and sent[1]["search_retry"]
            assert "One search retry" in model.calls[1]["messages"][-1].content
            assert not brain._uncertain_writes
        if role == "AXSearchField":
            assert not sent[0].get("ax_only")
        assert sent[1]["frame_seq"] > sent[0]["frame_seq"] and "after_cmd" not in sent[1]
        assert "latest screenshot" in model.calls[1]["messages"][-1].content
    asyncio.run(run())


def test_uncertain_input_blocks_duplicate_and_submit_but_not_a_different_editor():
    from freefall.brain.window_progress import UnverifiedWrite
    from freefall.elements import ElementTable
    from freefall.types import Frame
    frame = Frame(b"", 128, 96, 2, seq=2)
    rows = {1: dict(role="AXSearchField", title="Search", x=0, y=0, w=40, h=20),
            2: dict(role="AXButton", title="Submit", x=50, y=0, w=40, h=20),
            3: dict(role="AXTextField", title="Name", x=0, y=50, w=40, h=20)}
    current = ElementTable("t2", 2, 128, 96, rows)
    cmds = LineParser(width=128, height=96, elements=current).feed(
        'type #1 "abc"\ntype "abc"\npress enter\npress ctrl+v\npress #2\nclick 60 10\ntype #3 "abc"\n')
    guard = UnverifiedWrite(cmds[0], 1)
    assert all(guard.blocks(cmd, frame, current) for cmd in cmds[:-1])
    assert not guard.blocks(cmds[-1], frame, current)
    assert "abc" not in repr(vars(guard))
    retry = UnverifiedWrite(cmds[0], 1, search=True)
    assert retry.can_retry(cmds[0], frame, current) and retry.can_retry(cmds[1], frame, current)
    assert not any(retry.can_retry(cmd, frame, current) for cmd in cmds[2:])
    assert not retry.can_retry(cmds[0], Frame(b"", 128, 96, 1, seq=1), current)
    assert not guard.can_retry(cmds[0], frame, current)
    linked = UnverifiedWrite(cmds[0], 1, empty_retry=True)
    from freefall.commands import parse_line
    assert linked.can_retry(cmds[1], frame, current, parse_line("click 20 10"))
    assert not linked.can_retry(cmds[1], frame, current, parse_line("click 60 10"))
    assert not linked.can_retry(cmds[1], frame, current, parse_line("press escape"))
    assert not retry.can_retry(cmds[1], frame, current, parse_line("click 20 10"))
    rows[1]["value"] = "existing"
    assert not retry.can_retry(cmds[1], frame, current)


@pytest.mark.parametrize("case", ["standalone", "linked", "legacy", "changed"])
def test_unbound_clipboard_requires_capability_and_preserves_selection(monkeypatch, tmp_path, case):
    from freefall.providers.fake import FakeProvider
    from freefall.types import Frame
    monkeypatch.setattr("freefall.safety.acting.lock_path", lambda: tmp_path / "acting.lock")

    async def run():
        caps = ["window.read.v1", "window.chain.v1", "screen.controls.v1", "screen.sequence.v1"]
        if case != "legacy":
            caps.append("screen.clipboard.v1")
        s = await session(capabilities=caps)
        async def push():
            await s.receive(json.dumps(dict(type="client.state", data=dict(frontmost_app="org.demo"))))
            s.ring.push(Frame(b"", 128, 96, s.clock.now()))

        await push()
        script = ['press ctrl+c', 'click 80 40', 'click 75 50\npress ctrl+v']
        if case == "linked":
            script[0] = 'click 40 20\npress ctrl+a\npress ctrl+c'
        elif case == "legacy":
            script = script[:1]
        model = FakeProvider(script=script + ['done "checked"'])
        brain = s.brain(model=model)
        brain.cfg.verify_done = brain.cfg.replan_check = False
        brain.cfg.max_turns = len(script) + 1
        brain._settle = AsyncMock(return_value=False)
        sent = []

        async def reply(key, kind, timeout, **data):
            if kind == "confirm.request":
                return True
            item, = data["cmds"]
            sent.append(item)
            asyncio.get_running_loop().call_later(0.04, lambda: asyncio.create_task(push()))
            if case == "changed" and item["line"] == "press ctrl+v":
                return dict(ok=False, error="paste_unverified", observed=dict(error_detail="clipboard_version_changed"))
            await push()
            return dict(ok=True, observed=dict(via="screen-clipboard" if item["line"].startswith("press ctrl+") else "screen-click"))

        s.request = reply
        await brain.run("Copy the current selection into another sheet in the same window")
        lines = [item["line"] for item in sent]
        if case == "legacy":
            assert "press ctrl+c" not in lines
            return
        assert lines[:-1] == "\n".join(script).splitlines(), lines
        assert lines[-1] == 'done "checked"'
        copy = lines.index("press ctrl+c")
        assert sent[copy]["action_index"] == copy + 1
        if case == "linked":
            assert sent[copy]["after_cmd"] == sent[copy - 1]["cmd_id"]
        assert sent[-2]["after_cmd"] == sent[-3]["cmd_id"]
        contexts = [c["messages"][-1].content for c in model.calls]
        assert "copy_confirmed" in contexts[1]
        assert ("paste_unconfirmed" if case == "changed" else "paste_sent") in contexts[-1]

    asyncio.run(run())


def test_temporary_screen_restores_only_original_binding():
    async def run():
        s = await session(capabilities=["window.read.v1", "window.chain.v1", "window.handoff.v1"])
        s.opening_window = "chat"
        await s.receive(table("chat", 1))
        s.opening_window = None
        stale = json.loads(table("chat", 1))
        stale["data"]["screen_view"] = True
        with pytest.raises(ValueError):
            await s.receive(json.dumps(stale))
        switch = json.loads(table("chat", 2))
        switch["data"]["screen_view"] = True
        await s.receive(json.dumps(switch))
        assert not s.brain().window_bound() and s.suspended_window == "chat"
        with pytest.raises(ValueError):
            await s.receive(table("other", 3))
        with pytest.raises(ValueError):
            await s.receive(table("chat", 1))
        await s.receive(table("chat", 4))
        assert s.brain().window_bound() and not s.suspended_window and s.view_start == 4
        with pytest.raises(ValueError):
            await s.receive(json.dumps(switch))
        old = await session(capabilities=["window.read.v1", "window.chain.v1"])
        old.bound_window = "chat"
        with pytest.raises(ValueError):
            await old.receive(json.dumps(switch))
    asyncio.run(run())


def test_selected_delete_requires_editor_and_rechecks_after():
    from freefall.brain.window_progress import needs_observation
    from freefall.elements import ElementTable
    select, delete, click = LineParser(window_chain=True).feed("press ctrl+a\npress backspace\nclick 50 20\n")
    t = ElementTable("t", 1, 128, 96, {1: dict(role="AXButton")})
    assert needs_observation(select, delete, t)
    t.elements[1]["role"] = "AXTextField"
    assert not needs_observation(select, delete, t)
    assert needs_observation(delete, click, t)
    assert needs_observation(click, delete, t)


def test_repeated_incomplete_selection_replans():
    from io import BytesIO
    from PIL import Image
    from freefall.brain.window_progress import WindowProgress
    from freefall.types import Frame
    data = BytesIO()
    Image.new("L", (64, 48), 80).save(data, "JPEG")
    frame = Frame(data.getvalue(), 64, 48, 0)
    progress = WindowProgress()
    prefix = [("click", (5, 4)), ("press", "press ctrl+a")]
    shifted = [("click", (14, 4)), prefix[-1]]
    progress.record("chat", frame, None, shifted, False, checkpoint=[("press backspace", None)])
    for i in range(3):
        pending = [("press backspace", None)] + ([("click", None)] if i == 1 else [])
        status = progress.record("chat", frame, None, prefix, False, checkpoint=pending)
        assert status[0] == "warn"
    assert not progress.blocked("chat", frame, None, shifted)
    assert progress.blocked("chat", frame, None, prefix)
    assert not progress.blocked("dialog", frame, None, prefix)
    progress.record("chat", frame, None, [("type",)], False)
    assert not progress.blocked("chat", frame, None, prefix)


def test_window_labels_keep_text_without_advertising_hidden_hit_points():
    from freefall.elements import ElementTable
    t = ElementTable("t", 1, 128, 96, {
        1: dict(role="AXStaticText", title="Updates", x=10, y=10, w=40, h=10),
        2: dict(role="AXButton", title="Check", x=10, y=40, w=40, h=10),
    })
    label, button = t.lines(button_titles=True)
    assert "Updates" in label and "label only" in label and "@" not in label
    assert 'tap "Check" @30,45' in button
    assert "@30,15" in t.lines()[0]


def test_scroll_loop_warns_on_revisits_and_resets_on_navigation():
    from io import BytesIO
    from PIL import Image
    from freefall.brain.window_progress import WindowProgress
    from freefall.types import Frame
    progress = WindowProgress()

    def scroll(color, scope="app"):
        buf = BytesIO()
        Image.new("L", (64, 48), color).save(buf, "JPEG")
        frame = Frame(buf.getvalue(), 64, 48, 0)
        return progress.record(scope, frame, None, [("scroll", color)], False, checkpoint=True)

    for color in [10, 30, 50, 70, 90, 110, 90]:
        assert not scroll(color)
    assert scroll(110)[0] == "warn"
    assert not scroll(110, "dialog")
    assert not scroll(110, "dialog")
    assert scroll(110, "dialog")[0] == "warn"
    progress.record("dialog", Frame(b"", 64, 48, 0), None, [("click", 1)], False)
    assert not scroll(110, "dialog")


def test_dialog_review_requires_ack_and_same_origin():
    from freefall.brain.window_progress import ActionReview
    from freefall.types import Frame
    from freefall.act.executor import ExecResult
    from freefall.commands import parse_line
    r = ActionReview("Send document to the group")
    for seq, name in enumerate(["Open", "Keep both"], 1):
        f = Frame(b"prior", 128, 96, seq, seq=seq)
        f.meta["screen_buttons"] = [dict(title=name, x=40, y=30)]
        c = parse_line("click 40 30")
        r.remember("app", True, "screen", f, None, [(c, ExecResult(c, posted_t=seq))])
    now = Frame(b"current", 128, 96, 4, seq=4)
    assert not r.review_due("app", True, now)
    assert r.review_due("app", False, now)
    note, images = r.evidence(now)
    assert "keep both" in note and "numeric suffix" in note and [i.seq for i in images] == [4, 1, 2]
    assert not r.review_due("app", False, now)
    r.remember("app", True, "screen", f, None, [(c, ExecResult(c, posted_t=2, error="stale_target"))])
    assert not r.review_due("app", False, now)
    assert not r.review_due("other", False, now) and not r.dialog


@pytest.mark.parametrize("case", ["panel", "drag", "dialog", "screen_dialog", "escape", "select_drag"])
def test_dynamic_panel_drag_and_return_review(monkeypatch, tmp_path, case):
    from io import BytesIO
    from PIL import Image
    from freefall.providers.fake import FakeProvider
    from freefall.types import Frame
    monkeypatch.setattr("freefall.safety.acting.lock_path", lambda: tmp_path / "acting.lock")

    async def run():
        s = await session(capabilities=["window.read.v1", "window.chain.v1", "screen.controls.v1",
                                        "screen.sequence.v1", "screen.drag.v1", "screen.panel.v1"])
        data = BytesIO()
        Image.new("RGB", (128, 96), "white").save(data, "JPEG")

        def push():
            f = Frame(data.getvalue(), 128, 96, s.clock.now())
            if case == "screen_dialog" and s.ring.latest(1):
                result = BytesIO()
                Image.new("RGB", (128, 96), "green").save(result, "JPEG")
                f.jpeg = result.getvalue()
            f.meta["screen_buttons"] = [dict(title=str(n), x=10*n, y=30) for n in range(1, 6)]
            s.ring.push(f)
        push()
        done = 'done "verified"'
        if case == "panel":
            taps = [f'tap "{i}" @{10*i},30' for i in [1, 2, 3, 4, 5] * 4]
            script = ['plan {"judge":"initial","remaining":"read result"}\n' + "\n".join(taps), done, done]
        elif case == "drag":
            script = ["drag 18 20 18 64", "drag 34 20 34 64", done]
        elif case == "select_drag":
            script = ["drag 18 20 18 64", "click 20 30", "drag 34 20 34 64", done]
        elif case == "escape":
            script = ["press escape", done]
        elif case == "screen_dialog":
            s.state["frontmost_app"] = "chat"
            script = ["click 10 30", "click 20 30", "click 30 30", done]
        else:
            s.suspended_window = "chat"
            script = ["click 20 30", "click 30 30", done]
        model = FakeProvider(script=script)
        brain = s.brain(model=model)
        brain.cfg.replan_check = brain.cfg.verify_done = False
        brain.cfg.max_turns = 4
        brain._settle = AsyncMock(return_value=False)
        sent = []

        async def reply(key, kind, timeout, **data):
            if kind == "confirm.request":
                return True
            item, = data["cmds"]
            sent.append(item)
            if case == "screen_dialog":
                s.state["frontmost_app"] = "picker" if len(sent) < 3 else "chat"
            if case == "dialog" and len(sent) == 2:
                s.suspended_window, s.bound_window = None, "chat"
            push()
            return dict(ok=True)
        s.request = reply
        task = {"panel": "Use the visible buttons", "drag": "Move object down", "dialog": "Send my file",
                "select_drag": "Move an object", "escape": "Dismiss the menu",
                "screen_dialog": "Send my file"}[case]
        result = await brain.run(task)
        assert result.status == "done", (sent, result)
        if case == "panel":
            assert len(sent) == 21 and sent[19]["action_index"] == 20 and sent[19]["turn_id"] == 1
            assert "Judge the original" in model.calls[-1]["messages"][0].content
        elif case == "drag":
            assert not sent[0].get("system_drag") and sent[1]["system_drag"]
            assert "no visible movement" in model.calls[1]["messages"][-1].content
        elif case == "escape":
            assert [c["line"] for c in sent] == ["press escape", done]
        elif case == "select_drag":
            assert not sent[1].get("system_drag") and sent[2]["system_drag"]
        elif case == "screen_dialog":
            assert "system picker" in model.calls[1]["messages"][-1].content
            assert model.calls[3]["images"] == 4
        else:
            assert "numeric suffix" in model.calls[2]["messages"][0].content
            assert model.calls[2]["images"] == 3
    asyncio.run(run())


def test_copied_tap_requires_exact_coordinate_suffix():
    parser = LineParser(window_planning=True, screen_buttons={"Key": (40, 30)}, width=128, height=96)
    good, bad = parser.feed('tap "Key" @40,30\ntap "Key" @41,30\n')
    assert good.raw == "click 40 30" and isinstance(bad, Rejected)


def test_menu_zoom_once_and_drag_retry_expires_on_context_change():
    from freefall.brain.window_progress import ActionReview
    from freefall.types import Frame
    from freefall.act.executor import ExecResult
    from freefall.commands import parse_line
    review = ActionReview("Upload a file")
    cmd = parse_line("click 40 30")
    for seq in (1, 2):
        frame = Frame(b"", 128, 96, seq, seq=seq)
        review.remember("app", False, "app", frame, None, [(cmd, ExecResult(cmd, posted_t=seq))])
    now = Frame(b"", 128, 96, 3, seq=3)
    assert review.menu_zoom("app", now) == (40, 30)
    assert review.menu_zoom("app", now) is None
    assert review.screen_origin("picker", now) == ("app", True)
    assert review.screen_origin("picker", Frame(b"", 128, 96, 90)) == ("picker", False)
    review.drag_retry = ("app", 128, 96, 2)
    review.misses = 1
    assert review.retry_ready("app", now)
    assert not review.retry_ready("other", now)
    assert not review.retry_ready("app", now)


@pytest.mark.parametrize("case", ["visual", "premature_close", "ax", "still", "old", "delayed"])
def test_outgoing_dialog_and_bounded_replan(monkeypatch, tmp_path, case):
    from io import BytesIO
    from PIL import Image
    from freefall.providers.fake import FakeProvider
    from freefall.types import Frame
    monkeypatch.setattr("freefall.safety.acting.lock_path", lambda: tmp_path / "acting.lock")

    async def run():
        s = await session(capabilities=["window.read.v1", "window.chain.v1", "screen.controls.v1",
                                        "screen.sequence.v1"], confirmations=False)
        s.state["frontmost_app"] = "chat"
        sent = []

        def push(late=False):
            data = BytesIO()
            color = "white" if case == "still" else ["white", "blue", "gray", "green"][min(len(sent), 3)]
            if len(sent) == 2 and case in ("old", "delayed"):
                color = "green" if late and case == "delayed" else "white"
            Image.new("RGB", (128, 96), color).save(data, "JPEG")
            frame = Frame(data.getvalue(), 128, 96, s.clock.now(), changed=case != "still")
            if case == "ax" and len(sent) == 2:
                frame.meta["screen_buttons"] = [dict(title="新增文件", x=85, y=65)]
            s.ring.push(frame)

        async def reply(key, kind, timeout, **data):
            if kind == "confirm.request":
                return True
            item, = data["cmds"]
            sent.append(item["line"])
            if case != "still":
                s.state["frontmost_app"] = "picker" if len(sent) == 1 else "chat"
            push()
            if len(sent) == 2 and case in ("old", "delayed"):
                asyncio.get_running_loop().call_later(0.15, push, True)
            return dict(ok=True)

        push()
        s.request = reply
        lines = ["click 10 30", "double 40 30", "click 85 65", 'done "verified"']
        script = list(lines)
        if case in ("old", "delayed"):
            script = lines[:2] + [lines[-1], lines[-1]]
        elif case == "visual":
            script.insert(2, "inspect 20 10 90 70\nclick 100 12")
        elif case == "premature_close":
            script.insert(2, "click 100 12")
        elif case == "still":
            script = [f"click {x} 30" for x in (10, 30, 50, 70, 90)]
        model = FakeProvider(script=script)
        brain = s.brain(model=model)
        brain.cfg.replan_check = brain.cfg.verify_done = False
        brain.cfg.max_turns = 6
        brain._settle = AsyncMock(return_value=False)
        result = await brain.run("Send the selected file to the group")
        if case == "still":
            assert result.status == "stuck" and sent == script[:4], (result, sent)
            assert "Replan once" in model.calls[3]["messages"][-1].content
            assert model.calls[3]["images"] >= 2
            return
        if case in ("old", "delayed"):
            assert "source views are identical" in model.calls[2]["messages"][0].content
            assert len(model.calls) == 4
            assert result.status == ("no_effect" if case == "old" else "done"), result
            assert sent == (lines[:2] if case == "old" else lines[:2] + [lines[-1]])
            return
        assert result.status == "done" and sent == lines, (result, sent)
        if case == "premature_close":
            assert "click was NOT sent" in model.calls[3]["messages"][-1].content
        if case in ("visual", "premature_close"):
            assert "double-click" in model.calls[2]["messages"][0].content
            assert model.calls[2]["images"] == 3
            assert model.calls[3]["images"] >= 2
        assert "新增文件" in model.calls[-2]["messages"][0].content
        assert "current dialog" in model.calls[-2]["messages"][-1].content
        assert "numeric suffix" in model.calls[-1]["messages"][0].content
        assert model.calls[-1]["images"] == 4
    asyncio.run(run())


def test_submission_baseline_survives_menu_and_late_foreground_report():
    from freefall.act.executor import ExecResult
    from freefall.brain.window_progress import ActionReview
    from freefall.commands import parse_line
    from freefall.types import Frame

    review = ActionReview("Upload my document")
    click = parse_line("click 12 14")
    for seq, owner, temporary, image in [(1, None, False, b"original"), (2, "app", False, b"menu"),
                                          (3, "app", True, b"picker")]:
        before = Frame(image, 128, 96, seq, seq=seq)
        review.remember(owner, temporary, "screen", before, None, [(click, ExecResult(click, posted_t=seq))])
    after = Frame(b"original", 128, 96, 4, seq=4)
    assert review.review_due("app", False, after)
    assert review.unchanged(after)
    assert [f.seq for f in review.evidence(after)[1]] == [4, 1, 3]
    assert not review.unchanged(Frame(b"new", 128, 96, 5, seq=5))
    assert not review.unchanged(Frame(b"original", 128, 96, 100, seq=6))
    assert not review.review_due("other", False, after)
    assert review.baseline(after) is None


def _navigation_frame(seq, panel=False, shade=235):
    from io import BytesIO
    from PIL import Image, ImageDraw
    from freefall.types import Frame

    im = Image.new("L", (480, 320), shade)
    if panel:
        ImageDraw.Draw(im).rectangle((300, 85, 375, 115), fill=180)
    out = BytesIO()
    im.save(out, "JPEG")
    return Frame(out.getvalue(), 480, 320, seq, seq=seq)


def test_small_popup_dismissal_uses_current_target_and_preserves_repeat_guard():
    from freefall.act.executor import ExecResult
    from freefall.brain.window_progress import ActionReview, WindowProgress, action_key
    from freefall.commands import parse_line
    from freefall.elements import ElementTable

    review = ActionReview("Navigate to advanced preferences")
    a, b, back = _navigation_frame(1), _navigation_frame(2, True), _navigation_frame(3)
    row = dict(x=120, y=90, w=140, h=20, title="Advanced", role="AXButton")
    old = ElementTable("old", 2, 480, 320, {2: row})
    new = ElementTable("new", 3, 480, 320, {9: row})
    click = parse_line("click 340 76")
    target = Command("el_press", {"element": row}, "press #2")
    review.remember("app", False, "panel", a, None, [(click, ExecResult(click, posted_t=1))])
    nav = review.navigation
    assert not nav.feedback("panel", a, None)
    event, hint = nav.feedback("panel", b, old)
    assert event == "popup" and "press escape" in hint
    review.remember("app", False, "panel", b, old, [(target, ExecResult(target, posted_t=2))])
    event, hint = nav.feedback("panel", back, new)
    assert event == "dismissed" and "current #9" in hint and "#2" not in hint
    assert "current #" not in nav.feedback("panel", back, None)[1]
    assert not nav.feedback("other", back, new)
    assert not nav.feedback("panel", back, new)

    progress = WindowProgress()
    keys = [action_key(target)]
    for _ in range(4):
        progress.record("panel", b, old, keys, False)
    assert progress.blocked("panel", b, old, keys)
    assert not progress.blocked("panel", back, new, keys)


def test_navigation_cycle_and_invalid_evidence():
    from freefall.act.executor import ExecResult
    from freefall.brain.window_progress import NavigationReview
    from freefall.commands import parse_line

    nav = NavigationReview()
    a, b, back = _navigation_frame(1), _navigation_frame(2, shade=70), _navigation_frame(3)
    first, second = parse_line("click 48 50"), parse_line("click 150 200")
    one, two = (first, ExecResult(first, posted_t=1)), (second, ExecResult(second, posted_t=2))
    nav.remember("panel", a, None, [one])
    assert not nav.feedback("panel", b, None)
    nav.remember("panel", b, None, [two])
    assert nav.feedback("panel", back, None)[0] == "cycle"
    assert not nav.feedback("panel", _navigation_frame(60), None)
    for batch in ([one, two], [(first, ExecResult(first, error="stale_target"))]):
        nav.remember("panel", a, None, batch)
        assert not nav.feedback("panel", _navigation_frame(2, True), None)


def test_navigation_feedback_reaches_planner_without_replaying_click(monkeypatch, tmp_path):
    from freefall.providers.fake import FakeProvider

    monkeypatch.setattr("freefall.safety.acting.lock_path", lambda: tmp_path / "acting.lock")

    async def run():
        s = await session(capabilities=["window.read.v1", "window.chain.v1"], target_app="org.example")
        sent = []

        def push(panel):
            frame = _navigation_frame(len(sent) + 1, panel)
            frame.t = s.clock.now()
            s.ring.push(frame)

        push(False)
        script = ["click 340 76", "click 190 100", "click 190 100", 'done "Verified"']
        model = FakeProvider(script=script)
        brain = s.brain(model=model)
        brain.cfg.replan_check = brain.cfg.verify_done = False
        brain.cfg.max_turns = 4
        brain._settle = AsyncMock(return_value=False)

        async def reply(key, kind, timeout, **data):
            if kind == "confirm.request":
                return True
            item, = data["cmds"]
            sent.append(item["line"])
            push(len(sent) == 1)
            return dict(ok=True)

        s.request = reply
        result = await brain.run("Open the advanced settings panel")
        assert result.status == "done" and sent == script
        assert "AX controls behind it" in model.calls[1]["messages"][-1].content
        assert "only closed it" in model.calls[2]["messages"][-1].content

    asyncio.run(run())


def test_blocked_escape_preserves_visual_inspection_without_sending_suffix(monkeypatch, tmp_path):
    from freefall.providers.fake import FakeProvider

    monkeypatch.setattr("freefall.safety.acting.lock_path", lambda: tmp_path / "acting.lock")

    async def run():
        s = await session(capabilities=["window.read.v1", "window.chain.v1"], target_app="org.example")
        sent = []

        def push():
            frame = _navigation_frame(len(sent) + 1, True)
            frame.t = s.clock.now()
            s.ring.push(frame)

        push()
        model = FakeProvider(script=["press escape"] * 4 + [
            "press escape\nclick 120 160\ninspect 100 140 180 50", "click 88 110", 'done "Verified"'])
        brain = s.brain(model=model)
        brain.cfg.replan_check = brain.cfg.verify_done = False
        brain.cfg.max_turns = 7

        async def settle(*args, **kwargs):
            push()
            return False

        brain._settle = settle

        async def reply(key, kind, timeout, **data):
            if kind == "confirm.request":
                return True
            item, = data["cmds"]
            sent.append(item["line"])
            push()
            return dict(ok=True)

        s.request = reply
        result = await brain.run("Find an alternative route")
        assert result.status == "done", (result.error, sent)
        assert sent == ["press escape"] * 4 + ["click 88 110", 'done "Verified"']
        assert "Escape was sent" in model.calls[1]["messages"][-1].content
        context = model.calls[5]["messages"][-1].content
        assert "Escape withheld" in context and "click 120 160" in context
        assert "Zooms from the previous turn" in context, context

    asyncio.run(run())
