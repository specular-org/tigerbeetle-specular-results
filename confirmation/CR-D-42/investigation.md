# Investigation: live but idle client session is evicted when the client table is full

- Finding: CR-D-42 (source: code review, no counterexample)
- Tree reviewed: `aea893f0298328321d57015d84717082358c2d2d` (2026-12-18)
- Date of tracker search: 2026-12-24

Status: DROPPED (code-review × known, cite: https://github.com/tigerbeetle/tigerbeetle/issues/3944)

Fix status: unfixed.

## Step 1: Code audit

### Cited code

- `src/vsr/client_sessions.zig:275-301` (`evictee()`): iterates every session and keeps the entry
  with the smallest `header.commit` (comparison at line 291). It asserts that the table is full.
  No other input is used.
- `src/vsr/replica.zig:5746-5802` (`client_table_entry_create()`): when a register commits and the
  table holds `clients_max` sessions, calls `evictee()` (line 5772) and removes that session
  (line 5773).
- `src/config.zig:228`: `clients_max` is 64 by default.

### Call chain

1. A client's first request is preceded by `operation=register`.
2. The register is prepared and committed. `execute_op` calls `client_table_entry_create()` for
   `.register` (`src/vsr/replica.zig:5573`) on every replica.
3. If the table is full, `evictee()` picks the session with the oldest commit, and it is removed.
4. The evicted client learns of it on its next request (`src/vsr/replica.zig:6675-6679`) or its next
   ping (`src/vsr/replica.zig:6069-6080`), through an eviction message with reason `no_session`.
5. `tb_client` maps `no_session` to `Evicted` (`src/clients/c/tb_client/context.zig:539-542`), and
   the application's requests fail from then on.

Reachable in normal use: it needs only more than `clients_max` registrations.

### Is liveness available?

- Clients ping every replica every 30 s (`src/vsr/client.zig:175-179`, `647-660`).
- `on_ping_client` (`src/vsr/replica.zig:1915-1929`) only replies. It stores nothing.
- A name-based search of `src/` for stored per-client liveness (`last_heard`, `client_liveness` and
  similar) found nothing.
- Eviction runs at commit and must be identical on all replicas (comment at
  `src/vsr/client_sessions.zig:266-274`), so replica-local ping state cannot be read there directly.

### Trigger scenario

1. Client A registers, commits one request, then stays idle but alive.
2. Other clients register and commit until the table holds `clients_max` sessions. Their processes
   may already have exited: closing a client does not end its session.
3. One more client registers. A has the oldest commit, so A is evicted, even if the other sessions
   belong to dead processes.
4. A's next request fails with the evicted error.

### Safeguards encountered

- None prevents step 3.
- The client is told explicitly (eviction message) and the application gets an error. It is not
  silent. The application must create a new client to continue.

## Step 2: Developer knowledge

### Issue tracker

- **Issue #3944**, "Session eviction ignores liveness: an idle but live client is evicted before dead
  sessions". https://github.com/tigerbeetle/tigerbeetle/issues/3944
  - Opened 2026-10-02 by an outside user. Closed 2026-10-03T14:35:24Z, `state_reason: completed`,
    0 comments.
  - Verbatim: "When the client table is full, registering a new client evicts the session that
    committed a request the longest time ago (`ClientSessions.evictee()`, called from
    `client_table_entry_create()`). Liveness plays no part in that choice. A client that is alive but
    idle is evicted ahead of sessions whose processes are already dead, as long as the dead ones
    committed more recently."
  - The reporter states they reproduced it: "a live client that had committed one request earlier and
    then stayed idle was evicted when other clients registered, and its next request failed with
    `session evicted`."
- **PR #3945**, "vsr: evict the session of the client that has been silent the longest" ("Closes
  #3944"). https://github.com/tigerbeetle/tigerbeetle/pull/3945
  - Closed 2026-10-03T14:34:41Z, `merged: false`, 0 comments, 0 reviews.
- **PR #3946**, "vsr: let a client end its session with operation=deregister" ("Related: #3944").
  https://github.com/tigerbeetle/tigerbeetle/pull/3946
  - Closed 2026-10-03T14:34:22Z, `merged: false`, 0 comments, 0 reviews.
- All three were closed by the same account, `matklad`, whose author association is `MEMBER`.

### Correction to the finding's summary

The summary says the ledger notes that the maintainers treat this as intended, citing the closed
issue and PR. The threads do not say that: a project member closed all three within about a minute,
without any comment. The evidence of intent is elsewhere (next sections). `completed` does not show a
fix either: no commit or merged PR is linked to the close.

### Docs

- `docs/reference/sessions.md:44`: "The evicted session is chosen as the session that committed a
  request the longest time ago."
- `docs/reference/sessions.md:46-48`: "Typically the evicted client is no longer active (already
  terminated), but if it is active, the eviction message causes it to self-terminate, bubbling up to
  the application as an `session evicted` error."
- `docs/reference/sessions.md:50-51`: "If active clients are terminating with `session evicted`
  errors, it most likely indicates that the application is trying to run too many concurrent
  clients."
- `docs/internals/vsr.md:237`: "(If the cluster is at the maximum number of clients, it evicts the
  oldest)."
- `CHANGELOG.md:4309-4311` (#2484): "Note that if running clients are evicted, that typically
  indicates that there are too many clients running".
- The wording at `sessions.md:44` dates back to 305fbbbee (2022-11-03).

### Commits and PRs

- Line 291 comes from 279bcda233 ("VSR: ClientReplies/ClientSessions review", 2023-04-17).
- PR #2153 (eviction tests) says: "To be clear, enrolling so many clients is an operator error. But
  we should handle it more gracefully nonetheless!"
- PR #3769 made replicas notify an idle evicted client on its next ping. It changed the
  notification, not the choice of session.

### Tests that assert the current behavior

- `src/vsr/replica_test.zig:1720-1746` ("Cluster: eviction: no_session via request"),
  `1748-1768` ("... via ping") and `1794-1824` ("... session_too_low"): C0 makes one request,
  `clients_max` others register, and C0, which is still alive, is expected to be evicted.
- `src/clients/rust/tests/tests.rs:1264-1308` (`client_evicted`): the same scenario through the Rust
  client, expecting `ClientEvicted`.

### Search coverage

- Issues and PRs, any state, seven queries: `evict session`, `"session evicted"`, `clients_max`,
  `idle client evicted`, `eviction in:title`, `liveness client session`, `deregister`. Only #3944,
  #3945 and #3946 report this behavior. The other results were ruled out by title, except those
  listed next.
- Opened and ruled out as different topics: #44 (raise `clients_max`), #206 (client timeouts, start of
  the description only), #781 (client panics on eviction).
- Published security advisories: none returned. GitHub Discussions: 0 results for `evict`.
- Persistent findings registry (`specular findings lookup`): no matching record, so this candidate was
  not confirmed earlier.
- Not searched: Slack or other chat, and CVE databases outside GitHub.

## Step 3: Known status

**KNOWN.** Issue #3944 matches the finding on every point:

| | This finding | Issue #3944 |
|---|---|---|
| Code | `src/vsr/client_sessions.zig:291`, `evictee()` | `ClientSessions.evictee()` |
| Cause | Only the age of the last commit counts | "Liveness plays no part in that choice" |
| Trigger | More clients register than `clients_max` allows | Table full, another client registers |
| Consequence | A live, idle client is evicted | "an idle but live client is evicted" |

The finding adds no other cause, trigger path or consequence, so it is not `PARTIALLY KNOWN`.

**Unfixed.** #3945 and #3946 were closed unmerged. The tip of upstream `main` on 2026-12-24 is the
reviewed commit itself, and `src/vsr/client_sessions.zig` is identical there.

The finding is code-review-sourced and `KNOWN`, so the Phase 1 pre-filter drops it. Phase 2 was not
run and no `repro/` test was written, as the pre-filter requires.
