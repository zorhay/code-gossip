"""Read a bounded Codex transcript tail as supporting evidence, never as live hooks."""
from datetime import datetime
import json
import os
from pathlib import Path
import stat

from .contracts import clipped
from .store import SESSION_TTL


TAIL_BYTES = 2 * 1024 * 1024


def _lines(path, session):
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    directory = (home / "sessions").resolve(strict=True)
    path = Path(path).resolve(strict=True)
    if directory not in path.parents or path.suffix != ".jsonl" or not path.is_file():
        return
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return
        header = json.loads(source.readline(256 * 1024))
        if (not isinstance(header, dict) or header.get("type") != "session_meta"
                or not isinstance(header.get("payload"), dict) or header["payload"].get("id") != session):
            return
        if source.tell() < info.st_size - TAIL_BYTES:
            source.seek(info.st_size - TAIL_BYTES)
            source.readline(TAIL_BYTES)  # Drop a partial first record.
        for line in source.read(TAIL_BYTES).split(b"\n")[:-1]:
            try:
                record = json.loads(line)
                if not isinstance(record, dict) or record.get("type") != "event_msg":
                    continue
                payload = record.get("payload")
                if not isinstance(payload, dict) or payload.get("thread_id", session) != session:
                    continue
                stamp = datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00"))
                if stamp.tzinfo:
                    yield stamp.timestamp(), payload
            except (AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
                continue


def _evidence(payload):
    kind = payload.get("type")
    if kind == "user_message":
        return "UserPromptSubmit", "", payload.get("message")
    if kind == "task_complete":
        return "Stop", "", payload.get("last_agent_message")
    item = payload.get("item")
    if kind != "item_completed" or not isinstance(item, dict):
        return
    if item.get("type") == "UserMessage" and isinstance(item.get("content"), list):
        text = " ".join(part["text"] for part in item["content"] if isinstance(part, dict)
                        and part.get("type") == "text" and isinstance(part.get("text"), str))
        return "UserPromptSubmit", "", text
    if item.get("type") in ("CommandExecution", "FileChange", "McpToolCall") and item.get("id"):
        # Exclude commands, arguments, patches and unstructured MCP results.
        result = {key: item[key] for key in ("status", "exit_code", "aggregated_output", "stdout", "stderr")
                  if isinstance(item.get(key), (str, int))}
        if result:
            return "PostToolUse", item["id"], json.dumps(result, ensure_ascii=False)


def recover(store, sid, now):
    source = store.row("SELECT s.source_id,t.path FROM sessions s JOIN transcripts t ON t.session_id=s.id "
                       "WHERE s.id=? AND s.agent='codex'", (sid,))
    if not source:
        return []
    turn = None
    recent = {}
    try:
        for stamp, payload in _lines(source["path"], source["source_id"]):
            if not now - SESSION_TTL < stamp <= now:
                continue
            if payload.get("type") == "task_started":
                turn = payload.get("turn_id")
            owner = payload.get("turn_id") or turn
            item = _evidence(payload)
            if payload.get("type") in ("task_complete", "turn_aborted"):
                turn = None
            if not item or not isinstance(owner, str) or not owner or len(owner) > 200:
                continue
            event, call, text = item
            if not isinstance(call, str) or len(call) > 256 or not isinstance(text, str) or not text.strip():
                continue
            recent[owner, event, call] = {
                "session": sid, "turn": owner, "time": stamp, "event": event,
                "evidence": clipped(text, 800).encode("utf-8", "replace").decode(),
            }
            if len(recent) > 64:
                recent.pop(next(iter(recent)))
    except (OSError, ValueError, RuntimeError):
        return []
    if not recent:
        return []
    # A late hook wins on the next read. Rebuilding this small view avoids
    # persisting a second copy of the transcript, offsets or synthetic IDs.
    turns = {key[0] for key in recent}
    for row in store.rows(f"""
        SELECT i.source_id AS turn,e.event,e.call_id FROM events e
        JOIN interactions i ON i.id=e.interaction_id WHERE i.session_id=?
        AND i.source_id IN ({','.join('?' for _ in turns)})
        AND e.event IN ('UserPromptSubmit','Stop','PostToolUse','PostToolUseFailure')
    """, (sid, *turns)):
        if row["event"] in ("PostToolUse", "PostToolUseFailure"):
            recent.pop((row["turn"], "PostToolUse", row["call_id"]), None)
        else:
            recent.pop((row["turn"], row["event"], ""), None)
    return list(recent.values())
