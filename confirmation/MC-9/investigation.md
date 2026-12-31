# MC-9: investigation record (evidence only, no verdict)

Source: `confirmation/shared-worktree` at `aea893f0298328321d57015d84717082358c2d2d`, clean. Upstream
`main` had the same commit on 2026-12-24, so there is no newer fix. All `file:line` references are
relative to that tree.

## 1. Code audit

### The two marks of a reply slot

`ClientReplies` (`src/vsr/client_replies.zig`) has two bit sets per reply slot:

- `writing`: a write to the slot is in progress.
- `faulty`: the reply is not on this replica and must be fetched from another one. It "is cleared at
  the start of a write when the reply is still in RAM" (133-136). `write_reply` does that at 376-379.

So on every path except the one below, a slot whose current reply is being written is not faulty.

### The code that breaks this

1. `sync_superblock_update_start` (`src/vsr/replica.zig:10533`) resets the session table and clears all
   `faulty` bits (10556-10560). It does not wait for reply writes and does not cancel them. The step
   before it, `grid.cancel`, only waits for grid I/O. A normal checkpoint does wait for reply writes
   (`client_replies.checkpoint`), a state sync does not.
2. When the session table of the new checkpoint has been fetched, `client_sessions_open_callback`
   (968-1017) marks every entry with a body and an op in `sync_op_min..sync_op_max` as faulty
   (1005-1011). Line 999 says that writes may be in progress: `maybe(!self.client_replies.writing.empty())`.
   It does not look at which replies are being written.
3. If the table names the reply that is being written, the slot is now `faulty` and `writing` with the
   same reply. `read_reply_sync` (141-178) handles a write that does *not* match the table (166-174) and
   asserts `!faulty` for a write that matches: line 176.

### Who runs into the assertion

`read_reply_sync` has two callers (a third use, 194, is inside `read_reply`, after a caller got `null`):

- `on_get_reply` (3213-3262, call at 3241): another replica asks for the reply. `ignore_repair_message`
  accepts `get_reply` in every status and view, except from itself and on standbys. That is on
  purpose: "A recovering_head/syncing replica can still assist others with WAL/Reply-repair" (6177).
- `on_request_repeat_reply` (6685-6731, call at 6710): a client sends the request again. Reached on the
  primary and, since `1c9c60718` (2025-09-02), on backups through `ignore_request_message_backup`
  (6455-6476). A client sends each retry to the primary and to one random backup
  (`src/vsr/client.zig` 666-682 and 739-753).

Releases are built with `ReleaseSafe` (`src/scripts/release.zig:320`), so the assertion is active in
production. It ends the process with SIGABRT.

### Reachability

The table of the new checkpoint names the reply that the replica is writing when

- the replica has op X in its log and did not know that X is committed (it lost its connection, or was
  paused, right after it received the prepare),
- the client of X has sent nothing after X (an idle client, a client that ended, or a client that still
  waits for the reply to X), so the entry is unchanged two checkpoints later. The reply header is
  computed deterministically, so all replicas have the same checksum for it.
- the replica is connected again, learns the commit number, commits X, and starts to write the reply;
  then it gets a `view` message with a checkpoint that is two ahead, and starts a state sync
  (`on_view_set_checkpoint`, 2851-2911; one checkpoint ahead is enough if its own repair is stuck),
- the write takes longer than the sync needs for the superblock and the session table.

`sync_op_min` is the trigger of the replica's old checkpoint + 1, or 0. Everything that a replica
commits after its last checkpoint is therefore in the range that is marked.

### Things that can hide it

- The write ends before the session table is opened: no bad state.
- The write ends after that, or the replica's own repair gets the reply from another replica
  (`repair`, one request for the first faulty slot per round; `on_reply`, 2342-2389, clears the bit):
  the bad state ends. It only lasts for a limited time.
- No message asks for exactly this reply in that time.

These make the panic a matter of timing. None of them runs before a message that arrives in time.

### Comparison with the counterexample

`spec/output/MC_hunt_checkpoint_sync_reply_writes.bfs1.out`, violation of `ReplyWriteConsistent`, 70
states. The last steps are: `MCOnPrepare(2)` (state 67), `MCOnView(2)` (68: replica 2 starts to sync, the
checkpoint in the view message has the same reply for client c1 as its own table),
`MCSyncCancelDone(2)` (69: sessions reset, no reply marked), `MCOpenGrid(2)` (70: c1 has the same reply
again, c1 is marked faulty, the write of c1's reply is still in progress). The reproduction has the same
order: commit and start of the write, `on_view_set_checkpoint: sync started`,
`canceling_grid..updating_checkpoint`, `updating_checkpoint..idle`, table opened, slot marked.

## 2. What the developers know

- **Issue #1486** (VOPR crash 15814337035080855944, 2024-01-29, closed): panic of
  `assert(!client_replies.faulty.isSet(slot.index))` in `read_reply_sync`, called for a `request_reply`
  (now `get_reply`) message.
  https://github.com/tigerbeetle/tigerbeetle/issues/1486
- **Its fix, `4b64528e3` (PR #1489)**: "During state sync, we don't bother to "cancel" in-flight
  client_replies. This is OK: we mark entries as faulty during state sync, and in-flight outdated writes
  can't clobber that state. This means though that any in-flight write might not actually match the
  contents of client_sessions table, tripping an assert in `read_reply_sync`." The commit adds the
  branch for a write that does not match. It keeps the assertion for a write that matches, and it moves
  the marking of the slots into `client_sessions_open_callback`.
- Review of PR #1489: "we are missing a `ClientReplies.cancel()` to do likewise before we state sync."
  Answer: "On the closer reading, it seems that's actually intentionally concurrent [...] that logic
  requires accounting for a case of a wrong reply in `read_reply_sync` as well." The case of the right
  reply is not mentioned.
- **PR #2444, `72408055e`** (2024-11-04): the write in progress belongs to a *different client* after a
  sync. Same function, another check.
- **Issue #1511, PR #1515, `4db067f8d`** (2024-02-05): the same assertion through a race between a read
  and a write of the slot, without a sync.
- `0c84d1954` (2025-03-20) added `maybe(!self.client_replies.writing.empty())` at 999.
- Tests: `replica_test.zig` has tests for lag and sync and one for a corrupt reply. None has a reply
  write in progress during a sync, and none asserts this behavior. No `TODO` or "known issue" note
  describes it.
- The stock VOPR draws a random client for each request (`src/vopr.zig:1443-1460`), and its idle phases
  stop all clients at once. It is rare that one client is silent for two checkpoints.

Searches on the upstream tracker (issues and PRs, all states): client_replies, read_reply_sync,
ClientReplies, client_sessions_open_callback, on_request_repeat_reply, "client replies state sync",
"client sessions sync faulty", "reply write inflight sync", "get_reply assertion", "request_reply
crash", "faulty reply sync panic", "client_replies.zig unreachable", "repeat request backup reply",
"reply slot faulty writing", "state sync crash reply", and the panic, crash and sync reports since
August 2025. #3641, #3970 and #3946 were read and are unrelated. The full lists of open issues and open
PRs were also read. The earlier findings registry had no entry for these symbols.

## 3. Known status

`PARTIALLY KNOWN`. Known: a state sync leaves reply writes in progress, and `read_reply_sync` then
panics if the write does not match the synced session table (issue #1486, PR #2444). Both cases are
fixed. New: the panic if the synced table names exactly the reply that is being written. The assertion
for that case is still in the code. The finding has a real counterexample, so the pre-filter for known
code-review findings does not apply.

## 4. Runs

Programs: `repro/test_bugMC-9_sync_reply_write.zig` and `.sh`. Summaries:
`logs/final-1-default.log`, `logs/final-2-controls-long_log-sweep.log`. Logs of the single runs:
`final/logs/`. Stock VOPR: `logs/L0-vopr/`. All runs use the unmodified tree, built from outside.

| Batch | Level | Bad state seen | Panic at `client_replies.zig:176` |
|---|---|---|---|
| natural latencies, two replicas per site | 0 | 10/2000 | 3/2000, all through `replica.zig:3241` |
| natural latencies, replica and client in one site | 0 | 10/2000 | 0/2000 |
| stock VOPR, seeds 1001-1600, at most 45 s each (108 cut off) | 0 | not measured | 0/600 |
| one slow write (2 s), two replicas per site | 1 | 996/1000 | 192/1000, all through `replica.zig:3241` |
| one slow write (2 s), replica and client in one site | 1 | 1000/1000 | 2/1000, both through `replica.zig:6710` |
| the same two with the production log length, checkpoint interval and I/O limits | 1 | 100/100 each | 43/100 and 1/100 |
| control: write of 10, 100 or 200 ms, both scenarios | - | 0/600 | 0/600 |
| control: mark not set for a reply that is being written | - | | 0/1000 and 0/1000 |
| control: crash in the bad state, restart 1 s later | - | 996 + 1000 | all 1996 restarted replicas recovered |

- "Bad state" means that the program read `faulty` and "being written" for the same reply at the end of
  a simulated tick (10 ms). Three runs of the slow batch (seeds 263, 552, 865) panicked in the very tick
  in which the state arose, before the program could see it. The restart control has the same three
  panics for the same reason.
- ReleaseSafe merges the assertions of `read_reply_sync`. Every panicking seed was therefore run again
  with the Debug build. All 241 are the assertion at line 176.
- In the slow batches the bad state began 180-730 ms after the start of the write and lasted 70-440 ms.
  In all runs without a panic the replica's own repair ended it, while the write was still in progress.
- An earlier version of the program (4 replicas with 2 in the site, only the links between replicas cut)
  had 3/400 and 1/400 panics in `read_reply_sync` at level 0, one of them through `replica.zig:6710`:
  `logs/L0-natural-peer`, `logs/L0-natural-client` (seed 297).
- Not tested: a real cluster with real disks; whether both replicas of a site can crash in one sync (the
  simulator ends at the first panic, but both were in the bad state at once in Level 0 runs); the
  suggested change as a source change.
