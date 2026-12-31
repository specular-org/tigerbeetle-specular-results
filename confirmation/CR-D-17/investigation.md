# CR-D-17: investigation record (evidence only, no verdict)

Source: `aea893f0298328321d57015d84717082358c2d2d` (2026-12-18). On 2026-12-24 `src/vsr/replica.zig` of
upstream `main` was byte-identical to this checkout.

## Step 1: code audit

### Life of the timer

| What | Where |
|---|---|
| Period: 10 s | `src/vsr/replica.zig:1367-1371` |
| Started by a prepare that needs a quorum | `src/vsr/replica.zig:7489` (new prepare), `:10170` (prepares left over from a view change) |
| Started by a request that is dropped because the clock is not synchronized, if not ticking yet | `src/vsr/replica.zig:1977-1986` |
| Reset by a new `prepare_ok` | `src/vsr/replica.zig:2292-2297` |
| Stopped when no prepare waits for a quorum any more | `src/vsr/replica.zig:2334-2337` |
| Stopped when a view change begins | `src/vsr/replica.zig:10297` |
| Fires: `primary_abdicating = true`, without any check of the reason | `src/vsr/replica.zig:3702-3713` |

There is no other `stop()`. The clock synchronizes inside `Clock.tick()` (`src/vsr/clock.zig:445-512`,
called at `src/vsr/replica.zig:1551`). It does not tell the replica, and the replica does not look.

### Call chain

1. client -> message bus -> `on_request` -> `clock.realtime_synchronized() == null` -> timer starts,
   request dropped (`src/vsr/replica.zig:1977-1986`).
2. `Clock.tick` -> `synchronize` installs an epoch. From here on `on_request` would accept requests.
3. `tick` -> `on_primary_abdicate_timeout` -> `primary_abdicating = true` (`:3712`).
4. `send_commit` returns before it sends anything (`:11428-11436`): no heartbeats.
5. Backups: `tick_normal_heartbeat_fault` -> `send_exit_view` (`:1587-1628`).
6. `on_exit_view` collects `quorum_view_change` votes -> `transition_to_view_change_status(view + 1)`.
7. If the primary of `view + 1` is down, the replicas wait for `view_change_status_timeout` (5 s,
   `:1395-1399`) before they try `view + 2`.

### Reachability

Normal operation is enough. A replica cannot synchronize its clock before 2 s have passed since its start
(`window_min`, `src/vsr/clock.zig:450`) and before the pongs of its first ping, which it sends 1 s after
its last status change (`ping_timeout`, `src/vsr/replica.zig:1357-1361`). A primary that is elected right
after a restart therefore drops requests for at least 1 s. A clock that found no agreement for 60 s
(`src/vsr/clock.zig:387`) also becomes unsynchronized in a running cluster; that path was read, not run.

### Safeguards found (each one was looked for in the runs)

- Any prepare that reaches its quorum before the timer fires stops it: a request of any client, a pulse,
  an upgrade. A client that keeps retrying until it is served hides the bug.
- A `prepare_ok` after the timer fired clears `primary_abdicating` (`:2293`). A request that arrives before
  the backups give up (about 1.2 to 1.5 s in the runs) averts the view change.
- A prepare left over from the view change can also stop the timer, if it reaches its quorum after the drop.
- The abdicating primary does not vote for the view change itself: the only calls of `send_exit_view` are
  for a backup (`:1626`), for a vote that was cast before (`:3747`) and for `status=view_change` (`:3756`).
  By reading: with three replicas and one backup down the other backup alone has no quorum of two, so no
  view change follows until the third replica is back. Not run.
- One replica (`solo`) returns early (`:3706`).

### Trigger scenario

Restart a cluster. A client sends a request in the first second after the election and gives up. Nobody
sends a request for the next 12 s.

## Step 2: what the developers know

- `7e211a63e` / [PR #2311](https://github.com/tigerbeetle/tigerbeetle/pull/2311) (2024-09-13) added the
  start of the timer in `on_request`. Purpose: "let the primary abdicate if it is **unable to convert a
  request to prepare**". It also says: "Resetting clock sync condition on the prepare_ok feels a bit odd, but
  I think that is fine, as we are still making progress." Neither the text nor the review mentions a clock
  that synchronizes while no request follows.
- `419c24312` in [PR #2635](https://github.com/tigerbeetle/tigerbeetle/pull/2635) (2025-01-07): "vsr: **avoid
  spurious view changes; stop primary_abdicate_timer** in on_prepare_timeout". Same timer, same outcome, other
  path: closed-loop replication left the timer running although nothing waited for a quorum. `a04c92540`
  (2025-08-29) removed closed-loop replication and that code.
- `docs/internals/vsr.md:113`: the primary pauses `command=commit` "When the replica has not recently
  received a `prepare_ok` **(and it has a prepare in flight)**". `:108`: the protocol starts view changes
  "with minimal disruption".
- `src/vsr/replica.zig:2557-2559`, on the exit-view quorum: "This ensures that we **do not start a view-change
  while normal request processing is possible**."
- `src/vsr/replica.zig:500-506`, on `primary_abdicating`: "(status=normal primary, a request was dropped due
  to clock sync)". `:531-534`, on the timer: "(status=normal primary, pipeline has prepare with
  !ok_quorum_received)".
- `f7144b81c` / PR #3544 (2026-02-25) calls primary abdication "Anomalous behaviour" and logs it as a warning.
- Tests: `src/vsr/replica_test.zig:545` ("primary no clock sync") keeps the clock unsynchronized and expects
  the abdication. No test synchronizes the clock again. No test asserts the behavior of this finding.

## Step 3: known status

Searched on 2026-12-24, without credentials. Raw answers: `evidence/tracker/`.

- Issues and PRs of `tigerbeetle/tigerbeetle` in every state, 15 queries: abdicate; abdicating;
  primary_abdicate_timeout; primary_abdicating; "clock not synchronized"; "view change" clock; spurious view
  change; unnecessary view change; "no agreement on cluster time"; idle cluster view change; heartbeat lost
  view change; primary step down clock; clock synchronized primary timeout stop; primary steps down idle;
  on_request dropping clock.
- Review comments of #476, #2311, #2499, #2635, #3471, #3528, and the comments of #1787, #3692.
- Everything touched since 2026-12-10, and all open PRs.
- Commit messages: `git log --grep`, `git log -S`, and the commit search.
- The web, and the list of systems in the Specular case studies (no TigerBeetle entry).

Nothing reports this defect. Closest: #3692 (closed) is a replica that cannot reach its peers, #3528 is a
primary that should abdicate and does not.

Novelty: **PARTIALLY KNOWN**. Known: `419c24312` fixed the same wrong outcome (the timer keeps running without
a reason, and a healthy primary abdicates) on another path. New: the path through a dropped request and a
clock that synchronizes afterwards. Not `KNOWN`, so the finding goes to Phase 2.

Limits: chat rooms of the project were not searched, and the search only sees text that names one of the terms.
