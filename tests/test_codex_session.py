"""Exercise the live transport over real stdio pipes with an offline stub."""
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from engine import codex_session
from engine.trajectory import runtime
from engine.trajectory.contracts import TextRequest


@pytest.fixture
def server(tmp_path, monkeypatch):
    log = tmp_path / "requests"
    binary = tmp_path / "codex"
    binary.write_text(f"#!{sys.executable}\n" + r'''
import json, os, sys, time
from pathlib import Path
def record(item):
    with Path(os.environ["TEST_REQUESTS"]).open("a") as f:
        print(json.dumps(item), file=f)
def send(**item):
    print(json.dumps(item), flush=True)
record(dict(pid=os.getpid(), args=sys.argv[1:], cwd=os.getcwd(),
            internal=os.environ["CODE_GOSSIP_INTERNAL"], narrator=os.environ["CODE_GOSSIP_NARRATOR"]))
mode = os.environ.get("TEST_MODE")
for line in sys.stdin:
    message=json.loads(line)
    record(message)
    method=message["method"]
    params=message["params"]
    if method=="initialized":
        continue
    result={}
    if method=="model/list":
        result=dict(data=[dict(model="cli-default",isDefault=True)])
    if method=="thread/start":
        if mode=="old":
            send(id=message["id"], error={"message":"do not log this"})
            continue
        thread=str(message["id"])
        result=dict(model=params["model"], reasoningEffort="low", sandbox=dict(type="readOnly"),
                    thread=dict(id=thread, ephemeral=mode!="persistent"))
    send(id=message["id"],result=result)
    if method=="turn/start":
        if mode=="hang":
            time.sleep(60)
        if mode=="request":
            send(id=42,method="item/commandExecution/requestApproval",params={})
            continue
        for tid,phase,text in [(thread,"commentary","partial"),(thread,"final_answer","final"),
                               ("unrelated","final_answer","private")]:
            send(method="item/completed",params=dict(threadId=tid,item=dict(type="agentMessage",phase=phase,text=text)))
        send(method="turn/completed",params=dict(threadId=thread,turn=dict(status="failed" if mode=="failed" else "completed")))
''')
    binary.chmod(0o700)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("TEST_REQUESTS", str(log))
    monkeypatch.setattr(codex_session, "executable", lambda name: str(binary))
    session = codex_session.CodexSession()
    try:
        yield session, log
    finally:
        session.close()


def test_reuse_only_the_process_with_private_threads(server):
    session, log = server
    assert session.process is None
    for n in (1, 2):
        assert session.generate(TextRequest("interaction", "Summary", f"Input {n}"), "test-model") == "final"
    proc = session.process
    session.close()
    launch, *messages = map(json.loads, log.read_text().splitlines())
    assert not Path(launch["cwd"]).exists() and proc.poll() is not None
    assert launch["internal"] == launch["narrator"] == "1"
    args = launch["args"]
    assert args[:2] == ["app-server", "--stdio"]
    for feature in ("hooks", "shell_tool", "plugins", "apps", "multi_agent"):
        assert args[args.index(feature) - 1] == "--disable"
    assert "notify=[]" in args and "project_doc_max_bytes=0" in args
    assert 'web_search="disabled"' in args
    starts = [m["params"] for m in messages if m["method"] == "thread/start"]
    turns = [m["params"] for m in messages if m["method"] == "turn/start"]
    assert len(starts) == len(turns) == 2
    assert all(t["sandbox"] == "read-only" and t["ephemeral"] for t in starts)
    assert all(t["model"] == "test-model" and t["effort"] == "low" for t in turns)
    assert [t["input"][0]["text"] for t in turns] == ["Input 1", "Input 2"]
    assert turns[0]["threadId"] != turns[1]["threadId"]
    assert [t["threadId"] for t in turns] == [
        m["params"]["threadId"] for m in messages if m["method"] == "thread/unsubscribe"]


def test_custom_provider_uses_isolated_exec_without_starting_server(server, tmp_path):
    session, log = server
    (tmp_path / "config.toml").write_text('model_provider="custom"')
    assert session.generate(TextRequest("interaction", "Summary", "Test"), "") is None
    assert not log.exists()


def test_use_cli_default_once_and_keep_explicit_model_override(server):
    session, log = server
    for name in ("", "", "chosen"):
        assert session.generate(TextRequest("interaction", "Summary", "Input"), name) == "final"
    _, *messages = map(json.loads, log.read_text().splitlines())
    assert sum(m["method"] == "model/list" for m in messages) == 1
    assert [m["params"]["model"] for m in messages if m["method"] == "thread/start"] == [
        "cli-default", "cli-default", "chosen"]


def test_server_suppresses_configured_integrations(server, tmp_path):
    pytest.importorskip("tomllib")
    (tmp_path / "config.toml").write_text('notify=["private"]\n[mcp_servers.example]\ncommand="ignored"')
    session, log = server
    assert session.generate(TextRequest("interaction", "Summary", "Input"), "chosen") == "final"
    args = json.loads(log.read_text().splitlines()[0])["args"]
    assert "mcp_servers.example.enabled=false" in args and "notify=[]" in args


@pytest.mark.parametrize("mode", ["old", "persistent"])
def test_unusable_server_falls_back_before_sending_context(server, monkeypatch, mode):
    session, log = server
    monkeypatch.setenv("TEST_MODE", mode)
    assert session.generate(TextRequest("interaction", "Summary", "Private input"), "") is None
    assert session.disabled and session.process is None
    assert "Private input" not in log.read_text()


@pytest.mark.parametrize("mode", ["failed", "hang", "request"])
def test_unfinished_turn_never_returns_partial_text_or_replays_in_exec(server, monkeypatch, mode):
    session, log = server
    monkeypatch.setenv("TEST_MODE", mode)
    with pytest.raises(RuntimeError, match="Codex commentary failed"):
        session.generate(TextRequest("interaction", "Summary", "Input"), "", timeout=1.5)
    assert session.disabled and session.process is None
    launch = json.loads(log.read_text().splitlines()[0])
    with pytest.raises(ProcessLookupError):
        os.kill(launch["pid"], 0)


def test_disabling_ai_during_codex_startup_never_submits_the_prompt(server, monkeypatch, tmp_path):
    _, log = server
    config = {"voice_profile": "narrator", "voice_on": True, "narrator_provider": "codex_cli"}
    monkeypatch.setattr(runtime, "settings", lambda _: dict(config))
    call = codex_session.CodexSession._call

    def disable_after_setup(self, method, params):
        result = call(self, method, params)
        if method == "thread/start":
            config["voice_on"] = False
        return result

    monkeypatch.setattr(codex_session.CodexSession, "_call", disable_after_setup)
    data = {"session_id": "one", "prompt": "Private task"}
    sid = runtime.observe("codex", "UserPromptSubmit", data, root=tmp_path, launch=False)
    runtime.observe("codex", "Stop", {"session_id": "one"}, root=tmp_path, launch=False)
    runtime.work(tmp_path, sid)
    messages = log.read_text()
    assert "thread/start" in messages
    assert "turn/start" not in messages and "Private task" not in messages


def test_idle_worker_wakes_for_next_hook_or_stops_at_deadline(server, monkeypatch, tmp_path):
    session, _ = server
    clock = [0.0]
    config = {"voice_profile": "narrator", "voice_on": True, "narrator_provider": "codex_cli"}
    monkeypatch.setattr(runtime, "settings", lambda _: config)
    monkeypatch.setattr(runtime, "time", SimpleNamespace(monotonic=lambda: clock[0],
                        sleep=lambda delay: clock.__setitem__(0, clock[0] + delay)))
    store = Mock()
    # An event after nine quiet minutes should reuse the child and reset the timer.
    store.generation.side_effect = lambda _: 3 if clock[0] < 9 * 60 else 4
    session.generate(TextRequest("interaction", "Summary", "Input"), "")
    assert runtime.wait_for_hook(tmp_path, store, 1, 3, session)
    idle_since = clock[0]
    assert not runtime.wait_for_hook(tmp_path, store, 1, 4, session)
    assert 600 <= clock[0] - idle_since <= 600.21
    config["voice_on"] = False
    assert not runtime.wait_for_hook(tmp_path, store, 1, 3, session)
