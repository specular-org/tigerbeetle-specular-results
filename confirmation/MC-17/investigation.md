# MC-17 investigation (evidence only, no verdict)

Sections 1-4 were written before the reproduction, section 5 after it.

Source: `aea893f0298328321d57015d84717082358c2d2d` (shared worktree). All `file:line` are at this commit.

## 1. Code audit

### Cited code
- `src/vsr/replica.zig:11125-11240` `jump_view`. In `recovering_head`, every prepare, commit, exit_view,
  join_view, ping or pong with `view >= self.view`, from any replica, makes the replica send one `get_view`.
  The only destination is `self.primary_index(header.view)` (11206-11215), whoever sent the message.
- `src/vsr/replica.zig:6240-6253` `ignore_repair_message`. A backup drops `get_view` ("misdirected message
  (backup)"). It neither answers nor forwards it. During a view change it is dropped too (6257-6270).
- `src/vsr/replica.zig:3022-3044` `on_get_view`. Asserts `self.primary()`, answers with a `view` that carries
  the nonce of the request.

### How `recovering_head` is entered and left
- Entered only in `Replica.open` (883-896), if `log_view == view` and not `op_head_certain()` (7044-7098):
  the slot of the head, of `op_prepare_max`, or any slot after the head is faulty.
- Left only in `on_view_set_journal` (2998-3004), on a `view` message. `on_view` (2763-2778) accepts it if
  its view is newer, or its op is at `op_prepare_max`, or its nonce is the one of this replica.
- `view` is sent by a primary only: `on_get_view` (3035) and `primary_send_view` (9574-9591, nonce 0, after a
  view change).
- No repair in `recovering_head`: `repair_sync_timeout`, `journal_repair_timeout` and `get_view_message_timeout`
  do not tick (9971-9985). Only ping, grid repair and grid scrub do. A restart finds the same bad sector.

### Why it cannot vote
- `ignore_exit_view_message` (6816-6843) drops `exit_view` in `recovering_head`; the replica never sends one
  (`send_exit_view` 8823 asserts normal or view_change).
- `ignore_view_change_message` (6905-6912) drops `join_view`.
- `on_exit_view` needs `quorum_view_change` votes (2 of 3).

### Call chain, reachability
`tigerbeetle start` -> `Replica.open` -> `transition_to_recovering_head_from_recovering_status` ->
message bus -> `on_message` (1775) -> `jump_view` -> `get_view` to the primary only. All of it runs in a
normal restart of a replica whose write-ahead log has one bad sector at or after the head.

### Trigger scenario
Three replicas, R1 primary, R0 and R2 backups, all with the same log.
1. The newest prepare on the disk of R0 gets corrupt. R0 restarts: `recovering_head`.
2. The link R0-R1 is down. R0-R2 and R2-R1 work. R0 asks R1 only, so it stays in `recovering_head`.
3. R1 crashes. R2 sends `exit_view`, R0 drops it. One vote of two: no view change.

### Safeguards that could prevent or mask it (to be tested in phase 2)
- R0 leaves `recovering_head` in time if the link works. Test: same faults, link intact.
- The link heals after the crash. R1 is down, so nobody can answer.
- R1 comes back. It starts view 2 with R2, and R2 as the new primary answers R0. This ends the outage.
- `tigerbeetle recover` for a lost R1: `docs/operating/recovering.md` "requires the cluster to be healthy and
  capable of view-changing".

### Would it be safe for R2 to answer?
Not on its own. R0 may have acknowledged an op that only R0 and R1 have (that is a commit quorum). A `view` with
the older head of R2 would make R0 forget it. This is the bug fixed by `66ec3f7bc` / PR #828 and tested in
"Cluster: recovery: recovering_head, outdated View" (`src/vsr/replica_test.zig:251`). A fix must relay the
question to the primary, or let R0 vote with its uncertain slots marked (#1376).

## 2. Developer knowledge
- `src/vopr.zig:933-939`, on `core_missing_primary`: "Until we fix this issue, we special-case this scenario in
  VOPR and don't treat it as a liveness failure." and "TODO: make sure that .recovering_head replicas can
  transition to normal even without direct connection to the primary" (`48ffc3661` 2023-06-15 / PR #880;
  the TODO: `90883699e` 2023-11-02 / PR #1262). `cluster_recoverable` calls
  `unimplemented("repair requires reachable primary")` for it (875-876).
- `src/vopr.zig:961-988` `core_missing_quorum`: too many core replicas in `recovering_head` is logged as
  "no liveness, core replicas cannot view-change" and excused.
- Open issue tigerbeetle#1376 (2023-12-20, matklad) "Allow recovering head replicas to contribute to DVC":
  "We are a little less tolerant of storage faults if they cause a replica to enter into recovering head [...]
  This seems fixabe -- recovering head replicas can still contribute some nacks to DVC quorum". Comment
  2024-09-20: "Partially fixed by not getting replicas into recovering head in many cases!" Design in
  https://github.com/tigerbeetle/tigerbeetle/issues/1283#issuecomment-1864856466
- PR #933 review (matklad, 2023-06-28), against: "for `.recovering_head` after a crash this is a fair game ---
  the replica isn't considered fully started until it recovered its head".
- `6c002dfc9` (2023-03-08) "VSR: Fix recovering_head deadlock": R0 in `recovering_head` did not react to votes.
  The fix made `jump_view` send the request on `exit_view`, to the primary.
- Tests: `replica_test.zig:83` "2/3 can't commit when 1/2 is status=recovering_head" asserts that two replicas,
  one of them in `recovering_head`, do not commit. No test has a broken link to the primary.
- User docs: `docs/concepts/safety.md:82-84` "to remain available unless the data gets corrupted on every single
  replica"; `docs/operating/monitoring.md:35` "It will try and recover from the remainder of the cluster";
  `docs/internals/vsr.md:163-169` get_view goes "to the primary of a view".

## 3. Prior reports, novelty
Search: GitHub issues and PRs of tigerbeetle/tigerbeetle (open and closed; about 25 queries with the old and new
message names; the ones that hit the rate limit were repeated), `git log`/`blame`, source, docs, web.
- tigerbeetle#1376 (open): the replica cannot vote. Trigger there: storage faults.
- dotnwat/torx#30 (2026-09-29, another repository, cites #1376): two of three replicas in `recovering_head` after
  one bad WAL-header sector on EACH of two disks. Cluster down for good on 0.17.9. No network fault.
- vopr.zig TODO: the replica needs a direct link to the primary.
- Not found: any report where one replica is in `recovering_head`, only its link to the primary is broken, and the
  crash of the primary stops the cluster.
=> PARTIALLY KNOWN. Model-checking finding with a counterexample, so it goes to phase 2 anyway.

## 4. Counterexample (`spec/output/MC_hunt_time_pulse_link_live.bfs1.out`)
View 1, R1 primary. States 1-13: op 1 is prepared, replicated to 3/3 and committed. 14: the prepare of op 1 on the
disk of R0 gets corrupt. 15: R0 crashes. 16: R0 is up in `recovering_head`, slot 1 faulty. 17-18: the link R0-R1 is
cut in both directions. 19: R1 crashes. 20: the client sends a request. 21: R2 sends `exit_view`. 22: stuttering.

## 5. Reproduction (phase 2)
Test: `repro/test_bugMC-17_recovering_head_primary_link.py`. Output: `confirmation/MC-17/logs/run.txt`, full logs of all
replicas in `logs/run/`. Binary: `/mnt/run/tigerbeetle/tigerbeetle`, ReleaseSafe, git_commit
`aea893f0298328321d57015d84717082358c2d2d`, unmodified, not built for this finding.

- Final run, 13 clusters at a 40s window: stopped in 8 of 8 cases with all ingredients (3 torn writes, 5 bad sectors, one of
  them with 6 replicas), available in 5 of 5 controls. Exit status 0.
- `logs/earlier/`: runs with earlier versions of the script. Stopped 2 of 2 (torn, 10s window), 6 of 6 (bad sector). One
  more run (bad sector, 4 of 4) has no kept logs. An early dry run failed because the script picked the wrong log slot; it
  never reached the trigger and is not counted.
- Steps against the counterexample: 14-16 bad prepare, restart in `recovering_head`; 17-18 link cut; 19 crash of the primary;
  20 client request; 21 vote of R2; 22 nothing more happens. The test cuts the link before R0 restarts, not after. The two
  steps are independent: in the counterexample R0 gets no `view` in between either.
- Safeguards of section 1, measured: with the link intact R0 is normal before the crash (3 of 3 clusters). After the crash
  neither the healed link (4 of 4), nor a restart of the survivors (2 of 2), nor `tigerbeetle recover` for R1 (2 of 2)
  helps. The return of R1 with its data file ends the outage in 2.1-3.3s (6 of 6).
- While the link was still cut, the return of R1 also got R0 out of `recovering_head` (torn-3, sector-3): R2 became the
  primary of view 2, and R0 can reach R2.
- Liveness: during the 40s R2 misses the heartbeat 10-11 times and sends about 88 votes, up to the last second; R0 ignores
  each of them, asks R1 about 168 times and any other replica never. All replicas that should run are running.

### Can a crash alone cause the uncertain head?
Yes, in the first 1024 ops: `torn_prepares()` (`src/vsr/journal.zig:1359-1483`) does not truncate a torn prepare if the
redundant header is `reserved` (1449-1455), and that is what `format` writes to every slot. Numbers and limits:
`logs/torn-write/README.txt`. PR #2345, which wrote this code, names only one way to such a header, a slot found corrupt at an
earlier start (https://github.com/tigerbeetle/tigerbeetle/pull/2345#issuecomment-2375297161). This gap is a defect of its own;
here it is only a trigger. (A file name in the shared `repro/` folder suggests that another finding covers it. Not opened.)

### Prior reports, added later
- https://github.com/tigerbeetle/tigerbeetle/pull/2678 (2025-01-27): with a primary that is only partially connected, "The
  *actual* solution is implementing partial connectivity awareness, which would allow an indirectly reachable primary to send
  `commit` messages to backups." About normal replicas, not about `recovering_head`.
- PR #3946: not related.

### Notes for a fix (by reading, not tested)
- A backup that passes on `get_view` or `view` unmodified would lose its connection: `Header.peer_type()`
  (`src/vsr/message_header.zig:216-232`) names the author as the peer, and `Peer.transition` (`src/vsr.zig:114-118`) rejects a
  second replica on one connection. The send path also asserts that the sender is the author (`replica.zig`, `.view` and
  `.get_view` in `send_message_to_replica_base`).
- `tigerbeetle recover` waits until its own requests are committed (`src/vsr/replica_reformat.zig:3-7`), so it cannot work for
  any replica while the cluster is stopped.
