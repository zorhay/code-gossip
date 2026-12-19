"""Session history across profile switches, with disposable hooks and a fake provider."""
from datetime import datetime, timezone
import json
from unittest.mock import Mock

import pytest

from engine.trajectory import recovery, runtime
from engine.trajectory.contracts import BatchSummary
from engine.trajectory.processor import Processor
from engine.trajectory.store import SESSION_TTL, Store


@pytest.fixture
def session(tmp_path, monkeypatch):
    (tmp_path / "configs").mkdir()
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.delenv("CODE_GOSSIP_INTERNAL", raising=False)
    monkeypatch.setattr(runtime, "start", Mock())
    monkeypatch.setattr(runtime.time, "time", lambda: 1000000)
    store = Store(tmp_path / "state/trajectories.sqlite3")
    calls = []

    def generate(request):
        calls.append(request)
        return json.dumps({"summary": "Summary of the evidence.", "commentary": "Live update."})

    monkeypatch.setattr("engine.llm.client", lambda config: generate)

    def select(mode, remember=True):
        config = {"soundbar_mode": mode, "voice_on": mode != "effects",
                  "voice_profile": {"phrases": "senior", "clips": "generals"}.get(mode, "narrator"),
                  "narrator_deep_context": remember}
        (tmp_path / "configs/config.json").write_text(json.dumps(config))

    def hook(event, turn="one", **extra):
        return runtime.observe("codex", event, {"session_id": "s", "turn_id": turn, **extra}, root=tmp_path)

    try:
        yield store, select, hook, calls
    finally:
        store.close()


@pytest.mark.parametrize("agent,session_key,event", [
    ("cursor", "conversation_id", "beforeSubmitPrompt"),
    ("claude", "session_id", "UserPromptSubmit"),
    ("codex", "session_id", "UserPromptSubmit"),
])
def test_local_collection_requires_explicit_opt_in(session, agent, session_key, event, tmp_path, monkeypatch):
    store, select, _, calls = session
    data = {session_key: "s", "prompt": "Keep going"}
    for disabled in (False, "true", 1, None):
        select("effects", disabled)
        assert runtime.observe(agent, event, data, root=tmp_path) is None
    select("effects")
    sid = runtime.observe(agent, event, data, root=tmp_path)
    monkeypatch.setenv("CODE_GOSSIP_INTERNAL", "1")
    assert runtime.observe(agent, event, data, root=tmp_path) is None
    assert len(store.export(sid)["events"]) == 1
    assert not calls
    runtime.start.assert_not_called()


def test_switches_within_request_separate_history_from_live_speech(session, tmp_path):
    store, select, hook, calls = session
    select("effects")
    sid = hook("UserPromptSubmit", prompt="Fix the parser")
    hook("PermissionRequest", tool_use_id="a")
    select("phrases")
    hook("PostToolUse", tool_use_id="a", output="Parsing failed", event_id="result")
    runtime.start.assert_not_called()
    select("ai")
    hook("PostToolUse", tool_use_id="a", output="Parsing failed", event_id="result")
    hook("PermissionRequest", tool_use_id="b")
    runtime.work(tmp_path, sid)
    first = json.loads(calls[0].user)
    assert [e["event"] for e in first["batch_events"]] == ["PermissionRequest"]
    assert "Parsing failed" in str(first["interaction_trajectory_so_far"])
    assert store.next_delivery()["text"] == "Live update."
    assert store.next_delivery()["session_through"]
    runtime.work(tmp_path, sid, rollup=True)
    assert [r.purpose for r in calls] == ["interaction"] * 3
    assert all('"commentary"' not in r.system for r in calls[1:])

    runtime.start.reset_mock()
    select("clips")
    hook("PostToolUse", tool_use_id="b", output="Corrected the token")
    assert store.next_delivery() is None
    select("effects")
    hook("PermissionRequest", tool_use_id="c")
    runtime.start.assert_not_called()
    runtime.work(tmp_path, sid, rollup=True)
    assert len(calls) == 3
    select("ai")
    hook("Stop", last_assistant_message="Parser updated")
    runtime.work(tmp_path, sid)
    current = json.loads(calls[3].user)
    assert [e["event"] for e in current["batch_events"]] == ["Stop"]
    assert len(current["interaction_trajectory_so_far"]["records"]) == 3
    assert "Corrected the token" in str(current["interaction_trajectory_so_far"])
    runtime.work(tmp_path, sid, rollup=True)
    exported = store.export(sid)
    assert len(exported["events"]) == 7
    assert len(exported["interaction_records"]) == 5
    assert len(exported["session_records"]) == 1
    assert [n["batch_id"] for n in exported["narrations"] if n["status"] == "pending"] == [
        exported["events"][-1]["batch_id"]]
    assert store.narration_candidate(sid, True) is None


def test_repeated_switches_across_requests_keep_live_work_first(session, tmp_path):
    store, select, hook, calls = session
    for index in range(3):
        select("phrases" if index == 1 else "effects")
        sid = hook("UserPromptSubmit", str(index), prompt=f"Request {index}")
        hook("Stop", str(index), last_assistant_message=f"Outcome {index}")
    hook("UserPromptSubmit", "other", session_id="different", prompt="Unrelated session")
    select("ai")
    hook("UserPromptSubmit", "current", prompt="Ready to ship?")
    hook("Stop", "current")
    runtime.work(tmp_path, sid)
    assert len(calls) == 1
    live = json.loads(calls[0].user)
    assert live["interaction_request"] == "Ready to ship?"
    assert live["original_session_task"] == "Request 0"
    assert [r["interaction"] for r in live["prior_session_trajectory"]["recent_local_events"]] == [1, 1, 2, 2, 3, 3]
    runtime.work(tmp_path, sid, rollup=True)
    assert len(store.export(sid)["session_records"]) == 4
    assert [json.loads(r.user)["interaction_request"] for r in calls if r.purpose == "interaction"] == [
        "Ready to ship?", "Request 0", "Request 1", "Request 2"]
    assert all("Unrelated session" not in r.user for r in calls)
    count = len(calls)
    runtime.work(tmp_path, sid)
    runtime.work(tmp_path, sid, rollup=True)
    assert len(calls) == count


def test_disabling_history_mid_request_blocks_local_evidence_and_pending_speech(session, tmp_path, monkeypatch):
    store, select, hook, calls = session
    select("effects")
    sid = hook("UserPromptSubmit", prompt="Local-only task")
    hook("PreToolUse", command="Local-only command")
    select("ai")
    hook("PermissionRequest", tool_use_id="a")
    runtime.work(tmp_path, sid)
    assert store.next_delivery()
    assert "Local-only command" in calls[0].user
    select("ai", False)
    speak = Mock()
    monkeypatch.setattr("engine.speech.speak", speak)
    runtime.deliver(tmp_path)
    speak.assert_not_called()
    calls.clear()
    hook("Stop", last_assistant_message="Live outcome")
    runtime.work(tmp_path, sid)
    runtime.work(tmp_path, sid, rollup=True)
    assert len(calls) == 1 and "Live outcome" in calls[0].user
    assert "Local-only" not in calls[0].user
    assert "Summary of the evidence" not in calls[0].user
    assert store.next_local_batch(sid)
    select("effects", False)
    assert hook("UserPromptSubmit", "other", prompt="Do not collect") is None
    assert len(store.export(sid)["events"]) == 4


def test_live_decision_with_history_off_excludes_unsummarized_local_backlog(session, tmp_path):
    store, select, hook, calls = session
    select("ai")
    sid = hook("UserPromptSubmit", prompt="Review the patch")
    hook("PermissionRequest", tool_use_id="first")
    runtime.work(tmp_path, sid)
    for index, mode in enumerate(("effects", "phrases", "clips")):
        select(mode)
        hook("PermissionRequest", tool_use_id=str(index), command=f"Private operation {index}")
    select("ai", False)
    hook("Stop", last_assistant_message="Review complete")
    runtime.work(tmp_path, sid)
    assert len(calls) == 2
    assert "Review the patch" in calls[-1].user and "Review complete" in calls[-1].user
    assert "Private operation" not in calls[-1].user
    assert store.next_local_batch(sid)


def test_mixed_turn_keeps_unheard_live_changes_after_opt_out(session, tmp_path):
    store, select, hook, calls = session
    select("ai")
    sid = hook("UserPromptSubmit", prompt="Review release")
    select("effects")
    hook("PostToolUse", output="Private local output")
    select("ai", False)
    store.commit_batch(BatchSummary(store.next_batch(sid)["id"], "Review started"), 1000000)
    # A real change has fallen out of the four most recent records.
    for index in range(7):
        hook("PermissionRequest", tool_use_id=str(index))
        batch = store.next_batch(sid)
        summary = json.dumps({"summary": "Check", "change": "LIVE_FAILURE" if index == 1 else ""})
        store.commit_batch(BatchSummary(batch["id"], summary), 1000000)
    hook("Stop")
    runtime.work(tmp_path, sid)
    assert "Private local output" not in calls[0].user
    assert "LIVE_FAILURE" in calls[0].user


@pytest.mark.parametrize("remember", [True, False])
def test_local_polling_never_displaces_pending_live_results(session, tmp_path, remember):
    store, select, hook, calls = session
    select("ai")
    sid = hook("UserPromptSubmit", prompt="Review release")
    select("effects")
    hook("PostToolUse", output="Local error")
    for _ in range(10):
        hook("PostToolUse", output="Polling")
    select("ai", remember)
    # Three closed live batches make Stop the next decision.
    hook("PostToolUse", output="Live error")
    hook("PermissionRequest", tool_use_id="approval")
    hook("Stop")
    runtime.work(tmp_path, sid)
    assert json.loads(calls[0].user)["batch_events"][-1]["event"] == "Stop"
    assert "Live error" in calls[0].user
    assert calls[0].user.count("Local error") == int(remember)
    assert calls[0].user.count("Polling") == int(remember)


def test_background_summary_during_compression_cannot_disappear(session):
    store, select, hook, _ = session
    select("ai")
    sid = hook("UserPromptSubmit", prompt="Review release")
    select("effects")
    hook("PostToolUse", output="Late finding")
    select("ai")
    store.commit_batch(BatchSummary(store.next_batch(sid)["id"], "Review started"), 1000000)
    for index in range(8):
        hook("PermissionRequest", tool_use_id=str(index))
        batch = store.next_batch(sid)
        store.commit_batch(BatchSummary(batch["id"], "live " * 320), 1000000)
    hook("PostToolUse", tool_use_id="7")
    other = Store(store.path)
    background = Processor(other, lambda request: "Late finding")
    compressed = []

    def generate(request):
        if request.purpose == "compress":
            compressed.append(request.user)
            assert background.rollup_step(sid, 1000002) == "batch"
            return "Earlier summary"
        return '{"summary":"Current work","commentary":""}'

    try:
        Processor(store, generate).step(sid, 1000002, allow_rollup=False)
    finally:
        other.close()
    assert len(compressed) == 1 and "Late finding" not in compressed[0]
    assert "Late finding" in str(store.trajectory("interaction", batch["interaction_id"])["records"])


def test_local_only_maintenance_without_workers(session, monkeypatch):
    store, select, hook, _ = session
    select("effects")
    hook("UserPromptSubmit", prompt="Old", session_id="expired")
    monkeypatch.setattr(runtime.time, "time", lambda: 1000000 + SESSION_TTL)
    limit = Store.limit_payloads
    monkeypatch.setattr(Store, "limit_payloads", lambda self, sid: limit(self, sid, limit=100))
    sid = hook("UserPromptSubmit", prompt="long " * 300)
    assert json.loads(store.export(sid)["events"][0]["payload"])["evicted"]
    assert store.rows("SELECT source_id FROM sessions") == [{"source_id": "s"}]
    runtime.start.assert_not_called()


def line(kind, when=999990, **payload):
    return json.dumps({"timestamp": datetime.fromtimestamp(when, timezone.utc).isoformat(),
                       "type": "event_msg", "payload": {"type": kind, **payload}}) + "\n"


def transcript(tmp_path, contents, session="s"):
    path = tmp_path / "sessions/2026/12/18/rollout-s.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    header = {"type": "session_meta", "payload": {"id": session, "instructions": "Private system data"}}
    path.write_text(json.dumps(header) + "\n" + contents)
    return path


def test_transcript_fills_only_missing_events_across_restarts(session, tmp_path):
    store, select, hook, calls = session
    tool = {"type": "CommandExecution", "id": "result", "aggregated_output": "Recovered output",
            "command": "Private command", "exit_code": 1}
    contents = (
        line("task_started", turn_id="missing") + line("user_message", message="Earlier goal") +
        line("task_complete", turn_id="missing", last_agent_message="Earlier outcome") +
        line("item_completed", turn_id="one", thread_id="s", item={
            "type": "UserMessage", "content": [{"type": "text", "text": "Duplicate prompt"}]}) +
        line("item_completed", turn_id="one", item={**tool, "id": "known", "aggregated_output": "Duplicate output"}) +
        line("item_completed", turn_id="one", item=tool) * 2 +
        line("task_complete", turn_id="one", last_agent_message="Duplicate stop") +
        line("item_completed", turn_id="one", thread_id="other", item={**tool, "id": "other",
                                                                       "aggregated_output": "Private result"}) +
        line("user_message", when=1, turn_id="old", message="Private old data") +
        line("user_message", when=1000010, turn_id="future", message="Private future data") +
        line("agent_reasoning", turn_id="one", text="Private reasoning") + "bad json\n" +
        line("user_message", turn_id="partial", message="Private incomplete")[:-1])
    path = transcript(tmp_path, contents)
    select("effects")
    sid = hook("UserPromptSubmit", prompt="Real prompt", transcript_path=str(path))
    hook("PostToolUseFailure", tool_use_id="known", error="Actual error")
    select("ai")
    hook("Stop")
    runtime.work(tmp_path, sid)
    request = json.loads(calls[0].user)
    assert [e["evidence"] for e in request["prior_session_trajectory"]["transcript_gaps"]] == [
        "Earlier goal", "Earlier outcome"]
    gaps = request["interaction_trajectory_so_far"]["transcript_gaps"]
    assert len(gaps) == 1 and "Recovered output" in gaps[0]["evidence"]
    assert "Private" not in calls[0].user and "Duplicate" not in calls[0].user
    assert "Real prompt" in calls[0].user and "Actual error" in calls[0].user
    assert store.next_delivery()["session_through"]
    assert len(store.export(sid)["events"]) == 3
    assert recovery.recover(store, sid, 1000000) == request["prior_session_trajectory"]["transcript_gaps"] + gaps
    select("clips")
    hook("PostToolUse", tool_use_id="result", output="Actual result")
    select("ai")
    hook("UserPromptSubmit", "second", prompt="Next")
    hook("Stop", "second")
    runtime.work(tmp_path, sid)
    assert "Recovered output" not in calls[-1].user
    assert "Actual result" in calls[-1].user
    assert "Earlier goal" in calls[-1].user
    assert len(store.export(sid)["events"]) == 6


def test_joining_mid_turn_recovers_request_without_leaking_after_opt_out(session, tmp_path, monkeypatch):
    store, select, hook, calls = session
    path = transcript(tmp_path, line("user_message", turn_id="old", message="Outside the tail") +
                      "x" * 4096 + "\n" + line("item_completed", turn_id="one", item={
                          "type": "UserMessage", "content": [{"type": "text", "text": "Missing objective"}]}))
    monkeypatch.setattr(recovery, "TAIL_BYTES", 1024)
    select("ai")
    sid = hook("PermissionRequest", transcript_path=str(path), tool_use_id="a")
    runtime.work(tmp_path, sid)
    assert json.loads(calls[0].user)["interaction_request"] == "Missing objective"
    assert "Outside the tail" not in calls[0].user
    assert store.export(sid)["interactions"][0]["request"] == ""
    assert store.next_delivery()["session_through"]
    select("ai", False)
    hook("Stop")
    runtime.work(tmp_path, sid)
    assert "Missing objective" not in calls[-1].user
    assert "Summary of the evidence" not in calls[-1].user


def test_transcript_deduplicates_poll_assigned_to_earlier_turn(session, tmp_path):
    store, select, hook, _ = session
    path = transcript(tmp_path, line("item_completed", turn_id="two", item={
        "type": "CommandExecution", "id": "poll", "aggregated_output": "Already observed"}))
    select("ai")
    sid = hook("UserPromptSubmit", prompt="Run checks", transcript_path=str(path))
    hook("PostToolUse", tool_use_id="start", tool_response={"session_id": 44})
    hook("Stop")
    hook("UserPromptSubmit", "two", prompt="Can we ship?")
    hook("PostToolUse", "two", tool_use_id="poll", tool_input={"session_id": 44}, output="Real result")
    events = store.export(sid)["events"]
    assert events[0]["interaction_id"] == events[-1]["interaction_id"]
    assert recovery.recover(store, sid, 1000000) == []


@pytest.mark.parametrize("observed", [True, False])
def test_long_turn_retains_missing_request_and_only_unobserved_results(session, tmp_path, observed):
    store, select, hook, _ = session
    contents = line("user_message", turn_id="one", message="Missing request")
    select("effects")
    for index in range(70):
        contents += line("item_completed", turn_id="one", item={
            "type": "CommandExecution", "id": str(index), "aggregated_output": "Known result"})
        if observed:
            hook("PostToolUse", tool_use_id=str(index), output="Known result")
    path = transcript(tmp_path, contents)
    sid = hook("Stop", transcript_path=str(path))
    recovered = recovery.recover(store, sid, 1000000)
    assert recovered[0]["evidence"] == "Missing request"
    assert len(recovered) == (1 if observed else 64)


def test_switch_during_background_summary_preserves_pending_history(session, tmp_path, monkeypatch):
    store, select, hook, calls = session
    select("effects")
    sid = hook("UserPromptSubmit", prompt="Background task")
    hook("Stop")
    select("ai")
    hook("UserPromptSubmit", "two", prompt="New request")
    hook("Stop", "two")
    runtime.work(tmp_path, sid)

    def pause(request):
        select("phrases")
        return "Discard this response"

    with monkeypatch.context() as change:
        change.setattr("engine.llm.client", lambda config: pause)
        runtime.work(tmp_path, sid, rollup=True)
    assert store.next_local_batch(sid)["attempts"] == 0
    select("ai")
    runtime.work(tmp_path, sid, rollup=True)
    assert store.next_local_batch(sid) is None
    assert len(store.export(sid)["session_records"]) == 2
    assert all("Discard this response" not in r.user for r in calls)


@pytest.mark.parametrize("problem", ["missing", "outside", "wrong_id", "malformed", "disabled"])
def test_recovery_fails_closed_without_blocking_live_work(session, tmp_path, monkeypatch, problem):
    _, select, hook, calls = session
    path = transcript(tmp_path, line("user_message", turn_id="old", message="Secret"),
                      session="other" if problem == "wrong_id" else "s")
    if problem == "missing":
        path = path.with_name("missing.jsonl")
    if problem == "outside":
        path.symlink_to(path.rename(tmp_path / "outside.jsonl"))
    if problem == "malformed":
        path.write_text("bad header\n")
    if problem == "disabled":
        monkeypatch.setattr(recovery, "recover", Mock(side_effect=AssertionError("Transcript read while off")))
    select("ai", problem != "disabled")
    sid = hook("UserPromptSubmit", prompt="Live request", transcript_path=str(path))
    hook("Stop")
    runtime.work(tmp_path, sid)
    assert len(calls) == 1 and "Live request" in calls[0].user
    assert "Secret" not in calls[0].user
