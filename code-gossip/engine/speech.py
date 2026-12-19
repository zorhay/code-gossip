"""Speech delivery and engine checks; no narration or trajectory dependencies."""
import fcntl
import json
import logging
import os
import socket as sock_mod
import subprocess
import tempfile
import time
from paths import STATE, ENGINE, executable

_log = logging.getLogger("speech")

TTS_ENGINES = {
    "say": {
        "name": "macOS Say",
        "description": "Built-in macOS TTS. No setup needed.",
    },
    "kokoro": {
        "name": "Kokoro",
        "description": "Local neural TTS via background daemon. Keeps model warm for fast speech.",
    },
}

KOKORO_VOICES = [
    {"id": "af_heart", "name": "Heart", "gender": "female"},
    {"id": "af_bella", "name": "Bella", "gender": "female"},
    {"id": "af_nicole", "name": "Nicole", "gender": "female"},
    {"id": "af_sarah", "name": "Sarah", "gender": "female"},
    {"id": "af_sky", "name": "Sky", "gender": "female"},
    {"id": "am_adam", "name": "Adam", "gender": "male"},
    {"id": "am_michael", "name": "Michael", "gender": "male"},
    {"id": "bf_emma", "name": "Emma (British)", "gender": "female"},
    {"id": "bf_isabella", "name": "Isabella (British)", "gender": "female"},
    {"id": "bm_george", "name": "George (British)", "gender": "male"},
    {"id": "bm_lewis", "name": "Lewis (British)", "gender": "male"},
]


def speak(text, engine, voice, volume):
    """Speak text via configured TTS engine."""
    _log.info("speak: engine=%s voice=%s volume=%s", engine, voice, volume)
    if engine == "kokoro":
        return speak_kokoro(text, voice, volume)
    else:
        return speak_say(text, voice, volume)


def speak_say(text, voice, volume):
    """Speak text via macOS TTS with volume control."""
    vol_str = f"{volume // 100}.{volume % 100:02d}"
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(suffix=".aiff", prefix="soundbar_narr_")
        os.close(fd)
        subprocess.run(
            [executable("say") or "say", "-v", voice, "-r", "190", text, "-o", tmp],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=10, check=True,
        )
        subprocess.run(
            [executable("afplay") or "afplay", "-v", vol_str, tmp],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=30, check=True,
        )
        return True
    except Exception:
        return False
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


KOKORO_SOCK = STATE / "kokoro.sock"
KOKORO_VENV = STATE / ".venv" / "bin" / "python"
KOKORO_DAEMON = ENGINE / "kokoro_server.py"
KOKORO_READY_TIMEOUT = 30


def _kokoro_request(cmd, timeout=30, **kwargs):
    """Send a request to the Kokoro daemon. Returns response dict or None."""
    _log.debug("kokoro request: cmd=%s timeout=%s", cmd, timeout)
    s = sock_mod.socket(sock_mod.AF_UNIX, sock_mod.SOCK_STREAM)
    try:
        s.connect(str(KOKORO_SOCK))
        s.settimeout(timeout)
        req = json.dumps({"cmd": cmd, **kwargs})
        s.sendall(req.encode() + b"\n")
        resp = s.makefile().readline()
        result = json.loads(resp) if resp else None
        _log.debug("kokoro response: %s", result)
        return result
    except Exception as e:
        _log.error("kokoro request failed: cmd=%s err=%s", cmd, e)
        return None
    finally:
        s.close()


def _ensure_kokoro_daemon():
    """Start Kokoro daemon if not running. Returns True if daemon is available."""
    # Preview helpers and hooks are separate processes. Recheck health under the
    # lock so concurrent cold starts share one launch, including its socket wait.
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (STATE / "kokoro-start.lock").open("a") as lock:
        deadline = time.monotonic() + 5
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    _log.error("timed out waiting for Kokoro startup")
                    return False
                time.sleep(.05)
        return _start_kokoro_daemon()


def _start_kokoro_daemon():
    """Called with the cross-process startup lock held."""
    _log.debug("ensure_kokoro_daemon: sock=%s exists=%s", KOKORO_SOCK, KOKORO_SOCK.exists())

    # Already running?
    if KOKORO_SOCK.exists():
        resp = _kokoro_request("health", timeout=3)
        if resp and resp.get("ok"):
            _log.debug("daemon already running")
            return True
        # Only the daemon holding its lifetime lock may replace a stale socket.
        # A temporarily unresponsive daemon must keep its listening address.

    # Venv must exist
    if not KOKORO_VENV.exists():
        _log.error("venv python missing: %s", KOKORO_VENV)
        return False

    # Start daemon (detached)
    daemon_cmd = [str(KOKORO_VENV), str(KOKORO_DAEMON)]
    _log.info("starting kokoro daemon: %s", daemon_cmd)

    # Capture daemon stderr to a log file for debugging
    daemon_log = STATE / "kokoro_daemon.log"
    with daemon_log.open("a") as daemon_err:
        subprocess.Popen(
            daemon_cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=daemon_err,
            start_new_session=True,
        )

    # Wait for socket — daemon creates it before model finishes loading
    started = time.monotonic()
    deadline = started + 5
    while time.monotonic() < deadline:
        time.sleep(0.1)
        remaining = deadline - time.monotonic()
        if KOKORO_SOCK.exists() and remaining > 0:
            resp = _kokoro_request("health", timeout=min(1, remaining))
            if resp and resp.get("ok"):
                _log.info("daemon started after %.1fs", time.monotonic() - started)
                return True
    _log.error("daemon failed to start within 5s. Check %s", daemon_log)
    return False


def wait_for_kokoro(voice, cancelled=None):
    """Prepare the selected voice without ever submitting speech for retry."""
    if not _ensure_kokoro_daemon():
        _log.error("Kokoro could not start. Check the daemon log.")
        return False
    deadline = time.monotonic() + KOKORO_READY_TIMEOUT
    command = "prepare"
    while (remaining := deadline - time.monotonic()) > 0:
        status = _kokoro_request(command, voices=[voice], timeout=min(3, remaining))
        if not status or not status.get("ok") or status.get("state") == "error":
            _log.error("Kokoro model or voice preparation failed. Retry model loading in Soundbar.")
            return False
        if status.get("ready"):
            return True
        if cancelled and cancelled():
            return False
        command = "health"
        time.sleep(min(.2, remaining))
    _log.error("Kokoro model or voice was not ready within %ss. Check model loading in Soundbar.",
               KOKORO_READY_TIMEOUT)
    return False


def speak_kokoro(text, voice, volume, *, cancelled=None):
    """Wait for the requested voice. Never substitute another speech engine."""
    if cancelled and cancelled():
        return False
    if not wait_for_kokoro(voice, cancelled=cancelled):
        return False
    if cancelled and cancelled():
        return False
    return play_prepared_kokoro(text, voice, volume)


def play_prepared_kokoro(text, voice, volume):
    # A lost response may follow actual playback. Never retry this request.
    resp = _kokoro_request("speak", timeout=30, text=text, voice=voice, volume=volume)
    if not resp or not resp.get("ok"):
        _log.error("speak_kokoro: speak failed: %s", resp)
    return bool(resp and resp.get("ok"))


def _read_integrations():
    """Read integrations.json for cached state."""
    try:
        return json.loads((STATE / "integrations.json").read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def check_kokoro(voices=None, prepare=False, retry=False):
    """Report model readiness separately from package installation."""
    voices = voices or ["af_heart"]
    if not KOKORO_VENV.exists():
        py_info = _read_integrations().get("kokoro_python")
        if py_info and not py_info.get("ok"):
            return {"ok": False, "message": py_info.get("message", "No compatible Python found.")}
        return {"ok": False, "message": "Kokoro packages are not installed. Install Kokoro in the speech settings."}
    if prepare and not _ensure_kokoro_daemon():
        return {"ok": False, "message": "Kokoro could not start. Check the speech settings and daemon log."}
    if KOKORO_SOCK.exists():
        response = _kokoro_request("prepare" if prepare else "health", timeout=3,
                                   voices=voices, **({"retry": retry} if prepare else {}))
        if response and response.get("ok"):
            ready = bool(response.get("ready"))
            state = response.get("state", "ready" if ready else "loading")
            message = response.get("message") or ("Kokoro is ready." if ready else "Kokoro model is loading…")
            return {"ok": ready, "pending": not ready and state != "error",
                    "message": message, "model": response}
        return {"ok": False, "message": "Kokoro did not report model readiness. Restart Soundbar and its speech engine."}
    return {"ok": False, "message": "Kokoro model is not loaded. Check the speech engine to prepare it."}
