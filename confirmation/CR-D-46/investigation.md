# Investigation: CR-D-46

- Status: DROPPED (code-review × known, cite: https://github.com/tigerbeetle/tigerbeetle/pull/3905, https://github.com/tigerbeetle/tigerbeetle/issues/3664)
- Source: Code Review (no scenario, config or counterexample in the finding)
- Revision examined: `aea893f0298328321d57015d84717082358c2d2d` (0.18.2-2-gaea893f02), which was also upstream `main` when checked
- Upstream state checked: 2026-12-24T19:46Z

Phase 2 was not entered. No `repro/` test was written or run.

## Step 1: Code audit

### Cited code

- `src/clients/node/node.zig:28`: `var napi_null: c.napi_value = undefined;`. Process-wide. Set at `node.zig:44` in `napi_register_module_v1`, which Node-API runs once for each environment that loads the module.
- `src/clients/node/node.zig:31`: `var request_error_ctor_ref: c.napi_ref = undefined;`. Process-wide. Set at `node.zig:73-81` in `init()`.

Correction to the finding: it says both variables are set on module load and cites line 73. Only `napi_null` is set on load (line 44). Line 73 is in `init()`, which runs on every `createClient()` call.

### Call chain

1. `createClient()` (`src/index.ts:133-140`) calls `binding.init()` with its own environment's `RequestError` class.
2. `init()` stores a reference to that class in the process-wide `request_error_ctor_ref`, replacing whatever another environment stored.
3. A request fails. `request_error()` (`node.zig:326-328`) passes the current `env` and the process-wide reference to `throw_typed_error` (`src/translate.zig:47-97`), which calls `napi_get_reference_value`, then `napi_new_instance`.

`request_error()` is reached from:

- `destroy()`: line 240, client closed
- `request()`: line 289, too many events; line 321, client closed
- `on_completion_js()`: lines 446, 449, 452, 455, 458, for closed, evicted, release too low, release too high, too much data

`napi_null` is used on every completion, including successful ones: lines 468, 474, 490.

### Reachability

Reachable through the public API. Each worker thread that requires `tigerbeetle-node` is a separate environment. Any request error in an environment that was not the last to call `createClient()` uses another environment's reference.

### Safeguards

None found. There is no `napi_set_instance_data` / `napi_get_instance_data` use, no check that a reference belongs to `env`, and no documented restriction on worker threads.

### Trigger scenario

1. Start two or more worker threads in one process. Each calls `createClient()`.
2. Send a request that fails, such as an oversized batch, from a worker that was not the last to call `createClient()`.

## Step 2: Developer knowledge

### Issue tracker

**Issue #3664**, open, label `triaged`, opened 2026-04-24, not closed. "tigerbeetle-node 0.17.1: FATAL ERROR: v8::HandleScope::CreateHandle() Cannot create a handle without a HandleScope".

- The native stack in the report contains `napi_new_instance` <- `node.request_error` <- `node.on_completion_js`, on a `node::worker::Worker` thread.
- The reporter's script starts N workers, each sending one oversized `lookupAccounts`: "With 1 worker this returns ERR_TOO_MUCH_DATA; with multiple workers it crashes natively." For 4 workers: "you should get a seg fault basically immediately".
- A maintainer (lewisdaly, 2026-04-28): "I was able to reproduce with that script (thanks!)".
- The reporter: "it does not crash when running that script with 4 workers for 0.16.78, but does on 0.17.0 and 0.17.1."

**PR #3905**, open, not merged, opened 2026-08-04. "fix(node): Correct handling of napi_values and napi_refs in node client". Body starts "Fixes https://github.com/tigerbeetle/tigerbeetle/issues/3664".

- "`napi_ref`s and `napi_value`s are only valid within the `napi_env` they originate from and can't be shared across `napi_env`s. The existing client implementation with a globally cached `napi_value` for null and `napi_ref` for the typed error constructor happens to work so long as there is only ever a single `napi_env`".
- "subsequent calls to `init()` would overwrite the global `napi_ref`. When an error occurred, if the `napi_env` was different, the client attempted to instantiate the `RequestError` object using the invalid (in this env) `napi_ref`, causing a native crash."
- On null: "Although null seemed to work fine across envs, that it probably due to some implementation detail within V8, rather than something actually supported by NAPI."
- It removes both process-wide variables and adds a two-worker test: "Before the changes in this PR that caused a native crash every time."
- Its diff is based on blobs `65a46397fc` (node.zig), `e61d2c5ded` (index.ts) and `965f2287a1` (translate.zig). These are the same blobs as in the examined revision.

Tracker searches: `napi_ref`, `napi_value`, `napi_null`, `worker_threads`, `"worker threads" node`, `HandleScope`, `request_error_ctor_ref`, `jest`. The only relevant results were #3664 and #3905.

### Commits and blame

- `napi_null`: `7c02af9a0` (2023-10-15), "node: Use napi_get_null() instead of zig null".
- `request_error_ctor_ref`: `0aeb77e39` (2026-03-31), "[Node] Use typed `RequestError` class.", first released in 0.17.0. PR #3905 names this commit as the origin of the crash.
- 0.16.78 has `napi_null` but not `request_error_ctor_ref`. This fits the reporter's version comparison and points to the constructor reference as the cause of the reported crash.
- Neither commit message mentions multiple environments.

### Comments and docs

- `node.zig:76-77`: "Weak reference: type and symbol references are never GCed and cannot be deleted during cleanup." Nothing about several environments.
- `node.zig:223`: "Javascript is single threaded so no synchronization is necessary for closing/accessing a client."
- `README.md:64`: "Clients are thread-safe and a single instance should be shared between multiple concurrent tasks."
- `CHANGELOG.md` mentions neither #3664 nor #3905.

### Tests

No existing Node client test loads the client in a second environment.

## Step 3: Known status

`KNOWN`, fix-status `unfixed`.

| Part of the finding | Already reported in |
|---|---|
| `napi_null` is process-wide (`node.zig:28`) | PR #3905 |
| `request_error_ctor_ref` is process-wide (`node.zig:31`) | PR #3905 |
| Values from one environment are used in another | PR #3905 |
| Trigger: client loaded in several environments, such as worker threads | Issue #3664, PR #3905 |
| Consequence: the process crashes | Issue #3664, PR #3905 |

`PARTIALLY KNOWN` was considered and rejected: no part of the finding is missing from these reports.

## Limits

- The crash was not observed here. The evidence for it is the upstream stack trace, the maintainer's reproduction and the PR author's test result.
- Neither the finding nor the upstream reports show a crash caused by `napi_null` alone.
- PR #3905 was read, not built or tested.
- The search covered the upstream tracker, git history and source, as the task specifies. The local findings registry was not queried.

## Raw evidence

- `evidence/issue-3664/issue.json`
- `evidence/issue-3664-comments/comments.json`
- `evidence/pr-3905/pr.json`
- `evidence/pr-3905-diff/pr-3905.diff`
