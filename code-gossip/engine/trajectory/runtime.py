#!/usr/bin/env python3
"""Composition roots for ingestion, background summarization, and speech.

Hooks call observe(); provider and audio modules load only in worker processes.
"""
import fcntl
import json
import logging
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from paths import ROOT
from engine.trajectory.contracts import GenerationCancelled, Observation
from engine.trajectory.store import Store


def settings(root):
    result = {}
    for name in ("config.defaults.json", "config.json"):
        try:
            data = json.loads((Path(root) / "configs" / name).read_text())
            if isinstance(data, dict):
                result.update(data)
        except (OSError, ValueError):
            pass
    return result


def enabled(config):
    return config.get("voice_profile") == "narrator" and (config.get("voice_on") is True or config.get("soundbar_mode") == "ai")


def internal():
    return os.environ.get("CODE_GOSSIP_INTERNAL") == "1"


def start(root, command, *args):
    python = settings(root).get("python3_path") or sys.executable
    if not Path(python).is_file() or not os.access(python, os.X_OK):
        python = sys.executable
    subprocess.Popen([python, str(Path(__file__).resolve()), command, str(root), *map(str, args)],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True, close_fds=True)


def observe(agent, event, data, root=ROOT, launch=True):
    """Collection is independent of sound classification, suppression, and locks."""
    if internal() or not enabled(settings(root)):
        return None
    observation = Observation.from_hook(agent, event, data)
    if observation is None:
        return None
    store = Store(Path(root) / "state" / "trajectories.sqlite3")
    try:
        sid = store.collect(observation)
    finally:
        store.close()
    if launch:
        start(root, "work", sid)
    return sid


def lock(root, name):
    directory = Path(root) / "state" / "trajectory-locks"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle = (directory / name).open("a")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    handle.seek(0)
    handle.truncate()
    handle.write(str(os.getpid()))
    handle.flush()
    return handle


def work(root, sid):
    from engine.llm import client
    from engine.narrate import style_prompt
    from engine.trajectory.processor import Processor

    def generation_config():
        config = settings(root)
        if not enabled(config) or (processor.session_context and config.get("narrator_deep_context") is not True):
            raise GenerationCancelled
        return config

    def generate(request):
        # A step may issue several requests. Do not send stale context or
        # commit an answer produced while the user was disabling history.
        result = client(generation_config())(request)
        generation_config()
        return result

    handle = lock(root, f"session-{sid}.lock")
    if handle is None:
        return
    store = Store(Path(root) / "state" / "trajectories.sqlite3")
    generation = store.generation(sid)
    processor = Processor(store, generate)
    failures = retries = 0
    maintenance_due = 0
    try:
        store.prune()
        if not store.session(sid):
            return
        while True:
            config = settings(root)
            if not enabled(config):
                break
            generation = store.generation(sid)
            if time.time() >= maintenance_due:
                store.limit_payloads(sid)
                maintenance_due = time.time() + 60
            processor.style = style_prompt(config.get("narrator_style", "pair_programmer"))
            processor.session_context = config.get("narrator_deep_context") is True
            try:
                changed = processor.step(sid, time.time())
            except GenerationCancelled:
                # Rebuild from the saved settings, or exit if AI is now off.
                continue
            except Exception as error:
                logging.warning("Trajectory generation failed (%s); evidence remains pending", type(error).__name__)
                failures += 1
                if failures >= 3:
                    break
                time.sleep(failures)
                continue
            failures = 0
            if changed == "narration":
                start(root, "deliver")
            if changed:
                continue
            if store.waiting(sid, processor.deferred_batches, processor.deferred_rollups):
                time.sleep(.1)  # Flush a quiet batch without needing another hook.
                continue
            # Ready evidence and narration get a turn before failed summaries
            # are retried. Keep unfinished work durable for a future hook.
            if retries >= 2 or not (processor.deferred_batches or processor.deferred_rollups):
                break
            retries += 1
            processor.deferred_batches.clear()
            processor.deferred_rollups.clear()
    finally:
        handle.close()
        # A collector may have committed after our last idle check while its worker lost the lock.
        wake = store.session(sid) and store.generation(sid) != generation
        store.close()
        if wake:
            start(root, "work", sid)


def deliver(root):
    from engine.playback_gate import milliseconds
    from engine.speech import speak

    handle = lock(root, "speaker.lock")
    if handle is None:
        return
    store = Store(Path(root) / "state" / "trajectories.sqlite3")
    drained = False
    try:
        store.recover_delivery(time.time())
        while True:
            item = store.next_delivery()
            if not item:
                drained = True
                break
            config = settings(root)
            if not enabled(config) or not config.get("voice_on") or not config.get("voice_volume", 100):
                store.delivery_status(item["id"], "muted", time.time())
                continue
            history = config.get("narrator_deep_context") is True
            if (not history and (item["target_batch_id"] or item["session_through"])) or not store.delivery_current(item):
                store.delivery_status(item["id"], "superseded", time.time())
                continue
            scope = None if history else item["interaction_id"]
            if store.already_delivered(item["session_id"], item["text"], scope):
                store.delivery_status(item["id"], "silent", time.time())
                continue
            if store.session(item["session_id"])["agent"] == "codex" and config.get("codex_permission_sound_on") is False:
                sources = (item["batch_id"], item["target_batch_id"])
                if any(e["event"] == "PermissionRequest" for bid in sources if bid for e in store.batch_events(bid)):
                    store.delivery_status(item["id"], "muted", time.time())
                    continue
            gap = milliseconds(config.get("voice_cooldown_ms"), 3000)
            if item["urgent"]:
                gap = min(gap, 1)
            if config.get("sound_spacing_on") is not False and time.time() - store.last_delivery() < gap:
                time.sleep(.1)
                continue
            store.delivery_status(item["id"], "playing", time.time())
            engine = config.get("tts_engine", "say")
            voice = config.get("kokoro_voice", "af_heart") if engine == "kokoro" else config.get("voice_main", "Tara")
            try:
                ok = speak(item["text"], engine, voice, int(config.get("voice_volume", 100)))
            except Exception as error:
                logging.warning("Speech failed (%s)", type(error).__name__)
                ok = False
            store.delivery_status(item["id"], "completed" if ok else "failed", time.time())
    finally:
        handle.close()
        # Close the lost-wakeup window only after a clean drain. On error
        # the same pending item must not launch a chain of replacements.
        try:
            wake = drained and store.pending_delivery_generation()
        finally:
            store.close()
    if wake:
        start(root, "deliver")


def main():
    command, root = sys.argv[1:3]
    root = Path(root)
    (root / "state").mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=root / "state" / "trajectory.log", level=logging.WARNING)
    try:
        if command == "work":
            work(root, int(sys.argv[3]))
        elif command == "deliver":
            deliver(root)
        elif command == "inspect":
            store = Store(root / "state" / "trajectories.sqlite3")
            try:
                print(json.dumps(store.export(int(sys.argv[3])), ensure_ascii=False, indent=2))
            finally:
                store.close()
    except (OSError, ValueError, sqlite3.Error):
        logging.exception("Trajectory runtime failed")


if __name__ == "__main__":
    main()
