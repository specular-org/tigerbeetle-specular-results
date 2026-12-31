# MC-11 investigation (Phase 1: evidence only, no verdict)

Source: `aea893f0298328321d57015d84717082358c2d2d` (newest commit of origin/main in the clone,
2026-12-18; newest release before it: 0.18.2). All line numbers are for this commit.

## 1. Code

### 1.1 The replaced primary evicts (consumer of the bad state)

`ignore_request_message_duplicate`, `src/vsr/replica.zig:6645-6681`. The primary has no session for
the client of a request:

- `register` → a new session is prepared.
- `pipeline.queue.message_by_client(client)` → "waiting for session to commit", no eviction.
- else, line 6679: `self.send_eviction_message_to_client(message.header.client, .no_session)`.

The comment at 6670-6674 names the protection on which this relies:

> We must have all commits to know whether a session has been evicted. For example, there is the
> risk of sending an eviction message (even as the primary) if we are partitioned and don't yet know
> about a session. We solve this by having clients include the view number and rejecting messages
> from clients with newer views.

The ping path has another condition for the same eviction (`ignore_ping_client`, 6068-6082):
`self.status == .normal and self.primary() and self.commit_min >= message.header.session`. The
request path has no comparison of `commit_min` with the session.

A cut-off primary stays `normal`. `on_primary_abdicate_timeout` (3702) only sets
`primary_abdicating`, which stops the commit heartbeats. The eviction is sent before the check for a
synchronized clock in `on_request` (1977).

### 1.2 The reply that carries an old view (origin of the bad state)

1. A backup gets a `view` message in status `view_change` (`on_view`, 2759). Lines 2993-2997:
   `transition_to_normal_from_view_change_status(view)`, `send_prepare_oks_after_view_change()`,
   `commit_journal()`.
2. The transition sets `self.log_view = view_new` and only starts the superblock write
   (`view_durable_update()`, 10190-10192). `log_view_durable()` still returns the old value.
3. `commit_journal` (4337) has no guard for `view_durable_updating()`. If the `view` message says that
   the op is committed (`commit_max >= op`), then the op is executed in the same handler. An old
   primary has the prepare in its pipeline cache, so no disk read comes in between.
4. `execute_op` builds the reply with `.view = prepare.header.view`. The primary of the view and one
   backup reply (`execute_op_reply_to_client`, 5382: PRNG seeded with the op).
5. `send_reply_message_to_client`, 9021: `if (reply.header.view >= self.log_view_durable())` → the
   reply is sent as it is, with the view of the prepare. The comment above it (9013-9016) says what
   must not happen:

   > If the request committed in a different view than the one it was originally prepared in, we must
   > inform the client about this newer view before we send it a reply. Otherwise, the client might
   > send a next request to the old primary, which would observe a broken hash chain.

`prepare_ok`, `join_view` and `view` messages wait until the log view is durable (9378-9420). The
reply does not wait.

### 1.3 The client accepts the eviction

`src/vsr/client.zig:444`: `if (eviction.header.view < self.view)` → ignored. Otherwise the client is
evicted for good (`evicted = true`, all later messages are dropped). The client learns a view only
from accepted replies and from pongs. It sends pings only at `register()` and every 30 s. The pings
of `register()` are sent before the TCP connections exist, so they are lost (seen in the client log:
"send_message_to_replica: no connection to=…").

### 1.4 Who sees it

- C client and all language clients: `client_eviction_callback` (`src/clients/c/tb_client/context.zig:769`)
  → `.client_evicted` (882) for the request in flight and for every later request. Python:
  `ClientEvictedError` (`src/clients/python/src/tigerbeetle/client.py:206-207`).
- REPL: the client is created without an eviction callback (`src/repl.zig:645`), so
  `on_eviction` panics ("session evicted: …").

## 2. Reachability

Names: view V has primary P, V+1 has S, V+2 has T.

1. P prepares the client's `register` as op N in view V. It does not reach a replication quorum.
2. S is elected in V+1 by a quorum that does not know op N. S is cut off as soon as it is elected,
   so its `view` message reaches nobody (if it did, op N would be dropped for good).
3. T is elected in V+2 by a quorum that knows op N, and commits it. The client does not get T's reply.
4. P reconnects. The `view` message of T already contains the commit, so P executes op N and replies
   with view V before its superblock write has finished.
5. The client knows only view V. Its next request goes to the primary of view V (P) and to one random
   other replica (`send_request_with_hedging`, client.zig:743). If that is S, S evicts the client with
   view V+1.

Cluster sizes (quorums at `src/vsr.zig:1212`):

- 1 or 2 replicas: not possible.
- 3 replicas: T needs the `prepare_ok` of P to commit in V+2, and P sends it only after its log view
  is durable. So P's reply carries V+2. Not affected by this path (reasoning, not a test).
- 4, 5, 6 replicas: possible. 6 is the recommended size (`docs/operating/cluster.md:15`).

P must be the backup that replies for op N. That is true for about 1/(n-1) of the ops. With P = R1 and
T = R3, op 6 qualifies for 4, 5 and 6 replicas (computed with a port of `stdx.PRNG`, which reproduces
the histogram in `src/stdx/prng.zig` for seed 92).

Faults that are needed: lost messages (network partitions) only. No crash, no disk fault, no clock
fault. The project's own simulator injects symmetric and asymmetric partitions
(`src/testing/packet_simulator.zig:28-30`), and `docs/internals/vsr.md:120` discusses asymmetric ones.

Safeguards that were found, and whether they stop the path:

- View number in the request (`header.view > self.view` → ignored): works only if the client knows
  V+2. It does not here.
- View number in the eviction (client.zig:444): the eviction carries V+1 > V. Accepted.
- "waiting for session to commit": works if a retry of the `register` reached S while S was the
  primary. Then S does not evict.
- Pong with a newer view: only every 30 s.
- Backups reply to duplicates with the durable view: a retry that P answers after its write is done
  teaches the client V+2.

## 3. The counterexample

`spec/output/MC_hunt_stale_primary_eviction.bfs1.out`, 41 states, 4 replicas, `EvictionSound`:
state 3 R1 prepares op 1 in view 1; 4-15 R2 is elected in view 2 with an empty log; 16-30 R3 is
elected in view 3 with op 1 from R1's log; 34 R1 enters view 3, superblock write pending; 35 R3
commits op 1; 36-37 R1 commits and replies with view 1; 38 the client accepts; 39 the client sends
request 1; 40 R2 evicts with view 2 (`no_session`); 41 the client accepts the eviction.

Trace of a simulator run on instrumented code with 5 replicas, `traces/evict_live_session.ndjson`:
the same order of events (R1 replies with view 1, R2 evicts with view 2, then R3 prepares the same
request as op 7).

## 4. What the developers know

- Contract, `docs/reference/sessions.md:29-41`: a session ends when the client terminates, or when it
  is evicted to make room for a new session while `clients_max` (64) sessions are active.
- Issue 662 (2023-04-22, closed), comment of sentientwaffle: the same outcome with 3 replicas. The
  `register` was prepared in view 1 and committed in view 3, "Right now replies send back view from
  `prepare.header.view`", and R2, still the primary of view 2, evicts: "Client A panics!".
  https://github.com/tigerbeetle/tigerbeetle/issues/662#issuecomment-1520188056 (675 is a duplicate.)
- PR 679, commit `1d337943a` (2023-04), "vsr: prevent old primaries from evicting clients", fixed it:
  "If the client knows a certain reply, it is aware of a view that committed the corresponding
  prepare. Otherwise, the client sends a next request to the old primary and gets kicked out."
- PR 3206, commit `1c9c60718e` (2025-09-02): a random backup replies, too, and clients send each
  request also to a random backup. Replies were still dropped while the log view was not durable.
- PR 3239, commit `c28d63ba19` (2025-09-03), "vsr: don't drop outgoing reply/pong_client to client":
  removed `if (self.log_view_durable() < self.log_view) { … return; }` for replies and pongs and used
  `log_view_durable()` as the view. Commit `ca8f92fab3` (2025-09-04) set the present hot path (`>=`).
  The reviews discuss a view that is too HIGH for the client, not one that is too low. The test that
  covers it is "Cluster: partitioned replica with higher view cannot lock out client"
  (`src/vsr/replica_test.zig:2031`).
- All of this is in every release from 0.16.58 (2025-09-12) to 0.18.2. 0.16.57 does not have it.
- PR 3769, commit `2b2753992` (0.17.6): added the eviction on a ping, with the condition
  `commit_min >= session`. The request path was not changed.

No test sets up this scenario and expects the eviction.

## 5. Search for earlier reports, and result

Searched on 2026-12-24 (GitHub API without login): "evicted" since 2025-08-25, "session evicted",
`no_session`, `log_view_durable`, eviction + primary + partition + client view, "old primary" evict,
backup reply + client view + durable, `client_evicted`, `ClientEvicted`, open eviction issues, open
PRs. Also `git log` and blame at the sites. `specular findings lookup` had no earlier record.

- Same outcome through another path: 662 / 675, fixed by 679 in 2023.
- Different: 3944, 3945, 3946 (which session is chosen when the limit is reached), 3255 and 3373
  (VOPR), 107, 551.
- Nothing reports the path through a backup that replies before its log view is durable, and nothing
  reports that PR 3239 undid the invariant of PR 679.

Class: PARTIALLY KNOWN. Known: the outcome and the rule that prevents it (662, 679). New: the present
path, and that it is open again since 0.16.58.

## 6. Artefacts used for the runs

- Server and REPL: `/mnt/run/tigerbeetle/tigerbeetle`, sha256 `76cd14134f58…`, ReleaseSafe build of
  `aea893f`, unmodified. It was there before; it was not built for this finding.
- Python client for that server: `python-client/`, built with `zig build clients:python -Drelease` in
  a private clone of the same commit (`/dev/shm/mc11-build`, removed afterwards). No source was
  edited, and nothing was written into the shared worktree. `typing_extensions.py` was copied in,
  because Python 3.10 needs it.
- Official release 0.18.2 (commit `45b27bacd72d`, published 2026-12-21), downloaded from
  https://github.com/tigerbeetle/tigerbeetle/releases/tag/0.18.2 (`tigerbeetle-x86_64-linux.zip`,
  sha256 `96b2ae5a306d6df8972b8c28b701d5384573c049c30d2e6d77641b8e33634aca`, equal to the digest that
  GitHub publishes), and its client from PyPI (`tigerbeetle-0.18.2-py3-none-any.whl`, sha256
  `401d65e931313d80b1d99626eab6c0b10d161b5d28d9ba57db11dd099c6558cf`, equal to the digest that PyPI
  publishes). Both are kept in `release-0.18.2/`; the runs used the same files under
  `/dev/shm/mc11-release`.
- `aea893f` differs from 0.18.2 in one file, `src/lsm/manifest_level.zig`.

## 7. Development runs that do not count

They used older versions of the test (`run/dev1` to `run/dev8`):

| Run | Setup | Live session evicted | What was wrong |
|---|---|---|---|
| dev1 | fixed, 6 replicas | 0/1 | the client never got a reply; the timetable was wrong |
| dev2 | fixed, 6 replicas | 0/1 | first try of the new timetable |
| dev3 | observed, 6 replicas | 0/1 | the client could still hear T at the commit |
| dev4 | fixed, 6 replicas | 2/10 | nothing; older version of the test |
| dev5 | observed, 4 replicas | 2/3, 2 harness errors | REPL exit code 1 for "No accounts were found." was taken for an error |
| dev6 | observed, 4 replicas | 2/5, 5 harness errors; then 3/10 | the last lookup got no result in time |
| dev7 | observed, 4 replicas, Python application | 0/3, 3 harness errors; 0/0, 8 harness errors; 0/2, 6 harness errors; then 5/8 | the check of the primary read only its own connection and timed out; in the second run, random cluster IDs that this build refuses |
| dev8 | control, 4 replicas | 0/5, 1 harness error; then 0/4 | trials disturbed each other, see below |

"Harness error" means that the trial has no result, so it is in neither number.

In dev8 one replica stopped with "reached unreachable code", because two trials that ran at the same
time used the same port and cluster ID 0, so that it got messages of another cluster. That is a
mistake of the harness, not a finding. Since then every trial has its own loopback address, and the
test stops if it sees a client of another trial.
