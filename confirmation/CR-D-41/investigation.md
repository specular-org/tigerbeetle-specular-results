# Investigation: two replicas, a data file recreated with `format`, a replica aborts

Status: DROPPED (code-review × known, cite: https://github.com/tigerbeetle/tigerbeetle/issues/3641)

Source revision: `aea893f0298328321d57015d84717082358c2d2d`, which is also upstream `main` on 2026-12-24.
The official 0.18.2 release differs from it only in `src/lsm/manifest_level.zig`.

## Step 1: code audit

**Cited code.** `src/vsr/replica.zig:11993`, `assert(op > op_head_min)`, in `JVQuorum.quorum_headers`. The comment above it
says "Never nack op_head_min (aka commit_max)".

**Call chain.** message bus -> `on_messages` (1682) -> `on_message` (1808) -> `on_join_view` (2629) -> `quorum_headers` (11993).
It runs in the primary of the new view as soon as it holds two `join_view` messages. Reached with the public command line only.

**How the state arises**

1. `format` writes a data file with view 0, log view 0 and op 0 (`src/vsr/superblock.zig:854`, `.view = options.view orelse 0`).
2. The nack quorum is `replica_count - quorum_replication + 1` (`src/vsr.zig:1246`). With two replicas that is 1, which
   `quorum_headers` also asserts (11901). `docs/internals/vsr.md:289` prints that 1 in bold.
3. In a view change the survivor's log is canonical, because its log view is higher. `op_head_min` is its commit number (11915).
4. The loop starts at `op = op_head_min`. The blank replica reports op 0, so `jv.header.op < op` (11937) counts one nack.
5. One nack is enough, `op == op_head_min`, and the assertion fails in the first iteration of the loop.

**Which process dies.** The primary of the next view, so it can be the new node or the survivor. Both were observed.

**Safeguards.** The assertion is the safeguard: it stops the cluster from truncating committed ops. There is no operator message on this
path. `vsr.fatal` (`src/vsr.zig:725`) exists for such messages and is not used here.

**Trigger condition found here.** The blank replica has to take part in a view change. If the survivor is never restarted and the new node
takes over the old address, the primary brings the new node up to date and nothing aborts. If the new node has a new address, the
survivor has to restart with a new `--addresses` list, and that restart causes the view change.

**`recover` is refused, not just impractical.** `src/tigerbeetle/cli.zig:826-828` rejects `--replica-count` of 1 or 2 regardless of the
health of the cluster, since release 0.16.43 (2025-05-30). `ReplicaReformat.init` asserts at least 3 replicas (`src/vsr/replica_reformat.zig:62`).

## Step 2: developer knowledge

**Issue tracker** (GitHub search, 22 queries over open and closed issues and pull requests, plus the full list of open pull requests; saved in `upstream/`)

- **#3641** "1 node crashed (terminated) out of 2 nodes TB cluster." Opened 2026-04-11, open, label `triaged`, no linked pull request.
  - Setup in the report: `tigerbeetle format --cluster=1 --replica-count=2 --replica=0 ...`.
  - Trigger in the report: "i terminated 1 of 2 instances with its volume(ebs volume) and now created new ec2 instance and trying to connect to TB cluster."
  - Symptom in the report: replica 0 logs `transition_to_view_change_status: view=1..2`, then `panic: reached unreachable code`, then SIGABRT.
    The reporter asks "how to resolve this issue".
  - Maintainer: could not reproduce by killing a node and letting it rejoin. After the reporter's clarification: "with a 2-replica TB
    cluster, the quroum size is 2, so if you _completely_ lose one of the replicas, the cluster can't make progress safely."
  - Nobody in the thread names `format` as the cause or identifies the assertion.
- #2767 (closed): `format` after losing a node can lose acknowledged operations. Different consequence. Fixed by #2996.
- #2996 (merged): adds `recover`. "currently the only way to bring a new replica into the cluster is by running `tigerbeetle format`";
  "this won't work for 2-replica clusters."
- #2714 (closed question): a maintainer calls `format` after a loss unsafe. "We do try to protect from operator errors of this sorts, but
  there's no guarantees there."

**Commits.** The assertion dates from 58ead15e4 (2023-03-27) and 21a862152 (2023-04-03). Neither message mentions a reformatted replica.
No upstream commit, issue or pull request refers to #3641.

**Docs.** `docs/operating/recovering.md:6-9` says `format` "must **not** be used for this purpose" because it "could cause the cluster to lose
committed data". It does not mention an abort, or that `recover` is unavailable with two replicas.

**Tests.** `src/vsr/replica_test.zig:329` and `:357` cover `recover` with three replicas. No test covers a lost data file with two replicas.

## Step 3: known status

The existing record for this finding named #3641 but called the match inferred, because the reporter never says how the new data file was
made. That gap was closed in three ways.

**1. No other command could have made the file.** `start` on a missing file panics with "Path does not exist.". `recover` did not exist before
0.16.43 and refuses two replicas since then. All three commands were run and behaved this way.

**2. Same log.** The quoted lines fit the stock releases 0.16.32 to 0.16.62: older ones have no `on_connect: connected to=` line at info
level, newer ones do not print `started with extra verification checks`. The steps of the report were replayed with the official
0.16.62 release. All 7 quoted process lines appear in the same order (2 of 2 runs):

    info(main): 0: Grid cache: 512MiB, LSM-tree manifests: 128MiB
    info(main): 0: cluster=1: listening on ...
    info(main): 0: started with extra verification checks
    info(message_bus): 0: on_connect: connected to=1
    info(replica): 0v: transition_to_view_change_status: view=1..2 status=vsr.replica.Status.view_change..vsr.replica.Status.view_change
    thread N panic: reached unreachable code
    Unable to dump stack trace: debug info stripped

Each run had one more line in between, from an asynchronous event: once the connection of the test's own client, once the clock.

The fifth line identifies the dying process as the new node. A blank replica 0 opens in `view_change` at view 1
(`replica.zig:888-890`). A surviving replica 0 opens in `normal` and logs `0n: ... status=.normal...view_change`, as the run with a lost primary shows.

**3. Same assertion.** The debug builds print the stack:

| Release | Assertion that fails, all in `quorum_headers` |
|---|---|
| 0.16.62 | `src/vsr/replica.zig:11701` |
| 0.16.78 | `src/vsr/replica.zig:11861` |
| 0.18.2, same code as this revision | `src/vsr/replica.zig:11993` |

All three lines read `assert(op > op_head_min);`.

**Runs.** Official release binaries, real processes, public command line only.

| Scenario | Releases | Replica aborted |
|---|---|---|
| Node lost, data file from `format`, survivor restarted | 0.16.62, 0.16.78, 0.18.2 | 8 of 8 |
| Same, but the survivor is never restarted | 0.16.78, 0.18.2 | 0 of 2 |
| Control: the node returns with its own data file | 0.16.62, 0.16.78, 0.18.2 | 0 of 3 |

In 2 of the 8 runs the script reached its time limit before it printed a summary. The abort is in the replica logs of both.
In the runs with 0.16.78 only two accounts had been created. The other runs had also committed 3 transfers.

**Is any part of the finding new?** No.

- Trigger and symptom are the ones in the report. The skill counts a report that describes the same trigger "even without naming the root
  cause", so the missing root cause does not make the finding new.
- That the survivor can be the one that dies is the same trigger and the same assertion with the other replica as next primary. It is not
  a separate trigger path.

**Classification: `KNOWN` (cite: https://github.com/tigerbeetle/tigerbeetle/issues/3641; fix-status: unfixed).**
The finding comes from code review and has no counterexample, so the pre-filter applies: drop before Phase 2, no `repro/` test.

**Corrections to the existing record**

- An earlier note says "The stack matches (0.16.78)". The report contains no stack, and its lines do not fit a stock 0.16.78 build.
- "`recover` needs a healthy cluster" understates it: with two replicas the command is always refused.

## Files

- `novelty/replay_3641.py`: replays the report. `novelty/logs/`: summaries. `novelty/logs/raw/`: logs of the replicas that died.
- `upstream/`: the downloaded issue, comments, timeline and search results.
- Binaries: `https://github.com/tigerbeetle/tigerbeetle/releases/download/<release>/tigerbeetle-x86_64-linux[-debug].zip`, checked
  against the digests that GitHub publishes for each release.
