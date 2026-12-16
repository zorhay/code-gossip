"""On-demand Codex transport owned by a live trajectory worker.

The process can be reused. Each request gets a new ephemeral thread over
private pipes, never a shared conversation or a network listener.
"""
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import tempfile
import time

from engine.llm import CODEX_INSTRUCTIONS, CODEX_OPTIONS
from paths import executable


IDLE_SECONDS = 600  # 10 minutes


def server_options():
    # app-server lacks exec's --ignore-user-config. Only reuse it when we
    # can isolate the settings it would load. Otherwise use isolated exec.
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    config = home / "config.toml"
    options = ["-c", "notify=[]"]
    if config.exists():
        import tomllib
        with config.open("rb") as source:
            settings = tomllib.load(source)
        if settings.keys() - {"model", "model_reasoning_effort", "desktop", "notify", "projects",
                              "plugins", "marketplaces", "hooks", "mcp_servers"}:
            return None
        for name in settings.get("mcp_servers", {}):
            if not name.replace("-", "").replace("_", "").isalnum():
                return None
            options.extend(["-c", f"mcp_servers.{name}.enabled=false"])
    return options


class CodexSession:
    def __init__(self):
        self.process = self.directory = None
        self.default_model = None
        self.disabled = False
        self.sequence = 0
        self.buffer = b""

    def close(self):
        process, self.process = self.process, None
        if process is not None:
            process.stdin.close()
            try:
                process.wait(timeout=.5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
            process.stdout.close()
        if self.directory:
            self.directory.cleanup()
            self.directory = None
        self.buffer = b""

    def _start(self):
        binary = executable("codex")
        options = server_options()
        if not binary or options is None:
            return False
        self.directory = tempfile.TemporaryDirectory(prefix="code-gossip-codex-")
        self.process = subprocess.Popen(
            [binary, "app-server", "--stdio", *CODEX_OPTIONS, *options],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            cwd=self.directory.name, start_new_session=True, bufsize=0,
            env=dict(os.environ, CODE_GOSSIP_NARRATOR="1", CODE_GOSSIP_INTERNAL="1"),
        )
        os.set_blocking(self.process.stdin.fileno(), False)
        self._call("initialize", {"clientInfo": {"name": "code_gossip", "version": "1.0"}})
        self._send({"method": "initialized", "params": {}})
        return True

    def _remaining(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        return remaining

    def _send(self, message):
        pipe = self.process.stdin
        data = memoryview((json.dumps(message, ensure_ascii=False) + "\n").encode())
        while data:
            if not select.select([], [pipe], [], self._remaining())[1]:
                raise TimeoutError
            data = data[os.write(pipe.fileno(), data):]

    def _receive(self):
        pipe = self.process.stdout
        while b"\n" not in self.buffer:
            if not select.select([pipe], [], [], self._remaining())[0]:
                raise TimeoutError
            chunk = os.read(pipe.fileno(), 65536)
            if not chunk or len(self.buffer) > 2 ** 21:
                raise ValueError
            self.buffer += chunk
        line, self.buffer = self.buffer.split(b"\n", 1)
        message = json.loads(line)
        if "id" in message and "method" in message:
            # Never service tool or permission requests.
            raise ValueError
        return message

    def _call(self, method, params):
        self.sequence += 1
        self._send({"method": method, "id": self.sequence, "params": params})
        while True:
            reply = self._receive()
            if reply.get("id") == self.sequence:
                return reply["result"]

    def generate(self, request, model, timeout=30, *, before_submit=None):
        """Return None only before submitting a turn, for the exec fallback."""
        if self.disabled:
            return None
        self.deadline = time.monotonic() + min(timeout, 5)
        submitted = False
        try:
            if self.process is None and not self._start():
                self.disabled = True
                return None
            # A blank Soundbar model means the CLI default, independent of
            # the model selected for the user's interactive coding sessions.
            if not model:
                if not self.default_model:
                    models = self._call("model/list", {})["data"]
                    self.default_model = next((m["model"] for m in models if m["isDefault"]), None)
                if not self.default_model:
                    raise ValueError
                model = self.default_model
            info = self._call("thread/start", {
                "cwd": self.directory.name, "model": model, "sandbox": "read-only",
                "ephemeral": True, "baseInstructions": CODEX_INSTRUCTIONS + request.system,
            })
            if (info["model"] != model or info["reasoningEffort"] != "low"
                    or info["sandbox"]["type"] != "readOnly" or not info["thread"]["ephemeral"]):
                raise ValueError
            thread = info["thread"]["id"]
            if before_submit is not None:
                before_submit()
            submitted = True
            self.deadline += max(0, timeout - 5)
            self._call("turn/start", {"threadId": thread, "model": model, "effort": "low",
                                      "input": [{"type": "text", "text": request.user}]})
            text = ""
            while True:
                message = self._receive()
                params = message.get("params", {})
                if params.get("threadId") != thread:
                    continue
                if message.get("method") == "item/completed":
                    item = params["item"]
                    if item["type"] == "agentMessage" and item.get("phase") in (None, "final_answer"):
                        text = item["text"]
                if message.get("method") == "turn/completed":
                    if params["turn"]["status"] != "completed" or not text.strip():
                        raise ValueError
                    break
            try:
                self._call("thread/unsubscribe", {"threadId": thread})
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                # The answer is already final. Retire an incompatible child
                # without making another model call for the same result.
                self.close()
                self.disabled = True
            return text.strip()
        except (ImportError, OSError, ValueError, KeyError, TypeError, AttributeError):
            self.close()
            self.disabled = True
            if submitted:
                raise RuntimeError("Codex commentary failed") from None
            return None
