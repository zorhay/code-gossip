# Persistent trajectories

## Intention

The listener should be able to look away from the screen and still follow what the agent is trying to do, what it has learned, whether it is making progress, and when it needs their attention. This is the goal of [issue #23](https://github.com/zorhay/code-gossip/issues/23).

## Data and relationships

An **interaction** is one user request and its associated agent work. A **trajectory** is a persistent, ordered account of how that work progresses toward the goal.

```text
Session
├── Session trajectory (one)
│   └── Records (one summary per interaction)
└── Interactions (many)
    ├── Interaction trajectory (one)
    │   └── Records (one summary per batch)
    └── Batches (many)
        └── Observed events (many)
```

Each record links to its source batch or interaction. The store keeps the original task and later user requests separately. The latest request and corrections take precedence. A session might start with finding a ticket, move on to reviewing its implementation, and end with a request to evaluate the design. The ticket still helps identify the subject even after the search is over.

## How the listener's needs shape commentary

1. **Collect evidence.** Group observations within a request. After a silent decision the worker gives related events a little longer to accumulate. Approval requests and turn endings still close a batch immediately.
2. **Summarize and choose the words.** The model describes the current goal, what changed, supporting evidence, completed work, and open questions. It compares this with what the listener has heard. In the same response it supplies one or two spoken sentences in `commentary`, or an empty string for silence. The selected style applies only to this field.
3. **Check delivery.** Keep the factual record even when the listener needs no update. Recheck the current request, outstanding approvals and recently heard lines before playback. Late or recovered evidence can trigger a fresh decision.
4. **Update the session in the background.** Once a request ends, summarize its course and outcome. If the next request arrives first, session context can draw on the latest batch summary until the session record is available.

A read that explains why login fails may be worth hearing. Ten more reads confirming the same thing may add nothing. If the login test passes and then fails again, the second failure tells the listener something new even if the narrator uses the same words.

With session context off, the current request supplies the goal and only its own speech history is considered. With it on, a late test result from an earlier request can change the answer to “Can we ship now?” The result stays linked to the request that started the test. The narrator considers its relevance to the active request separately. An unrelated result can stay silent without displacing a pending update.

### Switching profiles

With session context enabled, switching away from AI commentary leaves hook collection running locally. A change between live and local collection starts a new batch, even within a request. Local batches retain their original turn and tool links. On return to AI commentary, the first live decision can use up to six distinct unsummarized local events per trajectory. A separate worker builds the missing records in order. Local batches never request speech, including missed approvals and turn endings. Switching context off excludes local evidence while preserving pending live results and unheard changes from the current request.

When Codex supplies a transcript under its sessions directory, the worker verifies the session ID. It matches prompts and final messages by turn, and tool results by call ID across the session because a later poll can belong to an earlier request. It removes entries already present in hooks before retaining up to 64 gaps in memory. Long turns keep the latest missing prompt alongside recent results. A later hook takes precedence on the next read. The worker skips reasoning, instructions, malformed records and incomplete lines. A missing or unreadable transcript leaves the hook history usable.

Run `python3 code-gossip/engine/trajectory/replay.py tests/fixtures/trajectory-session.json` to inspect [a recorded example](../../tests/fixtures/trajectory-session.json). It simulates playback outcomes so later decisions see what the listener heard. It uses no live provider or audio.

## Module boundaries

| Module | Responsibility |
|---|---|
| Agent adapters | Collect observations independently of sound filtering |
| Store | Persist events, relationships, trajectories, and speech history |
| Transcript recovery | Supply bounded, session-verified Codex evidence when hooks are missing |
| Trajectory builders | Build factual records and separate a proposed line from the batch summary |
| Commentary | Supply the speaking instructions, validate lines and reconsider evidence when needed |
| LLM transport | Execute text-generation requests |
| Speech | Deliver text and report whether playback succeeded |

The processor coordinates trajectory updates; the runtime supplies storage, provider, and speech implementations. Builders contain no SQL or audio logic. Narration consumes trajectories without owning their construction.

See [Architecture](../../ARCHITECTURE.md#narration-and-speech) for runtime details.
