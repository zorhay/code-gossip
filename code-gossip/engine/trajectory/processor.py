"""Application coordination; repository and text generation are injected."""
from . import builders
from .contracts import GenerationCancelled
from engine.commentary import compose


class Processor:
    def __init__(self, store, generate, style="", narrate=True, session_context=True):
        self.store, self.generate, self.style, self.narrate = store, generate, style, narrate
        self.session_context = session_context
        self.deferred_batches = set()
        self.deferred_rollups = set()

    def context(self, scope, owner, before=None, *, live=False):
        generation = self.store.generation(self.store.trajectory_session(scope, owner))
        view = self.store.trajectory(scope, owner, before=before, session_context=self.session_context)
        if live:
            # Reuse the saved prefix without making compression calls or caching
            # a view that skips evidence still being summarized.
            view["records"] = view["records"][-4:]
            if scope == "interaction":
                pending = self.store.recent_pending(owner, before)
                if pending:
                    view["recent_unsummarized_events"] = pending
            return view
        compacted, update = builders.compact(view, self.generate)
        if update and not any(r.get("provisional") for r in view["records"]):
            self.store.save_context(scope, owner, *update, expected_generation=generation,
                                    session_context=self.session_context)
        return compacted

    def prior(self, sid, ordinal, request, *, live=False):
        if not self.session_context:
            return request, {"context": "", "through": 0, "records": []}
        return self.store.session(sid)["original_task"], self.context("session", sid, before=ordinal, live=live)

    def step(self, sid, now, *, allow_rollup=True):
        """Process one item. Defer failed summaries until the next retry pass."""
        self.store.seal_due(sid, now)
        priority = None
        if self.narrate and (self.deferred_batches or self.deferred_rollups or self.store.backlogged(sid)):
            priority = self.store.live_batch(sid, self.session_context)
            candidate = self.store.narration_candidate(sid, self.session_context)
            # Finish an outstanding decision before backfilling history. Revisit
            # silence once after backfill, not after every recovered record.
            if (candidate and (not candidate["decision"] or candidate.get("late_result"))
                    and not (self.session_context and self.store.late_result_waiting(candidate["id"]))):
                return self.narrate_batch(sid, candidate, now, live=True)
        batch = self.store.next_batch(sid, self.deferred_batches, priority=priority)
        if batch and batch["closed"]:
            try:
                live = batch["id"] == priority
                task, previous = self.prior(sid, batch["interaction_order"], batch["request"], live=live)
                trajectory = self.context("interaction", batch["interaction_id"], before=batch["ordinal"], live=live)
                scope = None if self.session_context else batch["interaction_id"]
                late = self.store.pending_late_result(batch["id"]) if self.session_context else None
                summary = builders.interaction(batch, self.store.batch_events(batch["id"]), previous,
                                               trajectory, task, self.generate, self.store.delivered(sid, scope),
                                               style=self.style if self.narrate else None, late_result=late)
            except GenerationCancelled:
                raise
            except Exception:
                self.deferred_batches.add(batch["id"])
                self.store.batch_failed(batch["id"])
                raise
            self.store.commit_batch(summary, now, used_history=self.session_context and batch["interaction_order"] > 1)
            if summary.commentary is not None:
                # Recheck ownership after inference. A newer prompt, a live
                # approval, or recovered evidence may require another decision.
                candidate = self.store.narration_candidate(sid, self.session_context)
                source = late["batch_id"] if late else batch["id"]
                if (candidate and candidate["id"] == source
                        and candidate["interaction_id"] == batch["interaction_id"]
                        and candidate["ordinal"] == batch["ordinal"]
                        and not (self.session_context and self.store.late_result_waiting(batch["id"]))):
                    return self.decide(sid, candidate, summary.commentary, now)
            return "batch"
        if self.narrate:
            candidate = self.store.narration_candidate(sid, self.session_context)
            if candidate:
                return self.narrate_batch(sid, candidate, now)
        if allow_rollup:
            return self.rollup_step(sid, now)
        return None

    def rollup_step(self, sid, now):
        rollup = self.store.next_rollup(sid, self.deferred_rollups)
        if not rollup:
            return None
        try:
            trajectory = self.context("interaction", rollup["id"])
            task, previous = self.prior(sid, rollup["ordinal"], rollup["request"])
            summary = builders.session(rollup, trajectory, previous, task, self.generate)
        except GenerationCancelled:
            raise
        except Exception:
            self.deferred_rollups.add(rollup["id"])
            raise
        self.store.commit_rollup(summary, now)
        return "session"

    def narrate_batch(self, sid, candidate, now, *, live=False):
        # The summary already evaluated the listener's needs. A late result needs
        # a fresh decision because its builder saw a different request.
        if candidate.get("change") == "":
            self.store.record_narration(candidate["id"], "", "silent", now)
            return "silent"
        task, previous = self.prior(sid, candidate["interaction_order"], candidate["request"], live=live)
        trajectory = self.context("interaction", candidate["interaction_id"], before=candidate["ordinal"] + 1, live=live)
        scope = None if self.session_context else candidate["interaction_id"]
        late = candidate.get("late_result")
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
