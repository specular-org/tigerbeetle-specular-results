# CR-D-24: investigation record (Phase 1)

- **Status**: DROPPED (code-review × known, cite: https://github.com/tigerbeetle/tigerbeetle/issues/3986)
- **Novelty**: KNOWN (cite: https://github.com/tigerbeetle/tigerbeetle/issues/3986; fix-status: unfixed)
- **Source**: Code Review (`counterexample`, `config`, `invariant` and `scenario` are all null)
- **Source revision**: `aea893f0298328321d57015d84717082358c2d2d` (shared worktree, not modified)
- **Phase 2**: not entered. The skill writes no `repro/` test for this drop, so nothing was reproduced here.

## Step 1: Code audit

### Call chain

Publish side:

1. `Runner.consume_dispatch`, state `.publish` (`src/cdc/runner.zig:869`), encodes every event of the batch
   with `publish_enqueue` (`src/cdc/runner.zig:874`), then calls `publish_send` once
   (`src/cdc/runner.zig:890`). The progress message uses the same path (`src/cdc/runner.zig:913`, `:925`).
2. `Client.publish_send` (`src/cdc/amqp.zig:515`) -> `send_and_forget` (`:670`) -> `send` (`:680`), which
   submits `io.send` for the whole buffer on `self.fd` with `send_completion`.
3. `send_callback` (`:698`) handles a short send: `send_buffer.remaining(size)` returns the unsent tail and
   a new `io.send` is submitted for it (`:709-718`).

Heartbeat side:

1. `receive()` is armed at connect (`src/cdc/amqp.zig:251`) and `receive_callback` always re-arms it
   (`:781-788`), so frames are processed while a publish is being sent. The code says so itself for
   confirms: "Confirmations can be received while sending a batch of messages." (`:883`).
2. `process` (`:791`) on a `.heartbeat` frame calls `send_heartbeat()` (`:806-809`).
3. `send_heartbeat` (`:975`) submits a second `io.send` on the same `self.fd` with its own completion
   (`:995-1002`).
4. `on_heartbeat_callback` (`:1005`) discards the byte count (`:1013`).

### Facts

- The kernel send is `prep_send` with only `MSG_NOSIGNAL` (`src/stdx/io/linux.zig:434-440`), so a short send
  is a normal result. `send_callback` is written to handle it.
- The only guard in `send_heartbeat` is `if (self.heartbeat == .sending) return;` (`:977`). It does not look at
  `send_buffer.state`, which is `.sending` for the whole flush.
- `heartbeat_seconds` defaults to null (`src/cdc/amqp/types.zig:15`) and nothing in the tree sets it, so the
  client accepts the interval the broker proposes (`src/cdc/amqp.zig:351-355`).
- A connection-close from the broker reaches `fatal` (`src/cdc/amqp/protocol.zig:790-798`), which exits with
  status 1 (`FatalReason.cli`, `src/vsr.zig:702`).

### Reachability and trigger

Reachable with the default configuration and a broker that uses heartbeats. By code reading:

1. The CDC process starts to send a batch that is larger than the free socket buffer.
2. The broker reads slowly or not at all, so the send completes only partially.
3. The broker sends a heartbeat frame while the rest of the batch is still unsent.
4. The CDC process submits the 8 heartbeat bytes. If they go out between two partial sends of the batch, they
   land inside a message frame.

### Safeguards

None found that prevents the overlap. Recovery is a restart: the docs promise at-least-once delivery and say the
job may replay events (`docs/operating/cdc.md:174-177`, `:203-208`).

## Step 2: Developer-knowledge search

### Issue tracker (GitHub, queried 2026-12-24)

Issue **#3986**, "cdc/amqp: heartbeat send races with in-flight publish flush, corrupting AMQP framing".
Open, no comments, empty timeline (no linked PR or commit). Created 2026-12-22T17:24:24Z, before this run
started (2026-12-23 03:17 MST, 10:17Z). It is filed against `main` at `aea893f02983`, the revision examined here.

Claim-by-claim comparison:

| Claim in this finding | In #3986 |
|---|---|
| A broker heartbeat is answered at once with a second send (`amqp.zig:806-808`, `:995`) | Item 1: `Client.process()` "invokes `self.send_heartbeat()`, which submits a second `self.io.send(...)` on the same `self.fd.?`" |
| The guard ignores a partly sent publish (`:977`, `:709-718`) | Item 1: "without checking whether `self.send_buffer` is mid-flush"; cites `:698-732` |
| Two sends can be active on one socket | Item 1 heading: "Concurrent `io.send()` can split an in-flight publish flush" |
| The callback ignores the byte count (`:1013`) | Item 2: "`Client.on_heartbeat_callback()` discards the `usize` byte count returned by `io.send()`" |
| The 8 heartbeat bytes land inside the payload and corrupt the stream | Item 1: "the 8-byte heartbeat frame is inserted at whatever offset the previous partial send ended (typically inside a `Basic.Publish` `Content-Body` JSON frame)" |
| The CDC process fails | Reported output: `amqp_exit=1 spliced=True`, `Connection closed: FrameError=FRAME_ERROR` |
| It has to publish again | Not stated in the issue. It is the documented result of the restart (`docs/operating/cdc.md:203-208`), not another defect or trigger |

The issue goes further than this finding: it includes a runnable script, a simulated broker that answers with
501 FRAME_ERROR, a control run without the heartbeat, and a proposed fix. The outputs quoted above are the
reporter's. They were not re-run here.

Other hits, all about different defects:

- #3974 (closed, completed) and PR #3975 (closed, not merged): `--amqp-timeout-seconds` did not fire during
  publish confirms. Fixed by `a47dba2d5`. #3974 mentions heartbeats only to say they have no client-side deadline.
- PR #3272 (closed, not merged): DNS names for the AMQP host.

Queries on `repo:tigerbeetle/tigerbeetle` (issues and PRs, any state): `heartbeat amqp`, `amqp in:title`,
`heartbeat cdc`, `cdc rabbitmq`, `FRAME_ERROR`, `amqp partial send`, `3986`, `cdc corrupt`,
`change data capture disconnect`, `amqp "Connection closed"`, `concurrent send socket in:title`,
`amqp backpressure`. Also checked: the 19 open PRs, the 60 most recently updated closed PRs, and published
security advisories (none).

### Fix status

Unfixed. Upstream `main` HEAD is `aea893f0298328321d57015d84717082358c2d2d`, the same commit as this checkout, and
its `src/cdc/amqp.zig` is byte-identical. None of the 19 open PRs mentions AMQP, CDC, RabbitMQ or heartbeats in its
title or description. The Node.js client PR #3905 (opened 2026-08-04, before the issue) contains the digits "3986" but
is not about this code.

### Commits and blame

`send_heartbeat`, its guard and its callback date from the first AMQP client commit (`5166d0e39`, 2025-04-23). Later
commits changed only the encoder calls and the `fd` type. No commit message discusses a heartbeat during a publish.

### Comments, docs and tests

- No TODO, FIXME or "known issue" note in `src/cdc` describes this failure.
- `src/scripts/amqp.zig:675` (RabbitMQ integration test): `maybe(self.client.heartbeat != .idle); // It may be
  processing a heartbeat.` The developers know a heartbeat can be in flight independently. The comment does not
  describe the overlap with a publish.
- No test sends a heartbeat during a publish, and none asserts the current behavior as correct.
- The five GitHub comments on the original CDC PR (#2917) do not mention heartbeats.

## Step 3: Known-status

`KNOWN`. #3986 reports the same defect: same root cause, same trigger, same wrong outcome, same code lines and same
revision. `PARTIALLY KNOWN` does not fit, because both code defects (the unguarded second send and the discarded byte
count) are in the issue and this finding adds no other trigger path.

The finding is code-review-sourced and `KNOWN`, so the skill's only pre-filter applies: drop before Phase 2.

This is a novelty decision. It does not say the defect is harmless or a false positive.

## Saved evidence

- `evidence/issue-3986.json`: full issue, including the reporter's script and output
- `evidence/issue-3986-timeline.json`: empty timeline
- `evidence/up-main-head.json`, `evidence/up-main-amqp.zig`: upstream `main` used for the fix-status check
- `evidence/up-open-prs.json`, `evidence/up-closed-prs.json`, `evidence/up-advisories.json`,
  `evidence/search-symptom-*.json`: remaining tracker search results
