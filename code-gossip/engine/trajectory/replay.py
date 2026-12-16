#!/usr/bin/env python3
"""Replay an annotated trace offline: no provider, speech, or personal state."""
import argparse
from collections import deque
import json
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from engine.trajectory.contracts import COALESCE_SECONDS, Observation
from engine.trajectory.processor import Processor
from engine.trajectory.store import Store


def replay(fixture):
    responses = {key: deque(values) for key, values in fixture["responses"].items()}
    requests = []

    def generate(request):
        requests.append({"purpose": request.purpose, "input": json.loads(request.user)})
        if not responses.get(request.purpose):
            raise ValueError("Missing recorded response for " + request.purpose)
        response = responses[request.purpose].popleft()
        return json.dumps(response) if isinstance(response, dict) else response

    with tempfile.TemporaryDirectory(prefix="trajectory-replay-") as directory:
        store = Store(Path(directory) / "trajectories.sqlite3")
        sessions = set()
        processor = Processor(store, generate, session_context=fixture.get("session_context", True))

        def flush(now):
            for sid in sorted(sessions):
                for _ in range(1000):
                    if processor.step(sid, now) is None:
                        break
                else:
                    raise ValueError("Replay did not become idle")

        try:
            for item in fixture["events"]:
                event = Observation.from_hook(item["agent"], item["event"], item["data"], now=item["at"])
                if event:
                    sid = store.collect(event)
                    sessions.add(sid)
                if "flush_at" in item:
                    flush(item["flush_at"])
                    if "delivery" in item:
                        pending = store.next_delivery()
                        if item["delivery"] not in ("completed", "failed", "muted"):
                            raise ValueError("Invalid simulated playback outcome")
                        if not event or not pending or pending["session_id"] != sid or not store.delivery_current(pending):
                            raise ValueError("No current line for simulated playback")
                        store.delivery_status(pending["id"], item["delivery"], item["flush_at"])
            flush(fixture["events"][-1]["at"] + COALESCE_SECONDS)
            if any(responses.values()):
                raise ValueError("Unused recorded responses")
            return {"sessions": [store.export(sid) for sid in sorted(sessions)], "requests": requests}
        finally:
            store.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixture", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = json.dumps(replay(json.loads(args.fixture.read_text())), ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.write_text(result)
    else:
        print(result, end="")
