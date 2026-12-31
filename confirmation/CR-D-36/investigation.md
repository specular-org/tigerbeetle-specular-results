# CR-D-36: clients in every connection slot lock out a returning replica

Source revision: `aea893f0298328321d57015d84717082358c2d2d` (2026-12-18). This is also the head of upstream `main` when checked on 2026-12-24, and `src/message_bus.zig` and `src/vsr/client.zig` are byte-identical there. All `file:line` references are to this revision.

## 1. Code audit

### The cited code

- **Slots.** A replica has `(replicas - 1) + clients_limit + 1` connection slots (`src/message_bus.zig:113-118`). `clients_limit` is 8 + `limit_pipeline_requests` (`src/tigerbeetle/main.zig:421`), which defaults to 24 in production (`src/tigerbeetle/cli.zig:474-476`). A default three-replica cluster therefore has 35 slots per replica. The flag that changes this is experimental and undocumented (`src/tigerbeetle/cli.zig:71-77`).
- **Who connects to whom.** Each replica connects to the replicas after it in the configuration and accepts connections from the replicas before it (`src/message_bus.zig:330-342`). Its outbound slots are retaken on every tick. Only *inbound* connections, from lower-numbered replicas, can be locked out.
- **Making room.** When no slot is free and a lower-numbered replica is missing, `tick_accept` calls `reclaim_connection` on every 10 ms tick (`src/message_bus.zig:345-373`). The comment on `reclaim_connection` (`:453-457`) promises to drop, in this order: an unknown peer past its time limit, "Any client peer", "Any unknown peer". The switch (`:467-478`) handles `.unknown` and `.client`. Everything else, including `.client_likely`, falls into `else => {}` (`:477`). If all inbound slots hold `client_likely` connections, the function returns without dropping anything.
- **How a client is classified.** A request makes a connection `client_likely`, because replicas forward requests too. Only `ping_client` makes it `client` (`src/vsr/message_header.zig:198-214`, `src/vsr.zig:92-127`).
- **When clients ping.** Every 30 s (`src/vsr/client.zig:175-179`), plus once in `register()` "so they can identify this peer" (`src/vsr/client.zig:326-328`).
- **Why the ping in `register()` never arrives.** `tb_client_init` calls `register()` before the IO thread exists and before the first tick, which is what opens the connections (`src/clients/c/tb_client/context.zig:392-399`, `:441-466`). `send_message_to_replica` drops a message when there is no connection (`src/message_bus.zig:902-915`). The register request is lost in the same way, but it has a retry timer. The ping is not sent again for 30 s. The REPL, the benchmark and AOF recovery use the same order.

### Call chain

`tb_client_init` / `tb_client_submit` (application) → client connects to every replica → `accept_callback` → `recv_update_peer` stores `client_likely` → all slots taken → the restarted replica's TCP connect succeeds in the kernel but waits in the accept queue → `tick` → `tick_accept` → `reclaim_connection` → `else => {}`.

Everything on this path is normal operation of released components with default flags.

### Conditions

1. At least 34 clients on a default three-replica cluster while one lower-numbered replica is missing. By the slot formula it takes one more client for each additional missing replica. The documented session limit is 64 (`docs/reference/sessions.md:38-41`).
2. The clients that hold the slots have sent requests but have not pinged since they last connected.
3. The missing replica has a lower number than the replica it needs to reach.

Condition 2 also applies to clients that were identified long ago. Once a replica goes missing, each identified client is dropped once, reconnects without a ping, and comes back as `client_likely`.

### Safeguards looked at

| Safeguard | Does it help? |
|---|---|
| Unknown peers are dropped, oldest first, after 45 s at the latest (`src/constants.zig:741-747`) | No. Clients with a request in flight are not `unknown`. |
| Identified clients are dropped | Only after their next periodic ping. This is what ends the lockout. |
| Spare slot that closes surplus connections (`src/message_bus.zig:401-418`) | No. It applies only when *all* replicas are connected. |
| The locked-out replica retries | No. Its TCP connection is established, so it has nothing to retry. |
| Another path between the two replicas | None. There is one connection per pair, and only the lower-numbered replica opens it. |

## 2. What the developers know

**Pull request #3748** (merged 2026-06-02, first release 0.17.6), <https://github.com/tigerbeetle/tigerbeetle/pull/3748>, added the reclaim on the accept path:

> in the absence of this logic, we could have clients race to connect to a replica before the replicas that precede in the configuration do, causing those replicas to be locked out.

A maintainer described the test they had in mind (comment of 2026-06-01T21:30:37Z). I found no such test in the tree, and the Vortex driver still creates a single client (`src/testing/vortex/zig_driver.zig:46`):

> 1. Create a 3-replica cluster (R0, R1, R2) 2. Start R2 3. Start multiple clients, they will take up all connection slots on R2 4. Start R0 and R1 5. The connection reclamation logic should kick in, allowing R0 and R1 to connect to R2

So letting the replicas in promptly is the intended behaviour, and the clients in that test are ordinary clients.

**Pull request #3769** (merged 2026-06-01, first release 0.17.6), <https://github.com/tigerbeetle/tigerbeetle/pull/3769>, added the ping in `register()`:

> Currently, we only send the `ping_client` message every _30 seconds_, which means the client connection is identified as `client_likely` at replicas up till then.

**History of the gap.** Until commit `18356a84ec` (#3245, 2025-09-08, first release 0.16.58), a connection that had sent a request was stored as `.client`, so the reclaim logic (then only on the connect path) covered it. That commit stored `client_likely` on the connection without updating the reclaim logic. Commit `9720e47bc4` (#3748) rewrote the logic with `else => {}`.

**Intent.** No commit, comment, document or review says that skipping `client_likely` is deliberate. The review of #3748 did discuss how aggressively dropped clients reconnect, which matters for the fix (section 5).

**Tests.** `src/message_bus_fuzz.zig` runs more clients than the limit, but pings are a large share of its messages and it only checks that messages are delivered eventually, so it passes with the defect. No other test mentions `reclaim_connection` or `client_likely`.

## 3. Prior reports and novelty

Searched on 2026-12-24 with `gh` (raw results in `search/`): 21 issue and pull request queries by symbol and by symptom, the lists of open issues and open pull requests, recent commits to both files, the discussions of #3748, #3769, #3245, #3206 and #3373, and issues #3641, #3114, #3178, #1716, #3605, #3035 and #206. The audit report linked from #3748 (Swival 010) covers idle sockets that never send anything, which are `unknown`.

Also searched: two GitHub-wide issue searches, one GitHub-wide code search, and the file list of the Specular case-study repository. They showed no report besides the upstream pull requests above.

Limit: the maintainers' private channels cannot be searched.

**PARTIALLY KNOWN.**

- *Known:* clients that take every slot can lock out a preceding replica (#3748, fixed there for `unknown` and identified `client` connections); clients stay `client_likely` until they ping (#3769).
- *New:* the merged reclaim logic skips `client_likely`, so the lockout still happens; the ping from #3769 is always dropped in `register()`; clients that were already identified are affected too.

It is not `KNOWN`: the comment on #3748 plans a test of the fix and does not report that the fix fails. No report says that the lockout still occurs after #3748.

## 4. Reproduction

Level 0 (public API only) triggered it, so higher levels were not needed. `repro/test_bugCR-D-36_replica_lockout.py` starts the unmodified server binary and uses the public C client library. It only decides when processes start and stop.

| Batch on the unmodified server | Locked out for 5 s or longer | Output |
|---|---|---|
| Final batch: clients started together 13/13, clients started over 30 s 0/3 | 13/16 | `evidence/affected-server.txt` |
| Same scenarios, previous version of the test | 14/14 | `evidence/earlier-batches/final-affected.txt` |
| First full batch | 10/10 | `evidence/earlier-batches/affected.txt` |
| Long-running clients | 6/6 | `evidence/earlier-batches/restart-affected.txt` |
| Repeat of `rejoin` | 3/3 | `evidence/earlier-batches/side-affected.txt` |
| Exactly 34 clients | 2/3 | `evidence/earlier-batches/threshold.txt` |

Controls with 33 clients: 0/5 (`evidence/control-33-clients.txt`), 0/5 (`earlier-batches/final-control.txt`) and 0/3 (`earlier-batches/threshold.txt`).

Checks that this is the claimed mechanism, in the final batch:

- Between the replica's TCP connect and the next client ping, the replica without a free slot dropped no connection in any of the 16 trials (`evidence/reclaims-per-trial.txt`).
- After that ping it dropped 6 or 7 `client` connections in every trial with clients started together, and then accepted the replica. In the `returning` and `bringup` trials, where the accept queue was sampled during the lockout, 7 connections were waiting in it.
- Its event loop was running all the time: in the `returning` trials it retried its connection to the stopped replica 46 or 47 times during the lockout.

Two early attempts are not counted. The first was cut off by my own time limit; its replica logs show a 14.6 s lockout. In the second, a busy disk made replicas too slow to start. The data files were then moved to tmpfs.

## 5. Fix experiments

All variants were built from clean exports in a scratch directory. The shared source checkout was not changed.

| Variant | Locked out | Note |
|---|---|---|
| Server drops the *oldest* `client_likely` (`evidence/patches/recommended_oldest_client_likely.patch`) | 0/16 in the final batch, 0/31 before | Replica accepted 0.90-1.02 s after connecting, as in the control |
| Server drops the *first* `client_likely` in the table (`variant_first_client_likely.patch`) | 0/17 | Replica needed up to 4.1 s, because its own new connection can be dropped again |
| Client's first ping is delivered (`variant_client_ping_delivered.patch`), server unmodified | 3/3 | Each identified client is dropped once and returns without a ping |

The last row shows that the root cause is the switch in `reclaim_connection`. The lost ping only contributes.

**Cost of the recommended fix.** While a replica is down and clients outnumber the slots, the server keeps dropping one client connection every other tick, about 47 per second. In the final batch about 1% of requests took longer than 200 ms (0.6 s at most), compared with 0.1% on the unmodified server. In return all 40 clients were served, instead of 35. The 99th percentile varied between 133 and 598 ms across batches, compared with 32 to 47 ms.

**Project fuzzer.** `fuzz message_bus SEED` passes for seeds 1 to 150 with and without the fix. A build with a log line in the new branch shows that it ran in 35 of the 150 seeds (`evidence/fuzz-summary.txt`).

## 6. Corrections to the finding as reported

- The root cause is the skipped `client_likely` state. Delivering the client's first ping is not enough.
- It is not limited to new clients.
- The long lockout needs clients that started at about the same time. With starts spread over 30 s, any client's ping frees a slot and the lockout lasted 0.9 to 3.9 s.
- The cluster is unavailable only if the returning replica is needed for a quorum. Otherwise the cluster keeps running with reduced redundancy.
- Only lower-numbered replicas can be locked out.

## 7. Builds

Built with Zig 0.16.0, `-Drelease`, by `evidence/build.sh`. Hashes are in `evidence/binaries.sha256`. `src/` of the unmodified build is identical to the source revision. The scratch copy of `build.zig` has one extra step that builds the C client library for one platform only (`evidence/patches/build_native_client_library_only.patch`).
