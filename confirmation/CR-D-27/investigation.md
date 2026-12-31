# Investigation: `aof recover` does not replay the expiry of pending transfers

Evidence only, no verdict. Line numbers refer to commit `aea893f0298328321d57015d84717082358c2d2d`
(2026-12-18, after release 0.18.2). Upstream `main` was the same commit on 2026-12-24.

Terms used below:

- **AOF**: the append-only file to which a replica writes every committed operation.
- **pulse**: the internal operation that expires pending transfers whose `timeout` has passed. It
  releases the amount they reserved and reopens an account they had temporarily closed.
- **recovery mode**: a cluster started with `--experimental --aof-recovery`, into which
  `aof recover` replays an AOF.

## 1. What the code does

1. A replica writes every committed prepare to the AOF, pulses included
   (`src/vsr/replica.zig:5471-5479`).
2. `aof recover` (`src/aof.zig:1155-1166`) calls `replay()` (`src/aof.zig:399-443`), which skips
   every entry that `replay_message()` rejects (`src/aof.zig:406`).
3. `replay_message()` (`src/aof.zig:448-465`) starts with
   `if (header.operation.vsr_reserved()) return false;` (line 449). Lines 460-461 then say
   `// Pulses are replayed to handle pending transfer expiry.` / `.pulse => return true,`.
4. A pulse is a reserved operation: `pulse = 4` (`src/vsr.zig:315`), `vsr_reserved()` is true for
   every value below 128 (`src/vsr.zig:357-359`, `src/constants.zig:32`). So line 449 returns first
   and line 461 is never reached.
5. The recovering replicas do not make pulses of their own: `pulse_enabled()` returns false under the
   comment `// Pulses are replayed during `aof recovery`.` (`src/vsr/replica.zig:11464-11465`), and
   the pulse timer is not started (`src/vsr/replica.zig:10044`, `:10164`).

Each side relies on the other to expire transfers, so nothing does during recovery.

What then happens to replayed transfers (`create_transfer`, `src/state_machine.zig:3699`):

| State left by the missing expiry | Effect on a later transfer | Code |
|---|---|---|
| amount still reserved on a limited account | rejected with `exceeds_credits` (or `exceeds_debits`) | `src/state_machine.zig:3892-3893` |
| account still closed by a pending closing transfer | rejected with `debit_account_already_closed` (or credit) | `src/state_machine.zig:3826-3827` |
| amount still reserved, transfer uses `balancing_debit` | accepted with a smaller amount | `src/state_machine.zig:3832-3835` |

The first two results are transient errors (`src/tigerbeetle.zig:322-333`), which permanently mark
the transfer ID as failed (`src/state_machine.zig:3195-3231`). A later attempt with that ID returns
`id_already_failed` (`src/state_machine.zig:3716`).

## 2. Reachability

Call chain: `aof recover` command -> `main` (`src/aof.zig:1155`) -> `replay()` (`:399`) ->
`replay_message()` (`:448`). This is the only path of the command and runs for every entry.

Needed: an AOF (`--aof-file` or `--aof`, both need `--experimental`), a pending transfer with a
`timeout` that expired, and a later transfer whose result depended on that expiry. No fault, race or
unusual cluster size is needed.

## 3. Safeguards examined

| Safeguard | Does it prevent or repair the harm? |
|---|---|
| Pulses made by the recovering cluster | No, switched off in recovery mode (section 1, item 5). |
| Expiry after the restart into normal mode | Partly. `timestamp_next` starts at `timestamp_min` (`src/state_machine.zig:5047-5052`), so the first pulse releases the leftover reservations. Missing and altered transfers stay as they are. |
| The tool checking results | No. `replay_callback()` discards each reply (`src/aof.zig:475-488`), and AOF entries do not contain results. Exit code 0, no warning. |
| Comparing logs with `aof debug` (`src/aof.zig:119-122`) | No. It uses the same filter (`src/aof.zig:1178`), so both logs give the same data checksum. |
| Client resubmitting the lost transfer | No, `id_already_failed`. |

## 4. Trigger scenario

1. Account 2 may not overdraw and holds 100. A pending transfer reserves the 100 for one second.
2. The reservation expires. The cluster logs a pulse.
3. A payment of 100 from account 2 is acknowledged as `created`.
4. The cluster is rebuilt from its AOF. The pulse is skipped, the 100 is still reserved, and the
   payment is rejected. The tool ignores this and reports success.

The test also covers a follow-on payment that spends the money from step 3, an account closed by a
pending `closing_debit` transfer, and a `balancing_debit` transfer.

## 5. Developer intent

- `src/aof.zig:4-6`: "Note that a AOF-recovered cluster is *not* physically identical to the original
  cluster. It should be logically identical though -- the same data (minus the client table), just in
  different places."
- `src/aof.zig:460` and `src/vsr/replica.zig:11464`: both comments say that pulses are replayed.
- PR #1657 body, about pulses: "there's no special limitation around this except by not exposing
  functions for calling them (in fact the AOF logic calls it)".
- Review of the same PR, https://github.com/tigerbeetle/tigerbeetle/pull/1657#discussion_r1524017721:
  "We can't bc the aof recovery calls it."
- Commit 154982c4a (2024-03-14): "VSR: Allow AOF recover with client=0 messages".
- `src/tigerbeetle/cli.zig:6-8`: experimental flags are undocumented, but "must adhere to the same
  strict standard of safety".
- `docs/reference/transfer.md:331-349` says the removal of expired pending balances is best-effort and
  may be late. That is about when a balance is released. It says nothing about recovery changing the
  result of a transfer that was already acknowledged.

No comment, document, commit or test was found that accepts the loss.

## 6. History

- Expiry and this defect reached `main` together in PR #1657 (merge d6d533b46, 2024-03-15).
- Before commit 99f176e52 of that PR (2024-03-13), expiry was operation 134, above the reserved range,
  and the filter let it through. 99f176e52 made it reserved operation 4 and left the filter unchanged.
- 0.14.184 has no expiry. 0.15.0 is the first release with expiry and already has the defect. So this is
  not a regression between releases: no release has replayed expiry.
- By source inspection only, all 95 release tags from 0.15.0 to 0.18.2 have the same three conditions
  (reserved pulse, filter that skips reserved operations, no pulses in recovery mode).
- 83ebbb15f (2024-07-31, PR #2218) added the `.pulse => return true` case that is never reached.

## 7. Existing tests

- `.github/ci/test_aof.sh:40` runs the benchmark without pending transfers. Lines 45 and 80-88 compare
  `aof debug` checksums, which leave pulses out. Lines 92-97 compare recovered clusters with each
  other, not with the original.
- `src/vopr.zig:364-368` checks the AOF files, not a recovery.

No test asserts the current behaviour and none exercises expiry with recovery.

## 8. Prior-report search (2026-12-24)

Repository `tigerbeetle/tigerbeetle`, all states:

- Issues and PRs, 16 queries: aof recover, aof pulse, aof pending, aof expire / expiry, aof timeout
  transfer, aof recovery missing transfers, replay_message, aof recovery pulse, vsr_reserved pulse, aof
  replay, append-only file, aof balance, pulses replayed, expired pending transfer, recovery
  exceeds_credits.
- Discussions (4 queries, no hits), commit messages, open PRs that mention the AOF (only #3850,
  unrelated), security advisories (none published), `CHANGELOG.md`.
- Two web searches, nothing relevant.
- The Specular case-studies repository has no TigerBeetle entry in its `systems/` directory.

Read in full or in the relevant parts: #315, #355, #1657, #1723, #1729, #2045, #2118, #2218, #2844,
#3421, #3467, #3470, #3505, #3946 (saved in `upstream-search/`). The closest ones:

| Report | Why it is not this defect |
|---|---|
| https://github.com/tigerbeetle/tigerbeetle/pull/3946 (closed, not merged) | Says `replay_message()` "skips every reserved operation, including `register`", so the recovered cluster lacks the clients' sessions. Does not mention pulses, expiry or lost transfers. |
| https://github.com/tigerbeetle/tigerbeetle/issues/2844 (closed) | Panic during recovery of a large file. Shows a user running `aof recover` in disaster-recovery exercises. |
| https://github.com/tigerbeetle/tigerbeetle/issues/2118 (closed, fixed) | Late expiry in an idle running cluster. No recovery involved. |

Limit of the search: the project's Slack workspace is not publicly searchable and was not checked.

## 9. Novelty

**NEW.** No issue, PR, advisory or comment found reports that recovery skips expiry, or that a recovered
cluster loses or alters transfers because of it.

## 10. Runs

All on `-Drelease` builds of the commit above. `base` is unmodified, `full` has `fix-full.patch`, `naive`
has `fix-naive.patch`.

| Log | What was run | Result |
|---|---|---|
| `logs/base.log` | unmodified, 3 trials and 1 control, recover into 1 replica | 3/3 differ from the original, control 0/1 |
| `logs/base-3replicas.log` | unmodified, 1 trial, recover into 3 replicas | 1/1 differs |
| `logs/fix-1replica.log` | `full`, 1 trial and 1 control, 1 replica | 0/1 differ, control 0/1 |
| `logs/fix-3replicas.log` | `full`, 1 trial, 3 replicas | 0/1 differ |
| `logs/same-log.log` | the log of trial 1, recovered with `base` and with `full` (`check_same_log.py`) | `base` differs, `full` equal |
| `logs/filter-only.log` | `naive`, 1 trial | `aof recover` had not finished after 15 s. The replica dropped the pulse 11 times: `on_message: invalid (command=.request, pulse: client != 0)` |
| `logs/fix-unit-tests.log` | `zig build test:unit` with `fix-full.patch` | 366 of 368 passed, 2 skipped |

Not run: `.github/ci/test_aof.sh` and the simulator on the patched tree.

Attempts before the final script: the first version stopped before the comparison because the REPL runs
only the first statement of a non-interactive command. Later versions gave the same outcome as the final
one on the unmodified build (1/1, 3/3, and 1/1 with three replicas).
