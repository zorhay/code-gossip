"""SQLite ownership: evidence, both trajectories, and delivery history.

Transactions are short. A separate per-session process lock serializes builders;
collectors continue to append while a builder waits on a provider.
"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import stat
import time

from .contracts import (COALESCE_SECONDS, QUIET_SECONDS, MAX_BATCH_SECONDS, MAX_BATCH_EVENTS,
                        MAX_BATCH_BYTES, clipped, parse_progress, recent_transcript_events)


SESSION_TTL = 7 * 86400

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
 id INTEGER PRIMARY KEY, agent TEXT NOT NULL, source_id TEXT NOT NULL,
 original_task TEXT NOT NULL DEFAULT '', updated REAL NOT NULL,
 UNIQUE(agent, source_id));
CREATE TABLE IF NOT EXISTS interactions (
 id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL REFERENCES sessions ON DELETE CASCADE,
 source_id TEXT, ordinal INTEGER NOT NULL, request TEXT NOT NULL DEFAULT '',
 status TEXT NOT NULL DEFAULT 'active', boundary TEXT NOT NULL,
 UNIQUE(session_id, source_id), UNIQUE(session_id, ordinal));
CREATE TABLE IF NOT EXISTS session_trajectories (
 session_id INTEGER PRIMARY KEY REFERENCES sessions ON DELETE CASCADE,
 context TEXT NOT NULL DEFAULT '', context_through INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS interaction_trajectories (
 interaction_id INTEGER PRIMARY KEY REFERENCES interactions ON DELETE CASCADE,
 context TEXT NOT NULL DEFAULT '', context_through INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS batches (
 id INTEGER PRIMARY KEY, interaction_id INTEGER NOT NULL REFERENCES interactions ON DELETE CASCADE,
 ordinal INTEGER NOT NULL, created REAL NOT NULL, updated REAL NOT NULL,
 closed INTEGER NOT NULL DEFAULT 0, urgent INTEGER NOT NULL DEFAULT 0,
 bytes INTEGER NOT NULL DEFAULT 0, count INTEGER NOT NULL DEFAULT 0,
 attempts INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '',
 UNIQUE(interaction_id, ordinal));
CREATE UNIQUE INDEX IF NOT EXISTS one_open_batch ON batches(interaction_id) WHERE closed=0;
CREATE TABLE IF NOT EXISTS local_batches (
 batch_id INTEGER PRIMARY KEY REFERENCES batches ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS transcripts (
 session_id INTEGER PRIMARY KEY REFERENCES sessions ON DELETE CASCADE,
 path TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS late_results (
 batch_id INTEGER PRIMARY KEY REFERENCES batches ON DELETE CASCADE,
 target_batch_id INTEGER NOT NULL REFERENCES batches ON DELETE CASCADE);
CREATE INDEX IF NOT EXISTS late_results_target ON late_results(target_batch_id);
CREATE TABLE IF NOT EXISTS events (
 id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL REFERENCES sessions ON DELETE CASCADE,
 interaction_id INTEGER REFERENCES interactions ON DELETE CASCADE,
 batch_id INTEGER REFERENCES batches ON DELETE CASCADE,
 source_id TEXT, event TEXT NOT NULL, received REAL NOT NULL,
 call_id TEXT NOT NULL, payload TEXT NOT NULL, evidence TEXT NOT NULL,
 UNIQUE(session_id, source_id));
CREATE INDEX IF NOT EXISTS events_batch ON events(batch_id, id);
CREATE INDEX IF NOT EXISTS events_call ON events(interaction_id, call_id, id);
CREATE INDEX IF NOT EXISTS events_session ON events(session_id, id);
CREATE TABLE IF NOT EXISTS tool_links (
 session_id INTEGER NOT NULL REFERENCES sessions ON DELETE CASCADE,
 kind TEXT NOT NULL, source_id TEXT NOT NULL,
 interaction_id INTEGER NOT NULL REFERENCES interactions ON DELETE CASCADE,
 PRIMARY KEY(session_id, kind, source_id));
CREATE TABLE IF NOT EXISTS interaction_records (
 batch_id INTEGER PRIMARY KEY REFERENCES batches ON DELETE CASCADE,
 trajectory_id INTEGER NOT NULL REFERENCES interaction_trajectories ON DELETE CASCADE,
 summary TEXT NOT NULL, created REAL NOT NULL);
CREATE INDEX IF NOT EXISTS interaction_records_trajectory ON interaction_records(trajectory_id, batch_id);
CREATE TABLE IF NOT EXISTS contextual_batches (
 batch_id INTEGER PRIMARY KEY REFERENCES interaction_records ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS request_contexts (
 interaction_id INTEGER PRIMARY KEY REFERENCES interactions ON DELETE CASCADE,
 context TEXT NOT NULL, context_through INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS session_records (
 interaction_id INTEGER PRIMARY KEY REFERENCES interaction_trajectories ON DELETE CASCADE,
 trajectory_id INTEGER NOT NULL REFERENCES session_trajectories ON DELETE CASCADE,
 through_batch INTEGER NOT NULL, summary TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS narrations (
 id INTEGER PRIMARY KEY, batch_id INTEGER NOT NULL UNIQUE REFERENCES batches ON DELETE CASCADE,
 text TEXT NOT NULL, status TEXT NOT NULL, created REAL NOT NULL, finished REAL,
 session_through INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS interactions_session ON interactions(session_id, ordinal);
"""


class Store:
    def __init__(self, path):
        self.recovered = []
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # SQLite derives WAL and shared-memory permissions from the database
        # when it first opens them. Set the mode before any SQLite operation.
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        # A previous process may have left sidecars behind. Avoid opening and
        # closing an existing SQLite file, which can drop process-wide locks.
        for suffix in ("", "-wal", "-shm"):
            file = Path(str(self.path) + suffix)
            try:
                mode = file.lstat().st_mode
                if not stat.S_ISREG(mode):
                    raise OSError("Expected a regular trajectory file")
                if stat.S_IMODE(mode) != 0o600:
                    os.chmod(file, 0o600, follow_symlinks=False)
            except FileNotFoundError:
                if not suffix:
                    raise  # SQLite may remove sidecars as connections close.
        self.db = sqlite3.connect(str(path), timeout=.5, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def row(self, sql, args=()):
        row = self.db.execute(sql, args).fetchone()
        return dict(row) if row else None

    def rows(self, sql, args=()):
        return [dict(row) for row in self.db.execute(sql, args)]

    def collect(self, event, *, local_only=False, transcript=None):
        """Append evidence before any playback decision. Return the session key."""
        with self.transaction():
            # Expire the returning session before the upsert refreshes its clock.
            # This must be atomic with collection even when no worker ran all week.
            self.db.execute("DELETE FROM sessions WHERE agent=? AND source_id=? AND updated<=?",
                            (event.agent, event.session, event.received - SESSION_TTL))
            self.db.execute("INSERT INTO sessions(agent,source_id,updated) VALUES(?,?,?) "
                            "ON CONFLICT(agent,source_id) DO UPDATE SET updated=max(sessions.updated,excluded.updated)",
                            (event.agent, event.session, event.received))
            session = self.row("SELECT * FROM sessions WHERE agent=? AND source_id=?", (event.agent, event.session))
            sid = session["id"]
            if event.agent == "codex" and isinstance(transcript, str) and transcript:
                self.db.execute("INSERT OR REPLACE INTO transcripts VALUES(?,?)", (sid, transcript))
            self.db.execute("INSERT OR IGNORE INTO session_trajectories(session_id) VALUES(?)", (sid,))
            if event.source_id and self.row("SELECT id FROM events WHERE session_id=? AND source_id=?", (sid, event.source_id)):
                return sid
            interaction = self._interaction(sid, event)
            iid = interaction["id"] if interaction else None
            batch = None
            if iid:
                for kind, key in (("call", event.call), ("process", event.process)):
                    if key:
                        self.db.execute("INSERT OR IGNORE INTO tool_links VALUES(?,?,?,?)", (sid, kind, key, iid))
                if event.actor and event.event in ("SubagentStart", "subagentStart"):
                    self.db.execute("INSERT OR IGNORE INTO tool_links VALUES(?,?,?,?)", (sid, "actor", event.actor, iid))
                size = len(event.evidence.encode())
                batch = self.row("SELECT *,id IN (SELECT batch_id FROM local_batches) AS local_only "
                                 "FROM batches WHERE interaction_id=? AND closed=0", (iid,))
                if batch and (batch["local_only"] != local_only
                              or batch["count"] >= MAX_BATCH_EVENTS or batch["bytes"] + size > MAX_BATCH_BYTES
                              or event.received - batch["created"] >= MAX_BATCH_SECONDS):
                    self.db.execute("UPDATE batches SET closed=1 WHERE id=?", (batch["id"],))
                    batch = None
                if not batch:
                    ordinal = self.row("SELECT coalesce(max(ordinal),0)+1 AS n FROM batches WHERE interaction_id=?", (iid,))["n"]
                    bid = self.db.execute("INSERT INTO batches(interaction_id,ordinal,created,updated) VALUES(?,?,?,?)",
                                          (iid, ordinal, event.received, event.received)).lastrowid
                    if local_only:
                        self.db.execute("INSERT INTO local_batches VALUES(?)", (bid,))
                        # A local batch is history only, even after a restart or a failed summary.
                        self.db.execute("INSERT INTO narrations(batch_id,text,status,created) VALUES(?,'','superseded',?)",
                                        (bid, event.received))
                        self.db.execute("UPDATE narrations SET status='superseded',finished=? WHERE status='pending' "
                                        "AND batch_id IN (SELECT batch_id FROM events WHERE session_id=?)",
                                        (event.received, sid))
                else:
                    bid = batch["id"]
                self.db.execute("UPDATE batches SET count=count+1,bytes=bytes+?,updated=?,closed=?,urgent=max(urgent,?) WHERE id=?",
                                (size, event.received, int(event.urgent or interaction["status"] != "active"), int(event.urgent), bid))
                if interaction["status"] != "active" and not local_only:
                    # Preserve the original owner and separately remember who is waiting now.
                    self.db.execute("INSERT INTO late_results SELECT ?,b.id FROM batches b "
                                    "JOIN interactions i ON i.id=b.interaction_id "
                                    "WHERE i.session_id=? AND i.ordinal>? AND i.status='active' "
                                    "ORDER BY i.ordinal DESC,b.ordinal DESC LIMIT 1",
                                    (bid, sid, interaction["ordinal"]))
                if event.ending:
                    self.db.execute("UPDATE interactions SET status=? WHERE id=?", (event.ending, iid))
                # Late evidence invalidates the rollup, not the historical batch records.
                self.db.execute("DELETE FROM session_records WHERE interaction_id=?", (iid,))
                self.db.execute("UPDATE session_trajectories SET context='',context_through=0 WHERE session_id=? AND context_through>=?",
                                (sid, interaction["ordinal"]))
            else:
                bid = None
            self.db.execute("INSERT INTO events(session_id,interaction_id,batch_id,source_id,event,received,call_id,payload,evidence) "
                            "VALUES(?,?,?,?,?,?,?,?,?)", (sid, iid, bid, event.source_id or None, event.event,
                                                         event.received, event.call, event.payload, event.evidence))
        # No background worker runs in other profiles. Maintain retention at
        # batch boundaries rather than scanning the session on every hook.
        if local_only and not batch:
            self.prune(event.received)
            self.limit_payloads(sid)
        return sid

    def _interaction(self, sid, event):
        interaction = None
        if not event.starts:
            # A poll belongs to the referenced process, even if its call or
            # current turn originated in a later interaction.
            for kind, key in (("process", event.process_ref), ("call", event.call), ("actor", event.actor)):
                if key:
                    interaction = self.row("SELECT i.* FROM interactions i JOIN tool_links t ON t.interaction_id=i.id "
                                           "WHERE t.session_id=? AND t.kind=? AND t.source_id=?", (sid, kind, key))
                    if interaction:
                        break
        if not interaction and event.turn:
            interaction = self.row("SELECT * FROM interactions WHERE session_id=? AND source_id=?", (sid, event.turn))
        if not interaction and (event.starts or event.turn and (not event.actor or event.event in ("SubagentStart", "subagentStart"))):
            # A native turn can arrive before its prompt. Preserve its identity and fill the request later.
            ordinal = self.row("SELECT coalesce(max(ordinal),0)+1 AS n FROM interactions WHERE session_id=?", (sid,))["n"]
            iid = self.db.execute("INSERT INTO interactions(session_id,source_id,ordinal,request,boundary) VALUES(?,?,?,?,?)",
                                  (sid, event.turn or None, ordinal, event.prompt, "native" if event.turn else "prompt")).lastrowid
            self.db.execute("INSERT INTO interaction_trajectories(interaction_id) VALUES(?)", (iid,))
            interaction = self.row("SELECT * FROM interactions WHERE id=?", (iid,))
        if not interaction and not event.turn:
            interaction = self.row("SELECT * FROM interactions WHERE session_id=? AND status='active' ORDER BY ordinal DESC LIMIT 1", (sid,))
        if event.starts:
            # A prompt confirms the boundary even if a tool already created this
            # turn. A delayed prompt must never close a newer turn.
            older = self.rows("SELECT id FROM interactions WHERE session_id=? AND status='active' AND ordinal<?",
                              (sid, interaction["ordinal"]))
            for old in older:
                self.db.execute("UPDATE interactions SET status='superseded' WHERE id=?", (old["id"],))
                self.db.execute("UPDATE batches SET closed=1 WHERE interaction_id=? AND closed=0", (old["id"],))
        if interaction and event.prompt:
            self.db.execute("UPDATE interactions SET request=? WHERE id=?", (event.prompt, interaction["id"]))
            self.db.execute("UPDATE sessions SET original_task=? WHERE id=? AND original_task=''", (event.prompt, sid))
            interaction["request"] = event.prompt
        return interaction

    def seal_due(self, sid, now):
        with self.transaction():
            self.db.execute("""
                UPDATE batches SET closed=1
                WHERE closed=0 AND interaction_id IN (SELECT id FROM interactions WHERE session_id=?)
                AND (created<=? OR updated<=CASE WHEN EXISTS (
                    SELECT 1 FROM batches prev JOIN narrations n ON n.batch_id=prev.id
                    WHERE prev.interaction_id=batches.interaction_id AND prev.ordinal=batches.ordinal-1
                    AND n.status='silent'
                ) THEN ? ELSE ? END)
            """, (sid, now - MAX_BATCH_SECONDS, now - COALESCE_SECONDS, now - QUIET_SECONDS))

    def backlogged(self, sid):
        # One preceding batch can supply context. Never wait for a chain of them.
        return self.row("""
            SELECT 1 FROM batches b JOIN interactions i ON i.id=b.interaction_id
            LEFT JOIN interaction_records r ON r.batch_id=b.id
            WHERE i.session_id=? AND r.batch_id IS NULL
              AND b.id NOT IN (SELECT batch_id FROM local_batches) LIMIT 1 OFFSET 2
        """, (sid,)) is not None

    def live_batch(self, sid):
        latest = self.row("""
            SELECT b.id,b.interaction_id FROM batches b JOIN interactions i ON i.id=b.interaction_id
            WHERE i.session_id=? ORDER BY i.ordinal DESC,b.ordinal DESC LIMIT 1
        """, (sid,))
        if not latest:
            return None
        approval = self.open_approval(latest["interaction_id"])
        target = latest["id"]
        if approval and not self.row("SELECT 1 FROM narrations WHERE batch_id=?", (approval,)):
            target = approval
        return target

    def next_batch(self, sid, deferred=(), *, priority=None):
        return self.row("SELECT b.*,i.session_id,i.request,i.status,i.ordinal AS interaction_order "
                        "FROM batches b JOIN interactions i ON i.id=b.interaction_id "
                        "LEFT JOIN interaction_records r ON r.batch_id=b.id "
                        "WHERE i.session_id=? AND r.batch_id IS NULL "
                        "AND b.id NOT IN (SELECT batch_id FROM local_batches) "
                        f"AND b.id NOT IN ({','.join('?' for _ in deferred)}) "
                        "ORDER BY b.closed DESC,b.id=? DESC,i.ordinal,b.ordinal LIMIT 1", (sid, *deferred, priority))

    def recent_pending(self, iid, before):
        # Local evidence belongs exclusively to the opt-in history view.
        # Repeated polling can otherwise crowd every distinct result out of
        # the small live window. Keep the most recent occurrence of each.
        rows = self.rows("""
            SELECT e.event,e.evidence FROM events e JOIN batches b ON b.id=e.batch_id
            LEFT JOIN interaction_records r ON r.batch_id=b.id
            WHERE b.interaction_id=? AND b.ordinal<? AND b.attempts=0 AND r.batch_id IS NULL
              AND b.id NOT IN (SELECT batch_id FROM local_batches)
            GROUP BY e.event,e.evidence ORDER BY max(e.id) DESC LIMIT 3
        """, (iid, before))
        return [{"event": r["event"], "evidence": clipped(r["evidence"], 1200)} for r in reversed(rows)]

    def next_local_batch(self, sid, deferred=()):
        return self.row("SELECT b.*,i.request,i.ordinal AS interaction_order "
                        "FROM batches b JOIN interactions i ON i.id=b.interaction_id "
                        "JOIN local_batches l ON l.batch_id=b.id "
                        "LEFT JOIN interaction_records r ON r.batch_id=b.id "
                        "WHERE i.session_id=? AND b.closed AND r.batch_id IS NULL "
                        f"AND b.id NOT IN ({','.join('?' for _ in deferred)}) "
                        "ORDER BY i.ordinal,b.ordinal LIMIT 1", (sid, *deferred))

    def observed_keys(self, sid):
        """Match transcript evidence without loading raw hook payloads."""
        for row in self.db.execute("""
            SELECT e.event,e.call_id,i.source_id AS turn FROM events e
            LEFT JOIN interactions i ON i.id=e.interaction_id
            WHERE e.session_id=? AND e.event IN ('UserPromptSubmit','Stop','PostToolUse','PostToolUseFailure')
            ORDER BY e.id DESC
        """, (sid,)):
            if row["event"] in ("PostToolUse", "PostToolUseFailure"):
                yield "PostToolUse", row["call_id"]
            else:
                yield row["event"], row["turn"]

    def request_text(self, iid, request, session_context):
        if not session_context:
            local = self.row("SELECT 1 FROM events e JOIN local_batches l ON l.batch_id=e.batch_id "
                             "WHERE e.interaction_id=? AND e.event IN ('UserPromptSubmit','beforeSubmitPrompt') LIMIT 1",
                             (iid,))
            return "" if local else request
        if request or not self.recovered:
            return request
        # A first hook in the middle of a turn can lack the original prompt.
        # Keep the inferred request out of storage and of history-off views.
        owner = self.row("SELECT session_id,source_id FROM interactions WHERE id=?", (iid,))
        return next((e["evidence"] for e in self.recovered if e["session"] == owner["session_id"]
                     and e["turn"] == owner["source_id"] and e["event"] == "UserPromptSubmit"), "")

    def batch_events(self, bid):
        return [{"id": row["id"], "event": row["event"], "evidence": json.loads(row["evidence"])}
                for row in self.rows("SELECT id,event,evidence FROM events WHERE batch_id=? ORDER BY id", (bid,))]

    def commit_batch(self, summary, now, *, used_history=False):
        with self.transaction():
            batch = self.row("SELECT * FROM batches WHERE id=? AND closed=1", (summary.batch_id,))
            if not batch:
                raise ValueError("Only a closed batch can be summarized")
            inserted = self.db.execute("INSERT OR IGNORE INTO interaction_records VALUES(?,?,?,?)",
                                       (batch["id"], batch["interaction_id"], summary.text, now))
            if not inserted.rowcount:
                return
            if used_history:
                self.db.execute("INSERT INTO contextual_batches VALUES(?)", (batch["id"],))
            # A recovered summary may fill a gap inside an already compacted prefix.
            self.db.execute("UPDATE interaction_trajectories SET context='',context_through=0 "
                            "WHERE interaction_id=? AND context_through>=?", (batch["interaction_id"], batch["ordinal"]))
            self.db.execute("DELETE FROM request_contexts WHERE interaction_id=? AND context_through>=?",
                            (batch["interaction_id"], batch["ordinal"]))
            self.db.execute("UPDATE batches SET error='' WHERE id=?", (batch["id"],))

    def next_rollup(self, sid, deferred=(), *, session_context=True):
        return self.row("SELECT i.*,coalesce(max(b.id),0) AS through_batch FROM interactions i "
                        "JOIN batches b ON b.interaction_id=i.id "
                        "LEFT JOIN interaction_records r ON r.batch_id=b.id "
                        "LEFT JOIN session_records s ON s.interaction_id=i.id "
                        "WHERE i.session_id=? AND i.status!='active' "
                        "AND (? OR NOT EXISTS (SELECT 1 FROM batches x JOIN local_batches l ON l.batch_id=x.id "
                        "WHERE x.interaction_id=i.id)) "
                        f"AND i.id NOT IN ({','.join('?' for _ in deferred)}) GROUP BY i.id "
                        "HAVING count(b.id)=count(r.batch_id) AND (s.interaction_id IS NULL OR s.through_batch<max(b.id)) "
                        "ORDER BY i.ordinal LIMIT 1", (sid, session_context, *deferred))

    def commit_rollup(self, summary, now):
        with self.transaction():
            interaction = self.row("SELECT * FROM interactions WHERE id=?", (summary.interaction_id,))
            latest = self.row("SELECT max(id) AS n FROM batches WHERE interaction_id=?", (summary.interaction_id,))["n"]
            if latest != summary.through_batch:
                return False  # New evidence arrived while the provider was working.
            self.db.execute("UPDATE session_trajectories SET context='',context_through=0 "
                            "WHERE session_id=? AND context_through>=?", (interaction["session_id"], interaction["ordinal"]))
            self.db.execute("INSERT INTO session_records VALUES(?,?,?,?,?) ON CONFLICT(interaction_id) DO UPDATE SET "
                            "through_batch=excluded.through_batch,summary=excluded.summary,created=excluded.created",
                            (interaction["id"], interaction["session_id"], summary.through_batch, summary.text, now))
            return True

    def trajectory(self, scope, owner, before=None, *, session_context=True):
        if scope == "interaction":
            table = "interaction_trajectories" if session_context else "request_contexts"
            root = self.row(f"SELECT * FROM {table} WHERE interaction_id=?", (owner,))
            records = self.rows("""
                SELECT b.ordinal AS position,b.id AS source,
                       CASE WHEN ? OR c.batch_id IS NULL THEN r.summary END AS summary
                FROM interaction_records r JOIN batches b ON b.id=r.batch_id
                LEFT JOIN contextual_batches c ON c.batch_id=b.id
                WHERE r.trajectory_id=? AND (? OR b.id NOT IN (SELECT batch_id FROM local_batches))
                ORDER BY b.ordinal
            """, (session_context, owner, session_context))
        else:
            root = self.row("SELECT * FROM session_trajectories WHERE session_id=?", (owner,))
            # A follow-up can arrive while the previous session record is
            # being written. Its latest batch is already durable and useful.
            records = self.rows("""
                SELECT i.ordinal AS position,i.id AS source,coalesce(s.summary,r.summary) AS summary,
                       s.interaction_id IS NULL AS provisional
                FROM interactions i LEFT JOIN session_records s ON s.interaction_id=i.id
                LEFT JOIN interaction_records r ON s.interaction_id IS NULL AND r.batch_id=(
                    SELECT max(batch_id) FROM interaction_records WHERE trajectory_id=i.id)
                WHERE i.session_id=? AND i.status!='active' AND (s.summary IS NOT NULL OR r.summary IS NOT NULL)
                ORDER BY i.ordinal
            """, (owner,))
        if not root or (before is not None and root["context_through"] >= before):
            root = {"context": "", "context_through": 0}
        visible = []
        for record in records:
            if record["position"] <= root["context_through"] or (before is not None and record["position"] >= before):
                continue
            if record["summary"] is None:
                # The summary may repeat a previous task. Fall back to this request's own events.
                events = json.dumps(self.batch_events(record["source"]), ensure_ascii=False)
                visible.append({**record, "summary": "Observed events from this request.", "evidence": clipped(events, 2400)})
            else:
                if not record.get("provisional"):
                    record.pop("provisional", None)
                visible.append(self.unpack(record))
        view = {"context": root["context"], "through": root["context_through"], "records": visible}
        if session_context:
            self._add_history(view, scope, owner, before)
        return view

    def _add_history(self, view, scope, owner, before):
        # Live work must not wait for background summaries. Keep this bounded
        # evidence separate from the records eligible for compression.
        if scope == "interaction":
            condition = "i.id=? AND (? IS NULL OR b.ordinal<?)"
        else:
            condition = "i.session_id=? AND (? IS NULL OR i.ordinal<?)"
        rows = self.rows(f"""
            SELECT i.ordinal AS interaction,b.ordinal AS batch,e.event,e.evidence
            FROM interactions i JOIN batches b ON b.interaction_id=i.id
            JOIN local_batches l ON l.batch_id=b.id JOIN events e ON e.batch_id=b.id
            LEFT JOIN interaction_records r ON r.batch_id=b.id
            WHERE {condition} AND r.batch_id IS NULL
            GROUP BY i.id,e.event,e.evidence ORDER BY max(e.id) DESC LIMIT 6
        """, (owner, before, before))
        if rows:
            view["recent_local_events"] = [
                {**r, "evidence": clipped(r["evidence"], 800)} for r in reversed(rows)]
        if not self.recovered:
            return
        if scope == "interaction":
            target = self.row("SELECT i.source_id,i.session_id,max(b.updated) AS cutoff "
                              "FROM interactions i JOIN batches b ON b.interaction_id=i.id "
                              "WHERE i.id=? AND (? IS NULL OR b.ordinal<=?)", (owner, before, before))
            gaps = [e for e in self.recovered if e["session"] == target["session_id"]
                    and e["turn"] == target["source_id"] and e["event"] != "UserPromptSubmit"
                    and e["time"] <= target["cutoff"]]
        else:
            target = self.row("SELECT i.source_id,min(b.created) AS cutoff FROM interactions i "
                              "JOIN batches b ON b.interaction_id=i.id WHERE i.session_id=? AND i.ordinal=?",
                              (owner, before))
            gaps = [e for e in self.recovered if e["session"] == owner and e["turn"] != target["source_id"]
                    and (before is None or e["time"] < (target["cutoff"] or 0))]
        if gaps:
            view["transcript_gaps"] = recent_transcript_events(gaps, 6)

    @staticmethod
    def unpack(record):
        return {**record, **parse_progress(record["summary"])}

    def record_count(self, scope, owner):
        table = "interaction_records" if scope == "interaction" else "session_records"
        return self.row(f"SELECT count(*) AS n FROM {table} WHERE trajectory_id=?", (owner,))["n"]

    def save_context(self, scope, owner, text, through, expected_generation, *, expected_records=None,
                     session_context=True):
        table, key = ("interaction_trajectories", "interaction_id") if scope == "interaction" else ("session_trajectories", "session_id")
        sid = self.row("SELECT session_id FROM interactions WHERE id=?", (owner,))["session_id"] if scope == "interaction" else owner
        with self.transaction():
            if self.generation(sid) != expected_generation:
                return
            # A background summary can fill an earlier gap without a new
            # hook. Never cache a compressed prefix that skipped that record.
            if expected_records is not None and self.record_count(scope, owner) != expected_records:
                return
            if scope == "interaction" and not session_context:
                self.db.execute("INSERT OR REPLACE INTO request_contexts VALUES(?,?,?)", (owner, text, through))
            else:
                self.db.execute(f"UPDATE {table} SET context=?,context_through=? WHERE {key}=?", (text, through, owner))

    def trajectory_session(self, scope, owner):
        return self.row("SELECT session_id FROM interactions WHERE id=?", (owner,))["session_id"] if scope == "interaction" else owner

    def open_approval(self, iid):
        """A parallel tool finishing says nothing about a different pending approval."""
        request = self.row("""
            SELECT e.batch_id FROM events e
            WHERE e.batch_id=(SELECT id FROM batches WHERE interaction_id=? AND urgent=1
                              ORDER BY ordinal DESC LIMIT 1)
              AND e.event='PermissionRequest'
              AND NOT EXISTS (SELECT 1 FROM local_batches l JOIN batches b ON b.id=l.batch_id
                              WHERE b.interaction_id=e.interaction_id AND b.id>=e.batch_id)
              AND NOT EXISTS (
                  SELECT 1 FROM events result
                  WHERE result.interaction_id=e.interaction_id AND result.id>e.id
                    AND result.event IN ('PostToolUse','PostToolUseFailure')
                    AND e.call_id!='' AND result.call_id=e.call_id
              )
        """, (iid,))
        return request["batch_id"] if request else None

    def pending_late_result(self, target):
        # Late batches are sealed on arrival. Use recent evidence directly if
        # summarizing every linked result would hold up the current decision.
        rows = self.rows("""
            SELECT l.batch_id,r.summary,e.event,e.evidence FROM late_results l
            JOIN events e ON e.batch_id=l.batch_id
            LEFT JOIN interaction_records r ON r.batch_id=l.batch_id
            LEFT JOIN narrations n ON n.batch_id=l.batch_id
            WHERE l.target_batch_id=? AND n.id IS NULL ORDER BY l.batch_id DESC LIMIT 3
        """, (target,))
        if not rows:
            return None
        latest = rows[0]
        result = {"batch_id": latest["batch_id"]}
        if latest["summary"]:
            result.update(parse_progress(latest["summary"]))
        if len(rows) > 1 or not latest["summary"]:
            result["recent_events"] = [{"event": r["event"], "evidence": clipped(r["evidence"], 1200)}
                                       for r in reversed(rows)]
        return result

    def unheard_changes(self, iid, before, session_context):
        """Surface substantive developments outside the recent context window."""
        rows = self.rows("""
            SELECT b.ordinal,b.attempts,r.summary FROM interaction_records r
            JOIN batches b ON b.id=r.batch_id
            LEFT JOIN narrations n ON n.batch_id=b.id
            LEFT JOIN contextual_batches c ON c.batch_id=b.id
            WHERE r.trajectory_id=? AND b.ordinal<? AND n.id IS NULL AND (? OR c.batch_id IS NULL)
            ORDER BY b.ordinal DESC
        """, (iid, before, session_context))
        changes = []
        for row in rows:
            record = parse_progress(row["summary"])
            change = record.get("change")
            if change or (change is None and row["attempts"]):
                changes.append({"position": row["ordinal"], "change": clipped(change or record["summary"], 1200)})
                if len(changes) == 4:
                    break
        return list(reversed(changes))

    def narration_candidate(self, sid, session_context, *, reconsider=True):
        interaction = self.row("SELECT id AS interaction_id,request,status,ordinal AS interaction_order "
                               "FROM interactions WHERE session_id=? ORDER BY ordinal DESC LIMIT 1", (sid,))
        if not interaction:
            return None
        iid = interaction["interaction_id"]
        approval = self.open_approval(iid)
        # A read may arrive before the approval summary is ready. Give the
        # unresolved approval its own decision before the ordinary batch.
        current = self.row("""
            SELECT b.id,b.ordinal,r.summary,n.status AS decision
            FROM batches b JOIN interaction_records r ON r.batch_id=b.id
            LEFT JOIN narrations n ON n.batch_id=b.id
            WHERE b.interaction_id=? AND b.id NOT IN (SELECT batch_id FROM local_batches) AND (
                (b.id=? AND n.id IS NULL) OR
                b.ordinal=(SELECT max(ordinal) FROM batches WHERE interaction_id=?))
            ORDER BY b.ordinal LIMIT 1
        """, (iid, approval, iid))
        if not current:
            return None
        current.update(interaction)
        if session_context:
            # If both arrived before the worker caught up, one decision covers both.
            # The late batch was created last, so recording it also covers its target.
            late = self.pending_late_result(current["id"])
            if late:
                late["current_batch_considered"] = current["decision"] is not None
                return {**current, "id": late["batch_id"], "late_result": late}
        if not current["decision"]:
            return {**current, "change": parse_progress(current["summary"]).get("change")}
        if reconsider and current["decision"] == "silent" and self.unheard_changes(iid, current["ordinal"], session_context):
            return current
        return None

    def record_narration(self, bid, text, status, now, *, keep_pending=False, session_context=False):
        batch = self.row("""
            SELECT i.session_id,b.interaction_id,b.id FROM batches b JOIN interactions i ON i.id=b.interaction_id
            WHERE b.id=coalesce((SELECT target_batch_id FROM late_results WHERE batch_id=?),?)
        """, (bid, bid))
        with self.transaction():
            if not keep_pending:
                approval = self.open_approval(batch["interaction_id"])
                # A decision based on late evidence still belongs to its target for playback.
                protected = approval if approval != batch["id"] else None
                self.db.execute("""
                    UPDATE narrations SET status='superseded',finished=? WHERE status='pending' AND batch_id IN (
                        SELECT b.id FROM batches b JOIN interactions i ON i.id=b.interaction_id
                        LEFT JOIN late_results l ON l.batch_id=b.id
                        WHERE i.session_id=? AND coalesce(l.target_batch_id,b.id) IS NOT ?
                    )
                """, (now, batch["session_id"], protected))
            through = 0
            if session_context:
                through = self.row("SELECT coalesce(max(id),0) AS n FROM interactions WHERE session_id=? AND id<?",
                                   (batch["session_id"], batch["interaction_id"]))["n"]
                if not through and self.uses_history(batch["interaction_id"]):
                    through = batch["interaction_id"]
            self.db.execute("""
                INSERT INTO narrations(batch_id,text,status,created,session_through) VALUES(?,?,?,?,?)
                ON CONFLICT(batch_id) DO UPDATE SET text=excluded.text,status=excluded.status,
                    created=excluded.created,session_through=excluded.session_through
                WHERE narrations.status='silent' AND excluded.status='pending'
            """, (bid, text, status, now, through))
            if bid != batch["id"]:
                # One decision covers this snapshot of linked results. Keep
                # later arrivals eligible and still summarize every batch.
                self.db.execute("INSERT OR IGNORE INTO narrations(batch_id,text,status,created) "
                                "SELECT batch_id,'','superseded',? FROM late_results "
                                "WHERE target_batch_id=? AND batch_id<?", (now, batch["id"], bid))
            # Older summarized batches have been considered in this trajectory view.
            self.db.execute("INSERT OR IGNORE INTO narrations(batch_id,text,status,created) "
                            "SELECT b.id,'','superseded',? FROM batches b JOIN interactions i ON i.id=b.interaction_id "
                            "JOIN interaction_records r ON r.batch_id=b.id WHERE i.session_id=? AND b.id<?",
                            (now, batch["session_id"], bid))

    def uses_history(self, iid):
        # Even the first observed request can contain material from a gap.
        return bool(self.recovered or self.row(
            "SELECT 1 FROM batches WHERE interaction_id=? AND (id IN (SELECT batch_id FROM local_batches) "
            "OR id IN (SELECT batch_id FROM contextual_batches)) LIMIT 1", (iid,)))

    def delivered(self, sid, interaction=None):
        return [r["text"] for r in self.rows("SELECT n.text FROM narrations n JOIN batches b ON b.id=n.batch_id "
                                            "JOIN interactions i ON i.id=b.interaction_id LEFT JOIN late_results l ON l.batch_id=b.id "
                                            "WHERE i.session_id=? AND n.status='completed' "
                                            "AND (? IS NULL OR (i.id=? AND l.batch_id IS NULL AND n.session_through=0)) "
                                            "ORDER BY n.id DESC LIMIT 5",
                                            (sid, interaction, interaction))][::-1]

    def already_delivered(self, sid, text, interaction=None):
        # Meaning is judged in context by the model. Only guard against an immediate echo.
        spoken = self.delivered(sid, interaction)
        return bool(spoken and spoken[-1].strip().casefold() == text.strip().casefold())

    def generation(self, sid):
        return self.row("SELECT coalesce(max(id),0) AS n FROM events WHERE session_id=?", (sid,))["n"]

    def session(self, sid):
        return self.row("SELECT * FROM sessions WHERE id=?", (sid,))

    def batch_failed(self, bid):
        self.db.execute("UPDATE batches SET attempts=attempts+1,error='Summary generation failed' WHERE id=?", (bid,))

    def waiting(self, sid, deferred_batches=(), deferred_rollups=()):
        return (self.next_batch(sid, deferred_batches) is not None or
                self.next_rollup(sid, deferred_rollups) is not None)

    def next_delivery(self):
        return self.row("SELECT n.*,i.session_id,i.id AS interaction_id,i.ordinal AS interaction_order,b.urgent,l.target_batch_id "
                        "FROM narrations n LEFT JOIN late_results l ON l.batch_id=n.batch_id "
                        "JOIN batches b ON b.id=coalesce(l.target_batch_id,n.batch_id) JOIN interactions i ON i.id=b.interaction_id "
                        "WHERE n.status='pending' ORDER BY b.urgent DESC,n.id LIMIT 1")

    def delivery_current(self, item):
        last = self.row("SELECT max(ordinal) AS n FROM interactions WHERE session_id=?", (item["session_id"],))["n"]
        if last != item["interaction_order"]:
            return False
        batch = self.row("SELECT max(id) AS n FROM batches WHERE interaction_id=?", (item["interaction_id"],))["n"]
        target = item["target_batch_id"] or item["batch_id"]
        return batch == target or (item["urgent"] and target == self.open_approval(item["interaction_id"]))

    def delivery_status(self, nid, status, now):
        self.db.execute("UPDATE narrations SET status=?,finished=? WHERE id=?", (status, now, nid))

    def recover_delivery(self, now):
        # Called only after acquiring the exclusive speaker lock. No old speaker can still own it.
        self.db.execute("UPDATE narrations SET status='uncertain',finished=? WHERE status='playing'", (now,))

    def last_delivery(self):
        return self.row("SELECT coalesce(max(finished),0) AS t FROM narrations WHERE status='completed'")["t"]

    def pending_delivery_generation(self):
        return self.row("SELECT coalesce(max(id),0) AS n FROM narrations WHERE status='pending'")["n"]

    def prune(self, now=None):
        now = time.time() if now is None else now
        self.db.execute("DELETE FROM sessions WHERE updated<=?", (now - SESSION_TTL,))

    def limit_payloads(self, sid, limit=32 * 1024 * 1024):
        """Bound retained raw text; preserve records and mark missing evidence."""
        with self.transaction():
            total = self.row("SELECT coalesce(sum(length(cast(payload AS blob))+length(cast(evidence AS blob))),0) AS n "
                             "FROM events WHERE session_id=?", (sid,))["n"]
            if total <= limit:
                return
            marker = '{"evicted":true,"reason":"session text storage limit"}'
            for row in self.rows("SELECT id,length(cast(payload AS blob))+length(cast(evidence AS blob)) AS bytes "
                                 "FROM events WHERE session_id=? ORDER BY id", (sid,)):
                if row["bytes"] <= len(marker) * 2:
                    continue
                self.db.execute("UPDATE events SET payload=?,evidence=? WHERE id=?", (marker, marker, row["id"]))
                total -= row["bytes"] - len(marker) * 2
                if total <= limit:
                    break

    def export(self, sid):
        """Inspectable replay output without importing a provider or audio."""
        return {"session": self.row("SELECT * FROM sessions WHERE id=?", (sid,)),
                "interactions": self.rows("SELECT * FROM interactions WHERE session_id=? ORDER BY ordinal", (sid,)),
                "events": self.rows("SELECT * FROM events WHERE session_id=? ORDER BY id", (sid,)),
                "interaction_records": [self.unpack(r) for r in self.rows(
                    "SELECT r.* FROM interaction_records r JOIN interactions i ON i.id=r.trajectory_id "
                    "WHERE i.session_id=? ORDER BY i.ordinal,r.batch_id", (sid,))],
                "session_records": [self.unpack(r) for r in self.rows(
                    "SELECT * FROM session_records WHERE trajectory_id=? ORDER BY interaction_id", (sid,))],
                "narrations": self.rows("SELECT n.*,l.target_batch_id FROM narrations n LEFT JOIN late_results l ON l.batch_id=n.batch_id "
                                        "JOIN batches b ON b.id=n.batch_id "
                                        "JOIN interactions i ON i.id=b.interaction_id WHERE i.session_id=? ORDER BY n.id", (sid,))}
