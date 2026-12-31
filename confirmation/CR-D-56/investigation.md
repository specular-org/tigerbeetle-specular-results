# Investigation: macOS `send` treats a network error as unreachable

Source: aea893f0298328321d57015d84717082358c2d2d (also upstream `main` on 2026-12-24; `darwin.zig` is byte-identical).

## Is the claim true in the code?

- `src/stdx/io/darwin.zig:709-731`: `IO.send` calls `posix.sendto` and turns nine errors into `unreachable`.
  Line 726 is `error.NetworkUnreachable => unreachable`. It is the only place in the macOS build that does this.
- `src/stdx/posix.zig:1058-1059`: `EHOSTUNREACH` and `ENETUNREACH` both become `error.NetworkUnreachable`.
- Release builds are ReleaseSafe, so `unreachable` is a panic and SIGABRT, not undefined behaviour.
- Neighbouring arms:
  - 727 `AddressNotAvailable`: dead code on macOS. `EADDRNOTAVAIL` is not in the POSIX mapping and becomes `error.Unexpected`,
    which is passed on. Checked at run time: a replica survives losing its interface address.
  - 728 `SocketNotConnected` (`ENOTCONN`): not observed. A reset or half-closed TCP socket gives `EPIPE`.
  - 729 `UnreachableAddress` (`EINVAL`): not observed.

## Who calls it, and can the error arrive there?

| Caller | Socket | Can `sendto` return EHOSTUNREACH/ENETUNREACH? |
|---|---|---|
| `src/trace/statsd.zig:325` | connected UDP | **Yes.** XNU returns output errors of UDP directly. Observed. |
| `src/message_bus.zig:977` | connected TCP | No, in 5 probes. XNU keeps `EHOSTUNREACH`, `ENETDOWN`, `EADDRNOTAVAIL` as soft errors on established connections (`tcp_output.c:3541-3552`). When it gives up on the connection, `send` returns `EPIPE`, because `sosendcheck` (`uipc_socket.c`) tests `SS_CANTSENDMORE` before the saved error. |
| `src/cdc/amqp.zig:685,701` | connected TCP | Same. Any send error is fatal to that process by design. |

XNU path for an offline host on the local network (xnu-12377.121.6, `bsd/netinet/in_arp.c`): 5 unanswered ARP requests
(`arp_maxtries`, line 208), at most one per second of traffic; the next send sets `RTF_REJECT` and gets `EHOSTUNREACH`
(lines 1562-1586). A host that was reachable gets there too: 60-180 s after its last ARP reply (`arp_llreach_base` = 120 s, randomised by
0.5-1.5) the kernel probes it again, 3 unicast and 5 broadcast requests, then rejects (lines 1423-1586).
The replica sends one burst of metrics every 10 s (`src/vsr/replica.zig:1442-1445`), so a host that is offline from the start costs
about 60 s.

Kernel probe results: `logs/kernel_probes.txt`.

## Developer intent

The error is meant to be handled, not asserted:

- `src/trace/statsd.zig:341`: "The UDP packets containing the metrics are sent in a fire-and-forget manner." `send_callback` counts any error.
- `src/trace/statsd.zig:222-223`: "Keep it as a log, rather than assert, to avoid the common pitfall of metrics killing the whole system."
- `src/trace/statsd.zig:273` and `:309`: "don't allow metrics to kill the system".
- `src/stdx/io/linux.zig:1167-1170`, from PR #3335: `posix.send` "has an `unreachable` on eg NetworkUnreachable and a few others. Tring to
  check this before using the socket is race prone, so rather use sendto() directly to correctly handle those cases."
- PR #3335 description: "we _want_ to be able to handle those connection errors ourselves!"
- The Linux `IO.send` (`src/stdx/io/linux.zig:672-705`) passes unknown errnos to the callback.

Not found: any comment, test or document saying that a network error on this path cannot happen or should stop the replica.

Configuration: `--statsd` takes any `IP:Port` (`docs/operating/monitoring.md:17`, `src/tigerbeetle/cli.zig:1147`). The same page says the
agent should run locally and shows `127.0.0.1:8125` (lines 6, 14); on loopback the kernel returns `ECONNREFUSED`, which is handled.
macOS is a supported platform (`docs/internals/HACKING.md:6`, `docs/operating/installing.md:38-39`), although production deployments are on Linux.

## Where it came from

Commit 22db4e9adf (merged 2025-07-03 with PR #2705, the Zig 0.14.1 upgrade) replaced `posix.send` by `posix.sendto` on macOS because UDP sends can return
`ConnectionRefused` (ziglang/zig#20219, PR #20223), and copied the other `unreachable` arms from `std.posix.send`. The review thread on that line
is only about `ConnectionRefused`.

## Prior reports (searched 2026-12-24; outputs in `search/`)

- tigerbeetle/tigerbeetle, all states: `NetworkUnreachable`, `EHOSTUNREACH`, `ENETUNREACH`, `statsd macos`, `statsd panic`, `statsd unreachable`,
  `macos crash statsd`, `darwin send`, `attempt to unwrap error`, `SendError`, and open PRs touching darwin. No report of this crash.
- PR #3335 (merged 2025-10-27, commit 8af5582fdd): the same assumption, fixed in the Linux `send_now` only. `darwin.zig` was not touched.
- #2454 (closed): Linux, `EHOSTUNREACH` on connect. #3947 (closed): macOS, `unreachable` in `setsockopt` after accept. #3913/#3914: `unreachable` in the
  client's `IO.init`. Different sites and triggers.
- ziglang/zig on GitHub and Codeberg: #20219/#20223 (`ConnectionRefused`) only.
- Apple developer forums thread 765285: `sendto` on UDP returning `EHOSTUNREACH` on macOS 15 without Local Network permission. Not about TigerBeetle.

Result: PARTIALLY KNOWN. PR #3335 and the comment it left at `src/stdx/io/linux.zig:1167-1170` name this error and this wrong assumption, for
Linux `send_now`. That the macOS `IO.send` still has it, and that an offline StatsD host aborts a replica there, is not reported.

## Reproduction

Level 0, unmodified release build: `repro/test_bugCR-D-56_statsd_host_offline_abort.{py,log}`, first run `logs/run1.txt`, manual session `logs/manual_session.txt`.
