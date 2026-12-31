# Investigation record: message pool and message bus count a different number of connections

Source: `aea893f0298328321d57015d84717082358c2d2d` (2026-12-18). On 2026-12-24 this is also the tip of
`main` in the upstream repository. Paths are relative to the source checkout.

Phase 1 is evidence only. The attempts to reproduce the problem are recorded in Phase 2 below.

## Phase 1, step 1: code audit

### The two sizes

| Place | Connections | Formula |
|---|---|---|
| `src/message_pool.zig:91`, `messages_max_replica` | `members_count - 1 + pipeline_limit` | the pool reserves 1 receive buffer and `connection_send_queue_max_replica` (4) queued sends for each |
| `src/message_bus.zig:113-118`, `MessageBus.init` | `configuration.len - 1 + clients_limit + 1` | "extra connection for explicit shutdown on overflow" |

`src/tigerbeetle/main.zig:421` sets `clients_limit = pipeline_prepare_queue_max + pipeline_requests_limit`,
which is the `pipeline_limit` of the pool. So the bus has exactly one connection more than the pool counts,
and the pool is 5 messages short.

The comment above the pool's formula states the purpose: "There must be enough messages to ensure that the
replica can always progress, to avoid deadlock." (`src/message_pool.zig:51-53`)

### What happens when the pool is empty

`get_message_base` does `pool.free_list.pop().?` (`src/message_pool.zig:263`). There is no error path: with an
empty list this panics, also in ReleaseSafe, which is how releases are built. The process ends.

### Can the extra connection stay in use?

Yes. `accept_callback` (`src/message_bus.zig:401-421`) drops the connection that fills the last slot only if
all other replicas are `.connected` at that moment. The comment assumes that the connection is then "either a
client connection past the limit, or a duplicate connection from a replica". If another replica is not
connected yet, the client keeps the slot. Nothing checks this again when that replica connects later.

### Call chain of the panic that was observed

1. A peer sends `get_prepare`. `recv_callback` → `recv_buffer_consume` (`src/message_bus.zig:713`, `877`) takes
   one message out of the pool for the message that is handled.
2. `Replica.on_messages` → `on_message` → `on_get_prepare` (`src/vsr/replica.zig:1682`, `1811`, `3056-3118`).
3. `Journal.read_prepare_with_op_and_checksum` (`src/vsr/journal.zig:756`) calls `get_message(.prepare)` at line
   772. The limit for reads on behalf of peers is only checked later, at line 797, so this message is needed
   even if the read is then refused.
4. `get_message_base` finds an empty list and panics.

Any other `get_message` fails too when the pool is empty. In 2 of the 19 panics of the final runs the peer had
only sent a routine `ping`: `on_ping` → `send_header_to_replica` (`src/vsr/replica.zig:9157`) needs a message for
the reply.

### Can all budgets be in use at the same time?

Not all of them, and that decides who is affected. Some lines of the pool's formula cannot be in use when the
rest is: 2 WAL reads are reserved for commits, and the loopback and `sync_view` messages are not used by a new
primary in view change. These 4 messages cover a part of the 5 missing ones. A replica with more than 2
members has a further reserve, because it only needs a quorum of `join_view` messages, while the pool has one
for each member (up to 6).

Peak need = 6 WAL reads for peers + WAL writes + 1 reply read + 2 reply writes + 4 block reads + pipeline + 1
prepare that is committed + `join_view` messages + 5 per connection + the message that is handled + the message
that is allocated. With the production constants and the default `--limit-pipeline-requests` of 24:

| Replicas | Pool | Need with a quorum of `join_view` | Need with a `join_view` of every replica |
|---:|---:|---:|---:|
| 2 | 251 | **252** | **252** |
| 3 | 257 | 257 | **258** |
| 4 | 263 | 263 | **264** |
| 5 | 269 | 268 | **270** |
| 6 | 275 | 274 | **276** |

With `--limit-pipeline-requests=0` every number is 144 lower; the differences are the same. With the project's
`test_min` configuration and 2 replicas the pool has 48 messages and the peak need is 49.

A new primary ignores further `join_view` messages once it has a conclusive quorum
(`src/vsr/replica.zig:6923`). It only keeps more than a quorum if the first ones were not conclusive because of
damaged log entries (`.awaiting_repair`, `src/vsr/replica.zig:12001`). So by this analysis:

- 1 replica: not affected, there are no peers to serve.
- 2 replicas: affected.
- 3 and 4 replicas: the pool is used up exactly. One more message is needed, such as one more `join_view`.
- 5 and 6 replicas: one message is left over. Two more are needed.

Only the case with 2 replicas was run. The recommended size is 6 (`docs/operating/cluster.md`).

### Trigger scenario

Two replicas, V and P, and `clients_limit + 1` clients.

1. V starts before P. All clients connect to V, so that the client above the limit keeps the extra connection.
   P starts, connects, and is the primary.
2. The clients read slowly. V has 4 replies queued for each.
3. V's disk is slow. V's WAL writes, reply writes, reply read and commit are all in progress, and V keeps the
   following prepares in memory.
4. P crashes and restarts, and some sectors of its disk are unreadable. V becomes the new primary and stays in
   view change until its commit ends. It holds two `join_view` messages.
5. P asks V for the prepares and blocks that it lost. V reads them from its slow disk.
6. P reads slowly as well. V queues 4 messages for P. The next request of P needs two messages, and one is left.

### Safeguards that were found

| Safeguard | Effect |
|---|---|
| The bus drops the last connection if all replicas are connected (`src/message_bus.zig:411`) | Works in that case only, see above |
| A full send queue drops the message (`src/message_bus.zig:935`) | The message was allocated before, so this does not lower the peak |
| Limits for reads on behalf of peers (`src/vsr/journal.zig:797`, `grid_reads`) | The first is checked after the allocation; both are part of the pool's budget |
| Budget lines that cannot be in use at the same time | Cover 4 of the 5 missing messages with 2 replicas, 5 with 3 or 4, and 6 with 5 or 6 |
| TCP keepalive and user timeout (`src/constants.zig:463-479`: 5 s + 3 x 4 s) | Close a connection that makes no progress after 17 s; the schedule needs 4 to 7 s |
| A supervisor that restarts the process (`docs/operating/deploying/README.md:43`) | Outside of TigerBeetle, and acts after the crash. The systemd recipe in `docs/operating/deploying/systemd.md` has no `Restart=` |

## Phase 1, step 2: what the developers know

- **History.** Pool and bus used the same count until commit `9720e47bc` (2026-06-01, PR
  [#3748](https://github.com/tigerbeetle/tigerbeetle/pull/3748)), which added the extra connection. Its message
  says: "Keeps a spare connection which is used to promplty close connections from clients that are past the
  `clients_limit`." The commit does not touch `src/message_pool.zig`. Neither its description nor its review
  comments mention the size of the pool.
- **Earlier practice.** PRs #1880 and #1895 changed the pool and the bus together.
- **Attitude towards a wrong size.** PR [#72](https://github.com/tigerbeetle/tigerbeetle/pull/72) (2022)
  introduced the static count and prefers a crash over a deadlock if the count is wrong. Issue
  [#693](https://github.com/tigerbeetle/tigerbeetle/issues/693) (open) says about limits in general: "if the
  limit was set a little too low, we might not find out."
- **Tests.** The simulator uses the `.testing` variant of the pool (PR #3304), which has no budget for
  connections at all, and a simulated network instead of `MessageBus`. It cannot find this. No test in the
  repository compares the two numbers.
- **Comments and docs.** No TODO, FIXME or document mentions the difference. Nothing says that the extra
  connection is meant to use messages reserved for something else.
- **Fault model.** `docs/concepts/safety.md:64-89` expects each of the faults used here: disks that "silently
  return corrupt data" or "just suddenly become extremely slow", and says that the cluster is "to remain
  available unless the data gets corrupted on every single replica". A point against: the project's own
  simulator does not damage table blocks if there are only 2 replicas (`src/testing/storage.zig:24`,
  `src/vopr.zig:494`). The reason it gives is that the leading replica "may have the only copy of a block in the
  cluster". That is not the case here: V has a good copy of every block and prepare that P lost.
- **Affected releases.** 0.17.5 (2026-06-01) has the same count on both sides. All releases that contain
  `9720e47bc` have the mismatch: 0.17.6 (2026-06-08) up to 0.18.2 (2026-12-21, the latest). Checked with `git tag
  --contains` and in the sources of 0.17.6 and 0.18.2.

## Phase 1, step 3: known status

**NEW.** No report of this defect or of a part of it was found. Searched on 2026-12-24:

- Issues and pull requests in any state, 24 queries: `message pool`, `MessagePool`, `messages_max`,
  `connections_max`, `connection_send_queue_max_replica`, `extra connection message_bus`, `out of messages`,
  `message_pool null unwrap panic`, `clients_limit`, `limit-pipeline-requests crash`, `attempt to use null value
  replica`, `message_bus connections limit crash`, `get_message_base`, `free_list.pop`, `message pool exhausted`,
  `ran out of messages`, `message pool deadlock`, `message pool size connections`, `on_get_prepare panic`,
  `read_prepare_with_op_and_checksum panic`, `recv_buffer message pool`, `send_queue message pool`, `crash view
  change message pool`, `extra connection for explicit shutdown on overflow`.
- PR #3748 with its description, reviews and comments; the titles of all open pull requests and of the open
  issues about memory, pools, connections and crashes.
- `git log` and `git blame` of both files, and the three upstream commits to `src/message_pool.zig` since
  2026-06-01. None changes the count.
- A public third-party audit of the project
  ([Swival, finding 010](https://github.com/Swival/security-audits/blob/main/tigerbeetle/010-idle-accepted-sockets-exhaust-all-connection-slots.md))
  is about idle sockets that use up all connection slots, not about messages.

Limit of the search: GitHub's search covers titles, descriptions and comments, not private reports.

## Phase 2: attempts to reproduce it

Machine: x86-64 Linux, 64 cores, 376 GB of memory. Nothing in the source tree was changed at any level.

### Level 0, public API only: the uncounted connection stays, no panic (0 of 3)

`level0/l0.py` starts three replicas with an unmodified release build of the same commit (`aea893f02`,
ReleaseSafe) with `--development --experimental --limit-pipeline-requests=0`, over real TCP. It opens
`clients_limit + 1` = 9 plain connections to replica 0 and counts the sockets that the process holds.

- `late`: replica 2 starts after the 9 connections. In 3 of 3 runs replica 0 keeps all of them, also after replica
  2 has joined. It then uses 11 connections, and its pool counts 10 (`level0/run-late-*.txt`).
- `control`: all replicas are up first. In 2 of 2 runs replica 0 closes the 9th connection
  (`level0/run-control-*.txt`).

The connections are idle, so this shows that the uncounted connection stays, not that the pool runs empty. For that
the disk of one machine and the network have to be slow in a particular order, which the command line does not
offer. Hence level 1.

Six of these runs at the same time timed out because they overloaded the disk of the test machine. They were
repeated one or two at a time and are not counted.

### Level 1, controlled timing: the replica panics (19 of 20 in the final runs)

`repro/test_bugCR-D-50_message_pool_exhaustion.zig` runs the project's own `Replica`, `MessageBus`, `MessagePool`,
`Client`, state machine and simulated `Storage` in one process, on a simulated TCP layer. The pool is created with
the same call as in `src/tigerbeetle/main.zig:325-330`. The test controls only the outside world: how long disk and
network operations take, when clients send requests, one crash with restart, and which sectors go bad. It injects
no replica state and sends no message of its own.

| Configuration | `bug` | `no-extra-client` | `bigger-pool` |
|---|---|---|---|
| `default_production` with the defaults of `tigerbeetle start`, except `--cache-grid=32MiB`; pool 251 | **9 of 10 panic**, 1 not reached | 0 of 10 panic: 8 with a peak of 247/251, 2 not reached | 0 of 10 panic: 9 with a peak of **252**/256, 1 not reached |
| `test_min` with `--limit-pipeline-requests=0`; pool 48 | **10 of 10 panic** | 0 of 10 panic, peak 43 or 44 of 48 | 0 of 10 panic, peak **49**/53 |

"Not reached" means that the schedule stopped before the critical moment, because P never asked for enough blocks
at once. These runs are counted in the totals.

- Seeds 201 to 210. No version of the schedule had run with them before. Summaries: `level1/*.txt`, full output:
  `level1/default_production/`, `level1/test_min/`.
- All 19 panics are `attempt to use null value` at `src/message_pool.zig:263`. The breakdown of the messages is the
  same in all runs of a configuration, and equal to the one computed in phase 1.
- The peak in `bigger-pool` is exactly one more than the shipped pool has, as computed.
- `bigger-pool` is what the pool would be with the suggested fix. After the slowness ends, every client gets 3 more
  replies. With the production configuration that takes at most 1.8 s. With `test_min` it takes up to 90 s in one
  run; both replicas are in normal operation and commit steadily all that time, so this is probably because 5
  clients compete for 4 pipeline slots without a queue.
- The slowness lasts 5.7 to 6.7 s with the production configuration, and 4.0 to 5.5 s with `test_min`.
- Damage in the production configuration: 2 prepares and 37 to 62 table blocks (one in 16) on P, and 24 prepares on
  V. V repairs those from P, and rewriting the bad sectors keeps its WAL writes busy.

Earlier versions of the schedule reached the panic less often. All runs that did not panic had stopped before all
of V's block reads were busy, except for one that peaked at 47/48.

| Batch | Panics | Logs |
|---|---|---|
| Production constants, `--limit-pipeline-requests=0`, seeds 1-10 | 4 of 10 | `level1-earlier-schedule/default_production.txt` |
| The same after a first correction, seeds 101-110 | 2 of 10 | `level1-earlier-schedule/seeds-101-110/` |
| `test_min`, seeds 1-10 | 9 of 10 | `level1-earlier-schedule/test_min.txt` |

Seeds 1 to 5 were also used to choose the settings (`build/try*`). They are not part of any count above, other than
the first and the last batch of this table.

### Levels 2 and 3: not needed

Level 1 triggered the panic, so no state was injected and no source was changed.

### What the test does not show

- The network and the disk are simulated. On a real machine the socket buffer of the kernel has to fill up first (up
  to 4 MiB per connection, `src/constants.zig:449`), so more replies must be waiting for each slow peer.
- Many conditions have to come together: a client above the limit that connected early, all clients and the other
  replica slow to read, a slow disk, a restart of the primary, and bad sectors that only the slow replica can repair.
- Only clusters with 2 replicas were run. The recommended size is 6.
- The restart of V after the panic was not run. There is no evidence of data loss, and none is claimed.
