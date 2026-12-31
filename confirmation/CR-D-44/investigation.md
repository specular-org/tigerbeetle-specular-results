# Investigation: unexpected header fields with a valid checksum

Source under test: HEAD `aea893f0298328321d57015d84717082358c2d2d` (`0.18.2-2-gaea893f02`, also
upstream `main` on 2026-12-24). `git diff --stat 0.18.2 HEAD` touches only
`src/lsm/manifest_level.zig`, so the official 0.18.2 binary runs exactly the cited code.

## Step 1: code audit

Receive path of a replica: kernel -> `MessageBuffer.advance_header` (header checksum, command is a
known enum value, size) -> `MessageBus.recv_buffer_advance` -> `recv_update_peer(header.peer_type())`
-> `Replica.on_messages` (cluster ID, suspend) -> `on_message` (`header.invalid()`, sync state,
`jump_view`) -> handler. A client uses the same buffer, then `Client.on_messages` -> `on_message`.

| Field | Site | What happens | Guard in front of it |
|---|---|---|---|
| command = reserved (0) | `src/vsr/message_header.zig:200` `.reserved => unreachable`, called at `src/message_bus.zig:853` | panic | none: 0 is a valid enum value, and `peer_type` runs before `invalid()` |
| command not in enum | `src/message_buffer.zig:141` `vsr.fatal(.unknown_vsr_command)` | log + exit status 7 | deliberate |
| request.client = 0 | `src/vsr/replica.zig:1676` assert | panic | `src/message_bus.zig` `.client_likely`: `if (client_id == 0) return false` -> connection dropped, unless an earlier message already typed the connection |
| replica >= node_count, sender known (ping, commit, ...) | `src/vsr/replica.zig:1777` assert | not reached | `src/message_bus.zig:734`: `if (replica_index >= bus.replicas_addresses.len) return false` -> connection dropped as `misdirected` |
| replica >= node_count, in a **prepare** | `src/vsr/replica.zig:1777` assert | panic | **none**: `peer_type()` is `.unknown` for prepares, so the line-734 guard is skipped; `Prepare.invalid_header()` does not check `replica`; `jump_view` returns early. Only the cluster ID check (`src/vsr/replica.zig:1645`) is left |
| pong_client.replica >= 6 | `src/vsr/client.zig:507` array index | panic in the client | none in the client; the sender must be a non-standby replica |
| ping release list | `src/vsr/replica.zig:12163`, `:12166`, called from `:1879` | panic | `invalid()` checks only release_count; the sender asserts the same list properties (`src/vsr/replica.zig:3600-3602`) |

### Who can produce each value (reachability)

- reserved: no release from 0.15.0 on sends it. Clients up to 0.14.x used a shorter frame
  (`version: u16`, then `command` at offset 110), so today's offset 114 reads 0.
- unknown: every command number in all 88 client releases (0.16.4..0.18.2) and 6 replica releases
  (0.17.8..0.18.2) in the support window is known to HEAD (`evidence/release_scan.txt`).
- client = 0: the only builder is `send_request_to_self` (`src/vsr/replica.zig:11504-11541`). It uses
  the in-memory loopback queue and never reaches the bus. When the primary loses its role, queued
  requests are dropped, not forwarded (`:12421-12436`). The AOF replay client sends its own non-zero
  ID, also for replayed pulses (`src/aof.zig:367`, `:417`; same in the eight releases checked between
  0.16.4 and 0.18.2).
- replica out of range, inside one cluster: not possible. A prepare carries the primary's index, which
  is below `replica_count`, and `Replica.open` refuses `replica_count > node_count`.
- replica out of range, from **another cluster with the same cluster ID**: possible. The primary sends
  prepares to every address in its list (`send_message_to_other_replicas_and_standbys`), and a
  replica connects to all later addresses (`tick_connect`). If one of them belongs to a cluster with
  fewer members than the primary's index requires, the prepare is out of range there.
  An index is at most 5 (`replicas_max = 6`), so a cluster with six or more members is not affected.
- pong_client: `ignore_ping_client` returns early on a standby, so the index is always < 6.
- release list: the sender verifies order and membership before sending; `src/multiversion.zig`
  refuses a new binary that does not include the running release (`RunningVersionNotIncluded`).

Trigger scenario constructed: two clusters formatted with `--cluster=0`; the larger one lists an
address where the smaller one listens. No scenario found for client 0, pong_client or release list.

## Step 2: developer knowledge

- PR #3206 (merged 2025-09-03), review thread on the replica index check in the bus:
  - https://github.com/tigerbeetle/tigerbeetle/pull/3206#discussion_r2316761234 "Imagine someone starts
    a new standby with replica_index=6. We want existing cluster to ignore it, rather than crash!"
  - https://github.com/tigerbeetle/tigerbeetle/pull/3206#discussion_r2316885686 "perhaps it _is_ better
    to ignore such messages, instead of crashing the replicas?"
  - https://github.com/tigerbeetle/tigerbeetle/pull/3206#discussion_r2316966278 "the fix is incomplete
    as we have an assert in `on_message`" -> the bus now drops the connection (commit 392764e75).
    That change covers only messages whose `peer_type()` is a replica. Prepares are not mentioned.
- Issue #316 (open, label bug) "Discard unknown command/operation": "must be safely discarded (and
  error-logged) — don't panic. This could happen due to a bad client version."
- PR #1850 (closed unmerged) "Fix panic when the replica receives a reserved command.", "occurs when a
  client < 0.15.3 connects to the cluster".
- Issue #2448 (closed): Go client 0.14.167 against server 0.16.11. Maintainer: "TigerBeetle assumes
  that the client is trusted, so, if they send something completely incomprehensible, the server errs
  on the side that it itself is buggy, and should shutdown."
- Issue #3775 (closed): "our fault model presently assumes that network is trusted ... so
  maliciously-crafted messages are not in scope."
- PR #3932 (closed unmerged, 2026-12-20) "vsr: reject unknown commands without crashing".
- PR #1039 and PR #2771 (merged) "vsr: explicitly crash on unknown commands".
- Docs, `docs/operating/deploying/README.md`: "`--cluster` specifies a globally unique 128 bit cluster
  ID. It is recommended to use a random number for a cluster id, cluster ID `0` is reserved for
  testing." and "the `--addresses` argument must be the same for all replicas and all clients".
  Every example in the docs, and `src/tigerbeetle/benchmark_driver.zig:126`, use `--cluster=0`.
- Docs, `docs/concepts/safety.md`: "humans will always make mistakes. TigerBeetle takes this into
  account and tries to protect from operator errors".
- Tests: `src/message_bus_fuzz.zig` only generates indices below its replica count.

## Step 3: known status

Searches on 2026-12-24: about 55 `gh search issues --include-prs` queries, `git log -S` on every cited
line, and the review comments of PR #3206. `gh search` does not cover review comments, so another
review thread could mention the same thing. No issue, PR or commit found that reports a prepare
reaching the replica index assertion, or the client-0, pong_client or release-list sites.

Status: PARTIALLY KNOWN.
- Known: reserved command, unknown command, and an out-of-range replica index in messages that identify
  their sender (fixed by PR #3206).
- New: an out-of-range replica index in a prepare.

An earlier version of this record said that nobody had discussed the replica index assertion and that
no real peer can send such a value. Both statements were wrong.

## Phase 2 result

### Confirmed: prepare from a larger cluster with the same cluster ID

Test `repro/test_bugCR-D-44_foreign_prepare_stops_replica.py`; output `evidence/foreign-prepare-run.log`,
details `evidence/foreign-prepare-result.json`, process logs `evidence/foreign-prepare-logs/`.
Level 0: official binaries, `format`, `start` and `repl` only.

- The replica of the single-replica cluster A stopped in 16/16 starts, 0.0 to 5.8 s after it was
  listening. All 8 starts with the debug binary end at `src/vsr/replica.zig:1777`.
- A's client got no answer afterwards. Without cluster B, A started again and still had its data.
- Controls, 40 s each: A with its own cluster ID kept running and dropped 60 connections because of the
  ID; with no writes to B, A kept running and dropped 71 connections as misdirected.
- Same result with a build of HEAD (2/2). With `evidence/foreign-prepare-fix.patch` A ran for 60 s and
  dropped 118 connections. Bus fuzzer (3 seeds) and 3 unit tests pass
  (`evidence/foreign-prepare-fix-checks.log`).
- Frame decoded by `tools/header_audit.py foreign`: prepare, replica 1, cluster 0, view 1, release
  0.18.2, valid checksum, receiver has 1 member.

### Related, not covered by the patch

If B's primary is replica 0, its prepares look like A's own. A then stopped in 2/3 starts at another
assertion, `src/vsr/replica.zig:6992` (`assert(self.backup())`), with and without the patch.

### Not confirmed: the other sites

`tools/header_audit.py`; output `evidence/header-audit-run.log`, `evidence/header-audit-result.json`,
process logs `evidence/header-audit-logs/` (renamed after the run).

- One cluster set up as documented, five scenarios (live, standby, upgrade 0.17.8 -> 0.18.2, swap,
  pause): 93,245 frames, 19 commands, none with a suspicious field, no replica stopped. 19,938 of
  the prepares came from client-0 requests, so that path was used, but no such request was on the wire.
- Client 0.14.167 stops a 0.18.2 replica at `src/vsr/message_header.zig:200`. Already reported.
- Synthetic frames stop the receiver at the client-0, pong_client and release-list sites. No real sender
  was found, so this is not a reproduction.
- Level 2 was not used for a reproduction. Level 3 was not needed.

Verdict: REPRODUCED for the replica index in a prepare.
