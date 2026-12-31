# Investigation record: CR-D-39 (evidence only, no verdict)

Pinned revision: `aea893f0298328321d57015d84717082358c2d2d` (2026-12-18). `git ls-remote` on 2026-12-24 shows the
same commit as upstream `main`, so nothing newer exists to compare against.

## 1. Code audit

### What the simulator does with a stuck cluster
- `src/vopr.zig:347-359`: after the liveness phase, if `simulator.pending()` still gives a reason, `main` calls
  `cluster_recoverable()`. Only a `true` result leads to `fatal(.liveness, ...)` (exit status 128,
  `src/testing/cluster.zig:51`). Otherwise `main` falls through to `log.info("PASSED ...")` (`src/vopr.zig:380`) and exits 0.
- `src/vopr.zig:874-892` `cluster_recoverable()`: chain of excuses, first match wins: missing primary, missing quorum,
  missing prepare, missing blocks, **missing reply**, evicted reformat client. If one matches, the stall is attributed to injected faults.
- `src/vopr.zig:1286-1311` `core_missing_reply()`: for every reply in `state_checker.client_replies`, look for a slot in the
  `client_replies` zone of a core replica with the same `header.checksum`. The first reply without a match is "lost".

### Where the expected replies come from
- `src/testing/cluster/state_checker.zig:110-141` `on_message()`: records the header of a reply when a replica sends it.
  An entry is only replaced by a reply with a higher op, so the **first** transmitted copy of each op is the one kept.
- `src/testing/cluster.zig` `on_replica_event(.message_sent)` feeds it; the message is the one actually sent, i.e. after any view rewrite.

### Two kinds of reply that are reported lost although nothing is lost
1. **Header-only replies.** `src/vsr/client_replies.zig:6-8`: stored in the zone only "when the body is non-empty";
   `write_reply` asserts `size != @sizeOf(Header)` (`:343`); `client_table_entry_update` calls `remove_reply` instead
   (`src/vsr/replica.zig:5836-5840`). The header lives in the `client_sessions` trailer, so the reply is intact and can be resent
   (`on_request_repeat_reply`, `src/vsr/replica.zig:6700`). `core_missing_reply` has no size check.
   Producers: every `noop` (`src/vsr/replica.zig:5489`, body 0) sent by a reformatting replica (`src/vsr/replica_reformat.zig`),
   and requests whose result is empty (testing `echo` of an empty body; accounting operations with no results).
   A reformat client ends on a `noop` and sends nothing afterwards, so its entry stays until the session is evicted.
2. **Replies first sent after a view change.** `send_reply_message_to_client` (`src/vsr/replica.zig:9006-9046`) sends a copy with
   `view = log_view_durable()` and a recomputed checksum when the durable log view is newer than the view the op was prepared in.
   The zone holds the original (`execute_op`, `src/vsr/replica.zig:5522-5540`). Checksums differ, the reply is the same.
   `Header.Reply.context` exists for exactly this: "remains stable if reply is retransmitted in a newer view"
   (`src/vsr/message_header.zig:978-983`).

   Correction to the finding's wording: a copy that is only *re*sent in a later view does not matter, because `on_message` ignores an op it
   already has. The copy has to be the first one sent for that op.

### Reachability
`zig build vopr` -> `main` -> `pending()` -> `cluster_recoverable()` -> `core_missing_reply()`. Reached in every default (non-lite,
non-performance) run that does not converge. No caller filters the result.

### Safeguards noticed (to be tested, not assumed)
- Excuses earlier in the chain can legitimately explain the same stall. A stall with a false reply excuse is harmful only if no other excuse applies.
- `core_missing_blocks` panics when a "missing" block is present in the core, so stalls on blocks are caught before the reply rule.
- `core_reformat_evicted` comes after the reply rule and can also explain a stall.
- A liveness bug is still caught on the seeds where no false excuse applies. The defect lowers sensitivity; it does not disable the check everywhere.

### Trigger scenario
1. Replica code under test has a liveness bug (the simulator's purpose is to find these).
2. During the run one client's latest reply is header-only, or was first sent after a view change.
3. The bug stalls the cluster; `pending()` is non-null at the end.
4. `core_missing_reply()` returns that reply, `cluster_recoverable()` returns false, the run prints PASSED and exits 0.

## 2. Developer knowledge
- `3dd09e6a8` (2025-02-03, PR #2677) added the rule: "Needed now that we are injecting corruption into the replies zone". Example: the
  reply was corrupted on the only core replica that had it. Intent: excuse only real loss. That version compared against
  `client_sessions` of the replicas, which hold the original header (no view rewrite), but it had no size check either.
- `5de082c22` (2025-04-01, PR #2866) "vopr: fix false positive": switched to replies seen by the state checker, "we verify state against anything
  that was externalized". This introduced the comparison with the rewritten copy.
- `9ca86870e` (2025-04-02, PR #2874): the new tracking "was not being exercised at all"; hook moved to the client send path. From here on the rule is live.
- `7648db1a5`/`18254ac9e` (2025-05-27, PR #2996): added reformatting to the simulator, hence `noop` replies in many runs.
- No commit, comment or doc says that header-only or re-stamped replies should count as lost. `src/vopr.zig:1286` states the intent:
  "Check whether the cluster is stuck because the entire core is missing the same reply[s]."
- `docs/internals/vopr.md:26`: "The key purpose of the VOPR is to test TigerBeetle's safety and liveness".
- No test covers `core_missing_reply`.

## 3. Prior reports
Searched on 2026-12-24, all states: GitHub issues and PRs of `tigerbeetle/tigerbeetle` (titles, bodies, comments) for `core_missing_reply`,
"is not available in core", `missing_reply`, "no liveness", "vopr reply lost", "client_replies" + vopr, "vopr masks liveness", "simulator reports
passed stuck", "vopr false negative", "vopr reply checksum view", "header-only reply", "vopr PASSED stuck", "vopr missing reply excuse", "vopr resonance",
"VOPR liveness reply false"; git log messages for the same terms; blame of the function; discussions of PRs #2837, #2996, #3023, #3206, #3618, #3630, #3643;
CHANGELOG; comments in the source; the local findings registry (`specular findings lookup`, empty).

Nothing reports this defect. Closest: #2837 mentions the function only in a storage API discussion; `5de082c22` fixed the opposite error in the same function
(uninitialized memory). Limits: unauthenticated search, and TigerBeetle's Slack is not public.

Novelty: **NEW**. Not a drop; continue with reproduction.

## 4. Plan for reproduction
The simulator's verdict is the component under test and stays unmodified. The simulated replica code is its input. A false PASSED needs a cluster that really
gets stuck, so the input has to contain a liveness bug. I use bugs that upstream really had, not invented ones:
- **PR #3093**: c28765b29 (2025-07-21) has the bug, the next commit 7830e769e fixes it ("jump_view cannot be budgeted, may cause liveness failure").
  Both commits can be built unmodified. `core_missing_reply`, `cluster_recoverable` and `on_message` are byte-identical there and at the pinned revision.
- PR #3023 (`d4d444099`), PR #2692 (`bb7c1b369`), 537bd807f, PR #3618 (`6b3780d9f`): reverted one at a time on the pinned code.

Controls for every hit: the same seed with only the reply rule corrected, and the same seed without the liveness bug.
All runs use the simulator's default options. A first set with shortened tick limits was discarded: short limits create stalls that do not exist.

## 5. Consumers of the verdict
- `src/vopr.zig:353-380` (`main`): no `fatal`, so `PASSED` and exit status 0.
- CI: `build.zig:679-687` (pinned) and `build.zig:456-464` (c28765b29) run `vopr -Drelease -- <commit hash>` for both workloads and gate on the exit status.
- Continuous fuzzing: `src/scripts/cfo.zig:346` at c28765b29, `seed_record.ok = std.meta.eql(term, .{ .Exited = 0 })`. The script left the repository on
  2026-08-27 (34a6d6bde); how the current fuzzing service judges a run is not visible.
- Developers: `docs/internals/HACKING.md:53-60`.

## 6. Results
See `results.md`.
