"""Codex transport and recursion regression tests: no network or real audio."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from unittest.mock import Mock, patch

import pytest
import narrate
import preview
from engine import llm
from engine.trajectory import runtime
from engine.trajectory.store import Store
from soundbar.catalog import NARRATOR_PROVIDERS
from tests.test_codex import codex


def fake_cli(tmp_path, monkeypatch, source):
    binary = tmp_path / "codex"
    binary.write_text(f"#!{sys.executable}\n" + source)
    binary.chmod(0o755)
    monkeypatch.setattr(llm, "codex_binary", lambda: str(binary))
    return binary


def test_transport_isolated_prompt_and_final_stdout(tmp_path, monkeypatch):
    record = tmp_path / "request.json"
    monkeypatch.setenv("REQUEST_RECORD", str(record))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "existing-auth-home"))
    fake_cli(tmp_path, monkeypatch, '''import os,sys,json
from pathlib import Path
args = sys.argv[1:]
instruction = next(a.split("=",1)[1] for a in args if a.startswith("model_instructions_file="))
Path(os.environ["REQUEST_RECORD"]).write_text(json.dumps({
    "args": args, "prompt": sys.stdin.read(), "cwd": os.getcwd(),
    "guard": os.environ.get("CODE_GOSSIP_NARRATOR"),
    "auth_home": os.environ.get("CODEX_HOME"),
    "instructions": Path(json.loads(instruction)).read_text()}))
print("Private CLI diagnostics", file=sys.stderr)
print("  Updated the parser.  ")
''')
    assert llm._dispatch("codex_cli", "chosen-model", "", "Speak naturally", "Edited parser.py") == "Updated the parser."
    request = json.loads(record.read_text())
    args = request["args"]
    assert args[0] == "exec" and args[-1] == "-"
    assert args[args.index("--model") + 1] == "chosen-model"
    for option in ("--ephemeral", "--ignore-user-config", "--skip-git-repo-check"):
        assert option in args
    for feature in ("hooks", "shell_tool", "plugins", "apps", "multi_agent"):
        assert args[args.index(feature) - 1] == "--disable"
    assert args[args.index("--sandbox") + 1] == "read-only"
    assert "project_doc_max_bytes=0" in args
    assert request["prompt"] == "Edited parser.py"
    assert "Speak naturally" in request["instructions"]
    assert request["guard"] == "1"
    assert request["auth_home"] == str(tmp_path / "existing-auth-home")
    assert not Path(request["cwd"]).exists(), "Temporary context must be cleaned up"


def test_cancel_during_exec_launch_closes_process_without_writing_prompt(tmp_path, monkeypatch):
    from engine.trajectory.contracts import GenerationCancelled
    received = tmp_path / "received"
    fake_cli(tmp_path, monkeypatch, f"""import sys
from pathlib import Path
prompt = sys.stdin.read()
if prompt:
    Path({str(received)!r}).write_text(prompt)
""")
    with patch.object(llm.os, "killpg", wraps=os.killpg) as kill:
        check = Mock(side_effect=[None, GenerationCancelled])
        with pytest.raises(GenerationCancelled):
            llm._call_codex_cli("", "Summary", "Private task", before_submit=check)
        kill.assert_called_once()
    assert not received.exists()


def test_default_model_and_catalog_agree(tmp_path, monkeypatch):
    fake_cli(tmp_path, monkeypatch, 'import sys\nassert "--model" not in sys.argv\nprint("Ready.")\n')
    assert narrate.PROVIDERS["codex_cli"] == NARRATOR_PROVIDERS["codex_cli"]
    assert narrate.call_provider("codex_cli", "", "", "Edited app.ts", "pair_programmer") == "Ready."


def install_cli(path, log, missing="", *, ignores=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = "--ephemeral --ignore-user-config --skip-git-repo-check --sandbox --color --disable -c --model"
    path.write_text(f"""#!{sys.executable}
import os, sys
from pathlib import Path
with Path({str(log)!r}).open("a") as out:
    print(Path(sys.argv[0]).parent.name, *sys.argv[1:3], file=out)
assert os.environ["CODE_GOSSIP_INTERNAL"] == os.environ["CODE_GOSSIP_NARRATOR"] == "1"
print("private stderr", file=sys.stderr)
if sys.argv[1:] == ["exec", "--help"]:
    assert not sys.stdin.read()
    print({flags.replace(missing, '')!r})
elif sys.argv[-2:] == ["features", "list"]:
    assert not sys.stdin.read() and Path(os.environ["CODEX_HOME"]).resolve() == Path.cwd()
    for name in ("hooks", "shell_tool", "plugins", "apps", "multi_agent"):
        if name == {missing!r} and not {ignores!r}:
            if name in sys.argv:
                sys.exit("Unknown feature, private stderr")
            continue
        disabled = name in sys.argv and sys.argv[sys.argv.index(name)-1] == "--disable" and name != {missing!r}
        print(name, "stable", "false" if disabled else "true")
elif sys.argv[1:] == ["--version"]:
    print("codex-cli 0.21.0")
else:
    assert not {missing!r}
    assert "--ignore-user-config" in sys.argv and "--ephemeral" in sys.argv
    assert sys.argv[sys.argv.index("--sandbox")+1] == "read-only"
    assert sys.stdin.read() == "Test event"
    print("Generated")
""")
    path.chmod(0o700)


def test_shadowed_cli_uses_compatible_install_without_sending_context_to_old(tmp_path, monkeypatch):
    old, new, log = tmp_path / "old/codex", tmp_path / ".local/bin/codex", tmp_path / "calls"
    install_cli(old, log, "--ephemeral")
    install_cli(new, log)
    monkeypatch.setenv("PATH", str(old.parent))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    is_file = Path.is_file
    monkeypatch.setattr(Path, "is_file", lambda path: path in (old, new) and is_file(path))
    assert narrate.check_provider("codex_cli", "", "")["ok"]
    assert log.read_text().splitlines() == ["old exec --help", "bin exec --help", "bin --disable hooks"]
    assert llm._call_codex_cli("", "Test", "Test event") == "Generated"
    assert log.read_text().splitlines()[-1] == "bin exec --ephemeral"
    assert len(log.read_text().splitlines()) == 4
    # Installing a newer executable at the same path invalidates the worker cache.
    install_cli(old, log)
    assert llm.codex_binary() == str(old)


@pytest.mark.parametrize("feature", ["hooks", "shell_tool", "plugins", "apps", "multi_agent"])
@pytest.mark.parametrize("ignores", [False, True])
def test_feature_values_checked_before_sending_any_context(tmp_path, monkeypatch, feature, ignores):
    old, new, log = tmp_path / "old/codex", tmp_path / "new/codex", tmp_path / "calls"
    install_cli(old, log, feature, ignores=ignores)
    install_cli(new, log)
    candidates = [str(old)]
    monkeypatch.setattr(llm, "executables", lambda name: candidates)
    result = narrate.check_provider("codex_cli", "", "")
    assert not result["ok"] and f"--disable {feature}" in result["message"]
    assert "private stderr" not in result["message"]
    candidates.append(str(new))
    assert narrate.check_provider("codex_cli", "", "")["ok"]
    assert llm._call_codex_cli("", "Test", "Test event") == "Generated"
    assert [line for line in log.read_text().splitlines() if "exec --ephemeral" in line] == ["new exec --ephemeral"]


@pytest.mark.parametrize("missing", ["--ephemeral", "--ignore-user-config", "--disable", "--sandbox"])
def test_incompatible_cli_reports_safe_diagnostic_and_stops_worker(tmp_path, monkeypatch, caplog, missing):
    old, log = tmp_path / "old/codex", tmp_path / "calls"
    install_cli(old, log, missing)
    monkeypatch.setattr(llm, "executables", lambda name: [str(old)])
    config = dict(voice_profile="narrator", voice_on=True, narrator_provider="codex_cli",
                  narrator_model="", narrator_api_key="")
    result = preview.run({"mode":"ai", "check":True, "scope":"provider", "config":config})
    assert not result["ok"]
    for value in (str(old), "0.21.0", missing, "Upgrade"):
        assert value in result["message"]
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(runtime, "settings", lambda root: config)
    sid = runtime.observe("codex", "UserPromptSubmit", {"session_id":"one", "prompt":"private prompt"},
                          root=tmp_path, launch=False)
    runtime.observe("codex", "Stop", {"session_id":"one"}, root=tmp_path, launch=False)
    with patch.object(runtime.time, "sleep") as sleep:
        runtime.work(tmp_path, sid)
    sleep.assert_not_called()
    assert result["message"] in caplog.text
    for secret in ("private prompt", "private stderr"):
        assert secret not in result["message"] + caplog.text
    assert log.read_text().splitlines() == ["old exec --help", "old --version", "old --version"]
    store = Store(tmp_path / "state/trajectories.sqlite3")
    try:
        assert store.next_batch(sid)["attempts"] == 1
        assert not store.next_delivery()
    finally:
        store.close()


def test_cli_discovery_with_restricted_hook_path(tmp_path, monkeypatch):
    import paths
    binary = tmp_path / ".local/bin/codex"
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    # Keep the test independent of machine-wide CLI installations.
    real_is_file = Path.is_file
    monkeypatch.setattr(Path, "is_file", lambda path: path == binary and real_is_file(path))
    assert paths.executable("codex") == str(binary)


def test_missing_binary_and_failure_do_not_expose_diagnostics(tmp_path, monkeypatch):
    monkeypatch.setattr(llm, "executables", lambda name: [])
    with pytest.raises(RuntimeError, match="not found"):
        llm._call_codex_cli("", "System", "Event")
    fake_cli(tmp_path, monkeypatch, 'import sys\nprint("secret diagnostic", file=sys.stderr)\nprint("Do not speak partial output")\nsys.exit(1)\n')
    with pytest.raises(RuntimeError, match="Codex CLI failed") as error:
        llm._call_codex_cli("", "System", "Event")
    assert "secret" not in str(error.value)


def test_timeout_kills_child_processes(tmp_path, monkeypatch):
    marker = tmp_path / "orphan.txt"
    ready = tmp_path / "child-started"
    start = tmp_path / "start-timer"
    child = f'''import time
from pathlib import Path
Path({str(ready)!r}).touch()
while not Path({str(start)!r}).exists():
    time.sleep(0.01)
time.sleep(1)
Path({str(marker)!r}).touch()
'''
    source = f'''import subprocess,sys,time
subprocess.Popen([sys.executable, "-c", {child!r}])
time.sleep(30)
'''
    fake_cli(tmp_path, monkeypatch, source)
    real_popen = subprocess.Popen

    def started_cli(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        try:
            # Test group cleanup after startup, independent of interpreter launch time.
            deadline = time.monotonic() + 5
            while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists(), "The child must actually start before testing cleanup"
            start.touch()
            return process
        except BaseException:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()
            raise

    monkeypatch.setattr(llm.subprocess, "Popen", started_cli)
    with pytest.raises(RuntimeError, match="timed out"):
        llm._call_codex_cli("", "System", "Event", timeout=0.5)
    time.sleep(0.7)
    assert not marker.exists(), "A child must not outlive the narrator deadline"


def test_cli_child_hooks_cannot_reenter_playback(tmp_path, monkeypatch):
    """Force lifecycle hooks from a child even if CLI hook suppression regresses."""
    root = Path(__file__).resolve().parents[1] / "code-gossip"
    marker = tmp_path / "playback.txt"
    # Import the real adapter, but use a disposable runtime that records playback.
    runtime = tmp_path / "runtime"
    (runtime / "engine").mkdir(parents=True)
    (runtime / "engine/play.sh").write_text(f'echo played >> "{marker}"\n')
    events = ["SessionStart", "UserPromptSubmit", "Stop", "SessionEnd"]
    source = f'''import importlib.util,json,sys,subprocess
from pathlib import Path
spec=importlib.util.spec_from_file_location("adapter", {str(root / "hooks/codex.py")!r})
adapter=importlib.util.module_from_spec(spec)
spec.loader.exec_module(adapter)
for event in {events!r}:
    adapter.dispatch({{"hook_event_name":event}}, Path({str(runtime)!r}))
    # Shared playback must exit before reading stdin or resolving dependencies.
    result=subprocess.run(["/bin/bash", "-x", {str(root / "engine/play.sh")!r}, "stop"],
                          input="{{}}", text=True, capture_output=True, timeout=1)
    assert result.returncode == 0
    assert "STDIN_DATA=" not in result.stderr
print("Updated the code.")
'''
    fake_cli(tmp_path, monkeypatch, source)
    assert llm._call_codex_cli("", "System", "Event") == "Updated the code."
    assert not marker.exists()
    # Positive control: normal agent events still dispatch to the runtime.
    monkeypatch.delenv("CODE_GOSSIP_NARRATOR", raising=False)
    codex.dispatch({"hook_event_name": "Stop"}, runtime)
    assert marker.read_text() == "played\n"


def test_playback_guard_exits_without_waiting_for_hook_stdin():
    play = Path(__file__).resolve().parents[1] / "code-gossip/engine/play.sh"
    with subprocess.Popen(["/bin/bash", str(play), "stop"], stdin=subprocess.PIPE,
                          env=dict(os.environ, CODE_GOSSIP_NARRATOR="1")) as process:
        assert process.wait(timeout=1) == 0
