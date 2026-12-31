# Investigation: one reply that cannot be obtained blocks the repair of all others

Evidence only. Source revision `aea893f0298328321d57015d84717082358c2d2d`.

## Step 1: Code audit

### Relevant code

| What | Where |
|---|---|
| Choice of the reply to repair: `if (self.client_replies.faulty.first_set()) \|slot\|` | `src/vsr/replica.zig:7767` |
| One `get_reply` per `repair()` call, to one random other replica | `src/vsr/replica.zig:7774-7784`, `choose_any_other_replica` at `:4295` |
| The timer: 100 ms, jitter 50..150 ms, never backs off, never stops in status normal | `src/vsr/replica.zig:1410-1414`, `:3795-3801`, `reset_with_jitter` in `src/vsr.zig:780` |
| After a state sync every reply with a body whose op lies in `sync_op_min..sync_op_max` is marked faulty | `src/vsr/replica.zig:998-1014` |
| Two more places that mark a reply faulty (a failed read for a peer, a failed read for a client) | `src/vsr/replica.zig:3281`, `:6745` |
| The peer: a reply it cannot read is not answered (no negative answer) | `src/vsr/replica.zig:3264-3284`; `docs/internals/vsr.md` "Repair Client Replies": "Otherwise do not reply." |
| Slot numbers: a new session takes the lowest free slot (`entries_present.first_unset()`) and keeps it for its whole life | `src/vsr/client_sessions.zig` (`put`) |
| A replica without the reply drops the repeated request of the client silently | `src/vsr/replica.zig:6743-6751` |
| State sync counts as finished only when every reply of the sync range is on the disk | `src/vsr/replica.zig:10776-10800` (`sync_content_done`, `sync_client_replies_done`) |
| The checkpoint clears `sync_op_min/max` only then | `src/vsr/replica.zig:5192-5203` |

`repair()` has no memory of what it asked for before. The bit of the lowest slot is cleared only by a
write to this slot, so as long as no peer answers, `first_set()` returns the same slot on every call.
No other statement in the source sends `get_reply` (`grep 'command = .get_reply'`: one place).
The only other use of `faulty.first_set()` (`:10558`) clears all bits when a state sync starts.

### Call chain and reachability

`replica.tick()` -> `journal_repair_timeout` -> `on_journal_repair_timeout` (`:3795`) -> `repair()` (`:7604`)
-> `:7767`. The timer runs on every replica in status `normal` or `view_change` (`:10041`, `:10062`,
`:10117`, `:10205`), the primary included. This is normal operation; no special configuration.

The bits get set by a state sync (all replies of the sync range at once), or by a failed read.

### What can end the block (safeguards; recorded, not judged)

1. The owner of the lowest slot commits another request, or its session is evicted and the slot is
   used again: `write_reply(.commit)` clears the bit (`client_replies.zig`, `write_reply`).
   A session whose client has terminated never commits again. Eviction needs 64 live sessions
   (`clients_max`), and it evicts the session with the oldest commit.
2. A replica with a good copy of this one reply comes back.
3. Another state sync resets all bits (and sets those of the new range).
4. The waiting client reaches a replica that has its reply: a backup answers repeated requests itself
   (`ignore_request_message_backup`, `:6455-6494`), so a client that is connected to the healthy peer
   gets its reply from there. This masks the consequence for clients with full connectivity, as long
   as this peer lives.

### Trigger scenario

3 replicas. R0 lags and state-syncs; R1 is the primary; R2 is down. Client c1 (slot 0) is gone or idle.
Client c2 (slot 1) has not received the reply to its last request. On R1 the sector of the reply to c1
is damaged; the reply to c2 is intact.

- R0 asks R1 for the reply to c1 for ever. It never asks for the reply to c2.
- c2 can reach R0 but not the primary R1: R0 never answers.
- Or: R2 is replaced (`tigerbeetle recover`), and blocks at the same reply. Later R1 is lost. Then the
  reply to c2 is lost for good, although R0 and R2 were connected to R1 the whole time.

### Match with the counterexample (`spec/output/MC_hunt_checkpoint_sync_live.bfs1.out`)

| State | Step | Meaning |
|---|---|---|
| 30-31 | sync of R0 | R0 installs checkpoint 3 with `sync_op` 0..4 |
| 32 | crash | R2 is down; it stays down |
| 34 | `MCCorruptReply(1, c1)` | R1's copy of the reply to c1 is damaged |
| 35 | `MCOpenGrid(0)` | R0: `replyFaulty = {c1, c2}` |
| 36-41 | WAL and tables repaired | R0 is otherwise complete |
| 42 | `MCReadReplyFails(1, c1)` | R1 cannot read the reply to c1 |
| 43-44, repeated | | R0 keeps `{c1, c2}`, `smax = 4`; R1's disk has the reply to c2 (`c2 :> <<4, 1>>`) |

## Step 2: Developer knowledge

### Statements about the behavior that is promised

- `docs/concepts/safety.md:79-81`: "In case of a latent sector error, the error is detected and
  repaired without any operator involvement."
- `src/vsr/client_replies.zig:8`: "Corrupt client replies can be repaired from other replicas."
- `src/vsr/client_replies.zig:15-20`: "If the same reply is corrupted by all replicas, the cluster is
  still available. If the respective client also never received the reply (due to a network fault), the
  client may be "locked out" of the cluster". This accepts the loss for *the respective client*. It says
  nothing about the clients in higher slots.
- `src/vsr/client.zig:739-742`: "This ensures logical availability of the cluster, i.e., as long the
  client is connected to a backup that in turn is connected to the primary, the request will be
  processed by the cluster."
- Issue #444 (closed by PR #3206): "If the client is partitioned from the primary (but able to
  communicate with the backup), the client should still be able to receive replies."
- `docs/reference/sessions.md:57-66`: a client retries until it receives the reply or is terminated;
  "the TigerBeetle client will never time out".

### Tests

- `src/vsr/replica_test.zig:704` "Cluster: repair: corrupt reply": the client hears only from A0, whose
  replies are all damaged; the test expects that A0 fetches the reply from a backup and the client gets
  it ("Pass A0 only to ensure that no other client forwards the reply"). It has one client, so it never
  has a second faulty reply in a lower slot.
- `src/vsr/replica_test.zig:497-530`: partitions between the client and the primary, with the
  expectation that the client is served.
- No test has an unobtainable reply next to an obtainable one.

### The simulator cannot report this

- `src/vopr.zig:874-889` (`cluster_recoverable`): if one reply is not available in the core
  (`core_missing_reply`, `:1287`), the whole run counts as "no liveness" and ends without an error
  (`:355`). The check does not look at the other replies.
- For grid blocks the same simulator does look: `src/vopr.zig:1248-1276` panics with "block found in
  core" if a core replica has a block that another core replica still misses.

### History of the code

- `6eb7b04d4` (2023-04-17, "VSR: Repair client replies") introduced the choice as
  `faulty.findFirstSet()`. `fd65a7f40` (2025-03-19) only renamed the function.
  Neither the commit nor PR #640 discusses the order.
- `3dd09e6a8` (2025-02-03, "VOPR: Add core_missing_reply") describes the first half of the trigger: "1.
  Replica 0 is in the core, and state syncing. It needs reply op=99 [...] 2. Replica 1 is not in the
  core [...] 3. Replica 2 is in the core. It had op=99, but it was corrupted." It does not mention that
  other replies are affected.
- `1717efc22` (2026-09-11, "replica: rotate the queue to avoid starvation of block repair requests")
  fixes the same pattern for grid blocks: "The solution is that we rotate the queue [...] This ensures
  fairness in that blocks that where previously not considered are now at the pole position."
  It is part of the tested revision (`src/vsr/replica.zig:11346`), with the comment "The contract here is
  that we ensure fairness on the sender-side." (`:3371`). The repair of replies was not changed.
- PR #3023 (2025-06): a liveness bug because a reply could not be obtained during a sync; fixed by no
  longer withholding `prepare_ok` for replies. The order of the repair stayed.

## Step 3: Known status

Searched on 2026-12-24 in `tigerbeetle/tigerbeetle` (issues and PRs in all states): "client replies",
"client_replies", core_missing_reply, "missing reply", request_reply, get_reply, reply starvation,
starvation repair, "repair" "replies" is:issue, "pending sync content", sync_content_done, "not
available in core" reply, first_set replies, findFirstSet replies, "client replies" repair stuck,
"client stuck reply lost backup", sync_op_max, "locked out" client reply, "state sync never completes",
"rotate queue starvation"; the titles of all open issues (82) and open PRs (19); the review comments of
PRs #640, #1160, #1179, #2437, #2463, #2506, #2677, #3023, #3193, #3205, #3206; `git log --grep` and
`-S`; a web search. Raw results: `upstream/`.

No report, comment or commit describes that an unobtainable reply blocks the others. The branch at
`replica.zig:7767` is identical in upstream `main` of 2026-12-24.

`3dd09e6a8` and the comment in `client_replies.zig` are about the lost reply itself (another aspect),
`1717efc22` is the same pattern at another message. Novelty: `NEW`.
