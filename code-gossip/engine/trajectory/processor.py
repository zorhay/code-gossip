"""Application coordination; repository and text generation are injected."""
from . import builders
from .contracts import GenerationCancelled
from engine.commentary import compose


class _Reschedule(Exception):
    """A hook arrived while the foreground worker was compacting history."""


class Processor:
    def __init__(self, store, generate, style="", narrate=True, session_context=True):
        self.store, self.generate, self.style, self.narrate = store, generate, style, narrate
        self.session_context = session_context
        self.deferred_batches = set()
        self.deferred_rollups = set()
        self.reschedule = False

    def context(self, scope, owner, before=None, *, live=False, incremental=False):
        sid = self.store.trajectory_session(scope, owner)
        generation = self.store.generation(sid)
        view = self.store.trajectory(scope, owner, before=before, session_context=self.session_context)
        if live:
            # Reuse the saved prefix without making compression calls or caching
            # a view that skips evidence still being summarized.
            view["records"] = view["records"][-4:]
            return view
        compacted, update = builders.compact(view, self.generate, incremental=incremental)
        if update and incremental and generation != self.store.generation(sid):
            raise _Reschedule
        if update and not any(r.get("provisional") for r in view["records"]):
            self.store.save_context(scope, owner, *update, expected_generation=generation,
                                    session_context=self.session_context)
        return compacted

    def include_unheard(self, trajectory, iid, before):
        pending = self.store.recent_pending(iid, before)
        if pending:
            trajectory["recent_unsummarized_events"] = pending
        changes = self.store.unheard_changes(iid, before, self.session_context)
        if changes:
            trajectory["unheard_changes"] = changes

    def prior(self, sid, ordinal, request, *, live=False, incremental=False):
        if not self.session_context:
            return request, {"context": "", "through": 0, "records": []}
        return self.store.session(sid)["original_task"], self.context(
            "session", sid, before=ordinal, live=live, incremental=incremental)

    def live_inputs(self, item, task, trajectory):
        """Apply the saved history scope after gathering all live evidence."""
        iid = item["interaction_id"]
        request = self.store.request_text(iid, item["request"], self.session_context)
        if not self.session_context:
            task = request
            if self.store.uses_history(iid):
                # Only the request cache and filtered records are safe for a
                # mixed turn. Raw pending events may span multiple profiles.
                trajectory = {key: trajectory[key] for key in ("context", "through", "records")}
        return request, task or request, trajectory

    def step(self, sid, now, *, allow_rollup=True):
        """Process one item. Defer failed summaries until the next retry pass."""
        self.store.seal_due(sid, now)
        priority = None
        if self.narrate and (self.reschedule or self.deferred_batches or self.deferred_rollups or self.store.backlogged(sid)):
            self.reschedule = False
            priority = self.store.live_batch(sid)
            candidate = self.store.narration_candidate(sid, self.session_context, reconsider=False)
            # Finish an outstanding decision before backfilling history. Revisit
            # silence once after backfill, not after every recovered record.
            if candidate:
                return self.narrate_batch(sid, candidate, now)
        batch = self.store.next_batch(sid, self.deferred_batches, priority=priority)
        if batch and batch["closed"]:
            try:
                current = self.narrate and batch["id"] == self.store.live_batch(sid)
                live = self.narrate and (priority is not None or batch["urgent"] or not current)
                task, previous = self.prior(sid, batch["interaction_order"], batch["request"],
                                            live=live, incremental=self.narrate)
                trajectory = self.context("interaction", batch["interaction_id"], before=batch["ordinal"],
                                          live=live, incremental=self.narrate)
                if current:
                    self.include_unheard(trajectory, batch["interaction_id"], batch["ordinal"])
                scope = None if self.session_context else batch["interaction_id"]
                late = self.store.pending_late_result(batch["id"]) if self.session_context else None
                batch["request"], task, trajectory = self.live_inputs(batch, task, trajectory)
                # Historical work supplies evidence for one current decision.
                # Never request a spoken line for an obsolete batch.
                summary = builders.interaction(batch, self.store.batch_events(batch["id"]), previous,
                                               trajectory, task, self.generate, self.store.delivered(sid, scope),
                                               style=self.style if current else None, late_result=late)
            except _Reschedule:
                self.reschedule = True
                return "reschedule"
            except GenerationCancelled:
                raise
            except Exception:
                self.deferred_batches.add(batch["id"])
                self.store.batch_failed(batch["id"])
                raise
            contextual = self.session_context and (
                batch["interaction_order"] > 1 or self.store.uses_history(batch["interaction_id"]))
            self.store.commit_batch(summary, now, used_history=contextual)
            if summary.commentary is not None:
                # Recheck ownership after inference. A newer prompt, a live
                # approval, or recovered evidence may require another decision.
                candidate = self.store.narration_candidate(sid, self.session_context, reconsider=False)
                source = late["batch_id"] if late else batch["id"]
                if (candidate and candidate["id"] == source
                        and candidate["interaction_id"] == batch["interaction_id"]
                        and candidate["ordinal"] == batch["ordinal"]):
                    return self.decide(sid, candidate, summary.commentary, now)
            # A linked result per call can keep a small queue at constant
            # depth forever. Give the current request the next turn after
            # one historical batch or an urgent summary still needing a line.
            self.reschedule = self.narrate and (not current or bool(batch["urgent"]))
            return "batch"
        if self.narrate:
            candidate = self.store.narration_candidate(sid, self.session_context)
            if candidate:
                return self.narrate_batch(sid, candidate, now)
        if allow_rollup:
            return self.rollup_step(sid, now)
        return None

    def background_pending(self, sid):
        return ((self.session_context and self.store.next_local_batch(sid, self.deferred_batches))
                or self.store.next_rollup(sid, self.deferred_rollups, session_context=self.session_context))

    def rollup_step(self, sid, now):
        # Rebuild local history in order on the background worker. These
        # summaries can inform the next request but never propose speech.
        batch = self.session_context and self.store.next_local_batch(sid, self.deferred_batches)
        if batch:
            try:
                batch["request"] = self.store.request_text(batch["interaction_id"], batch["request"], True)
                task, previous = self.prior(sid, batch["interaction_order"], batch["request"])
                trajectory = self.context("interaction", batch["interaction_id"], before=batch["ordinal"])
                summary = builders.interaction(batch, self.store.batch_events(batch["id"]), previous,
                                               trajectory, task, self.generate, [])
            except GenerationCancelled:
                raise
            except Exception:
                self.deferred_batches.add(batch["id"])
                self.store.batch_failed(batch["id"])
                raise
            self.store.commit_batch(summary, now, used_history=True)
            return "batch"
        rollup = self.store.next_rollup(sid, self.deferred_rollups, session_context=self.session_context)
        if not rollup:
            return None
        try:
            trajectory = self.context("interaction", rollup["id"])
            rollup["request"] = self.store.request_text(rollup["id"], rollup["request"], self.session_context)
            task, previous = self.prior(sid, rollup["ordinal"], rollup["request"])
            summary = builders.session(rollup, trajectory, previous, task, self.generate)
        except GenerationCancelled:
            raise
        except Exception:
            self.deferred_rollups.add(rollup["id"])
            raise
        self.store.commit_rollup(summary, now)
        return "session"

    def narrate_batch(self, sid, candidate, now):
        # The summary already evaluated the listener's needs. A late result needs
        # a fresh decision because its builder saw a different request.
        if candidate.get("change") == "":
            self.store.record_narration(candidate["id"], "", "silent", now)
            return "silent"
        task, previous = self.prior(sid, candidate["interaction_order"], candidate["request"], live=True)
        trajectory = self.context("interaction", candidate["interaction_id"], before=candidate["ordinal"] + 1, live=True)
        self.include_unheard(trajectory, candidate["interaction_id"], candidate["ordinal"])
        scope = None if self.session_context else candidate["interaction_id"]
        late = candidate.get("late_result")
        candidate["request"], task, trajectory = self.live_inputs(candidate, task, trajectory)
        text = compose(task, candidate["request"], previous, trajectory,
                       self.store.delivered(sid, scope), self.style, self.generate, late_result=late)
        return self.decide(sid, candidate, text, now)

    def decide(self, sid, candidate, text, now):
        late = candidate.get("late_result")
        scope = None if self.session_context else candidate["interaction_id"]
        if text and self.store.already_delivered(sid, text, scope):
            text = ""
        self.store.record_narration(candidate["id"], text, "pending" if text else "silent", now,
                                    session_context=self.session_context,
                                    keep_pending=bool(late and late["current_batch_considered"] and not text))
        return "narration" if text else "silent"
