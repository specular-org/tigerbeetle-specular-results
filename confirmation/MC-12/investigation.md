# MC-12: investigation (Phase 1, evidence only)

Source: `aea893f0298328321d57015d84717082358c2d2d` (0.18.2 `45b27bacd` plus `fe44b368a`, which only
changes `src/lsm/manifest_level.zig`). Persistent findings: no record matches.

## 1. Code audit

| Place | What the code does |
|---|---|
| `src/vsr/replica.zig:6345-6358` | `ignore_request_message`: a normal primary answers a request whose release is newer than its own with an eviction, `client_release_too_high`. |
| `src/vsr/replica.zig:6102-6117` | `ignore_ping_client`: the same for a client ping. |
| `src/vsr/replica.zig:6321-6326` | The only condition on the sender: "only the primary should send evictions". It is `primary()`, 6954-6957: `primary_index(self.view) == self.replica`. This is what the replica believes about its own view, not what the cluster has decided. |
| `src/vsr/replica.zig:6312` | A request with a view above that of the replica is ignored. A new client sends view 0. |
| `src/vsr/client.zig:95`, `444-450` | The client starts with view 0 and ignores evictions of older views only, so it accepts every eviction until it has learned a view. |
| `src/vsr/client.zig:455-484` | The client logs "your client is too new; downgrade to the same version as your cluster", sets `evicted` and never sends again. |
| `src/clients/c/tb_client/context.zig:441-445`, `543-547` | All language clients: no more ticks after an eviction, every batch completes with `client_release_too_high`. Python raises `ClientReleaseTooHighError` (`client.py:213`). |

Why the old primary stays primary: nothing makes a cut-off primary leave `status=normal`. Abdication
(`replica.zig:3702-3713`) only stops its heartbeats, `primary_abdicating` is read in `send_commit`
(`11428`) and nowhere on the client path.

Why the others can finish the upgrade: an upgrade needs all replicas (`src/vsr.zig:1257-1261`), but
what counts is the last release list that every replica has advertised in a ping
(`replica.zig:1867-1891`, `4031-4041`). It does not expire. After the first committed
`operation=upgrade` a new primary continues the upgrade anyway (`3999-4021`, `5734`).
So the old primary always has the new release available (`multiversion.releases_bundled()`).

Call chain: application -> tb_client -> `Client.register` / `on_request_timeout` ->
`send_request_with_hedging` (`client.zig:743-753`: replica `view % replica_count`, that is replica 0
for a new client, and one random backup) -> `Replica.on_request` -> `ignore_request_message` ->
`send_eviction_message_to_client` -> `Client.on_eviction` -> `client_eviction_callback` -> error in
the application. Reachable in normal use.

When pings matter: tb_client registers in `init` (`context.zig:392`), before it has a connection, so
the first registration and the ping sent with it are dropped (`src/message_bus.zig:906-913`). The
registration is repeated after the request timeout, the ping only after 30 s (`client.zig:175-179`).
The ping path therefore needs a client that has been waiting that long.

Safeguards seen: the view check in the client. It works as soon as the client knows the new view,
so a pong or reply of an upgraded replica that arrives first protects the client. Phase 2 has to show
how often it does.

## 2. What the developers know

- PR #2552 defines the reason: "The client's release is above the **cluster's current release** --
  downgrade the client (or upgrade the cluster)."
- Issue #662 and PR #679 (merged 2023-04-26, `1d337943a`), "vsr: prevent old primaries from evicting
  clients" (quotes: https://github.com/tigerbeetle/tigerbeetle/issues/662#issuecomment-1520188056):
  R2 "is still acting as primary of view=2", has no session of the client, "so it sends back
  an `eviction`. Client A panics!" Treated as a bug. The fix puts the current view into replies: "If
  the client knows a certain reply, it is aware of a view that committed the corresponding prepare."
  A client that has received no reply yet is not covered. The release checks came later (2024-03-08
  `7dbd3307a` for requests, 2025-03-05 `673293f55` for pings).
- `replica.zig:6670-6674`, at `no_session`: "there is the risk of sending an eviction message (even as
  the primary) if we are partitioned [...] We solve this by having clients include the view number".
- PR #3206 and issue #444: a client that is partitioned from some replicas is supposed to be served.
  `docs/internals/vsr.md:120`: asymmetric partitions are part of the design.
- `docs/operating/upgrading.md:13`: "There's no need to stop the cluster for upgrades, and the client
  upgrades can be rolled out gradually". `:37-39`: "The client version *cannot* be newer than the
  replica version, and will fail with an error message if so."
- Tests: `replica_test.zig:1782` covers a client that is newer than all replicas. No test combines an
  upgrade, an old primary and a new client. The simulator cannot reach it: its clients always have the
  oldest release (`vopr.zig:426`), and it allows `no_session` and `session_too_low` only (`1455`).

## 3. Prior reports

Searched on 2026-12-24: issues and PRs of tigerbeetle/tigerbeetle in all states (`client_release_too_high`,
"release too high", "release too new", "too new" client, stale / old / partitioned primary with evict,
evicted client upgrade release, upgrade partition, false eviction, ClientReleaseTooHigh), the history of
the sites, the bug bounty repository viewstamped-replication-made-famous, Jepsen's analysis of 0.16.11
(section 3.3 and #2484 are about the crash of the process), the web, and the file names of
specular-case-studies (listing truncated by GitHub, no TigerBeetle entry seen).

No report of this trigger. #662 / #679 report the same wrong outcome (a client of the cluster is evicted
by an old primary because it does not know the newer view) for clients with a session, reason
`no_session`. Novelty: PARTIALLY KNOWN.
