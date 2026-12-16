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

    def context(self, scope, owner, before=None):
        generation = self.store.generation(self.store.trajectory_session(scope, owner))
        view = self.store.trajectory(scope, owner, before=before, session_context=self.session_context)
        compacted, update = builders.compact(view, self.generate)
        if update:
            self.store.save_context(scope, owner, *update, expected_generation=generation,
                                    session_context=self.session_context)
        return compacted

    def prior(self, sid, ordinal, request):
        if not self.session_context:
            return request, {"context": "", "through": 0, "records": []}
        return self.store.session(sid)["original_task"], self.context("session", sid, before=ordinal)

    def step(self, sid, now):
        """Process one item. Defer failed summaries until the next retry pass."""
        self.store.seal_due(sid, now)
        # Once a summary fails, give live commentary first chance before
        # another old failure can exhaust the worker's retry budget.
        catch_up = bool(self.deferred_batches or self.deferred_rollups)
        if catch_up and self.narrate:
            candidate = self.store.narration_candidate(sid, self.session_context)
            if candidate:
                return self.narrate_batch(sid, candidate, now)
        batch = self.store.next_batch(sid, self.deferred_batches, newest=catch_up)
        rollup = None if catch_up and batch else self.store.next_rollup(sid, self.deferred_rollups)
        if rollup and (not batch or rollup["ordinal"] <= batch["interaction_order"]):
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
        if batch and batch["closed"]:
            try:
                task, previous = self.prior(sid, batch["interaction_order"], batch["request"])
                trajectory = self.context("interaction", batch["interaction_id"], before=batch["ordinal"])
                scope = None if self.session_context else batch["interaction_id"]
                summary = builders.interaction(batch, self.store.batch_events(batch["id"]), previous,
                                               trajectory, task, self.generate, self.store.delivered(sid, scope))
            except GenerationCancelled:
                raise
            except Exception:
                self.deferred_batches.add(batch["id"])
                self.store.batch_failed(batch["id"])
                raise
            self.store.commit_batch(summary, now, used_history=self.session_context and batch["interaction_order"] > 1)
            return "batch"
        if self.narrate:
            candidate = self.store.narration_candidate(sid, self.session_context)
            if candidate:
                return self.narrate_batch(sid, candidate, now)
        return None

    def narrate_batch(self, sid, candidate, now):
        # The summary already evaluated the listener's needs. A late result needs
        # a fresh decision because its builder saw a different request.
        if candidate.get("change") == "":
            self.store.record_narration(candidate["id"], "", "silent", now)
            return "silent"
        task, previous = self.prior(sid, candidate["interaction_order"], candidate["request"])
        trajectory = self.context("interaction", candidate["interaction_id"], before=candidate["ordinal"] + 1)
        scope = None if self.session_context else candidate["interaction_id"]
        late = candidate.get("late_result")
        text = compose(task, candidate["request"], previous, trajectory,
                       self.store.delivered(sid, scope), self.style, self.generate, late_result=late)
        if text and self.store.already_delivered(sid, text, scope):
            text = ""
        self.store.record_narration(candidate["id"], text, "pending" if text else "silent", now,
                                    session_context=self.session_context,
                                    keep_pending=bool(late and late["current_batch_considered"] and not text))
        return "narration" if text else "silent"
