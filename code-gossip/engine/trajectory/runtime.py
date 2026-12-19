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
    # CLI channel changes can leave the panel's last selection behind.
    # Only use that selection when both channels are muted.
    muted_ai = config.get("effects_on") is not True and config.get("soundbar_mode") == "ai"
    return config.get("voice_profile") == "narrator" and (config.get("voice_on") is True or muted_ai)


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
    if internal():
        return None
    config = settings(root)
    live = enabled(config)
    if not live and config.get("narrator_deep_context") is not True:
        return None
    observation = Observation.from_hook(agent, event, data)
    if observation is None:
        return None
    store = Store(Path(root) / "state" / "trajectories.sqlite3")
    try:
        transcript = data.get("transcript_path") if config.get("narrator_deep_context") is True else None
        sid = store.collect(observation, local_only=not live, transcript=transcript)
    finally:
        store.close()
    if launch and live:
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


def wait_for_hook(root, store, sid, generation, session):
    """Keep only a healthy Codex child warm during a short burst of work."""
    from engine.codex_session import IDLE_SECONDS

    deadline = time.monotonic() + IDLE_SECONDS
    while session.process.poll() is None and time.monotonic() < deadline:
        config = settings(root)
        if not enabled(config) or config.get("narrator_provider") != "codex_cli":
            break
        if store.generation(sid) != generation:
            return True
        time.sleep(.2)
    return False


def work(root, sid, *, rollup=False):
    from engine.codex_session import CodexSession
    from engine.llm import CodexUnavailable, client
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
        config = generation_config()
        provider, model = config.get("narrator_provider"), config.get("narrator_model")

        def check_submission():
            # Both Codex transports may spend seconds discovering a usable CLI.
            latest = generation_config()
            if latest.get("narrator_provider") != provider or latest.get("narrator_model") != model:
                raise GenerationCancelled

        if provider == "codex_cli":
            result = None if rollup else codex.generate(request, model, before_submit=check_submission)
            if result is None:
                result = client(config, before_submit=check_submission)(request)
        else:
            result = client(config)(request)
        check_submission()
        return result

    role = "rollup" if rollup else "session"
    handle = lock(root, f"{role}-{sid}.lock")
    if handle is None:
        return
    store = Store(Path(root) / "state" / "trajectories.sqlite3")
    codex = CodexSession()
    generation = store.generation(sid)
    processor = Processor(store, generate)
    recovered_generation = None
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
            if not rollup and time.time() >= maintenance_due:
                store.limit_payloads(sid)
                maintenance_due = time.time() + 60
            if not rollup:
                processor.style = style_prompt(config.get("narrator_style", "pair_programmer"))
            processor.session_context = config.get("narrator_deep_context") is True
            if processor.session_context and recovered_generation != generation:
                from engine.trajectory.recovery import recover
                store.recovered = recover(store, sid, time.time())
                recovered_generation = generation
            try:
                if rollup:
                    changed = processor.rollup_step(sid, time.time())
                else:
                    changed = processor.step(sid, time.time(), allow_rollup=False)
            except GenerationCancelled:
                # Rebuild from the saved settings, or exit if AI is now off.
                codex.close()
                continue
            except CodexUnavailable as error:
                logging.warning("%s Evidence remains pending.", error)
                failures += 1
                break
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
            if not rollup and store.next_batch(sid, processor.deferred_batches):
                time.sleep(.1)  # Flush a quiet batch without needing another hook.
                continue
            # Ready evidence and narration get a turn before failed summaries
            # are retried. Keep unfinished work durable for a future hook.
            if retries >= 2 or not (processor.deferred_batches or processor.deferred_rollups):
                if not rollup and processor.background_pending(sid):
                    start(root, "rollup", sid)
                if not rollup and codex.process and wait_for_hook(root, store, sid, generation, codex):
                    retries = 0
                    processor.deferred_batches.clear()
                    continue
                break
            retries += 1
            processor.deferred_batches.clear()
            processor.deferred_rollups.clear()
    finally:
        handle.close()
        # A collector may have committed after our last idle check while its worker lost the lock.
        try:
            if rollup:
                # Committing a batch makes an interaction eligible without a new hook.
                config = settings(root)
                processor.session_context = config.get("narrator_deep_context") is True
                wake = not failures and enabled(config) and processor.background_pending(sid)
            else:
                wake = enabled(settings(root)) and store.session(sid) and store.generation(sid) != generation
        finally:
            codex.close()
            store.close()
        if wake:
            start(root, "rollup" if rollup else "work", sid)


def deliver(root):
    from engine.playback_gate import milliseconds
    from engine.speech import play_prepared_kokoro, speak, wait_for_kokoro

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
            engine = config.get("tts_engine", "say")
            voice = config.get("kokoro_voice", "af_heart") if engine == "kokoro" else config.get("voice_main", "Tara")
            try:
                if engine == "kokoro":
                    # Keep the line pending during warm-up. A changed queue or
                    # preference goes back through all delivery checks above.
                    def changed():
                        return (settings(root) != config or store.next_delivery() != item
                                or not store.delivery_current(item))

                    ready = wait_for_kokoro(voice, cancelled=changed)
                    if changed():
                        continue
                    if not ready:
                        store.delivery_status(item["id"], "failed", time.time())
                        continue
                store.delivery_status(item["id"], "playing", time.time())
                volume = int(config.get("voice_volume", 100))
                if engine == "kokoro":
                    ok = play_prepared_kokoro(item["text"], voice, volume)
                else:
                    ok = speak(item["text"], engine, voice, volume)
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
        elif command == "rollup":
            work(root, int(sys.argv[3]), rollup=True)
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
