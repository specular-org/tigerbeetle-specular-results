# Investigation: CR-D-47

Status: DROPPED (code-review × known, cite: https://github.com/tigerbeetle/tigerbeetle/issues/3846)

Source under test: `aea893f0298328321d57015d84717082358c2d2d` (2026-12-18). On 2026-12-24 this was also
the head of upstream `main` (`evidence/upstream-main-head.json`).

Nothing was built or run for this finding. Everything marked "by reading" comes from the source only.

## Step 1: Code audit

### Cited code

- `src/repl/terminal.zig:288-306`, `get_screen`: asks for the cursor position (line 294), moves the cursor to
  65535,65535 (line 295), asks again (line 297), then builds `Screen` with `rows`/`columns` from the second
  reply and `cursor_row`/`cursor_column` from the first. The two replies are not compared with each other.
- `src/repl/terminal.zig:224-286`, `get_cursor_position`: sends `ESC[6n` (line 237) and parses the next
  `ESC[{row};{col}R` it finds on stdin. Stdin also carries the user's typing. If a delimiter is not found
  within 256 bytes, or a number does not parse, it hits `continue` (lines 245, 258, 264, 273, 279). That sends
  another `ESC[6n` without accounting for the reply still owed to the previous one.
- `src/repl/terminal.zig:315-326`, `update_cursor_position`: asserts
  `cell_index_current >= 0 and cell_index_current < cell_total` (line 326).

### Call chain

`tigerbeetle repl` -> `src/tigerbeetle/main.zig:199` -> `command_repl` (`main.zig:669`) -> `Repl.run`
(`src/repl.zig:694`) -> `do_repl` (`repl.zig:722`, `544`) -> `read_until_newline_or_eof` (`repl.zig:549`,
`107`) -> `get_screen` (`repl.zig:116`) -> on the next printable key, `update_cursor_position(1)`
(`repl.zig:188`).

`get_screen` runs at every interactive prompt, and again on Ctrl-L (`repl.zig:503`).

### Reachability

Reachable in normal interactive use, since every prompt runs `get_screen`. Getting the replies out of step
needs a lot of input pending on stdin. The upstream reporter reached it with a terminal fuzzer (Step 2).

### Safeguards

None found. There is no bounds check between `get_screen` and the first `update_cursor_position`.

### Trigger scenario (by reading, not run)

The finding says the terminal answers out of order. That is not needed: the terminal can answer in order while
the REPL falls one reply behind.

1. A prompt starts while 256 or more bytes without a `[` are already pending on stdin.
2. `get_cursor_position` hits `StreamTooLong` and sends a second request. Two replies are now owed.
3. It returns the first reply. The second is left for the next read, so every later read is one reply late.
4. If the pending input also ends the current prompt before the late reply is consumed, the next prompt's
   `get_screen` takes the bottom-right reply as the cursor and the real cursor as the screen size.
5. The next printable key calls `update_cursor_position(1)` and the assertion fails.

With the values in the upstream issue (`start=200,40 end=200,3`): `cell_total` = 600 and
`cell_index_current` = 636, so the assertion at line 326 does not hold.

## Step 2: Developer knowledge

### Issue tracker

- Issue #3846, "REPL: out-of-order CPR handling crash". Open, label `triaged`, opened 2026-06-29.
  Copy: `evidence/issue3846.md`, `evidence/issue3846-comments.md`.
  - Cause and effect: "As `get_screen` does *two* queries for cursor position -- one for the bounds of the
    screen and one for the actual position -- and because something is causing out-of-order processing of the
    responses, the `Screen` struct ends up with the flipped positions, which eventually trips the invariant in
    `update_cursor_position`."
  - It includes a panic backtrace through `terminal.zig` `update_cursor_position` <- `repl.zig`
    `read_until_newline_or_eof`, and the diagnostic `CPR mismatch: start=200,40 end=200,3`.
  - The reporter's suspected mechanism: "The retry sends a new request but doesn't necessarily read its
    response, causing a shifting behavior in the alternating cursor-position/cursor-bounds pattern".
  - Maintainer reply, 2026-07-06: "Sounds reasonable - I think after the parser refactor that just landed,
    we'll maybe want to refactor the terminal handling code there too."
  - Reporter, 2026-08-11: "I tried on latest `main` (97c7a8ef385270ebe0e1b75959d3d21d134629df) and it happens
    there too." Their full reproduction: https://github.com/owickstrom/tigerbomb (not run here).
- PR #3929, "repl: retry on out-of-order cursor-position responses". Open, not merged, no reviews or comments
  as of 2026-12-24. Copy: `evidence/pr3929.md`, `evidence/pr3929.patch.txt`.
  - "The responses (`ESC[{row};{col}R`) are read from stdin, which is shared with user input, and are not
    correlated to their requests."
  - It checks that the cursor lies inside the screen and retries up to 8 times. It states that it does not
    match replies to requests.
- Tracker searches run (issues and PRs, any state): `repl cursor`, `repl terminal crash`, `repl panic`,
  `repl paste`, `get_screen`, `update_cursor_position`, `get_cursor_position`, `cursor position`, `CPR`,
  `repl reached unreachable`, `repl assertion`, `repl hang terminal`, `repl resize`, `Bombadil`. By title, only
  #3846 and #3929 report this defect.
- Published security advisories for the repository: 0.

### Commits and blame

- `c8ce36fec` (2024-08-11) introduced `get_cursor_position` and `get_screen` with raw input mode
  (`evidence/commit-c8ce36fec.txt`, `evidence/blame-get_screen.txt`). Its message does not mention reply order.
- PR #2155, which carried that work. The author wrote on 2024-08-05: "I chose not to call `get_terminal` after
  every read because it's possible we consume some of the user's input as part of reading the cursor position."
  This is about lost input, not about mismatched replies (`evidence/pr2155-comments.txt`).
- `terminal.zig` changes since the reporter's 2026-08-11 commit are the Zig 0.16 API port. The logic of the
  two functions is unchanged (`evidence/diff-97c7a8ef-to-head.txt`).
- Upstream `main`'s `terminal.zig` is identical to the source under test, so no fix has landed.

### Comments, docs and tests

- `terminal.zig:227-229`: "The response is read from stdin, but it may have been altered by user input, so we
  keep retrying until successful." It does not mention a reply left over from an earlier request.
- No documentation covers this. No test calls `get_screen` or `get_cursor_position`; the test in
  `terminal.zig` covers `update_cursor_position` only.

## Step 3: Known status

Novelty: KNOWN (cite: https://github.com/tigerbeetle/tigerbeetle/issues/3846; fix-status: unfixed)

| Part of the finding | Already reported in |
|---|---|
| `get_screen` asks for the cursor position twice | #3846, #3929 |
| Replies are not matched to requests | #3929 in those words; #3846 describes the swapped positions |
| Replies handled out of order | #3846 title and body, #3929 title |
| The REPL crashes | #3846, with a backtrace |

Nothing in the finding is missing from those reports, so it is not PARTIALLY KNOWN.

The finding is code-review-sourced (no counterexample) and KNOWN, so the pre-filter applies. It is dropped
before Phase 2, with no `repro/` test and no `issue.json`.
