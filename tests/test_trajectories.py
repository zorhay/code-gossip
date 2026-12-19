"""Exercise the compression chain using evidence, fake text generation, and no audio."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from engine.trajectory.contracts import Observation, BatchSummary, InteractionSummary
from engine.trajectory.store import Store
from engine.trajectory.processor import Processor
from engine.trajectory import builders, runtime


@pytest.fixture
def store(tmp_path):
    result = Store(tmp_path / "trajectories.sqlite3")
    yield result
    result.close()


def add(store, event, now=100, agent="codex", session="one", **data):
    key = "conversation_id" if agent == "cursor" else "session_id"
    return store.collect(Observation.from_hook(agent, event, {key: session, **data}, now=now))


class Model:
    def __init__(self, narration="SILENT"):
        self.requests = []
        self.narration = narration

    def __call__(self, request):
        self.requests.append(request)
        return self.narration if request.purpose == "narration" else f"{request.purpose}: work toward the requested goal; outcome remains unverified."


def drain(store, sid, model, now=200, narrate=True, session_context=True):
    processor = Processor(store, model, narrate=narrate, session_context=session_context)
    for _ in range(100):
        if processor.step(sid, now) is None:
            return
    pytest.fail("Processor failed to become idle")


def test_two_persistent_trajectories_and_cross_interaction_context(store):
    sid = add(store, "UserPromptSubmit", turn_id="t1", prompt="Fix login")
    add(store, "PreToolUse", turn_id="t1", tool_name="Read", tool_input={"path": "auth.py"})
    model = Model()
    drain(store, sid, model, now=103)  # A quiet batch must be summarized before Stop arrives.
    add(store, "PostToolUse", now=104, turn_id="t1", tool_name="exec_command",
        tool_response={"exit_code": 1, "output": "Refresh race"})
    add(store, "Stop", now=105, turn_id="t1")
    add(store, "UserPromptSubmit", now=106, turn_id="t2", prompt="Keep the public API unchanged")
    add(store, "PostToolUse", now=107, turn_id="t2", tool_response={"exit_code": 0, "output": "tests pass"})
    add(store, "Stop", now=108, turn_id="t2")
    drain(store, sid, model)
    export = store.export(sid)
    assert len(export["interactions"]) == 2
    assert len(export["interaction_records"]) == 3
    assert len(export["session_records"]) == 2
    assert export["session"]["original_task"] == "Fix login"
    second = next(json.loads(r.user) for r in model.requests if r.purpose == "interaction"
                  and json.loads(r.user)["interaction_request"] == "Keep the public API unchanged")
    assert second["prior_session_trajectory"]["records"]
    assert second["original_session_task"] == "Fix login"
    assert all(n["status"] in ("silent", "superseded") for n in export["narrations"])


@pytest.mark.parametrize("agent,prompt,stop,turn_key", [
    ("claude", "UserPromptSubmit", "Stop", "prompt_id"),
    ("codex", "UserPromptSubmit", "Stop", "turn_id"),
    ("cursor", "beforeSubmitPrompt", "stop", "generation_id"),
])
def test_native_interaction_identity_and_raw_payload(store, agent, prompt, stop, turn_key):
    sid = add(store, prompt, agent=agent, **{turn_key: "a", "prompt": "Fix it"})
    add(store, "PostToolUse", agent=agent, **{turn_key: "a", "tool_response": {"content": [{"type": "text", "text": "Full result"}]}})
    add(store, stop, agent=agent, **{turn_key: "a"})
    drain(store, sid, Model())
    export = store.export(sid)
    assert export["interactions"][0]["source_id"] == "a"
    assert json.loads(export["events"][1]["payload"])["tool_response"]["content"][0]["text"] == "Full result"


def test_late_process_result_stays_with_original_interaction(store):
    sid = add(store, "UserPromptSubmit", prompt="First")
    add(store, "PostToolUse", tool_use_id="call1", tool_response={"session_id": 123, "output": "running"})
    add(store, "Stop")
    drain(store, sid, Model())
    add(store, "UserPromptSubmit", prompt="Second")
    add(store, "PostToolUse", tool_name="write_stdin", tool_input={"session_id": 123},
        tool_response={"exit_code": 0, "output": "done"})
    export = store.export(sid)
    assert export["events"][-1]["interaction_id"] == export["interactions"][0]["id"]
    drain(store, sid, Model())
    assert len(store.export(sid)["session_records"]) == 1


@pytest.mark.parametrize("poll_input", [None, {}, {"session_id": 123}])
def test_process_owner_wins_over_polling_turn_and_call(store, poll_input):
    sid = add(store, "UserPromptSubmit", turn_id="first", prompt="Run background tests")
    add(store, "PostToolUse", turn_id="first", tool_use_id="launch",
        tool_response={"session_id": 123, "output": "running"})
    add(store, "Stop", turn_id="first")
    drain(store, sid, Model())
    first = store.export(sid)["interactions"][0]["id"]
    previous = store.export(sid)["session_records"][0]["through_batch"]
    add(store, "UserPromptSubmit", now=201, turn_id="second", prompt="Inspect another file")
    if poll_input is not None:
        add(store, "PreToolUse", now=202, turn_id="second", tool_use_id="poll",
            tool_name="write_stdin", tool_input=poll_input)
    add(store, "PostToolUse", now=203, turn_id="second", tool_use_id="poll",
        tool_name="write_stdin", tool_input={"session_id": 123},
        tool_response={"exit_code": 0, "output": "background tests passed"})
    assert store.export(sid)["events"][-1]["interaction_id"] == first
    model = Model()
    drain(store, sid, model, now=206)
    # The current request may see a linked excerpt before the owner is summarized.
    owners = [json.loads(r.user)["interaction_request"] for r in model.requests
              if r.purpose == "interaction" and "background tests passed" in str(json.loads(r.user)["batch_events"])]
    assert owners == ["Run background tests"]
    assert store.export(sid)["session_records"][0]["through_batch"] > previous
    assert store.export(sid)["interactions"][1]["request"] == "Inspect another file"


def test_call_owner_wins_over_current_turn_without_process_reference(store):
    sid = add(store, "UserPromptSubmit", turn_id="first", prompt="First")
    add(store, "PreToolUse", turn_id="first", tool_use_id="call1")
    add(store, "UserPromptSubmit", turn_id="second", prompt="Second")
    add(store, "PostToolUse", turn_id="second", tool_use_id="call1", tool_response={"output": "late"})
    result = store.export(sid)
    assert result["events"][-1]["interaction_id"] == result["interactions"][0]["id"]


def test_new_prompt_ignores_previous_tool_ownership(store):
    sid = add(store, "UserPromptSubmit", turn_id="first", prompt="First")
    add(store, "PostToolUse", turn_id="first", tool_use_id="call1", tool_response={"session_id": 123})
    add(store, "UserPromptSubmit", turn_id="second", prompt="Second", tool_use_id="call1",
        tool_input={"session_id": 123})
    result = store.export(sid)
    assert len(result["interactions"]) == 2
    assert result["events"][-1]["interaction_id"] == result["interactions"][1]["id"]


def test_prompt_after_its_first_tool_closes_older_interaction(store):
    sid = add(store, "UserPromptSubmit", turn_id="first", prompt="First task")
    add(store, "PreToolUse", now=101, turn_id="second", tool_name="Read")
    add(store, "UserPromptSubmit", now=102, turn_id="second", prompt="Second task")
    first, second = store.export(sid)["interactions"]
    assert first["status"] == "superseded"
    assert store.next_batch(sid)["closed"]
    assert second["request"] == "Second task" and second["status"] == "active"
    add(store, "Stop", now=103, turn_id="second")
    add(store, "PostToolUse", now=104, tool_name="Read")
    drain(store, sid, Model())
    result = store.export(sid)
    assert [e["interaction_id"] for e in result["events"]] == [first["id"]] + [second["id"]] * 3 + [None]
    assert [r["interaction_id"] for r in result["session_records"]] == [first["id"], second["id"]]


def test_delayed_older_prompt_does_not_close_newer_request(store):
    sid = add(store, "PreToolUse", turn_id="first", tool_name="Read")
    add(store, "UserPromptSubmit", turn_id="second", prompt="Current")
    add(store, "UserPromptSubmit", turn_id="first", prompt="Delayed")
    add(store, "PostToolUse", tool_name="Read")
    result = store.export(sid)
    assert [i["status"] for i in result["interactions"]] == ["superseded", "active"]
    assert result["events"][-1]["interaction_id"] == result["interactions"][1]["id"]


@pytest.mark.parametrize("repeats", [1, 1000])
def test_cursor_subagent_findings_reach_builder_with_size_bound(store, repeats):
    sid = add(store, "beforeSubmitPrompt", agent="cursor", generation_id="turn", prompt="Fix login")
    task = "Trace the expired-token retry"
    summary = "The retry reuses an expired token after TimeoutError. " * repeats
    add(store, "subagentStop", agent="cursor", generation_id="turn", subagent_type="explore",
        status="completed", task=task, description="Inspecting authentication", summary=summary,
        duration_ms=45000, message_count=12, tool_call_count=8, loop_count=0, modified_files=[])
    model = Model()
    drain(store, sid, model)
    request = next(json.loads(r.user) for r in model.requests if r.purpose == "interaction")
    evidence = next(e["evidence"] for e in request["batch_events"] if e["event"] == "subagentStop")
    text = json.dumps(evidence, ensure_ascii=False)
    assert task in text
    assert "retry reuses an expired token after TimeoutError" in text
    assert len(text.encode()) <= 8000
    assert bool(evidence.get("truncated")) == (repeats > 1)


def test_unknown_session_is_not_invented_and_unknown_interaction_is_retained(store):
    assert Observation.from_hook("codex", "PostToolUse", {"cwd": "/same/project"}) is None
    sid = add(store, "PostToolUse", tool_input={"cmd": "ls"})
    event = store.export(sid)["events"][0]
    assert event["interaction_id"] is None
    assert store.next_batch(sid) is None


def test_retries_do_not_duplicate_evidence_or_summaries(store):
    sid = add(store, "UserPromptSubmit", prompt="Fix", event_id="e1")
    add(store, "UserPromptSubmit", prompt="Fix", event_id="e1")
    add(store, "Stop")
    failing = Processor(store, Mock(side_effect=TimeoutError))
    with pytest.raises(TimeoutError):
        failing.step(sid, 200)
    assert len(store.export(sid)["events"]) == 2
    assert not store.export(sid)["interaction_records"]
    drain(store, sid, Model())
    drain(store, sid, Model())
    result = store.export(sid)
    assert len(result["interaction_records"]) == len(result["session_records"]) == 1


def test_concurrent_ingestion_and_session_isolation(store):
    sid = add(store, "UserPromptSubmit", turn_id="t", prompt="A")
    other = add(store, "UserPromptSubmit", session="two", turn_id="t", prompt="B")
    def collect(n):
        writer = Store(store.path)
        try:
            add(writer, "PostToolUse", turn_id="t", event_id=f"event{n}", tool_response={"output": str(n)})
        finally:
            writer.close()
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(collect, range(40)))
    drain(store, sid, Model())
    assert len(store.export(sid)["events"]) == 41
    assert len(store.export(other)["events"]) == 1
    assert len(store.export(sid)["interaction_records"]) == 3


def test_pending_results_do_not_claim_success_and_grounding_is_in_prompt(store):
    sid = add(store, "UserPromptSubmit", prompt="Run tests")
    add(store, "PostToolUse", tool_response={"session_id": 99, "output": "running"})
    model = Model()
    drain(store, sid, model)
    request = next(r for r in model.requests if r.purpose == "interaction")
    assert "A tool starting is not success" in request.system
    assert "running" in request.user
    assert not store.export(sid)["session_records"]


def test_rollup_result_is_rejected_if_late_evidence_arrives(store):
    sid = add(store, "UserPromptSubmit", turn_id="t", prompt="Fix")
    add(store, "Stop", turn_id="t")
    processor = Processor(store, Model(), narrate=False)
    assert processor.step(sid, 200) == "batch"
    rollup = store.next_rollup(sid)
    add(store, "PostToolUse", now=201, turn_id="t", tool_response={"output": "late failure"})
    assert not store.commit_rollup(InteractionSummary(rollup["id"], rollup["through_batch"], "old"), 202)
    drain(store, sid, Model(), now=204)
    assert len(store.export(sid)["session_records"]) == 1


@pytest.mark.parametrize("compacted", [False, True])
def test_followup_sees_late_result_while_existing_rollup_is_outdated(store, compacted):
    sid = add(store, "UserPromptSubmit", turn_id="first", prompt="Run tests.")
    add(store, "Stop", turn_id="first")
    drain(store, sid, lambda request: '{"summary":"Tests still running.","commentary":""}')
    if compacted:
        store.save_context("session", sid, "Tests still running.", 1, store.generation(sid))
    add(store, "PostToolUse", turn_id="first", now=201, tool_response={"exit_code": 1})
    add(store, "UserPromptSubmit", turn_id="second", now=202, prompt="Can we ship?")
    prompts = []

    def generate(request):
        assert request.purpose == "interaction"
        prompts.append(json.loads(request.user))
        if len(prompts) == 1:
            return '{"summary":"Logout test failed.","commentary":""}'
        return '{"summary":"Do not ship.","commentary":"Hold the release."}'

    p = Processor(store, generate)
    assert p.step(sid, 204, allow_rollup=False) == "batch"
    assert p.step(sid, 204, allow_rollup=False) == "narration"
    previous = prompts[-1]["prior_session_trajectory"]
    assert previous["context"] == ""
    assert previous["records"][0]["summary"] == "Logout test failed."
    assert store.next_rollup(sid)


def test_compaction_keeps_records_and_recent_evidence(store):
    sid = add(store, "UserPromptSubmit", prompt="Fix")
    for n in range(8):
        add(store, "PostToolUse", now=100 + n * 20)
        batch = store.next_batch(sid)
        store.seal_due(sid, 120 + n * 20)
        store.commit_batch(BatchSummary(batch["id"], "evidence " * 220), 120 + n * 20)
    iid = store.export(sid)["interactions"][0]["id"]
    view = Processor(store, Model()).context("interaction", iid)
    assert len(view["records"]) == 4
    assert view["context"]
    assert len(store.export(sid)["interaction_records"]) == 8


def test_ingestion_needs_neither_provider_nor_speech(tmp_path, monkeypatch):
    (tmp_path / "configs").mkdir()
    (tmp_path / "configs/config.json").write_text(json.dumps({"voice_profile": "narrator", "voice_on": False, "soundbar_mode": "ai"}))
    monkeypatch.delenv("CODE_GOSSIP_INTERNAL", raising=False)
    sid = runtime.observe("codex", "UserPromptSubmit", {"session_id": "test", "prompt": "Fix"}, root=tmp_path, launch=False)
    store = Store(tmp_path / "state/trajectories.sqlite3")
    assert len(store.export(sid)["events"]) == 1
    store.close()
    monkeypatch.setenv("CODE_GOSSIP_INTERNAL", "1")
    assert runtime.observe("codex", "UserPromptSubmit", {"session_id": "internal"}, root=tmp_path) is None


def test_delivery_history_records_failure_not_success(store):
    sid = add(store, "UserPromptSubmit", prompt="Fix")
    add(store, "Stop")
    drain(store, sid, Model(narration="Tests still fail."))
    item = store.next_delivery()
    store.delivery_status(item["id"], "failed", 201)
    assert store.delivered(sid) == []
    store.delivery_status(item["id"], "completed", 202)
    assert store.delivered(sid) == ["Tests still fail."]


def test_single_worker_lock_and_idle_batch_policy(store, tmp_path):
    first = runtime.lock(tmp_path, "session-1.lock")
    assert runtime.lock(tmp_path, "session-1.lock") is None
    first.close()
    second = runtime.lock(tmp_path, "session-1.lock")
    assert second is not None
    second.close()
    sid = add(store, "UserPromptSubmit", prompt="Fix", now=100)
    processor = Processor(store, Model())
    assert processor.step(sid, 100.49) is None
    assert processor.step(sid, 100.5) == "batch"


def test_silence_extends_debounce_but_stop_is_immediate(store):
    sid = add(store, "UserPromptSubmit", prompt="Investigate")
    p = Processor(store, lambda _: '{"summary":"Still reading.","commentary":""}')
    assert p.step(sid, 100.5) == "silent"
    add(store, "PostToolUse", now=101, tool_name="Read")
    assert p.step(sid, 103.99) is None
    assert p.step(sid, 104) == "silent"
    add(store, "Stop", now=104.1)
    assert p.step(sid, 104.1) == "silent"
    assert len(store.export(sid)["interaction_records"]) == 3


@pytest.mark.parametrize("line", ["", "SILENT", "A test   failed."])
def test_one_call_records_the_batch_and_decides_whether_to_speak(store, line):
    sid = add(store, "UserPromptSubmit", prompt="Test login.")
    add(store, "Stop")
    calls = []

    def generate(req):
        calls.append(req)
        return json.dumps({"summary": "A failure was observed.", "commentary": line})

    p = Processor(store, generate, style="Friendly colleague")
    assert p.step(sid, 100) == ("narration" if line.startswith("A") else "silent")
    assert p.step(sid, 100, allow_rollup=False) is None
    assert [r.purpose for r in calls] == ["interaction"]
    assert "Friendly colleague" in calls[0].system and "already_spoken" in calls[0].user
    row = store.export(sid)["interaction_records"][0]
    assert "commentary" not in row and row["summary"] == "A failure was observed."
    if line.startswith("A"):
        assert store.next_delivery()["text"] == "A test failed."
    else:
        assert store.next_delivery() is None
    assert store.next_rollup(sid)


@pytest.mark.parametrize("commentary", [None, {}, "x" * 801])
def test_malformed_line_does_not_lose_or_repeat_a_good_summary(store, commentary):
    sid = add(store, "UserPromptSubmit", prompt="Check build")
    calls = []

    def answer(req):
        calls.append(req.purpose)
        if req.purpose == "interaction":
            return json.dumps({"summary": "Build failed.", "commentary": commentary})
        return "Build failed."

    drain(store, sid, answer)
    assert calls == ["interaction", "narration"]
    assert store.next_delivery()["text"] == "Build failed."
    assert len(store.export(sid)["interaction_records"]) == 1


def test_new_turn_during_combined_call_cannot_speak_the_stale_line(store):
    sid = add(store, "UserPromptSubmit", prompt="First")
    add(store, "Stop")

    def respond(req):
        add(store, "UserPromptSubmit", prompt="Second", now=101)
        return '{"summary":"First task done.","commentary":"Please approve the old task."}'

    assert Processor(store, respond).step(sid, 100) == "batch"
    assert store.next_delivery() is None
    assert len(store.export(sid)["interaction_records"]) == 1


def test_late_evidence_arriving_during_combined_call_prevents_stale_speech(store):
    sid = add(store, "UserPromptSubmit", turn_id="one", prompt="Verify login.")
    add(store, "Stop", turn_id="one")
    drain(store, sid, Model())
    add(store, "UserPromptSubmit", turn_id="two", now=201, prompt="Ship now?")
    calls = []

    def generate(request):
        calls.append(request)
        if len(calls) == 1:
            add(store, "PostToolUse", turn_id="one", now=203, tool_response={"exit_code": 1})
            return '{"summary":"Awaiting the suite.","commentary":"No results yet."}'
        if request.purpose == "interaction":
            return '{"summary":"Failed.","commentary":""}'
        assert json.loads(request.user)["late_result"]["summary"] == "Failed."
        return "Hold the release."

    p = Processor(store, generate)
    assert p.step(sid, 202) == "batch"
    assert store.next_delivery() is None
    assert p.step(sid, 203) == "batch"
    assert p.step(sid, 203) == "narration"
    assert store.next_delivery()["text"] == "Hold the release."


def test_combined_late_decision_uses_both_requests_without_waiting_for_rollup(store):
    sid = add(store, "UserPromptSubmit", turn_id="one", prompt="Test login.")
    add(store, "Stop", turn_id="one")
    drain(store, sid, Model())
    add(store, "UserPromptSubmit", turn_id="two", now=201, prompt="Ship now?")
    add(store, "PostToolUse", turn_id="one", now=201.3, tool_response={"exit_code": 1})
    calls = []

    def generate(request):
        assert request.purpose == "interaction"
        calls.append(json.loads(request.user))
        if len(calls) == 1:
            return '{"summary":"Logout failed.","commentary":"Obsolete response."}'
        assert calls[-1]["late_result"]["summary"] == "Logout failed."
        return '{"summary":"Hold the release.","commentary":"Do not ship yet."}'

    p = Processor(store, generate)
    assert p.step(sid, 202, allow_rollup=False) == "batch"
    assert store.next_delivery() is None
    assert p.step(sid, 202, allow_rollup=False) == "narration"
    assert p.step(sid, 202, allow_rollup=False) is None
    item = store.next_delivery()
    assert item["text"] == "Do not ship yet." and item["target_batch_id"]
    assert store.delivery_current(item) and store.next_rollup(sid)


@pytest.mark.parametrize("text", ["abc", "😀", '\\"'])
def test_large_payload_is_explicitly_truncated(text):
    event = Observation.from_hook("codex", "PostToolUse", {"session_id": "x", "tool_response": {"output": text * 100000}})
    assert json.loads(event.payload)["truncated"]
    assert len(event.payload.encode()) < 65536


def test_expiry_cascades_through_both_trajectories(store):
    sid = add(store, "UserPromptSubmit", prompt="Old", now=1)
    add(store, "Stop", now=2)
    drain(store, sid, Model(), now=3)
    store.prune(now=8 * 86400)
    assert store.session(sid) is None
    assert store.rows("SELECT * FROM interaction_records") == []
    assert store.rows("SELECT * FROM session_records") == []


def test_representative_trace_replay():
    from engine.trajectory.replay import replay
    fixture = json.loads((Path(__file__).parent / "fixtures/trajectory-session.json").read_text())
    result = replay(fixture)
    session = result["sessions"][0]
    assert len(session["interaction_records"]) == 4
    assert len(session["session_records"]) == 2
    assert len(session["narrations"]) == 4
    assert [n["status"] for n in session["narrations"]] == ["silent", "completed", "silent", "completed"]
    assert "full test suite was not run" in session["interaction_records"][-1]["summary"]
    assert [r["purpose"] for r in result["requests"]] == ["interaction", "interaction", "session"] * 2
    batches = [r["input"] for r in result["requests"] if r["purpose"] == "interaction"]
    assert batches[1]["already_spoken"] == []
    assert batches[-1]["already_spoken"] == [fixture["responses"]["interaction"][1]["commentary"]]
    assert batches[-1]["interaction_request"] == fixture["events"][5]["data"]["prompt"]
    assert batches[-1]["prior_session_trajectory"]["records"][0]["completed"] == "Reproduced the failure."
    assert batches[-1]["interaction_trajectory_so_far"]["records"][0]["remaining"] == "Verify the behavior."


def test_codex_quiet_result_is_collected_before_audio_filter(tmp_path):
    import codex
    payload = {"session_id": "x", "hook_event_name": "PostToolUse", "tool_name": "Read", "tool_response": {"text": "evidence"}}
    with patch("engine.trajectory.runtime.observe") as observe, patch.object(codex.subprocess, "run") as audio:
        codex.dispatch(payload, tmp_path)
    observe.assert_called_once_with("codex", "PostToolUse", payload, root=tmp_path)
    audio.assert_not_called()


def test_collection_failure_does_not_disable_claude_audio(tmp_path):
    import claude
    with patch("engine.trajectory.runtime.observe", side_effect=RuntimeError), patch.object(claude.subprocess, "run") as audio:
        claude.dispatch({"hook_event_name": "Stop", "session_id": "x"}, tmp_path)
    audio.assert_called_once()


def test_internal_provider_calls_do_not_reenter_hooks(tmp_path, monkeypatch):
    import codex
    import claude
    monkeypatch.setenv("CODE_GOSSIP_INTERNAL", "1")
    with patch("engine.trajectory.runtime.observe") as observe, patch("subprocess.run") as audio:
        codex.dispatch({"hook_event_name": "Stop"}, tmp_path)
        claude.dispatch({"hook_event_name": "Stop"}, tmp_path)
    observe.assert_not_called()
    audio.assert_not_called()


def test_worker_flushes_last_batch_without_another_hook(tmp_path, monkeypatch):
    from engine import llm
    clock = [100.0]
    monkeypatch.setattr(runtime.time, "time", lambda: clock[0])
    monkeypatch.setattr(runtime.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(runtime, "start", Mock())
    monkeypatch.setattr(llm, "client", lambda config: Model())
    (tmp_path / "configs").mkdir()
    (tmp_path / "configs/config.json").write_text('{"voice_on":true,"voice_profile":"narrator"}')
    store = Store(tmp_path / "state/trajectories.sqlite3")
    sid = add(store, "UserPromptSubmit", prompt="Fix", now=100)
    runtime.work(tmp_path, sid)
    assert 100.5 <= clock[0] <= 100.61
    assert len(store.export(sid)["interaction_records"]) == 1
    assert len(store.export(sid)["session_records"]) == 0
    store.close()


@pytest.mark.parametrize("summary_count", [8, 13])
def test_worker_stops_new_requests_when_disabled_during_compaction(tmp_path, monkeypatch, summary_count):
    from engine import llm
    config_file = tmp_path / "configs/config.json"
    config_file.parent.mkdir()
    config_file.write_text('{"voice_on":true,"voice_profile":"narrator","soundbar_mode":"ai"}')
    monkeypatch.setattr(runtime.time, "time", lambda: 1000)
    sleep = Mock()
    monkeypatch.setattr(runtime.time, "sleep", sleep)
    monkeypatch.setattr(runtime, "start", Mock())
    model = Model()

    def generate(request):
        result = model(request)
        if len(model.requests) == 1:
            assert request.purpose == "compress"
            config_file.write_text('{"voice_on":false,"voice_profile":"narrator","soundbar_mode":"effects"}')
        return result

    monkeypatch.setattr(llm, "client", lambda config: generate)
    store = Store(tmp_path / "state/trajectories.sqlite3")
    try:
        sid = add(store, "UserPromptSubmit", turn_id="turn", prompt="Fix", now=100)
        for n in range(summary_count):
            add(store, "PostToolUse", now=100 + n * 20, turn_id="turn")
            batch = store.next_batch(sid)
            store.seal_due(sid, 120 + n * 20)
            store.commit_batch(BatchSummary(batch["id"], "Prior evidence. " * 120), 120 + n * 20)
        add(store, "PostToolUse", now=500, turn_id="turn", tool_response={"output": "new evidence"})
        pending = store.next_batch(sid)["id"]
        events = store.export(sid)["events"]
        runtime.work(tmp_path, sid)
        assert [r.purpose for r in model.requests] == ["compress"]
        assert store.next_batch(sid)["id"] == pending
        assert store.next_batch(sid)["attempts"] == 0
        assert store.next_batch(sid)["error"] == ""
        assert len(store.export(sid)["interaction_records"]) == summary_count
        sleep.assert_not_called()

        # Re-enable AI while muted: the retained batch must still be processed.
        config_file.write_text('{"voice_on":false,"voice_profile":"narrator","soundbar_mode":"ai"}')
        runtime.work(tmp_path, sid)
        assert store.next_batch(sid) is None
        assert len(store.export(sid)["interaction_records"]) == summary_count + 1
        assert store.export(sid)["events"] == events
    finally:
        store.close()


def test_raw_storage_limit_preserves_trajectory(store):
    sid = add(store, "UserPromptSubmit", prompt="Fix")
    add(store, "PostToolUse", tool_response={"output": "large log " * 1000})
    add(store, "Stop")
    drain(store, sid, Model())
    store.limit_payloads(sid, limit=1000)
    export = store.export(sid)
    assert len(export["interaction_records"]) == len(export["session_records"]) == 1
    assert any(json.loads(e["payload"]).get("evicted") for e in export["events"])


def test_cli_provider_marks_its_own_hook_origin():
    from engine import llm
    with patch.object(llm.subprocess, "run", return_value=Mock(returncode=0, stdout="summary")) as run:
        assert llm._call_claude_cli("model", "system", "user") == "summary"
    assert run.call_args.kwargs["env"]["CODE_GOSSIP_INTERNAL"] == "1"
    command = run.call_args.args[0]
    assert command[command.index("--tools") + 1] == ""
    assert "--strict-mcp-config" in command and "--no-session-persistence" in command
    assert "user" in run.call_args.kwargs["input"] and "user" not in " ".join(command)
    assert not Path(run.call_args.kwargs["cwd"]).exists()


def test_speech_acknowledges_actual_player_failure():
    from engine import speech
    import subprocess
    with patch.object(speech.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "say")):
        assert speech.speak_say("hello", "Tara", 100) is False


def test_new_interaction_supersedes_pending_speech(store):
    sid = add(store, "UserPromptSubmit", prompt="First")
    add(store, "Stop")
    drain(store, sid, Model(narration="First result"))
    item = store.next_delivery()
    assert store.delivery_current(item)
    add(store, "UserPromptSubmit", prompt="Second")
    assert not store.delivery_current(item)


def test_late_old_result_updates_memory_without_superseding_current_speech(store):
    sid = add(store, "UserPromptSubmit", turn_id="first", prompt="First")
    add(store, "Stop", turn_id="first")
    drain(store, sid, Model(narration="First result"))
    add(store, "UserPromptSubmit", turn_id="second", prompt="Second")
    add(store, "Stop", turn_id="second")
    drain(store, sid, Model(narration="Second result"))
    add(store, "PostToolUse", now=201, turn_id="first", tool_response={"output": "late result"})
    model = Model(narration="Late first result")
    drain(store, sid, model, now=204)
    assert len(store.export(sid)["interaction_records"]) == 3
    assert len(store.export(sid)["session_records"]) == 2
    assert store.next_delivery()["text"] == "Second result"
    assert not any(r.purpose == "narration" for r in model.requests)


def test_crashed_speaker_is_not_replayed(store):
    sid = add(store, "UserPromptSubmit", prompt="First")
    add(store, "Stop")
    drain(store, sid, Model(narration="First result"))
    item = store.next_delivery()
    store.delivery_status(item["id"], "playing", 200)
    store.recover_delivery(201)
    assert store.next_delivery() is None
    assert store.export(sid)["narrations"][0]["status"] == "uncertain"


def test_subagent_evidence_keeps_its_parent_interaction(store):
    sid = add(store, "UserPromptSubmit", turn_id="first", prompt="First")
    add(store, "SubagentStart", turn_id="first", agent_id="child")
    add(store, "UserPromptSubmit", turn_id="second", prompt="Second")
    add(store, "PostToolUse", agent_id="child", turn_id="child-turn", tool_response={"output": "child result"})
    export = store.export(sid)
    assert len(export["interactions"]) == 2
    assert export["events"][-1]["interaction_id"] == export["interactions"][0]["id"]


def test_live_narrator_does_not_reserve_unused_playback_budget(tmp_path):
    import shutil
    import subprocess
    source = Path(__file__).resolve().parents[1] / "code-gossip"
    for name in ("engine/play.sh", "engine/playback_gate.py"):
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / name, target)
    (tmp_path / "configs").mkdir()
    (tmp_path / "configs/config.json").write_text('{"effects_on":false,"voice_on":true,"voice_profile":"narrator"}')
    result = subprocess.run(["bash", str(tmp_path / "engine/play.sh"), "read"], input='{"session_id":"x"}',
                            text=True, capture_output=True, timeout=5)
    assert result.returncode == 0
    assert not (tmp_path / "state/playback/state.json").exists()


def test_repeated_line_stays_silent_without_losing_trajectory_records(store):
    sid = add(store, "UserPromptSubmit", prompt="Fix")
    model = Model(narration="Tests still fail.")
    drain(store, sid, model, now=103)
    item = store.next_delivery()
    store.delivery_status(item["id"], "completed", 104)
    add(store, "PostToolUse", now=105, tool_response={"output": "same failure"})
    drain(store, sid, model, now=108)
    export = store.export(sid)
    assert len(export["interaction_records"]) == 2
    assert export["narrations"][-1]["status"] == "silent"


def test_return_after_expiry_starts_fresh_before_worker_prunes(store):
    sid = add(store, "UserPromptSubmit", now=0, prompt="Expired task", turn_id="old", event_id="start")
    add(store, "Stop", now=1, turn_id="old")
    drain(store, sid, Model("Expired speech"))
    store.delivery_status(store.next_delivery()["id"], "completed", 202)
    now = 8 * 86400
    sid = add(store, "UserPromptSubmit", now=now, prompt="New task", turn_id="new", event_id="start")
    model = Model()
    drain(store, sid, model, now=now + 3)
    assert model.requests and all("Expired" not in r.user for r in model.requests)
    assert store.session(sid)["original_task"] == "New task"
    assert len(store.export(sid)["events"]) == 1
    assert not store.delivered(sid)


def test_session_still_active_before_expiry(store):
    sid = add(store, "UserPromptSubmit", now=0, prompt="Keep this")
    add(store, "PostToolUse", now=7 * 86400 - 1)
    add(store, "PostToolUse", now=1)  # Late arrival cannot move the clock backwards.
    add(store, "Stop", now=8 * 86400)
    assert store.session(sid)["original_task"] == "Keep this"


def test_private_sqlite_files_on_first_write_in_existing_state_directory(tmp_path):
    import os
    import stat
    state = tmp_path / "state"
    state.mkdir(mode=0o755)
    path = state / "trajectories.sqlite3"
    previous = os.umask(0o022)
    try:
        db = Store(path)
        try:
            add(db, "UserPromptSubmit", prompt="Sensitive test input")
            files = [Path(str(path) + suffix) for suffix in ("", "-wal", "-shm")]
            assert all(stat.S_IMODE(file.stat().st_mode) == 0o600 for file in files)
            for file in files:
                file.chmod(0o644)
            reopened = Store(path)
            try:
                assert all(stat.S_IMODE(file.stat().st_mode) == 0o600 for file in files)
            finally:
                reopened.close()
        finally:
            db.close()
    finally:
        os.umask(previous)


@pytest.fixture
def live_store(tmp_path, monkeypatch):
    (tmp_path / "configs").mkdir()
    (tmp_path / "configs/config.json").write_text(json.dumps({
        "voice_profile": "narrator", "voice_on": True, "narrator_deep_context": True,
    }))
    def run_background(root, action, *args):
        if action == "rollup":
            runtime.work(root, *args, rollup=True)

    monkeypatch.setattr(runtime, "start", Mock(side_effect=run_background))
    monkeypatch.setattr(runtime.time, "time", lambda: 500)
    monkeypatch.setattr(runtime.time, "sleep", Mock())
    db = Store(tmp_path / "state/trajectories.sqlite3")
    try:
        yield db
    finally:
        db.close()


@pytest.mark.parametrize("rollup", [False, True])
@pytest.mark.parametrize("change", [{"voice_profile": "senior"}, {"narrator_deep_context": False},
                                    {"narrator_model": "new-model"}])
def test_codex_exec_rechecks_settings_after_discovery(live_store, tmp_path, monkeypatch, rollup, change):
    from engine import llm

    store = live_store
    sid = add(store, "UserPromptSubmit", turn_id="old", prompt="Earlier private task")
    add(store, "Stop", turn_id="old")
    store.commit_batch(BatchSummary(store.next_batch(sid)["id"], "Earlier private result"), 101)
    add(store, "UserPromptSubmit", turn_id="new", prompt="Current request")
    add(store, "Stop", turn_id="new")
    if rollup:
        store.commit_batch(BatchSummary(store.next_batch(sid)["id"], "Current result"), 102)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text('model_provider = "custom"')  # Force isolated exec.
    config = dict(runtime.settings(tmp_path), narrator_provider="codex_cli", narrator_model="old-model")
    settings = tmp_path / "configs/config.json"
    settings.write_text(json.dumps(config))
    monkeypatch.setattr(runtime, "start", Mock())

    def discover():
        settings.write_text(json.dumps({**config, **change}))
        return "codex"

    with patch.object(llm, "codex_binary", side_effect=discover), patch.object(llm.subprocess, "Popen") as launch:
        process = launch.return_value.__enter__.return_value
        process.communicate.return_value = ('{"summary":"Latest result","commentary":""}', "")
        process.returncode = 0
        runtime.work(tmp_path, sid, rollup=rollup)
    if "voice_profile" in change:
        launch.assert_not_called()
    elif "narrator_model" in change:
        assert launch.called and all("new-model" in call.args[0] for call in launch.call_args_list)
    else:
        prompts = [call.args[0] for call in process.communicate.call_args_list if "Current request" in call.args[0]]
        assert prompts and all("Earlier private" not in prompt for prompt in prompts)
    assert not store.row("SELECT id FROM batches WHERE attempts > 0")


@pytest.mark.parametrize("switch_during", ["compress", "interaction", "narration"])
def test_disabling_history_rebuilds_in_flight_requests(live_store, tmp_path, switch_during):
    store = live_store
    for i in range(5):
        sid = add(store, "UserPromptSubmit", turn_id=str(i), prompt=f"Earlier task {i}")
        add(store, "Stop", turn_id=str(i))
        batch = store.next_batch(sid)
        store.commit_batch(BatchSummary(batch["id"], "Done."), 120)
        summary = f"Earlier result {i}. " + "details " * 270
        store.commit_rollup(InteractionSummary(batch["interaction_id"], batch["id"], summary), 121)
    add(store, "UserPromptSubmit", now=130, turn_id="new", prompt="Inspect this patch")
    current = store.next_batch(sid)["id"]
    requests = []

    def generate(request):
        config = runtime.settings(tmp_path)
        history = config["narrator_deep_context"]
        requests.append((request, history))
        if history and request.purpose == switch_during:
            config["narrator_deep_context"] = False
            (tmp_path / "configs/config.json").write_text(json.dumps(config))
            return "Discard this response with earlier context."
        if history and request.purpose == "interaction":
            return "Patch reviewed in light of Earlier task 0."
        return "Patch reviewed." if request.purpose == "narration" else "Patch inspected."

    with patch("engine.llm.client", return_value=generate):
        runtime.work(tmp_path, sid)
    assert any(r.purpose == switch_during and history for r, history in requests)
    fresh = [r for r, history in requests if not history]
    assert fresh and fresh[-1].purpose == "narration"
    for request in fresh:
        assert "Inspect this patch" in request.user
        assert "Earlier task" not in request.user and "Earlier result" not in request.user
        assert "Discard this response" not in request.user
    assert store.next_delivery()["text"] == "Patch reviewed."
    assert store.row("SELECT attempts FROM batches WHERE id=?", (current,))["attempts"] == 0
    runtime.time.sleep.assert_not_called()


def test_disabled_history_excludes_mixed_summaries_cache_and_queued_speech(live_store, tmp_path):
    store = live_store
    sid = add(store, "UserPromptSubmit", prompt="Earlier task")
    add(store, "Stop")
    drain(store, sid, Model())
    add(store, "UserPromptSubmit", now=120, prompt="Check the patch")

    def contextual(request):
        if request.purpose == "narration":
            return "Earlier task influenced the patch."
        return "Earlier task. " + "details " * 250

    for index in range(6):
        now = 120 + index * 10
        add(store, "PostToolUse", now=now, tool_response={"output": f"Patch result {index}"})
        drain(store, sid, contextual, now=now + 3)
    item = store.next_delivery()
    assert "Earlier task" in store.trajectory("interaction", item["interaction_id"])["context"]
    config = {**runtime.settings(tmp_path), "narrator_deep_context": False}
    (tmp_path / "configs/config.json").write_text(json.dumps(config))
    with patch("engine.speech.speak") as speak:
        runtime.deliver(tmp_path)
    speak.assert_not_called()
    add(store, "PostToolUse", now=190, tool_response={"output": "Fresh result"})
    model = Model("Patch updated.")
    with patch("engine.llm.client", return_value=model):
        runtime.work(tmp_path, sid)
    assert all("Earlier task" not in r.user for r in model.requests)
    assert "Patch result 5" in next(r.user for r in model.requests if r.purpose == "interaction")
    assert store.next_delivery()["text"] == "Patch updated."


@pytest.mark.parametrize("arrival", ["before_summary", "during_narration", "after_queue"])
def test_unrelated_read_cannot_displace_approval(live_store, tmp_path, arrival):
    store = live_store
    sid = add(store, "UserPromptSubmit", prompt="Verify login")
    add(store, "PermissionRequest", now=101, tool_use_id="test", tool_name="Bash")

    def read():
        add(store, "PostToolUse", now=102, tool_use_id="other", tool_name="Read",
            tool_response={"output": "An unrelated file."})

    def generate(request):
        if request.purpose == "narration":
            if arrival == "during_narration":
                read()
            return "Approval needed."
        events = json.loads(request.user)["batch_events"]
        if any(e["event"] == "PermissionRequest" for e in events):
            return '{"summary":"Waiting for approval.","change":"Action needed."}'
        return '{"summary":"Unrelated read.","change":""}'

    if arrival == "before_summary":
        read()
    drain(store, sid, generate)
    if arrival == "after_queue":
        read()
        assert store.delivery_current(store.next_delivery())
        drain(store, sid, generate)
    with patch("engine.speech.speak", return_value=True) as speak:
        runtime.deliver(tmp_path)
    assert store.delivered(sid) == ["Approval needed."]
    speak.assert_called_once()
    assert len(store.export(sid)["interaction_records"]) == 2


def test_approval_considered_with_late_evidence_survives_ordinary_read(store):
    sid = add(store, "UserPromptSubmit", turn_id="first", prompt="Check the build")
    add(store, "Stop", turn_id="first")
    drain(store, sid, Model())
    add(store, "UserPromptSubmit", now=201, turn_id="second", prompt="Run the tests")
    add(store, "PermissionRequest", now=202, turn_id="second", tool_use_id="test")
    add(store, "PostToolUse", now=203, turn_id="first", tool_response={"exit_code": 0})
    drain(store, sid, Model("Approval needed."), now=205)
    pending = store.next_delivery()
    assert pending["target_batch_id"] and pending["urgent"]
    add(store, "PostToolUse", now=206, turn_id="second", tool_use_id="read", tool_name="Read")
    drain(store, sid, Model(), now=209)
    assert store.next_delivery() == pending
    assert store.delivery_current(pending)


@pytest.mark.parametrize("event", ["PostToolUse", "PostToolUseFailure", "Stop", "Interrupt", "UserPromptSubmit"])
def test_obsolete_approval_does_not_play(live_store, tmp_path, event):
    sid = add(live_store, "UserPromptSubmit", prompt="Verify login")
    add(live_store, "PermissionRequest", tool_use_id="test", tool_name="Bash")
    drain(live_store, sid, Model("Approval needed."))
    add(live_store, event, now=201, **({"tool_use_id": "test"} if event.startswith("PostTool") else {}))
    with patch("engine.speech.speak") as speak:
        runtime.deliver(tmp_path)
    speak.assert_not_called()
    assert live_store.next_delivery() is None


@pytest.mark.parametrize("failure,change,answer", [
    ("old_request", "Found a blocker.", "The build failed."),
    ("current_batch", "Found a blocker.", "The build failed."),
    ("current_batch", "Check whether this matters.", "SILENT"),
    ("current_batch", "", None),
])
def test_recovered_evidence_reconsidered_once_after_silent_stop(live_store, tmp_path, failure, change, answer):
    store = live_store
    if failure == "old_request":
        add(store, "UserPromptSubmit", prompt="Earlier work")
        add(store, "Stop")
    sid = add(store, "UserPromptSubmit", now=110, prompt="Check the build")
    add(store, "PostToolUse", now=111, tool_response={"exit_code": 1, "output": "BUILD FAILED"})
    store.seal_due(sid, 115)
    add(store, "Stop", now=116)
    requests = []

    def generate(request):
        requests.append(request)
        if len(requests) == 1:
            raise TimeoutError
        if request.purpose == "narration":
            return answer
        if "BUILD FAILED" in request.user:
            return json.dumps({"summary": "BUILD FAILED", "change": change})
        return '{"summary":"Turn ended.","change":""}'

    with patch("engine.llm.client", return_value=generate), patch("engine.speech.speak", return_value=True):
        runtime.work(tmp_path, sid)
        runtime.deliver(tmp_path)
        runtime.work(tmp_path, sid)
    decisions = [json.loads(r.user) for r in requests if r.purpose == "narration"]
    assert len(decisions) == int(bool(change))
    if decisions:
        assert decisions[0]["current_request"] == "Check the build"
        assert decisions[0]["interaction_trajectory"]["records"][0]["summary"] == "BUILD FAILED"
    assert store.delivered(sid) == ([answer] if answer and answer != "SILENT" else [])
    assert not store.waiting(sid)


@pytest.mark.parametrize("failure", ["session", "interaction"])
def test_failed_summary_cannot_block_later_approval(live_store, tmp_path, failure):
    store = live_store
    sid = add(store, "UserPromptSubmit", prompt="First task", turn_id="one")
    add(store, "Stop", turn_id="one")
    add(store, "UserPromptSubmit", prompt="Next task", turn_id="two")
    add(store, "PermissionRequest", turn_id="two")
    failed = []

    def generate(request):
        if request.purpose == failure and "First task" in request.user and "Next task" not in request.user:
            failed.append(request)
            raise ValueError("Malformed summary")
        return "Approval needed." if request.purpose == "narration" else "Approval requested."

    with patch("engine.llm.client", return_value=generate):
        runtime.work(tmp_path, sid)
    assert len(failed) == 3
    assert store.next_delivery()["text"] == "Approval needed."
    assert store.next_delivery()["urgent"]
    assert store.waiting(sid)
    recovery = Model()
    with patch("engine.llm.client", return_value=recovery):
        runtime.work(tmp_path, sid)
    assert not store.waiting(sid)
    assert len(store.export(sid)["session_records"]) == 1
    assert len(store.export(sid)["interaction_records"]) == 2
    assert [n["text"] for n in store.export(sid)["narrations"] if n["text"]] == ["Approval needed."]


def test_retry_uses_only_earlier_batches_in_same_request(live_store, tmp_path):
    store = live_store
    sid = add(store, "UserPromptSubmit", prompt="Check tests")
    add(store, "PermissionRequest", now=120)
    requests = []

    def generate(request):
        if request.purpose == "interaction":
            requests.append(json.loads(request.user))
            if len(requests) == 1:
                raise TimeoutError
        return "Approval requested."

    with patch("engine.llm.client", return_value=generate):
        runtime.work(tmp_path, sid)
    assert [r["batch_events"][0]["event"] for r in requests] == [
        "UserPromptSubmit", "PermissionRequest", "UserPromptSubmit"]
    assert not requests[-1]["interaction_trajectory_so_far"]["records"]
    assert len(store.export(sid)["interaction_records"]) == 2
    assert store.next_delivery()["urgent"]


@pytest.mark.parametrize("remember", [True, False])
def test_setting_scopes_task_history_and_speech(live_store, tmp_path, remember):
    store = live_store
    sid = add(store, "UserPromptSubmit", prompt="Original goal")
    add(store, "Stop")
    drain(store, sid, lambda r: "Earlier speech" if r.purpose == "narration" else "Earlier result")
    store.delivery_status(store.next_delivery()["id"], "completed", 202)
    add(store, "UserPromptSubmit", now=300, prompt="Follow up")
    add(store, "Stop", now=301)
    (tmp_path / "configs/config.json").write_text(json.dumps({
        "voice_profile": "narrator", "voice_on": True, "narrator_deep_context": remember,
    }))
    model = Model("Earlier speech")
    with patch("engine.llm.client", return_value=model):
        runtime.work(tmp_path, sid)
    assert [r.purpose for r in model.requests] == ["interaction", "narration", "session"]
    for request in model.requests:
        assert "Follow up" in request.user
        assert ("Original goal" in request.user) == remember
        assert ("Earlier result" in request.user) == remember
    assert ("Earlier speech" in model.requests[1].user) == remember
    assert bool(store.next_delivery()) != remember


@pytest.mark.parametrize("bad_gap", ["invalid", None, {}])
def test_bad_cooldown_uses_default_without_restarting_speaker(live_store, tmp_path, bad_gap):
    sid = add(live_store, "UserPromptSubmit", prompt="Check")
    drain(live_store, sid, Model("A result."))
    config = {**runtime.settings(tmp_path), "voice_cooldown_ms": bad_gap}
    with patch.object(runtime, "settings", return_value=config), patch("engine.speech.speak", return_value=True) as speak:
        runtime.deliver(tmp_path)
    speak.assert_called_once()
    assert live_store.delivered(sid) == ["A result."]
    runtime.start.assert_not_called()


def test_speaker_error_with_pending_item_does_not_respawn(live_store, tmp_path):
    sid = add(live_store, "UserPromptSubmit", prompt="Check")
    drain(live_store, sid, Model("A result."))
    with patch.object(Store, "delivery_current", side_effect=OSError), pytest.raises(OSError):
        runtime.deliver(tmp_path)
    runtime.start.assert_not_called()
    assert live_store.next_delivery()
    with patch("engine.speech.speak", side_effect=OSError):
        runtime.deliver(tmp_path)
    assert live_store.export(sid)["narrations"][0]["status"] == "failed"
    runtime.start.assert_not_called()


@pytest.mark.parametrize("returncode", [0, 1])
def test_kokoro_playback_exit_status_controls_delivered_history(live_store, tmp_path, monkeypatch, returncode):
    import sys
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from engine import kokoro_server as daemon, speech

    sid = add(live_store, "UserPromptSubmit", prompt="Test playback")
    drain(live_store, sid, Model("The test failed."))
    config = {**runtime.settings(tmp_path), "tts_engine": "kokoro"}
    monkeypatch.setattr(runtime, "settings", lambda _: config)
    monkeypatch.setattr(daemon.model, "prepare", lambda _: {"ready": True})
    monkeypatch.setattr(daemon.model, "pipelines", {"a": lambda *a, **k: [(None, None, [0])]})
    numpy = MagicMock()
    numpy.clip.return_value.__mul__.return_value.astype.return_value.tobytes.return_value = b"\0\0"
    monkeypatch.setitem(sys.modules, "numpy", numpy)
    player = Mock(return_value=SimpleNamespace(returncode=returncode))
    monkeypatch.setattr(daemon.subprocess, "run", player)
    monkeypatch.setattr(speech, "_ensure_kokoro_daemon", lambda: True)
    monkeypatch.setattr(speech, "_kokoro_request", lambda cmd, **kw: (
        {"ok": True, "ready": True} if cmd == "prepare" else daemon.Handler._speak(None, kw)))
    runtime.deliver(tmp_path)
    assert player.call_args.args[0][0] == "afplay"
    assert not Path(player.call_args.args[0][-1]).exists()
    assert live_store.delivered(sid) == ([] if returncode else ["The test failed."])
    assert live_store.export(sid)["narrations"][0]["status"] == ("failed" if returncode else "completed")


@pytest.mark.parametrize("change", ["none", "mute", "supersede", "timeout", "error", "lost_reply"])
def test_kokoro_delivery_waits_for_voice_and_rechecks_line(live_store, tmp_path, monkeypatch, caplog, change):
    from engine import speech

    config = dict(runtime.settings(tmp_path), tts_engine="kokoro", kokoro_voice="bf_emma")
    monkeypatch.setattr(runtime, "settings", lambda _: config.copy())
    monkeypatch.setattr(speech, "_ensure_kokoro_daemon", lambda: True)
    clock = [0.]
    monkeypatch.setattr(speech.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(speech.time, "sleep", lambda delay: clock.__setitem__(0, clock[0] + delay))
    sid = add(live_store, "UserPromptSubmit", prompt="Review")
    drain(live_store, sid, Model("Review finished."))
    attempts = []

    def request(command, **kwargs):
        if command == "speak":
            attempts.append((kwargs["voice"], kwargs["text"]))
            return None if change == "lost_reply" else {"ok": True}
        assert live_store.next_delivery()["status"] == "pending"
        assert kwargs["voices"] == ["bf_emma"]
        if command == "prepare":
            return {"ok": True, "ready": False, "state": "loading"}
        assert command == "health"
        if change == "mute":
            config["voice_on"] = False
        if change == "supersede":
            add(live_store, "UserPromptSubmit", now=201, prompt="New request")
        if change in ("timeout", "error"):
            return {"ok": True, "ready": False, "state": "error" if change == "error" else "downloading"}
        return {"ok": True, "ready": True, "state": "ready"}

    monkeypatch.setattr(speech, "_kokoro_request", request)
    with patch.object(speech, "speak_say") as fallback:
        runtime.deliver(tmp_path)
        runtime.deliver(tmp_path)
    fallback.assert_not_called()
    assert attempts == ([("bf_emma", "Review finished.")] if change in ("none", "lost_reply") else [])
    expected = {"none": "completed", "mute": "muted", "supersede": "superseded"}.get(change, "failed")
    assert live_store.export(sid)["narrations"][0]["status"] == expected
    if change == "timeout":
        assert clock[0] == speech.KOKORO_READY_TIMEOUT
        assert "not ready within" in caplog.text
    if change == "error":
        assert clock[0] < 1 and "preparation failed" in caplog.text


@pytest.mark.parametrize("event", ["PermissionRequest", "Stop"])
def test_live_decision_precedes_batch_backlog(live_store, tmp_path, event):
    store = live_store
    clock = [1000]
    received = []
    calls = []
    decisions = []

    def collect_live():
        received.append(clock[0])
        if event == "PermissionRequest":
            add(store, "UserPromptSubmit", now=clock[0], prompt="Deploy", turn_id="new")
        add(store, event, now=clock[0], tool_name="Deploy")

    def generate(request):
        assert request.purpose == "interaction"
        events = json.loads(request.user)["batch_events"]
        calls.append(events[-1]["event"])
        if event == "Stop" and len(calls) == 1:
            # Large tool outputs close a batch every three events during a healthy call.
            for i in range(97):
                clock[0] += .05
                add(store, "PostToolUse", now=clock[0], tool_response=f"result {i} " + "x" * 6500)
            collect_live()
            clock[0] = 1009
        else:
            clock[0] += 9
        if calls[-1] == event:
            if event == "Stop":
                assert "result 95" in request.user
            return '{"summary":"Current result.","commentary":"Current line."}'
        if events[-1]["evidence"].get("tool_name") == "Read":
            return '{"summary":"Unrelated read.","commentary":""}'
        return '{"summary":"Earlier work.","commentary":"Obsolete line."}'

    def start(root, action, *args):
        if action == "deliver":
            decisions.append((clock[0] - received[0], store.next_delivery()["text"]))
            assert store.next_batch(sid), "History should still be pending at the live decision"

    sid = add(store, "UserPromptSubmit", now=100, prompt="Investigate", turn_id="first")
    store.seal_due(sid, 101)
    if event == "PermissionRequest":
        for i in range(36):
            add(store, "UserPromptSubmit", now=110 + i, prompt=f"Old task {i}")
        with patch("engine.llm.client", side_effect=RuntimeError("outage")):
            runtime.work(tmp_path, sid)
        collect_live()
        # A parallel read must not displace the unresolved approval.
        add(store, "PostToolUse", now=1000, tool_name="Read", tool_use_id="other")
    with patch.object(runtime.time, "time", side_effect=lambda: clock[0]), \
            patch.object(runtime, "start", side_effect=start), patch("engine.llm.client", return_value=generate):
        runtime.work(tmp_path, sid)
    assert len(decisions) == 1 and decisions[0][1] == "Current line."
    assert decisions[0][0] <= (9 if event == "PermissionRequest" else 18)
    assert store.next_batch(sid) is None
    assert len(store.export(sid)["interaction_records"]) == len(calls)
    assert store.delivery_current(store.next_delivery())


@pytest.mark.parametrize("event", ["PermissionRequest", "Stop"])
@pytest.mark.parametrize("remember", [True, False])
def test_linked_result_burst_does_not_delay_or_replay_decision(store, event, remember):
    sid = add(store, "UserPromptSubmit", turn_id="old", prompt="Previous task")
    add(store, "Stop", turn_id="old")
    store.commit_batch(BatchSummary(store.next_batch(sid)["id"], "Waiting."), 101)
    add(store, "UserPromptSubmit", now=102, turn_id="new", prompt="Publish")
    if event == "PermissionRequest":
        add(store, event, now=103, turn_id="new", tool_use_id="deploy")
    for i in range(37):
        add(store, "PostToolUse", now=103.01 + i * .01, turn_id="old", tool_response=f"Old result {i}")
    if event == "Stop":
        add(store, event, now=104, turn_id="new")
    calls = []

    def generate(request):
        calls.append(request)
        return '{"summary":"Result.","commentary":"Current decision."}'

    worker = Processor(store, generate, session_context=remember)
    assert worker.step(sid, 105, allow_rollup=False) == "narration"
    assert len(calls) == 1
    data = json.loads(calls[0].user)
    assert data["batch_events"][-1]["event"] == event
    assert ("Old result 36" in calls[0].user) == remember
    assert "Old result 0" not in calls[0].user
    assert ("Previous task" in calls[0].user) == remember
    item = store.next_delivery()
    assert store.delivery_current(item)
    for _ in range(37):
        assert worker.step(sid, 150, allow_rollup=False) == "batch"
    assert worker.step(sid, 150, allow_rollup=False) is None
    assert store.next_delivery() == item
    assert len(store.export(sid)["interaction_records"]) == 39


@pytest.mark.parametrize("before", [False, True])
@pytest.mark.parametrize("remember", [True, False])
def test_one_linked_result_per_call_cannot_keep_approval_waiting(store, before, remember):
    sid = add(store, "UserPromptSubmit", turn_id="old", prompt="Run tests")
    add(store, "Stop", turn_id="old")
    store.commit_batch(BatchSummary(store.next_batch(sid)["id"], "Running."), 101)
    add(store, "UserPromptSubmit", turn_id="new", prompt="Deploy", now=102)
    add(store, "PermissionRequest", turn_id="new", tool_use_id="deploy", now=103)
    calls = []

    def result():
        add(store, "PostToolUse", turn_id="old", now=104 + 9 * len(calls), tool_response=f"Poll {len(calls)}")

    def generate(request):
        calls.append(request)
        result()  # Replace one finished batch with one new arrival.
        if request.purpose == "narration":
            return "Approve deployment?"
        return '{"summary":"Status.","commentary":"Approve deployment?"}'

    if before:
        result()
    worker = Processor(store, generate, session_context=remember)
    for _ in range(3 if before else 2):
        if worker.step(sid, 105 + 9 * len(calls), allow_rollup=False) == "narration":
            break
    item = store.next_delivery()
    assert item and item["urgent"] and store.delivery_current(item)
    assert store.next_batch(sid)
    assert ("Poll " in calls[-1].user) == remember


@pytest.mark.parametrize("event", ["PermissionRequest", "Stop"])
def test_urgent_work_skips_uncompressed_history(store, event):
    for i in range(40):
        sid = add(store, "UserPromptSubmit", turn_id=str(i), prompt=f"Task {i}")
        add(store, "Stop", turn_id=str(i))
        store.commit_batch(BatchSummary(store.next_batch(sid)["id"], f"Result {i} " * 130), 101)
    add(store, "UserPromptSubmit", turn_id="current", now=110, prompt="Publish")
    add(store, event, turn_id="current", now=111)
    calls = []

    def generate(request):
        calls.append(request)
        return '{"summary":"Latest.","commentary":"Current decision."}'

    assert Processor(store, generate).step(sid, 112, allow_rollup=False) == "narration"
    assert [r.purpose for r in calls] == ["interaction"]
    assert "Result 39" in calls[0].user and "Result 0 " not in calls[0].user
    assert len(store.trajectory("session", sid, before=41)["records"]) == 40


def test_approval_during_compression_preempts_remaining_chunks(store):
    sid = add(store, "UserPromptSubmit", prompt="Verify")
    for i in range(40):
        add(store, "PostToolUse", now=100 + i * 20)
        store.seal_due(sid, 103 + i * 20)
        store.commit_batch(BatchSummary(store.next_batch(sid)["id"], "Prior evidence. " * 120), 103 + i * 20)
    add(store, "PostToolUse", now=910)
    calls = []

    def generate(request):
        calls.append(request.purpose)
        if len(calls) == 1:
            add(store, "PermissionRequest", now=915, tool_use_id="deploy")
            return "Compressed prefix."
        return '{"summary":"Latest.","commentary":"Approve deployment?"}'

    worker = Processor(store, generate)
    assert worker.step(sid, 912, allow_rollup=False) == "reschedule"
    assert worker.step(sid, 921, allow_rollup=False) == "narration"
    assert calls == ["compress", "interaction"]
    assert store.next_delivery()["urgent"]
    assert store.next_batch(sid)["attempts"] == 0


def test_unheard_changes_respect_session_history_setting(store):
    sid = add(store, "UserPromptSubmit", prompt="Current")
    store.seal_due(sid, 103)
    batch = store.next_batch(sid)
    store.commit_batch(BatchSummary(batch["id"], '{"summary":"Review","change":"Private prior result."}'),
                       103, used_history=True)
    add(store, "Stop", now=110)
    model = Model("OK")
    drain(store, sid, model, session_context=False)
    assert model.requests and all("Private prior result" not in r.user for r in model.requests)


def test_continuous_tool_output_keeps_summarizing_closed_batches(store):
    sid = add(store, "UserPromptSubmit", prompt="Watch the tests")
    calls = []

    def generate(request):
        calls.append(request)
        failed = "TESTS_FAILED" in request.user
        return json.dumps({"summary": "TESTS_FAILED" if failed else "Reading output.",
                           "commentary": "Tests failed." if failed else ""})

    worker = Processor(store, generate, session_context=False)
    for i in range(150):
        now = 100 + .4 * i
        output = ("TESTS_FAILED " if i == 35 else "Read ") + "x" * 6500
        add(store, "PostToolUse", now=now, tool_response=output)
        if i % 23 == 4:  # More tools arrive during each nine-second call.
            assert worker.step(sid, now, allow_rollup=False) == "batch"
    assert len(calls) == 7 and not store.next_delivery()
    add(store, "Stop", now=161)
    assert worker.step(sid, 161, allow_rollup=False) == "narration"
    recent = json.loads(calls[-1].user)["interaction_trajectory_so_far"]["recent_unsummarized_events"]
    assert len(recent) <= 3 and "TESTS_FAILED" in str(recent)
    assert store.next_delivery()["text"] == "Tests failed."


@pytest.mark.parametrize("decision", ["Tests failed.", "SILENT"])
def test_unheard_change_outside_recent_window_reconsidered_once(store, decision):
    sid = add(store, "UserPromptSubmit", prompt="Check tests")
    for i in range(16):
        add(store, "PostToolUse", now=100 + i * 20, tool_response="TESTS_FAILED" if i == 3 else f"Read {i}")
    add(store, "Stop", now=450)
    decisions = []

    def generate(request):
        data = json.loads(request.user)
        if request.purpose == "narration":
            decisions.append(data)
            return decision
        if data["batch_events"][-1]["event"] == "Stop":
            assert "TESTS_FAILED" not in request.user
            return '{"summary":"Work stopped.","commentary":""}'
        assert "Also include change" in request.system
        if "TESTS_FAILED" in str(data["batch_events"]):
            return '{"summary":"Test run.","change":"TESTS_FAILED needs investigation."}'
        return '{"summary":"Reading output.","change":""}'

    worker = Processor(store, generate)
    assert worker.step(sid, 451, allow_rollup=False) == "silent"
    for _ in range(16):
        assert worker.step(sid, 452, allow_rollup=False) == "batch"
        assert not decisions
    assert worker.step(sid, 453, allow_rollup=False) == ("silent" if decision == "SILENT" else "narration")
    assert worker.step(sid, 454, allow_rollup=False) is None
    assert len(decisions) == 1
    view = decisions[0]["interaction_trajectory"]
    assert "TESTS_FAILED" in str(view["unheard_changes"]) and len(view["records"]) == 4
    assert (store.next_delivery() or {}).get("text", "SILENT") == decision


@pytest.mark.parametrize("line", ["", "Ready."])
def test_backfill_respects_live_decision_and_keeps_history(store, line):
    sid = add(store, "UserPromptSubmit", prompt="Check progress")
    for i in range(12):
        add(store, "PostToolUse", now=100 + i * 20, tool_response=str(i))
    add(store, "Stop", now=350)
    calls = []

    def generate(request):
        calls.append(request.purpose)
        if request.purpose == "narration":
            return line or "Stale update."
        if json.loads(request.user)["batch_events"][-1]["event"] == "Stop":
            return '{"summary":"Ended."}' if line else '{"summary":"Ended.","commentary":""}'
        return '{"summary":"Earlier progress.","commentary":"Stale update."}'

    p = Processor(store, generate)
    assert p.step(sid, 351) == ("batch" if line else "silent")
    if line:
        assert p.step(sid, 351) == "narration"
    assert store.next_batch(sid)
    while p.step(sid, 351, allow_rollup=False):
        pass
    assert calls.count("narration") == int(bool(line))
    assert len(store.export(sid)["interaction_records"]) == 13
    assert (store.next_delivery() or {}).get("text", "") == line


def test_summary_backlog_cannot_starve_current_request(live_store, tmp_path):
    store = live_store
    # Several completed requests have batch summaries but no session summary.
    for index in range(4):
        sid = add(store, "UserPromptSubmit", prompt=f"Old task {index}", turn_id=str(index))
        add(store, "Stop", turn_id=str(index))
        store.commit_batch(BatchSummary(store.next_batch(sid)["id"], "Earlier work."), 200)
    add(store, "UserPromptSubmit", prompt="New work", turn_id="new")
    add(store, "PermissionRequest", turn_id="new")
    calls = []

    def generate(request):
        calls.append(request.purpose)
        if request.purpose == "session":
            raise ValueError("Unavailable session summary")
        return "Approval needed."

    with patch("engine.llm.client", return_value=generate):
        runtime.work(tmp_path, sid)
    assert store.next_delivery() and store.next_delivery()["urgent"]
    assert calls[:3] == ["interaction", "narration", "session"]
    assert store.next_rollup(sid)


@pytest.mark.parametrize("remember", [True, False])
def test_followup_does_not_wait_for_inflight_rollup(live_store, tmp_path, remember):
    from threading import Event
    store = live_store
    sid = add(store, "UserPromptSubmit", turn_id="one", prompt="Test login.")
    add(store, "Stop", turn_id="one")
    # Drive the scheduled rollup in its own worker with the provider blocked.
    runtime.start.side_effect = None
    entered, finish = Event(), Event()
    prompts = []

    def generate(req):
        if req.purpose == "session":
            entered.set()
            assert finish.wait(5)
            return "Finished the full login suite."
        prompts.append(json.loads(req.user))
        if len(prompts) == 1:
            return '{"summary":"Observed expired token.","commentary":"Login failed."}'
        return '{"summary":"Needs approval.","commentary":"Approve the test run?"}'

    with patch("engine.llm.client", return_value=generate), ThreadPoolExecutor(max_workers=1) as pool:
        runtime.work(tmp_path, sid)
        assert [c.args[1] for c in runtime.start.call_args_list] == ["deliver", "rollup"]
        assert store.next_delivery()["text"] == "Login failed."
        future = pool.submit(runtime.work, tmp_path, sid, rollup=True)
        try:
            assert entered.wait(5)
            cfg = {**runtime.settings(tmp_path), "narrator_deep_context": remember}
            (tmp_path / "configs/config.json").write_text(json.dumps(cfg))
            add(store, "UserPromptSubmit", turn_id="two", prompt="Retest.", now=201)
            add(store, "PermissionRequest", turn_id="two", now=201.1)
            runtime.work(tmp_path, sid)
            assert store.next_delivery()["text"] == "Approve the test run?"
            assert ("Observed expired token." in json.dumps(prompts[-1])) == remember
            assert not store.export(sid)["session_records"]
        finally:
            finish.set()
            future.result(timeout=5)
    assert len(store.export(sid)["session_records"]) == 1
    assert not store.next_rollup(sid)


@pytest.mark.parametrize("interval", [0.5, 3])
def test_ten_quiet_reads_preserve_evidence_without_ten_commentary_checks(store, interval):
    calls = []

    def quiet(request):
        calls.append(request)
        return json.dumps({"summary": "Inspecting the retry path.", "change": ""})

    sid = add(store, "UserPromptSubmit", prompt="Investigate login errors")
    for i in range(10):
        now = 100 + i * interval
        add(store, "PostToolUse", now=now, tool_name="Read", tool_input={"path": f"{i}.py"},
            tool_response={"text": "Inspecting the retry path."})
        # As in the reproduction, let a fast worker run until the next read.
        drain(store, sid, quiet, now=now + interval - .01, session_context=False)
    end = 100 + 10 * interval
    add(store, "Stop", now=end)
    drain(store, sid, quiet, now=end, session_context=False)
    reads = [e["evidence"]["tool_input"]["path"] for r in calls if r.purpose == "interaction"
             for e in json.loads(r.user)["batch_events"] if e["event"] == "PostToolUse"]
    assert reads == [f"{i}.py" for i in range(10)]
    assert len(calls) <= (2 if interval == .5 else 5)
    assert not any(r.purpose == "narration" for r in calls)
    assert store.next_delivery() is None
    assert len(store.export(sid)["session_records"]) == 1


def test_same_tool_can_reveal_something_worth_hearing_after_a_quiet_read(store):
    calls = []
    change = "Two refreshes race each other. That explains the occasional logout."
    line = "Two refreshes, one token. The slower one keeps signing you out."

    def generate(request):
        calls.append(request)
        if request.purpose == "narration":
            return line
        evidence = json.loads(request.user)["batch_events"][-1]["evidence"]["tool_response"]
        return json.dumps({"summary": "Investigating refresh.", "evidence": evidence,
                           "change": change if evidence == "two overlapping refreshes" else ""})

    sid = add(store, "UserPromptSubmit", prompt="Why am I logged out?")
    add(store, "PostToolUse", tool_name="Read", tool_response="a single token")
    drain(store, sid, generate, now=102)
    assert [r.purpose for r in calls] == ["interaction"]
    add(store, "PostToolUse", now=103, tool_name="Read", tool_response="two overlapping refreshes")
    drain(store, sid, generate, now=105)
    assert len(calls) == 1
    drain(store, sid, generate, now=108)
    assert [r.purpose for r in calls] == ["interaction", "interaction", "narration"]
    records = json.loads(calls[-1].user)["interaction_trajectory"]["records"]
    assert records[0]["evidence"] == "a single token"
    assert records[1]["change"] == change
    assert store.next_delivery()["text"] == line


def test_approval_flushes_immediately_during_quiet_work(store):
    sid = add(store, "UserPromptSubmit", prompt="Fix login")
    drain(store, sid, lambda _: '{"summary":"Investigating.","change":""}', now=102)
    add(store, "PermissionRequest", now=103, tool_name="Bash")
    drain(store, sid, Model("I need your approval to continue."), now=103)
    assert store.next_delivery()["urgent"]


def test_same_words_can_announce_a_regression_after_recovery(live_store, tmp_path):
    sid = add(live_store, "UserPromptSubmit", prompt="Investigate flaky login")
    fail, passed = "Login test failed.", "Login test passed."
    config = {**runtime.settings(tmp_path), "sound_spacing_on": False}
    heard = []

    def generate(request):
        if request.purpose == "narration":
            return line
        heard.append(json.loads(request.user)["already_spoken"])
        return json.dumps({"summary": line, "change": line, "evidence": f"Exit code {int(line == fail)}"})

    with patch.object(runtime, "settings", return_value=config), patch("engine.speech.speak", return_value=True) as speak:
        for index, line in enumerate([fail, passed, fail, fail]):
            add(live_store, "PostToolUse", now=100 + index * 10, tool_name="exec_command",
                tool_input={"cmd": "pytest test_login"}, tool_response={"exit_code": int(line == fail)})
            drain(live_store, sid, generate)
            runtime.deliver(tmp_path)
    assert heard == [[], [fail], [fail, passed], [fail, passed, fail]]
    assert [call.args[0] for call in speak.call_args_list] == [fail, passed, fail]
    assert live_store.delivered(sid) == [fail, passed, fail]


@pytest.mark.parametrize("context,reply", [(True, "Hold the release. Login tests failed."), (True, "SILENT"),
                                           (False, "This must never reach narration.")])
def test_late_failure_reconsidered_for_current_goal_only_with_history(store, context, reply):
    sid = add(store, "UserPromptSubmit", turn_id="first", prompt="Check login before shipping.")
    add(store, "PostToolUse", turn_id="first", tool_name="exec_command",
        tool_response={"session_id": 123, "output": "running"})
    add(store, "Stop", turn_id="first")
    drain(store, sid, Model(), session_context=context)
    add(store, "UserPromptSubmit", now=201, turn_id="second", prompt="Can we ship now?")
    drain(store, sid, Model("Checking the release."), now=204, session_context=context)
    original = store.next_delivery()
    add(store, "PostToolUse", now=205, turn_id="second", tool_name="write_stdin",
        tool_input={"session_id": 123}, tool_response={"exit_code": 1, "output": "FAILED test_login"})
    calls = []

    def generate(request):
        calls.append(request)
        if request.purpose == "narration":
            return reply
        # Even a change judged quiet in its original context can affect a different goal.
        return json.dumps({"summary": "Login failed.", "evidence": "FAILED test_login", "change": ""})

    for _ in range(2):
        drain(store, sid, generate, now=206, session_context=context)
    exported = store.export(sid)
    assert exported["events"][-1]["interaction_id"] == exported["interactions"][0]["id"]
    assert exported["session_records"][0]["evidence"] == "FAILED test_login"
    decisions = [json.loads(r.user) for r in calls if r.purpose == "narration"]
    assert len(decisions) == int(context)
    if context:
        assert decisions[0]["late_result"]["evidence"] == "FAILED test_login"
        assert decisions[0]["current_request"] == "Can we ship now?"
    pending = store.next_delivery()
    if not context or reply == "SILENT":
        assert pending == original
    else:
        assert pending["text"] == reply
        assert pending["target_batch_id"] == original["batch_id"]
        assert store.delivery_current(pending)
        add(store, "UserPromptSubmit", now=207, turn_id="third", prompt="Switch tasks")
        assert not store.delivery_current(pending)


def test_shifting_objectives_survive_reopening_and_do_not_replace_original_task(store):
    requests = ["Find the ticket.", "Review its PR.", "Review the concept only."]
    goals = ["Locate the ticket", "Evaluate the implementation", "Assess the design"]
    calls = []

    def generate(request):
        calls.append(request)
        if request.purpose == "narration":
            return "SILENT"
        return json.dumps({"goal": goals[index], "summary": "Following the revised request.",
                           "completed": goals[index - 1] if index else "", "remaining": "Report findings.",
                           "evidence": "PR #24", "change": "The focus has shifted."})

    for index, prompt in enumerate(requests):
        sid = add(store, "UserPromptSubmit", turn_id=str(index), prompt=prompt)
        add(store, "Stop", turn_id=str(index))
        drain(store, sid, generate)
    final = json.loads(next(r.user for r in reversed(calls) if r.purpose == "narration"))
    assert final["original_task"] == requests[0]
    assert final["current_request"] == requests[-1]
    assert final["interaction_trajectory"]["records"][-1]["goal"] == goals[-1]
    assert [r["goal"] for r in final["session_trajectory"]["records"]] == goals[:-1]
    reopened = Store(store.path)
    try:
        assert [r["goal"] for r in reopened.export(sid)["session_records"]] == goals
    finally:
        reopened.close()


@pytest.mark.parametrize("bad", ['{"change":"Speak"}', '{"summary":"x","change":true}', '{"summary":', '[]'])
def test_invalid_progress_is_retried_without_losing_evidence(store, bad):
    sid = add(store, "UserPromptSubmit", prompt="Check login")
    with pytest.raises(ValueError):
        Processor(store, lambda _: bad).step(sid, 105)
    assert store.next_batch(sid)["attempts"] == 1
    drain(store, sid, lambda _: '```json\n{"summary":"Still looking.","change":""}\n```')
    assert store.export(sid)["interaction_records"][0]["summary"] == "Still looking."
    assert store.next_delivery() is None


def test_switching_off_session_context_cancels_queued_late_commentary(live_store, tmp_path):
    sid = add(live_store, "UserPromptSubmit", turn_id="one", prompt="Check login")
    add(live_store, "Stop", turn_id="one")
    add(live_store, "UserPromptSubmit", turn_id="two", prompt="Can we ship?")
    drain(live_store, sid, Model())
    add(live_store, "PostToolUse", turn_id="one", now=210, tool_response={"exit_code": 1})
    drain(live_store, sid, Model("Hold the release."), now=215)
    assert live_store.next_delivery()["target_batch_id"]
    config = {**runtime.settings(tmp_path), "narrator_deep_context": False}
    with patch.object(runtime, "settings", return_value=config), patch("engine.speech.speak") as speak:
        runtime.deliver(tmp_path)
    speak.assert_not_called()
    assert live_store.next_delivery() is None
    assert live_store.delivered(sid) == []


def test_compaction_keeps_recent_goals_and_carries_forward_older_evidence(store):
    sid = add(store, "UserPromptSubmit", prompt="Review the patch")
    for index in range(8):
        now = 100 + index * 20
        add(store, "PostToolUse", now=now, tool_response={"output": str(index)})
        store.seal_due(sid, now + 3)
        record = {"goal": "Review the patch", "summary": "A finding. " * 170,
                  "evidence": f"Result {index}", "remaining": "Check the API"}
        store.commit_batch(BatchSummary(store.next_batch(sid)["id"], json.dumps(record)), now + 3)
    iid = store.export(sid)["interactions"][0]["id"]
    model = Model()
    view = Processor(store, model).context("interaction", iid)
    assert model.requests[0].purpose == "compress"
    earlier = json.loads(model.requests[0].user)["records"]
    assert [r["evidence"] for r in earlier] == [f"Result {i}" for i in range(4)]
    assert [r["evidence"] for r in view["records"]] == [f"Result {i}" for i in range(4, 8)]
    assert view["records"][-1]["remaining"] == "Check the API"


def test_late_result_and_unheard_current_batch_get_one_decision(store):
    sid = add(store, "UserPromptSubmit", turn_id="one", prompt="Test login.")
    add(store, "Stop", turn_id="one")
    drain(store, sid, Model())
    add(store, "UserPromptSubmit", turn_id="two", now=201, prompt="Can we ship?")
    add(store, "PostToolUse", turn_id="one", now=201.3, tool_response={"exit_code": 1})
    model = Model("Hold the release. The login test failed.")
    drain(store, sid, model, now=205)
    decisions = [json.loads(r.user) for r in model.requests if r.purpose == "narration"]
    assert len(decisions) == 1
    assert decisions[0]["current_request"] == "Can we ship?"
    assert decisions[0]["late_result"]["current_batch_considered"] is False
    assert len(decisions[0]["interaction_trajectory"]["records"]) == 1
    assert store.delivery_current(store.next_delivery())
