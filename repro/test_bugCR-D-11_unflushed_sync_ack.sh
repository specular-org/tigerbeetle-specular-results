#!/usr/bin/env bash
#
# On macOS, a replica that has just finished state sync acknowledges prepares, and so vouches for
# its checkpoint, while grid blocks of that checkpoint are written but not flushed. If its power
# fails then, the blocks are gone although the cluster already counts the checkpoint as durable.
# If the machine that served the blocks is lost afterwards, the two remaining replicas cannot
# commit anything any more.
#
# This is a STATE-INJECTION test, not an end-to-end run on a Mac. TigerBeetle's own cluster
# simulator runs the unmodified src/vsr/replica.zig and src/vsr/grid.zig over simulated storage.
# The patch below touches two test files only. It adds what the simulator lacks: a power failure
# that loses the grid writes which were not flushed yet.
#
# The model follows src/stdx/io/darwin.zig. A grid write is pwrite() alone. Every other write is
# pwrite() plus F_FULLFSYNC on the same file, so it also persists all earlier grid writes. A power
# failure can therefore lose only grid writes newer than the last synchronous write.
#
# How the replicas get there, using requests, crashes and restarts only:
#   1. Replica C is offline for longer than a checkpoint. B's disk is slow at compaction, so B logs
#      and acknowledges prepares but executes few of them. A reaches checkpoint 39.
#   2. C returns, state syncs to checkpoint 39, writes the last missing block, and at once sends the
#      acknowledgements (ops 48..51) that it withheld until its checkpoint was complete.
#   3. A counts them. That makes checkpoint 39 durable, so B may overwrite the log entries that it
#      would need to rebuild checkpoint 39.
#   4. C loses power before its next synchronous write.
#   5. B restarts, and has to state sync to checkpoint 39 from A. Then A is lost for good.
#   6. C's power returns.
#
# Cases, each run once per seed:
#   level_0_public_api          requests, crashes and restarts at normal speed
#   level_1_controlled_timing   also slows B down and picks the moment of the crash
#   level_2_unflushed_lost      also loses C's unflushed blocks, in the tick of the acknowledgement
#   level_2_last_write_lost     the same, but only the newest block is lost
#   level_2_lost_after_counted  the same as unflushed_lost, but only after A counted the
#                               acknowledgement
#   control_lost_before_ack     the same loss one tick before C acknowledges
#   control_a_survives          the same loss, but A is not lost
#
# Usage:   test_bugCR-D-11_unflushed_sync_ack.sh [--with-fix]
#            --with-fix  also build and run a second tree with a prototype fix in replica.zig
# Settings (environment):
#   SOURCE   git repository containing the commit below. It is only read.
#   ZIG      Zig 0.16.0
#   WORK     scratch directory; must not exist yet. Default: a new one below $TMPDIR.
#   SEEDS    seeds to sweep (96)          JOBS   how many run at once (half of the cores)
# Exit status: 0 the bug reproduced, 1 it did not, 2 the setup failed.

set -euo pipefail

COMMIT=aea893f0298328321d57015d84717082358c2d2d
OUTPUT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SOURCE="${SOURCE:-$OUTPUT/confirmation/shared-worktree}"
ZIG="${ZIG:-/mnt/run/tigerbeetle/zig/zig}"
SEEDS="${SEEDS:-96}"
JOBS="${JOBS:-$(( ($(nproc) + 1) / 2 ))}"
# How long a cluster must go without a single reply to count as stalled, in ticks of 10 ms.
# The longest replica timeout is 10 s (primary_abdicate_timeout).
SWEEP_IDLE_TICKS=12000
TIMELINE_IDLE_TICKS=30000

fail() { echo "SETUP FAILED: $*" >&2; exit 2; }

prepare() { # <tree>
    local src="$WORK/$1/src"
    mkdir -p "$WORK/$1/logs"
    git clone -q --shared --no-checkout "$SOURCE" "$src" < /dev/null
    git -C "$src" -c advice.detachedHead=false checkout -q "$COMMIT"
    harness_patch | git -C "$src" apply -
    [ "$1" = affected ] || fix_patch | git -C "$src" apply -
}

build() { # <tree>
    cd "$WORK/$1/src"
    ZIG_GLOBAL_CACHE_DIR="$WORK/zig-global-cache" ZIG_LOCAL_CACHE_DIR="$WORK/$1/zig-cache" \
        timeout -k 10s 9m "$ZIG" build test:unit:build --prefix "$WORK/$1" -- \
        "Cluster: unflushed sync ack" < /dev/null > "$WORK/$1/logs/build.log" 2>&1
}

# All jobs of all trees go through one queue, so that no core waits for the slowest tree.
queue() { # <tree>...
    local tree seed
    for tree in "$@"; do echo "$tree timeline 123"; done
    for seed in $(seq 1 "$SEEDS"); do
        for tree in "$@"; do echo "$tree sweep $seed"; done
        echo "affected window $seed"
    done
}

job() { # <tree> <test> <seed>
    local idle=$SWEEP_IDLE_TICKS
    [ "$2" != timeline ] || idle=$TIMELINE_IDLE_TICKS
    cd "$WORK/$1"
    SYNC_ACK_TEST=$2 SYNC_ACK_SEED=$3 SYNC_ACK_IDLE_TICKS=$idle \
        timeout -k 10s 5m bin/test-unit < /dev/null > "logs/$2_$3.log" 2>&1
}

main() {
    local trees=(affected) tree pids
    case "${1:-}" in
        "") ;;
        --with-fix) trees+=(fixed) ;;
        *) fail "unknown argument: $1" ;;
    esac
    [ -x "$ZIG" ] || fail "no Zig compiler at $ZIG (set ZIG)"
    git -C "$SOURCE" cat-file -e "$COMMIT^{commit}" || fail "$SOURCE lacks $COMMIT (set SOURCE)"
    if [ -n "${WORK:-}" ]; then mkdir "$WORK"; else WORK="$(mktemp -d)"; fi
    WORK="$(cd "$WORK" && pwd)"

    echo "commit: $COMMIT"
    echo "zig: $("$ZIG" version)   host: $(uname -sm)   seeds: 1..$SEEDS   logs: $WORK/*/logs"
    for tree in "${trees[@]}"; do
        prepare "$tree" || fail "cannot prepare the $tree tree"
        echo "changed files, $tree tree:"
        git -C "$WORK/$tree/src" diff --stat | sed 's/^/ /'
    done
    [ -z "$(git -C "$WORK/affected/src" diff --name-only |
        grep -vxE 'src/testing/storage\.zig|src/vsr/replica_test\.zig')" ] ||
        fail "the affected tree must not change product code"

    pids=()
    for tree in "${trees[@]}"; do (build "$tree") & pids+=($!); done
    for pid in "${pids[@]}"; do wait "$pid" || fail "build failed, see $WORK/*/logs/build.log"; done
    echo "built after ${SECONDS}s"

    export -f job
    export WORK SWEEP_IDLE_TICKS TIMELINE_IDLE_TICKS
    queue "${trees[@]}" | nice xargs -P "$JOBS" -L 1 bash -c 'job "$@"' job ||
        fail "a test failed or timed out, see $WORK/*/logs"
    echo "ran after ${SECONDS}s"

    summary > "$WORK/summary.py"
    echo
    echo "================ affected tree: timeline of one seed ================"
    sed -n '/^--- 1\./,/^STALLED/p' "$WORK/affected/logs/timeline_123.log"
    if [ ${#trees[@]} -gt 1 ]; then
        echo
        echo "================ prototype fix: the same seed ================"
        sed -n '/^--- 1\./,/^--- 2\./p' "$WORK/fixed/logs/timeline_123.log" | sed '$d'
        echo
        echo "================ prototype fix: seeds 1..$SEEDS ================"
        python3 -I "$WORK/summary.py" fixed "$WORK"/fixed/logs || true
    fi
    echo
    echo "================ affected tree: seeds 1..$SEEDS ================"
    python3 -I "$WORK/summary.py" affected "$WORK"/affected/logs
}

summary() { cat <<'SUMMARY_END'
import collections, pathlib, sys

tree, logs = sys.argv[1], pathlib.Path(sys.argv[2])


def read(pattern, prefix):
    rows = []
    for path in logs.glob(pattern):
        for line in path.read_text().splitlines():
            at = line.find(prefix)  # The test runner prints the test's name on the same line.
            if at >= 0:
                rows.append(dict(kv.split("=", 1) for kv in line[at + len(prefix):].split()))
    return rows


def spread(values):
    values = sorted(values)
    return f"{values[0]}/{values[len(values) // 2]}/{values[-1]}"


order = ["level_0_public_api", "level_1_controlled_timing", "level_2_unflushed_lost",
         "level_2_last_write_lost", "level_2_lost_after_counted",
         "control_lost_before_ack", "control_a_survives"]
cases = {name: [] for name in order}
for row in read("sweep_*.log", "RESULT "):
    cases[row["case"]].append(row)

stalled = {}
errors = 0
print(f"{'case':<27}{'trials':>7}{'errors':>7}{'stalled':>8}{'blocks lost':>12}"
      f"{'on neither B nor C':>19}{'B log overwritten':>18}")
for name in order:
    ok = [r for r in cases[name] if "error" not in r]
    errors += len(cases[name]) - len(ok)
    stalled[name] = sum(r["stalled"] == "true" for r in ok)
    print(f"{name:<27}{len(cases[name]):>7}{len(cases[name]) - len(ok):>7}{stalled[name]:>8}"
          f"{sum(int(r['lost']) > 0 for r in ok):>12}"
          f"{sum(int(r['lost_everywhere']) > 0 for r in ok):>19}"
          f"{sum(int(r['b_overwritten']) > 0 for r in ok):>18}")

main = [r for r in cases["level_2_unflushed_lost"] if "error" not in r]
print("unflushed blocks when C acknowledged, min/median/max:",
      spread([int(r["unflushed"]) for r in main]))
print("trials with a synchronous write queued ahead of the acknowledgement:",
      sum(int(r["queued"]) > 0 for r in main))
level_2 = [r for name in order[2:5] for r in cases[name] if "error" not in r]
print("level 2 trials where 'stalled' and 'a block is on neither B nor C' disagree:",
      sum((r["stalled"] == "true") != (int(r["lost_everywhere"]) > 0) for r in level_2))
replies = collections.Counter(r["replies"] for r in level_2 if r["stalled"] == "true")
if replies:
    print("replies in stalled trials:", ", ".join(f"{k} x{v}" for k, v in replies.items()))
window = read("window_*.log", "WINDOW ")
if window:
    print("simulated ms from the acknowledgement to C's next synchronous write, min/median/max:",
          spread([int(r["window_ms"]) for r in window]))

if tree == "affected":
    others = [name for name in order if not name.startswith("level_2")]
    reproduced = (errors == 0 and stalled["level_2_unflushed_lost"] > 0
                  and stalled["level_2_lost_after_counted"] > 0
                  and all(stalled[name] == 0 for name in others))
    print()
    print("BUG REPRODUCED (level 2, state injection)" if reproduced else "NOT REPRODUCED")
    sys.exit(0 if reproduced else 1)
SUMMARY_END
}

# Test files only.
harness_patch() { cat <<'HARNESS_PATCH_END'
diff --git a/src/testing/storage.zig b/src/testing/storage.zig
index 5626407af..76f74dee8 100644
--- a/src/testing/storage.zig
+++ b/src/testing/storage.zig
@@ -64,6 +64,9 @@ pub const Storage = struct {
         write_latency_min: Duration = .{ .ns = 0 },
         /// Average number of ticks it may take to write data. Must be >= write_latency_min.
         write_latency_mean: Duration = .{ .ns = 0 },
+        /// Test-only: additional latency of grid writes. A replica whose compaction is slow still
+        /// logs and acknowledges prepares, but falls behind in executing them.
+        grid_write_latency_extra: Duration = .{ .ns = 0 },
         /// Minimum number of ticks it may take to flush (fsync) completed writes.
         flush_latency_min: Duration = .{ .ns = 0 },
         /// Average number of ticks it may take to flush. Must be >= flush_latency_min.
@@ -135,6 +138,16 @@ pub const Storage = struct {
         ready_at: Instant,
     };
 
+    /// What a grid block's sectors held before a write that is not on stable storage yet.
+    pub const UnflushedWrite = struct {
+        address: u64,
+        checksum: u128,
+        offset_in_storage: u64,
+        before: []u8,
+        before_written: bool,
+        before_faulty: bool,
+    };
+
     pub const NextTick = struct {
         link: QueueType(NextTick).Link = .{},
         source: NextTickSource,
@@ -207,6 +220,19 @@ pub const Storage = struct {
     /// There is at most one flush at a time, so we don't need a queue.
     flush: ?*Storage.Flush = null,
 
+    /// Test-only power-loss model for a platform where `IO.dsync_all` is false (macOS). Off by
+    /// default, in which case completed writes always survive a crash.
+    ///
+    /// `src/stdx/io/darwin.zig` executes a grid write as `pwrite` alone, and every other write as
+    /// `pwrite` followed by `F_FULLFSYNC` on the same file. `F_FULLFSYNC` covers the whole file.
+    /// So a completed grid write reaches stable storage when the next synchronous write or
+    /// explicit flush completes, and a power loss before then may lose it.
+    power_loss_model: bool = false,
+    /// Completed grid writes which are not on stable storage yet, oldest first.
+    unflushed_writes: std.ArrayListUnmanaged(UnflushedWrite) = .empty,
+    /// How often completed grid writes reached stable storage.
+    unflushed_writes_persisted: u64 = 0,
+
     ticks: u64 = 0,
     next_tick_queue: QueueType(NextTick) = QueueType(NextTick).init(.{
         .name = "storage_next_tick",
@@ -270,6 +296,8 @@ pub const Storage = struct {
         // The VOPR doesn't always finish runs at a checkpoint, so there may be unflushed writes.
         maybe(storage.durable.writes_persisted < storage.durable.writes_completed);
 
+        storage.unflushed_writes_persist();
+        storage.unflushed_writes.deinit(storage.allocator);
         storage.writes.deinit(allocator);
         storage.reads.deinit(allocator);
         allocator.destroy(storage.overlay_buffers);
@@ -616,12 +644,17 @@ pub const Storage = struct {
             .ready_at = storage.tick_instant().add(storage.write_latency()),
             .stack_trace = StackTrace.capture(),
         };
+        if (zone == .grid) {
+            write.ready_at = write.ready_at.add(storage.options.grid_write_latency_extra);
+        }
 
         // We ensure the capacity is sufficient for constants.iops_write_max in init()
         storage.writes.push(write);
     }
 
     fn write_sectors_finish(storage: *Storage, write: *Storage.Write) void {
+        if (storage.power_loss_model and !write.zone.dsync()) storage.unflushed_writes_push(write);
+
         storage.write_sectors_finish_overlay_misdirect(write);
 
         var sectors = SectorRange.from_zone(write.zone, write.offset, write.buffer.len);
@@ -644,10 +677,79 @@ pub const Storage = struct {
             write.buffer,
         );
 
+        // The synchronous write's `F_FULLFSYNC` also covers every grid write completed before it.
+        if (write.zone.dsync()) storage.unflushed_writes_persist();
+
         storage.durable.writes_completed += @intFromBool(!write.zone.dsync());
         write.callback(write);
     }
 
+    fn unflushed_writes_push(storage: *Storage, write: *const Storage.Write) void {
+        assert(storage.power_loss_model);
+        assert(write.zone == .grid);
+        // One sector per block in the test configuration, so one flag per write is enough.
+        comptime assert(constants.block_size == constants.sector_size);
+        assert(write.buffer.len == constants.sector_size);
+
+        const offset_in_storage = write.zone.offset(write.offset);
+        const sector = @divExact(offset_in_storage, constants.sector_size);
+        const header = schema.header_from_block(
+            @alignCast(write.buffer[0..constants.block_size]),
+        );
+        storage.unflushed_writes.append(storage.allocator, .{
+            .address = header.address,
+            .checksum = header.checksum,
+            .offset_in_storage = offset_in_storage,
+            .before = storage.allocator.dupe(
+                u8,
+                storage.memory[offset_in_storage..][0..write.buffer.len],
+            ) catch @panic("OOM"),
+            .before_written = storage.memory_written.isSet(sector),
+            .before_faulty = storage.faults.isSet(sector),
+        }) catch @panic("OOM");
+    }
+
+    /// Everything completed so far is on stable storage.
+    /// Also models the `F_FULLFSYNC` that macOS issues when a restarted process opens the file.
+    pub fn unflushed_writes_persist(storage: *Storage) void {
+        if (storage.unflushed_writes.items.len == 0) return;
+        for (storage.unflushed_writes.items) |unflushed| storage.allocator.free(unflushed.before);
+        storage.unflushed_writes.clearRetainingCapacity();
+        storage.unflushed_writes_persisted += 1;
+    }
+
+    /// The machine lost power: the newest `lost_max` grid writes which never reached stable storage
+    /// are gone. The drive had already written back any older ones by itself.
+    /// Call this after the replica has crashed.
+    pub fn power_loss(storage: *Storage, lost_max: usize) void {
+        assert(storage.power_loss_model);
+        assert(storage.writes.items.len == 0);
+        defer storage.unflushed_writes_persist();
+
+        // Newest first, in case one address was written more than once.
+        for (0..@min(lost_max, storage.unflushed_writes.items.len)) |_| {
+            const unflushed = storage.unflushed_writes.pop().?;
+            const sector = @divExact(unflushed.offset_in_storage, constants.sector_size);
+            stdx.copy_disjoint(
+                .exact,
+                u8,
+                storage.memory[unflushed.offset_in_storage..][0..unflushed.before.len],
+                unflushed.before,
+            );
+            storage.memory_written.setValue(sector, unflushed.before_written);
+            storage.faults.setValue(sector, unflushed.before_faulty);
+            storage.allocator.free(unflushed.before);
+        }
+    }
+
+    /// Synchronous writes that were submitted but have not completed yet. On macOS they are queued
+    /// ahead of anything the replica sends from now on, so they flush the file before it leaves.
+    pub fn synchronous_writes_pending(storage: *const Storage) usize {
+        var count: usize = 0;
+        for (storage.writes.items) |write| count += @intFromBool(write.zone.dsync());
+        return count;
+    }
+
     fn write_sectors_finish_overlay_misdirect(storage: *Storage, write: *Storage.Write) void {
         assert(storage.overlays.total() >= 2);
         // Clean up old misdirects if they are overwritten.
@@ -726,6 +828,7 @@ pub const Storage = struct {
 
         storage.flush = null;
         storage.durable.writes_persisted = flush.writes_completed;
+        storage.unflushed_writes_persist();
         flush.callback(flush);
     }
 
diff --git a/src/vsr/replica_test.zig b/src/vsr/replica_test.zig
index ac5ce9463..076906d01 100644
--- a/src/vsr/replica_test.zig
+++ b/src/vsr/replica_test.zig
@@ -2890,6 +2890,39 @@ const TestClients = struct {
         try std.testing.expectEqual(t.replies(), expect_replies);
     }
 
+    /// Queue requests without waiting for the replies. `tick_requests()` submits them.
+    pub fn request_later(t: *TestClients, requests: usize) void {
+        assert(t.requests <= requests);
+        outer: while (true) {
+            for (t.clients.const_slice()) |c| {
+                if (t.requests == requests) break :outer;
+                t.context.client_requests[c] += 1;
+                t.requests += 1;
+            }
+        }
+    }
+
+    /// Run one cluster tick, and submit whichever queued requests are due.
+    pub fn tick_requests(t: *TestClients) void {
+        _ = t.context.tick();
+        for (t.clients.const_slice()) |c| {
+            if (t.cluster.clients[c]) |*client| {
+                if (client.request_inflight == null and
+                    t.context.client_requests[c] > client.request_number)
+                {
+                    if (client.request_number == 0) {
+                        t.cluster.register(c);
+                    } else {
+                        const message = client.get_message();
+                        const body_size = 123;
+                        @memset(message.buffer[@sizeOf(vsr.Header)..][0..body_size], 42);
+                        t.cluster.request(c, .echo, message, body_size);
+                    }
+                }
+            }
+        }
+    }
+
     pub fn replies(t: *const TestClients) usize {
         var replies_total: usize = 0;
         for (t.clients.const_slice()) |c| replies_total += t.context.client_replies[c];
@@ -3001,3 +3034,522 @@ const TestClientBus = struct {
         t.message_bus.send_message_to_replica(replica, message.base());
     }
 };
+
+/// Observes the messages a replica sends. Never changes them.
+const SyncAckProbe = struct {
+    var forward: ?*const fn (replica: *const Cluster.Replica, event: vsr.ReplicaEvent) void = null;
+
+    /// The first acknowledgement which vouches for checkpoint_2, sent by `acker`.
+    var acker: u8 = 0;
+    var ack_op: ?u64 = null;
+    var ack_op_max: u64 = 0;
+    var ack_unflushed: usize = 0;
+    var ack_synchronous_pending: usize = 0;
+    var ack_flushed: bool = false;
+    var get_blocks_sent: [constants.members_max]usize = @splat(0);
+    /// `get_blocks_sent` when the last fifth of a stall began.
+    var get_blocks_sent_before: [constants.members_max]usize = @splat(0);
+
+    fn reset(acker_index: u8) void {
+        acker = acker_index;
+        ack_op = null;
+        ack_op_max = 0;
+        get_blocks_sent = @splat(0);
+        get_blocks_sent_before = @splat(0);
+    }
+
+    fn attach(t: *TestContext, replica_index: u8) void {
+        const replica = &t.cluster.replicas[replica_index];
+        assert(replica.event_callback.? != &on_event);
+        forward = replica.event_callback;
+        replica.event_callback = &on_event;
+    }
+
+    fn on_event(replica: *const Cluster.Replica, event: vsr.ReplicaEvent) void {
+        if (event == .message_sent) {
+            const message = event.message_sent;
+            if (message.header.command == .get_blocks) get_blocks_sent[replica.replica] += 1;
+            if (message.header.into(.prepare_ok)) |header| {
+                if (replica.replica == acker and header.op > checkpoint_2_prepare_ok_max) {
+                    if (ack_op == null) {
+                        const storage = replica.superblock.storage;
+                        ack_op = header.op;
+                        ack_unflushed = storage.unflushed_writes.items.len;
+                        ack_synchronous_pending = storage.synchronous_writes_pending();
+                        ack_flushed = storage.completed_writes_flushed();
+                    }
+                    ack_op_max = @max(ack_op_max, header.op);
+                }
+            }
+        }
+        forward.?(replica, event);
+    }
+};
+
+const SyncAckOptions = struct {
+    seed: u64,
+    platform: enum {
+        /// `IO.dsync_all = false`: a power loss may lose grid writes that completed since the last
+        /// synchronous write or flush.
+        macos,
+        /// `IO.dsync_all = true` (Linux and Windows): every completed write is on stable storage.
+        /// This is the simulator's stock behavior.
+        dsync_all,
+    } = .macos,
+    /// macOS: how many of the newest unflushed grid writes C loses with its power.
+    lost_max: usize = std.math.maxInt(usize),
+    /// When C loses power.
+    power_loss_at: union(enum) {
+        /// In the tick in which C sends the acknowledgement.
+        ack_sent,
+        /// Once A has received and counted the acknowledgement. C may have flushed by then.
+        ack_counted,
+        /// Control: one tick before C sends it (known from a run with the same seed), so C has not
+        /// vouched for anything yet.
+        before_ack: struct { ack_tick: u64 },
+    } = .ack_sent,
+    /// B executes slowly, so it is still a checkpoint behind.
+    b_slow: bool = true,
+    /// Whether A's machine is lost for good.
+    a_lost: bool = true,
+    /// After the cluster settles, replace A as docs/operating/recovering.md describes.
+    a_replaced: bool = false,
+    /// How long the cluster must go without a single reply before it counts as stalled.
+    idle_ticks_max: usize = 30_000,
+    verbose: bool = false,
+};
+
+const SyncAckResult = struct {
+    /// Tick (since C returned) in which C first vouched for checkpoint_2.
+    ack_tick: u64 = 0,
+    /// Grid writes that were not on stable storage when C vouched for checkpoint_2.
+    ack_unflushed: usize = 0,
+    /// Synchronous writes queued ahead of the acknowledgement. On macOS these would run first and
+    /// flush the file, so only `ack_synchronous_pending == 0` counts as vulnerable.
+    ack_synchronous_pending: usize = 0,
+    lost: usize = 0,
+    /// Lost blocks that neither B nor C holds in the end.
+    lost_everywhere: usize = 0,
+    /// How many of the ops which B needs in order to rebuild checkpoint_2 by itself were replaced
+    /// in its log by newer ones.
+    b_overwritten: usize = 0,
+    requests: usize = 0,
+    replies: usize = 0,
+    replies_after_replacement: usize = 0,
+
+    fn vulnerable(result: SyncAckResult) bool {
+        return result.ack_unflushed > 0 and result.ack_synchronous_pending == 0;
+    }
+
+    fn stalled(result: SyncAckResult) bool {
+        return result.replies < result.requests;
+    }
+};
+
+fn sync_ack_then_power_loss(options: SyncAckOptions) !SyncAckResult {
+    const requests_total = 120;
+    const phase_ticks_max = 60_000;
+    const Log = struct {
+        verbose: bool,
+        fn print(log_: @This(), comptime fmt: []const u8, args: anytype) void {
+            if (log_.verbose) std.debug.print(fmt, args);
+        }
+        fn state(log_: @This(), t: *TestContext, replicas: []const u8, names: []const u8) void {
+            for (replicas, names) |replica_index, name| {
+                const r = &t.cluster.replicas[replica_index];
+                log_.print("  {c}: status={s} view={} checkpoint={} commit={}/{} head={} " ++
+                    "tables_synced={} blocks_wanted={} get_blocks_sent={}\n", .{
+                    name,
+                    @tagName(r.status),
+                    r.view,
+                    r.op_checkpoint(),
+                    r.commit_min,
+                    r.commit_max,
+                    r.op,
+                    r.sync_tables == null and r.grid_repair_tables.executing() == 0,
+                    r.grid.blocks_missing.faulty_blocks.count() + r.grid.read_global_queue.count(),
+                    SyncAckProbe.get_blocks_sent[r.replica],
+                });
+            }
+        }
+    };
+    const out: Log = .{ .verbose = options.verbose };
+    var result: SyncAckResult = .{ .requests = requests_total };
+
+    const t = try TestContext.init(.{ .replica_count = 3, .seed = options.seed });
+    defer t.deinit();
+    for (t.cluster.storages) |*storage| storage.power_loss_model = options.platform == .macos;
+
+    var clients = t.clients(.{});
+    const a = t.replica(.A0);
+    const b = t.replica(.B1);
+    const c = t.replica(.B2);
+    const b_replica = &t.cluster.replicas[b.index()];
+    const c_replica = &t.cluster.replicas[c.index()];
+    const b_storage = &t.cluster.storages[b.index()];
+    const c_storage = &t.cluster.storages[c.index()];
+    SyncAckProbe.reset(c.index());
+
+    // C is offline for longer than one checkpoint. A and B carry on.
+    c.stop();
+    try clients.request(checkpoint_1_trigger, checkpoint_1_trigger);
+
+    // B's disk becomes slow at compaction. B still logs and acknowledges prepares, but falls behind
+    // in executing them.
+    if (options.b_slow) b_storage.options.grid_write_latency_extra = .ms(3_600_000);
+
+    // A reaches checkpoint_2. B logged every op up to it, so B could still rebuild it.
+    try clients.request(checkpoint_2_trigger, checkpoint_2_trigger);
+    try expectEqual(a.op_checkpoint(), checkpoint_2);
+    if (options.b_slow) {
+        try expectEqual(b.op_checkpoint(), checkpoint_1);
+        try expect(b.commit() < checkpoint_2);
+    }
+
+    // C returns and state syncs to checkpoint_2, while clients keep sending requests.
+    clients.request_later(requests_total);
+    c_storage.unflushed_writes_persist(); // Opening the file flushes it (darwin.zig:1109).
+    try c.open();
+    SyncAckProbe.attach(t, c.index());
+    if (options.power_loss_at == .before_ack) {
+        for (0..options.power_loss_at.before_ack.ack_tick - 1) |_| clients.tick_requests();
+        try expect(SyncAckProbe.ack_op == null);
+        try expect(c_replica.sync_tables != null);
+        result.ack_unflushed = c_storage.unflushed_writes.items.len;
+        out.print("C has not acknowledged past op {} yet: unflushed_blocks={}\n", .{
+            checkpoint_2_prepare_ok_max,
+            result.ack_unflushed,
+        });
+    } else {
+        while (SyncAckProbe.ack_op == null) {
+            clients.tick_requests();
+            result.ack_tick += 1;
+            if (result.ack_tick == phase_ticks_max) return error.NoAcknowledgement;
+        }
+        result.ack_unflushed = SyncAckProbe.ack_unflushed;
+        result.ack_synchronous_pending = SyncAckProbe.ack_synchronous_pending;
+        out.print("C acknowledged ops {}..{}: unflushed_blocks={} synchronous_writes_queued={}\n", .{
+            SyncAckProbe.ack_op.?,
+            SyncAckProbe.ack_op_max,
+            result.ack_unflushed,
+            result.ack_synchronous_pending,
+        });
+        // Table sync is what releases the acknowledgement, unless checkpoint_2 is already durable.
+        if (options.b_slow) try expect(c_replica.sync_tables == null);
+        // The storage interface agrees that something still has to be flushed.
+        if (result.ack_unflushed > 0) assert(!SyncAckProbe.ack_flushed);
+        if (options.power_loss_at == .ack_counted) {
+            // B is a checkpoint behind and withholds its own acknowledgements past this op, so A can
+            // only commit a newer one by counting C's.
+            assert(options.b_slow);
+            for (0..phase_ticks_max) |_| {
+                if (a.commit_max() > checkpoint_2_prepare_ok_max) break;
+                clients.tick_requests();
+            } else return error.AcknowledgementNotCounted;
+            out.print("A counted it: commit_max={}, while C still has unflushed_blocks={}\n", .{
+                a.commit_max(),
+                c_storage.unflushed_writes.items.len,
+            });
+        }
+    }
+    if (c.op_checkpoint() != checkpoint_2) return error.UnexpectedCheckpoint;
+
+    // C loses power.
+    const Block = struct { address: u64, checksum: u128 };
+    var lost: std.ArrayListUnmanaged(Block) = .empty;
+    defer lost.deinit(allocator);
+    c.stop();
+    const unflushed_at_crash = c_storage.unflushed_writes.items.len;
+    if (options.platform == .macos) {
+        const unflushed = c_storage.unflushed_writes.items;
+        for (unflushed[unflushed.len -| options.lost_max..]) |write| {
+            try lost.append(allocator, .{ .address = write.address, .checksum = write.checksum });
+        }
+        c_storage.power_loss(options.lost_max);
+    }
+    result.lost = lost.items.len;
+    out.print("C loses power: {} of {} unflushed blocks lost\n", .{
+        result.lost, unflushed_at_crash,
+    });
+
+    // If A counts C's acknowledgement, checkpoint_2 looks durable. Then B accepts newer prepares
+    // over the ops which it needs in order to rebuild checkpoint_2 itself.
+    for (0..500) |_| clients.tick_requests();
+    for (checkpoint_1 + 1..checkpoint_2_trigger + 1) |op| {
+        if (b_replica.journal.header_with_op(op + slot_count)) |header| {
+            result.b_overwritten += @intFromBool(b_replica.journal.has_prepare(header));
+        }
+    }
+    out.print("A: commit_max={}. B: checkpoint={}, executed up to op {}, " ++
+        "{} of the ops it needs to rebuild checkpoint {} are overwritten\n", .{
+        a.commit_max(),
+        b.op_checkpoint(),
+        b.commit(),
+        result.b_overwritten,
+        checkpoint_2,
+    });
+
+    // B restarts, with its disk back to normal.
+    b.stop();
+    b_storage.options.grid_write_latency_extra = .{ .ns = 0 };
+    b_storage.unflushed_writes_persist();
+    try b.open();
+    SyncAckProbe.attach(t, b.index());
+    for (0..phase_ticks_max) |_| {
+        clients.tick_requests();
+        if (b.op_checkpoint() >= checkpoint_2) break;
+    } else return error.NoSync;
+    out.print("B restarts and reaches checkpoint {} ({s})\n", .{
+        b.op_checkpoint(),
+        if (b_replica.superblock.working.vsr_state.sync_op_max > 0)
+            "state sync from A, blocks still to be fetched"
+        else
+            "rebuilt from its own log",
+    });
+
+    if (options.a_lost) {
+        // One machine of three is lost for good. The cluster is meant to survive that.
+        a.stop();
+        out.print("A is lost for good (replies so far: {})\n", .{clients.replies()});
+    }
+
+    // C's power returns.
+    try c.open();
+    SyncAckProbe.attach(t, c.index());
+    out.print("C's power returns\n", .{});
+
+    const settle = struct {
+        fn settle(clients_: *TestClients, idle_ticks_max: usize) usize {
+            var idle_ticks: usize = 0;
+            while (idle_ticks < idle_ticks_max and clients_.replies() < clients_.requests) {
+                if (idle_ticks == idle_ticks_max - @divFloor(idle_ticks_max, 5)) {
+                    SyncAckProbe.get_blocks_sent_before = SyncAckProbe.get_blocks_sent;
+                }
+                const replies_before = clients_.replies();
+                clients_.tick_requests();
+                idle_ticks = if (clients_.replies() == replies_before) idle_ticks + 1 else 0;
+            }
+            return idle_ticks;
+        }
+    }.settle;
+    const idle_ticks = settle(&clients, options.idle_ticks_max);
+    result.replies = clients.replies();
+
+    for (lost.items) |block| {
+        const on_b = block_on_disk(b_storage, block.address, block.checksum);
+        const on_c = block_on_disk(c_storage, block.address, block.checksum);
+        result.lost_everywhere += @intFromBool(!on_b and !on_c);
+        if (!on_b and !on_c) {
+            out.print("  block address={} checksum={x:0>32} is on neither B nor C\n", .{
+                block.address, block.checksum,
+            });
+        }
+    }
+    out.state(t, &.{ b.index(), c.index() }, "BC");
+    out.print("replies={}/{}, the last {}s without any (simulated)\n", .{
+        result.replies,
+        result.requests,
+        idle_ticks * constants.tick_ms / std.time.ms_per_s,
+    });
+    if (result.stalled()) {
+        var clients_waiting: usize = 0;
+        for (clients.clients.const_slice()) |index| {
+            const client = &(t.cluster.clients[index] orelse continue);
+            clients_waiting += @intFromBool(client.request_inflight != null);
+        }
+        const sent = &SyncAckProbe.get_blocks_sent;
+        const sent_before = &SyncAckProbe.get_blocks_sent_before;
+        out.print("in the last {}s of that: get_blocks sent by B={} C={}, " ++
+            "clients with an unanswered request={}/{}\n", .{
+            @divFloor(options.idle_ticks_max, 5) * constants.tick_ms / std.time.ms_per_s,
+            sent[b.index()] - sent_before[b.index()],
+            sent[c.index()] - sent_before[c.index()],
+            clients_waiting,
+            clients.clients.count(),
+        });
+    }
+
+    if (options.a_replaced) {
+        assert(options.a_lost);
+        try a.open_reformat();
+        for (0..options.idle_ticks_max) |_| {
+            if (a.health() == .up) break;
+            clients.tick_requests();
+        }
+        _ = settle(&clients, options.idle_ticks_max);
+        result.replies_after_replacement = clients.replies();
+        out.print("A's machine is replaced and runs `recover`: A is {s}, replies={}/{}\n", .{
+            @tagName(a.health()),
+            result.replies_after_replacement,
+            result.requests,
+        });
+    }
+    return result;
+}
+
+fn block_on_disk(storage: anytype, address: u64, checksum: u128) bool {
+    const offset = vsr.Zone.grid.offset((address - 1) * constants.block_size);
+    const sector = @divExact(offset, constants.sector_size);
+    if (!storage.memory_written.isSet(sector) or storage.faults.isSet(sector)) return false;
+    const header = std.mem.bytesAsValue(
+        vsr.Header.Block,
+        storage.memory[offset..][0..@sizeOf(vsr.Header)],
+    );
+    return header.checksum == checksum;
+}
+
+test "Cluster: unflushed sync ack: timeline" {
+    if (sync_ack_skip("timeline")) return error.SkipZigTest;
+    const seed = sync_ack_env("SYNC_ACK_SEED", 123);
+    const idle_ticks_max = sync_ack_env("SYNC_ACK_IDLE_TICKS", 30_000);
+
+    std.debug.print("\n--- 1. macOS: C loses power after A counted its acknowledgement\n", .{});
+    const main = try sync_ack_then_power_loss(.{
+        .seed = seed,
+        .idle_ticks_max = idle_ticks_max,
+        .power_loss_at = .ack_counted,
+        .a_replaced = true,
+        .verbose = true,
+    });
+    std.debug.print("--- 2. control, Linux and Windows: same faults, writes are synchronous\n", .{});
+    const synchronous = try sync_ack_then_power_loss(.{
+        .seed = seed,
+        .idle_ticks_max = idle_ticks_max,
+        .power_loss_at = .ack_counted,
+        .platform = .dsync_all,
+        .a_replaced = true,
+        .verbose = true,
+    });
+    std.debug.print("--- 3. control: same loss one tick before C would acknowledge\n", .{});
+    const early = try sync_ack_then_power_loss(.{
+        .seed = seed,
+        .idle_ticks_max = idle_ticks_max,
+        .power_loss_at = .{ .before_ack = .{ .ack_tick = main.ack_tick } },
+        .verbose = true,
+    });
+    std.debug.print("STALLED: macos={} synchronous={} lost_before_ack={}\n", .{
+        main.stalled(), synchronous.stalled(), early.stalled(),
+    });
+}
+
+test "Cluster: unflushed sync ack: sweep" {
+    if (sync_ack_skip("sweep")) return error.SkipZigTest;
+    const Case = enum {
+        /// Requests, crashes and restarts only. Every replica runs at normal speed.
+        level_0_public_api,
+        /// Also slows B down and picks the moment of the crash. Nothing that completed is lost.
+        level_1_controlled_timing,
+        /// Also loses what macOS had not flushed when the power failed.
+        level_2_unflushed_lost,
+        /// As level 2, but only the single newest write is lost.
+        level_2_last_write_lost,
+        /// As level 2, but the power fails only after A has counted the acknowledgement.
+        level_2_lost_after_counted,
+        control_lost_before_ack,
+        control_a_survives,
+    };
+    const seed_first = sync_ack_env("SYNC_ACK_SEED", 1);
+    const seed_count = sync_ack_env("SYNC_ACK_SEEDS", 1);
+    for (seed_first..seed_first + seed_count) |seed| {
+        var ack_tick: ?u64 = null;
+        for ([_]Case{
+            .level_0_public_api,
+            .level_1_controlled_timing,
+            .level_2_unflushed_lost,
+            .level_2_last_write_lost,
+            .level_2_lost_after_counted,
+            .control_lost_before_ack,
+            .control_a_survives,
+        }) |case| {
+            var options: SyncAckOptions = .{ .seed = seed };
+            switch (case) {
+                .level_0_public_api => {
+                    options.platform = .dsync_all;
+                    options.b_slow = false;
+                },
+                .level_1_controlled_timing => options.platform = .dsync_all,
+                .level_2_unflushed_lost => {},
+                .level_2_last_write_lost => options.lost_max = 1,
+                .level_2_lost_after_counted => options.power_loss_at = .ack_counted,
+                .control_lost_before_ack => options.power_loss_at = .{
+                    .before_ack = .{ .ack_tick = ack_tick orelse continue },
+                },
+                .control_a_survives => options.a_lost = false,
+            }
+            const result = sync_ack_then_power_loss(options) catch |err| {
+                std.debug.print("RESULT seed={} case={s} error={s}\n", .{
+                    seed, @tagName(case), @errorName(err),
+                });
+                continue;
+            };
+            if (case == .level_2_unflushed_lost) ack_tick = result.ack_tick;
+            std.debug.print("RESULT seed={} case={s} unflushed={} queued={} " ++
+                "lost={} lost_everywhere={} b_overwritten={} replies={}/{} stalled={}\n", .{
+                seed,
+                @tagName(case),
+                result.ack_unflushed,
+                result.ack_synchronous_pending,
+                result.lost,
+                result.lost_everywhere,
+                result.b_overwritten,
+                result.replies,
+                result.requests,
+                result.stalled(),
+            });
+        }
+    }
+}
+
+test "Cluster: unflushed sync ack: window" {
+    if (sync_ack_skip("window")) return error.SkipZigTest;
+    // How long do blocks stay unflushed after C has vouched for them, if the power stays on?
+    const seed_first = sync_ack_env("SYNC_ACK_SEED", 1);
+    const seed_count = sync_ack_env("SYNC_ACK_SEEDS", 1);
+    for (seed_first..seed_first + seed_count) |seed| {
+        const t = try TestContext.init(.{ .replica_count = 3, .seed = seed });
+        defer t.deinit();
+        for (t.cluster.storages) |*storage| storage.power_loss_model = true;
+
+        var clients = t.clients(.{});
+        const b = t.replica(.B1);
+        const c = t.replica(.B2);
+        const c_storage = &t.cluster.storages[c.index()];
+        SyncAckProbe.reset(c.index());
+        c.stop();
+        try clients.request(checkpoint_1_trigger, checkpoint_1_trigger);
+        t.cluster.storages[b.index()].options.grid_write_latency_extra = .ms(3_600_000);
+        try clients.request(checkpoint_2_trigger, checkpoint_2_trigger);
+        clients.request_later(120);
+        c_storage.unflushed_writes_persist();
+        try c.open();
+        SyncAckProbe.attach(t, c.index());
+        while (SyncAckProbe.ack_op == null) clients.tick_requests();
+        const unflushed = SyncAckProbe.ack_unflushed;
+        const persisted = c_storage.unflushed_writes_persisted;
+        var ticks: usize = 0;
+        while (unflushed > 0 and c_storage.unflushed_writes_persisted == persisted) : (ticks += 1) {
+            if (c_storage.unflushed_writes.items.len == 0) break; // Flushed in the same tick.
+            clients.tick_requests();
+        }
+        std.debug.print("WINDOW seed={} unflushed={} queued={} window_ms={} " ++
+            "network_one_way_ms_mean={} min={}\n", .{
+            seed,
+            unflushed,
+            SyncAckProbe.ack_synchronous_pending,
+            ticks * constants.tick_ms,
+            t.cluster.network.packet_simulator.options.one_way_delay_mean.to_ms(),
+            t.cluster.network.packet_simulator.options.one_way_delay_min.to_ms(),
+        });
+    }
+}
+
+/// Tests are selected when the binary is built. This selects one of ours when it runs.
+fn sync_ack_skip(name: []const u8) bool {
+    const selected = std.testing.environ.getPosix("SYNC_ACK_TEST") orelse return false;
+    return !std.mem.eql(u8, selected, name);
+}
+
+fn sync_ack_env(name: []const u8, default: u64) u64 {
+    const value = std.testing.environ.getPosix(name) orelse return default;
+    return std.fmt.parseInt(u64, value, 10) catch @panic("invalid environment variable");
+}
HARNESS_PATCH_END
}

# Prototype fix. Applied only to the second tree, and only with --with-fix.
fix_patch() { cat <<'FIX_PATCH_END'
--- a/src/vsr/replica.zig
+++ b/src/vsr/replica.zig
@@ -337,6 +337,16 @@
 
         /// Flush grid writes before the superblock references the written blocks.
         checkpoint_flush: Storage.Flush = undefined,
+        /// Set while the checkpoint waits for `sync_tables_flush`, before it can start its own.
+        checkpoint_flush_waiting: bool = false,
+
+        /// Flush synced blocks before acknowledging the prepares which vouch for them.
+        sync_tables_flush: Storage.Flush = undefined,
+        /// Whether every table synced so far is flushed (or will be, by the flush in progress).
+        sync_tables_flushed: bool = false,
+
+        /// At most one flush is in progress at a time.
+        flushing: enum { none, checkpoint, sync_tables } = .none,
 
         grid: Grid,
         grid_reads: IOPSType(BlockRead, constants.grid_repair_reads_max) = .{},
@@ -5142,7 +5152,12 @@
 
             if (self.superblock.storage.completed_writes_flushed()) {
                 self.commit_dispatch_resume();
+            } else if (self.flushing == .sync_tables) {
+                assert(!self.checkpoint_flush_waiting);
+                self.checkpoint_flush_waiting = true; // See `sync_tables_flush_callback`.
             } else {
+                assert(self.flushing == .none);
+                self.flushing = .checkpoint;
                 self.superblock.storage.flush_sectors(
                     commit_checkpoint_data_flush_callback,
                     &self.checkpoint_flush,
@@ -5152,6 +5167,8 @@
 
         fn commit_checkpoint_data_flush_callback(flush: *Storage.Flush) void {
             const self: *Replica = @alignCast(@fieldParentPtr("checkpoint_flush", flush));
+            assert(self.flushing == .checkpoint);
+            self.flushing = .none;
             assert(self.commit_stage == .checkpoint_data);
             assert(self.commit_stage.checkpoint_data.count() ==
                 CommitStage.CheckpointDataProgress.len);
@@ -10844,6 +10861,7 @@
                     const enqueue_result =
                         self.grid.blocks_missing.sync_table(table, table_bitset, &table_info);
 
+                    self.sync_tables_flushed = false;
                     switch (enqueue_result) {
                         .insert => self.trace.start(.{ .replica_sync_table = .{
                             .index = self.grid_repair_tables.index(table),
@@ -10891,6 +10909,24 @@
                     };
                     self.sync_enqueue_tables(); // Recursion depth never exceeds one.
                 } else {
+                    // The blocks are written, but if grid writes are not synchronous then they are
+                    // not necessarily on stable storage. The withheld prepare_oks vouch for them,
+                    // so the grid only counts as synced after a flush.
+                    if (!self.superblock.storage.completed_writes_flushed() and
+                        !(self.sync_tables_flushed and self.flushing != .sync_tables))
+                    {
+                        // Otherwise `repair()` retries, by way of `sync_reclaim_tables()`.
+                        if (self.flushing == .none) {
+                            self.flushing = .sync_tables;
+                            self.sync_tables_flushed = true;
+                            self.superblock.storage.flush_sectors(
+                                sync_tables_flush_callback,
+                                &self.sync_tables_flush,
+                            );
+                        }
+                        return;
+                    }
+                    self.sync_tables_flushed = false;
                     self.sync_tables = null;
                     self.sync_tables_op_range = null;
 
@@ -10901,6 +10937,19 @@
             }
         }
 
+        fn sync_tables_flush_callback(flush: *Storage.Flush) void {
+            const self: *Replica = @alignCast(@fieldParentPtr("sync_tables_flush", flush));
+            assert(self.flushing == .sync_tables);
+            self.flushing = .none;
+
+            if (self.checkpoint_flush_waiting) {
+                self.checkpoint_flush_waiting = false;
+                self.commit_checkpoint_data_flush();
+            }
+            // Does nothing if another state sync started in the meantime.
+            self.sync_reclaim_tables();
+        }
+
         fn sync_reclaim_tables(self: *Replica) void {
             assert((self.sync_tables == null) == (self.sync_tables_op_range == null));
 
FIX_PATCH_END
}

main "$@"
