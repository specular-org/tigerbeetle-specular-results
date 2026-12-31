//! Directed scenarios for the TLA+ model of VSR (Specular harness, Phase 2.5).
//!
//! The tests in `replica_test.zig` already drive most actions of the model. The tests here add
//! what is missing: for every scenario of the modeling brief and every ledger row that is marked
//! for model checking (D-1, D-2, ...) one execution that reaches the trigger path.
//!
//! Rules:
//! - Only the environment is controlled: crashes and restarts, the storage (latency, torn, lost
//!   and corrupt writes, a disk that hangs), the network (which messages pass on which link), the
//!   clock of the operating system, and what clients send. No test changes the state of a replica.
//! - Every test checks itself that the trigger was reached. It fails if it was not.
//! - `fact()` prints what a test has measured and no event of the model shows. It is not a part of
//!   the trace.
const std = @import("std");
const assert = std.debug.assert;
const expect = std.testing.expect;
const expectEqual = std.testing.expectEqual;

const stdx = @import("stdx");
const constants = @import("../constants.zig");
const vsr = @import("../vsr.zig");
const tla = @import("tla_trace.zig");
const Message = @import("../message_pool.zig").MessagePool.Message;
const Storage = @import("../testing/storage.zig").Storage;
const StorageInstant = @FieldType(Storage.Write, "ready_at");

const replica_test = @import("replica_test.zig");
const Cluster = replica_test.Cluster;
const ProcessSelector = replica_test.ProcessSelector;
const TestClients = replica_test.TestClients;
const TestContext = replica_test.TestContext;
const TestReplicas = replica_test.TestReplicas;
const releases = replica_test.releases;

const slot_count = constants.journal_slot_count;
const pipeline_max = constants.pipeline_prepare_queue_max;
const checkpoint_1 = vsr.Checkpoint.checkpoint_after(0);
const checkpoint_2 = vsr.Checkpoint.checkpoint_after(checkpoint_1);
const checkpoint_1_trigger = vsr.Checkpoint.trigger_for_checkpoint(checkpoint_1).?;
const checkpoint_2_trigger = vsr.Checkpoint.trigger_for_checkpoint(checkpoint_2).?;
const checkpoint_2_prepare_max = vsr.Checkpoint.prepare_max_for_checkpoint(checkpoint_2).?;

// -------------------------------------------------------------------------------------------------
// Helpers

/// Bounds a loop that waits for a condition.
const Wait = struct {
    t: *TestContext,
    ticks: u32 = 0,

    fn tick(wait: *Wait) !void {
        wait.ticks += 1;
        if (wait.ticks > 60_000) {
            print(wait.t);
            return error.WaitedTooLong;
        }
        _ = wait.t.tick();
    }
};

/// Prints "fact: <name> <key>=<value> ..." to the log of the scenario.
fn fact(comptime name: []const u8, values: anytype) void {
    std.debug.print("fact: " ++ name, .{});
    inline for (@typeInfo(@TypeOf(values)).@"struct".fields) |field| {
        std.debug.print(" {s}={}", .{ field.name, @field(values, field.name) });
    }
    std.debug.print("\n", .{});
}

fn print(t: *TestContext) void {
    for (t.cluster.replicas, t.cluster.replica_health, 0..) |*replica, health, index| {
        if (health == .up) {
            std.debug.print("replica {}: {s} view={} log_view={} op={} commit={}..{} " ++
                "checkpoint={}\n", .{
                index,
                @tagName(replica.status),
                replica.view,
                replica.log_view,
                replica.op,
                replica.commit_min,
                replica.commit_max,
                replica.op_checkpoint(),
            });
        } else {
            std.debug.print("replica {}: {s}\n", .{ index, @tagName(health) });
        }
    }
}

fn select(index: usize) ProcessSelector {
    return switch (index) {
        0 => .R0,
        1 => .R1,
        2 => .R2,
        3 => .R3,
        4 => .R4,
        5 => .R5,
        else => unreachable,
    };
}

/// A set of writes to the disk of a replica.
const Writes = struct {
    zone: vsr.Zone,
    /// The writes that begin here, or all writes to the zone.
    offset: ?u64 = null,

    const headers: Writes = .{ .zone = .wal_headers };
    const replies: Writes = .{ .zone = .client_replies };
    const grid: Writes = .{ .zone = .grid };

    fn prepare(op: u64) Writes {
        return .{
            .zone = .wal_prepares,
            .offset = (op % slot_count) * constants.message_size_max,
        };
    }

    fn contains(writes: Writes, write: *const Storage.Write) bool {
        if (write.zone != writes.zone) return false;
        return writes.offset == null or writes.offset.? == write.offset;
    }

    fn pending(writes: Writes, storage: *const Storage) bool {
        for (storage.writes.items) |write| {
            if (writes.contains(write)) return true;
        }
        return false;
    }
};

const never: StorageInstant = .{ .ns = std.math.maxInt(u64) };

/// The disk delays these writes and completes all others. Has to be called before every tick; a
/// write that is not named any more completes in the next one.
fn delay(storage: *Storage, delayed: []const Writes) void {
    var writes: stdx.BoundedArrayType(*Storage.Write, 128) = .{};
    while (storage.writes.pop()) |write| {
        const matches = for (delayed) |set| {
            if (set.contains(write)) break true;
        } else false;
        if (matches) {
            write.ready_at = never;
        } else if (write.ready_at.ns == never.ns) {
            write.ready_at = .{ .ns = 0 };
        }
        writes.push(write);
    }
    for (writes.const_slice()) |write| storage.writes.push(write);
}

/// The disk accepts reads, writes and flushes, but completes nothing. Has to be called before
/// every tick.
fn hang(storage: *Storage) void {
    delay(storage, &.{
        .{ .zone = .superblock },
        .{ .zone = .wal_headers },
        .{ .zone = .wal_prepares },
        .{ .zone = .client_replies },
        .{ .zone = .grid },
    });
    var reads: stdx.BoundedArrayType(*Storage.Read, 128) = .{};
    while (storage.reads.pop()) |read| {
        read.ready_at = never;
        reads.push(read);
    }
    for (reads.const_slice()) |read| storage.reads.push(read);
    if (storage.flush) |flush| flush.ready_at = never;
}

/// The view of the prepare of `op` on the disk, in the ring of the prepares and in the ring of
/// the redundant headers.
const OnDisk = struct { prepare: ?u32, header: ?u32 };

fn on_disk(storage: *const Storage, op: u64) OnDisk {
    const slot: usize = @intCast(op % slot_count);
    const prepare = &storage.wal_prepares()[slot].header;
    const header = &storage.wal_headers()[slot];
    return .{
        .prepare = if (prepare.operation != .reserved and prepare.op == op) prepare.view else null,
        .header = if (header.operation != .reserved and header.op == op) header.view else null,
    };
}

/// The client sends its next request (the first one is its registration).
fn send(t: *TestContext, c: *TestClients, client_index: usize) void {
    t.client_requests[client_index] += 1;
    c.requests += 1;
    send_next(t, client_index);
}

fn send_next(t: *TestContext, client_index: usize) void {
    const client = &t.cluster.clients[client_index].?;
    assert(client.request_inflight == null);
    if (client.request_number == 0) return t.cluster.register(client_index);
    send_sized(t, client_index, 123);
}

/// The reply has the size of the request. A damaged sector of the client replies is only noticed
/// if the reply fills it, because the padding is not checked.
fn send_sized(t: *TestContext, client_index: usize, body_size: u32) void {
    const client = &t.cluster.clients[client_index].?;
    const message = client.get_message();
    @memset(message.buffer[@sizeOf(vsr.Header)..][0..body_size], 42);
    t.cluster.request(client_index, .echo, message, body_size);
}

fn send_full_sector(t: *TestContext, c: *TestClients, client_index: usize) void {
    t.client_requests[client_index] += 1;
    c.requests += 1;
    send_sized(t, client_index, constants.sector_size - @sizeOf(vsr.Header));
}

/// The clients have more to do: `requests` in total, as in `TestClients.request()`.
fn demand(t: *TestContext, c: *TestClients, requests: usize) void {
    while (c.requests < requests) {
        for (c.clients.const_slice()) |client_index| {
            if (c.requests == requests) break;
            t.client_requests[client_index] += 1;
            c.requests += 1;
        }
    }
}

/// Every idle client sends its next request, if it has any left.
fn send_demanded(t: *TestContext, c: *const TestClients) void {
    for (c.clients.const_slice()) |client_index| {
        const client = if (t.cluster.clients[client_index]) |*client| client else continue;
        if (client.request_inflight != null) continue;
        if (t.client_requests[client_index] > client.request_number) send_next(t, client_index);
    }
}

/// The sector of the redundant headers that has the header of `op`.
fn header_sector(op: u64) u64 {
    const headers_per_sector = @divExact(constants.sector_size, @sizeOf(vsr.Header));
    return @divFloor(op % slot_count, headers_per_sector);
}

fn faulty(t: *TestContext, replica: TestReplicas, op: u64) bool {
    const journal = &t.cluster.replicas[replica.index()].journal;
    return journal.faulty.bit(journal.slot_for_op(op));
}

// -------------------------------------------------------------------------------------------------
// Baseline: a path of the view change that the tests in `replica_test.zig` do not take

test "TLA: view-change: new primary lacks headers" {
    // A vote has only the headers of the last ops. B1 has missed more of them, so it has to ask for
    // the headers in between. When the last one arrives, `repair()` first tries to commit, and only
    // then makes the new view durable.
    const t = try TestContext.init(.{ .replica_count = 3, .client_count = 2 });
    defer t.deinit();

    var c = t.clients(.{});
    try c.request(4, 4);

    const a0 = t.replica(.A0);
    const b1 = t.replica(.B1);
    const b1_replica = &t.cluster.replicas[b1.index()];
    b1.drop_all(.R_, .bidirectional);
    const commit = 4 + 2 * constants.view_headers_max;
    try expect(commit < checkpoint_1_trigger);
    try c.request(commit, commit);
    try expectEqual(b1.op_head(), 4);

    a0.stop();
    b1.pass_all(.R_, .bidirectional);
    var wait: Wait = .{ .t = t };
    while (!b1_replica.join_view_quorum) try wait.tick();
    try expectEqual(b1.op_head(), commit);
    try expect(b1_replica.journal.header_with_op(5) == null);
    try expect(b1_replica.commit_min < b1_replica.commit_max);

    try c.request(commit + 2, commit + 2);
    try expectEqual(b1.role(), .primary);
}

/// A prepares op 5 alone, and `slow`, a part of this write, hangs. The others elect a new primary
/// and prepare another op 5. A installs its header while the slot is still being written, so it
/// cannot write the new prepare yet. When the old write ends, A has to notice that it is outdated.
fn stale_write(slow: Writes) !void {
    const t = try TestContext.init(.{ .replica_count = 3 });
    defer t.deinit();

    var c = t.clients(.{});
    try c.request(4, 4);
    t.run();

    const a = t.replica(.A0);
    const b1 = t.replica(.B1);
    const b2 = t.replica(.B2);
    const a_journal = &t.cluster.replicas[a.index()].journal;
    const storage = &t.cluster.storages[a.index()];
    t.replica(.R_).drop_all(.R_, .bidirectional);
    send(t, &c, 0);
    var wait: Wait = .{ .t = t };
    while (!slow.pending(storage)) {
        delay(storage, &.{slow});
        try wait.tick();
    }

    b1.pass_all(select(b2.index()), .bidirectional);
    wait = .{ .t = t };
    while (b1.commit() < 5) {
        delay(storage, &.{slow});
        try wait.tick();
    }
    a.pass_all(.R_, .bidirectional);
    wait = .{ .t = t };
    while (a_journal.header_with_op(5) == null or a_journal.header_with_op(5).?.view == 1) {
        delay(storage, &.{slow});
        try wait.tick();
    }
    // The new prepare arrives in this time.
    for (0..100) |_| {
        delay(storage, &.{slow});
        try wait.tick();
    }
    try expect(slow.pending(storage));

    delay(storage, &.{});
    try c.request(6, 6);
    t.run();
    try expectEqual(t.replica(.R_).commit(), 6);
    try expectEqual(on_disk(storage, 5).prepare, b1.view());
    try expectEqual(on_disk(storage, 5).header, b1.view());
}

test "TLA: view-change: outdated prepare write ends" {
    try stale_write(Writes.prepare(5));
}

test "TLA: view-change: outdated header write ends" {
    try stale_write(Writes.headers);
}

test "TLA: view-change: view not durable yet" {
    // The primary is lost, and the superblock write for the new view hangs on B2. Until it ends, B2
    // may not tell the others anything about this view, neither with a join_view nor with an
    // exit_view when it gives up waiting. Its own vote counts at once.
    const t = try TestContext.init(.{ .replica_count = 3 });
    defer t.deinit();

    var c = t.clients(.{});
    try c.request(4, 4);

    const b2 = t.replica(.B2);
    const b2_replica = &t.cluster.replicas[b2.index()];
    const storage = &t.cluster.storages[b2.index()];
    t.replica(.A0).stop();
    var wait: Wait = .{ .t = t };
    while (b2_replica.status != .view_change or
        !b2_replica.exit_view_from_all_replicas.is_set(b2.index()))
    {
        delay(storage, &.{.{ .zone = .superblock }});
        try wait.tick();
    }
    try expect(b2_replica.view > b2_replica.superblock.working.vsr_state.view);

    delay(storage, &.{});
    try c.request(6, 6);
    try expect(t.replica(.A0).index() != b2.index() or b2.status() == .normal);
}

// -------------------------------------------------------------------------------------------------
// Scenario 1: WAL recovery and the right to nack

test "TLA: recovery: crash between prepare and header write, header fixed" {
    // The prepare is intact and its redundant header is missing, so the header is written at the
    // restart, and the replica goes on as before.
    const t = try TestContext.init(.{ .replica_count = 3, .client_count = 2 });
    defer t.deinit();

    var c = t.clients(.{});
    try c.request(4, 4);

    const b1 = t.replica(.B1);
    const storage = &t.cluster.storages[b1.index()];
    send(t, &c, 0);
    var wait: Wait = .{ .t = t };
    while (!(on_disk(storage, 5).prepare != null and Writes.headers.pending(storage))) {
        delay(storage, &.{Writes.headers});
        try wait.tick();
    }
    b1.stop();
    try expect(on_disk(storage, 5).header == null);

    try b1.open();
    try expect(on_disk(storage, 5).header != null);
    try expectEqual(b1.op_head(), 5);

    try c.request(6, 6);
    try expectEqual(t.replica(.R_).commit(), 6);
}

test "TLA: recovery: prepare write lost, slot clean after the second restart" {
    // D-1. B1 acknowledges op 7, but its disk has lost the prepare. After the first restart the
    // slot is faulty. The fix of the header of op 8 writes the whole sector, and with it a valid
    // empty header for op 7, so after the second restart the slot is clean and B1 nacks op 7.
    const t = try TestContext.init(.{ .replica_count = 3, .client_count = 4 });
    defer t.deinit();

    var c = t.clients(.{});
    try c.request(4, 4);

    const a0 = t.replica(.A0);
    const b1 = t.replica(.B1);
    const b2 = t.replica(.B2);
    const storage = &t.cluster.storages[b1.index()];

    // B2 never receives ops 5 to 8. The only storage fault is the lost write on B1.
    b2.drop_all(.R_, .bidirectional);
    storage.write_lost = .{ .zone = .wal_prepares, .offset = Writes.prepare(7).offset.? };
    for (0..4) |client_index| send(t, &c, client_index);

    // Ops 5, 6 and 7 commit, and their clients receive the replies. The header of op 8 is not on
    // the disk of B1 yet.
    var wait: Wait = .{ .t = t };
    while (true) {
        const acknowledged = on_disk(storage, 5).header != null and
            on_disk(storage, 6).header != null and
            on_disk(storage, 7).header != null;
        if (acknowledged and on_disk(storage, 8).prepare != null and
            Writes.headers.pending(storage) and c.replies() == 7) break;
        delay(storage, if (acknowledged) &.{Writes.headers} else &.{Writes.prepare(8)});
        try wait.tick();
    }
    try expect(storage.write_lost == null);
    try expect(on_disk(storage, 7).prepare == null);
    try expectEqual(a0.commit(), 7);

    // First restart.
    b1.stop();
    b1.drop_all(.__, .bidirectional);
    try b1.open();
    try expect(faulty(t, b1, 7));

    // Second restart, before op 7 could be repaired.
    b1.stop();
    try b1.open();
    try expect(!faulty(t, b1, 7));

    // A0, the only replica that has op 7, fails. B1 and B2 change the view. Their votes are
    // delivered after the end of the trace, because the decision truncates the committed op 7.
    a0.stop();
    b1.pass_all(.__, .bidirectional);
    b2.pass_all(.__, .bidirectional);
    b1.drop(.R_, .bidirectional, .join_view);
    wait = .{ .t = t };
    while (true) {
        const x = &t.cluster.replicas[b1.index()];
        const y = &t.cluster.replicas[b2.index()];
        if (x.status == .view_change and y.status == .view_change and x.view == y.view and
            x.superblock.working.vsr_state.view == x.view and
            y.superblock.working.vsr_state.view == y.view) break;
        try wait.tick();
    }
    tla.finding();

    b1.pass(.R_, .bidirectional, .join_view);
    wait = .{ .t = t };
    while (b1.status() != .normal or b2.status() != .normal) try wait.tick();
    try expect(b1.op_head() < 7);
    try expect(b2.op_head() < 7);
}

/// The power fails while two prepares are in flight on all replicas. The prepare write of `held`
/// tears on two of them and has not begun on the third. All other writes have completed.
fn power_loss(t: *TestContext, c: *TestClients, first: u64, held: u64) !void {
    try c.request(first - 1, first - 1);
    t.run();
    try expectEqual(t.replica(.R_).commit(), first - 1);
    for (0..2) |client_index| send(t, c, client_index);

    var wait: Wait = .{ .t = t };
    while (true) {
        const all = for (t.cluster.storages) |*storage| {
            if (!Writes.prepare(first).pending(storage)) break false;
            if (!Writes.prepare(first + 1).pending(storage)) break false;
        } else true;
        if (all) break;
        for (t.cluster.storages) |*storage| {
            delay(storage, &.{ Writes.prepare(first), Writes.prepare(first + 1) });
        }
        try wait.tick();
    }
    wait = .{ .t = t };
    while (true) {
        const all = for (t.cluster.storages) |*storage| {
            if (!Writes.prepare(held).pending(storage)) break false;
            if (storage.writes.items.len != 1) break false;
        } else true;
        if (all) break;
        for (t.cluster.storages) |*storage| delay(storage, &.{Writes.prepare(held)});
        try wait.tick();
    }
    for (t.cluster.storages) |*storage| {
        const other = if (held == first) first + 1 else first;
        try expect(on_disk(storage, other).prepare != null);
        try expect(on_disk(storage, other).header != null);
        try expect(on_disk(storage, held).header == null);
        // If both headers lie in one sector, the write of this sector for the other op has replaced
        // the header of the last wrap in the slot of `held` too.
        const header_reserved = storage.wal_headers()[@intCast(held % slot_count)].operation ==
            .reserved;
        try expectEqual(header_sector(first) == header_sector(first + 1), header_reserved);
    }

    // The storage itself damages the sectors of the writes that are pending at a crash.
    for (t.cluster.storages[0..2]) |*storage| {
        storage.options.crash_fault_probability = stdx.PRNG.ratio(1, 1);
    }
    t.replica(.R_).stop();
    for (t.cluster.storages) |*storage| {
        storage.options.crash_fault_probability = stdx.PRNG.Ratio.zero();
    }
    try t.replica(.R_).open();
}

/// The same, and `held` is not recognized as torn. Nobody has acknowledged it. All three replicas
/// run and are connected, but no view starts.
fn power_loss_stall(first: u64, held: u64) !void {
    const t = try TestContext.init(.{ .replica_count = 3, .client_count = 2 });
    defer t.deinit();

    var c = t.clients(.{});
    try power_loss(t, &c, first, held);
    try expect(header_sector(first) == header_sector(first + 1));
    for (0..3_000) |_| {
        _ = t.tick();
        for (t.cluster.replicas) |*replica| {
            try expectEqual(replica.log_view, 1);
            try expect(replica.status != .normal or
                replica.replica != replica.primary_index(replica.view));
        }
    }
    try expect(c.replies() < held);
}

test "TLA: recovery: power loss, newest op torn, neighbour header written" {
    // D-2. Op 42 is the last op. The sector write for the header of op 41 has put the reserved
    // header of op 42 on the disk, so nothing tells after the restart that op 42 was torn.
    try power_loss_stall(41, 42);
}

test "TLA: recovery: power loss, op torn below an intact one" {
    // D-3. Op 41 is torn, while op 42 is on all disks.
    try power_loss_stall(41, 41);
}

test "TLA: recovery: power loss, torn op recognized" {
    // The good case. The header of op 48 lies in another sector than the one of op 47, so the
    // header of op 16 is still there. It shows that op 48 was not acknowledged.
    const t = try TestContext.init(.{ .replica_count = 3, .client_count = 2 });
    defer t.deinit();

    var c = t.clients(.{});
    try power_loss(t, &c, 47, 48);
    try expect(header_sector(47) != header_sector(48));
    for (t.cluster.replicas) |*replica| {
        try expect(!replica.journal.faulty.bit(replica.journal.slot_for_op(48)));
    }
    try c.request(50, 50);
    try expectEqual(t.replica(.R_).commit(), 50);
}

test "TLA: recovery: torn op at the limit of the log" {
    // The superblock write for the second checkpoint hangs on B2, so op 51 is the last one that it
    // could use after a restart. The power of B2 fails while this op is being written. Its slot is
    // the only one where `torn_prepares()` looks for a torn op then.
    const t = try TestContext.init(.{ .replica_count = 3 });
    defer t.deinit();

    var c = t.clients(.{});
    try c.request(checkpoint_2_trigger - 1, checkpoint_2_trigger - 1);
    t.run();

    const b2 = t.replica(.B2);
    const storage = &t.cluster.storages[b2.index()];
    const superblock: Writes = .{ .zone = .superblock };
    const limit = vsr.Checkpoint.prepare_max_for_checkpoint(checkpoint_2).?;
    demand(t, &c, limit - 1);
    var wait: Wait = .{ .t = t };
    while (true) {
        const written = for (checkpoint_2_trigger..limit) |op| {
            if (on_disk(storage, op).header == null) break false;
        } else true;
        if (written) break;
        delay(storage, &.{superblock});
        send_demanded(t, &c);
        try wait.tick();
    }
    demand(t, &c, limit);
    wait = .{ .t = t };
    while (!Writes.prepare(limit).pending(storage)) {
        delay(storage, &.{ superblock, Writes.prepare(limit) });
        send_demanded(t, &c);
        try wait.tick();
    }
    try expectEqual(b2.op_checkpoint(), checkpoint_1);
    try expect(on_disk(storage, limit - slot_count).header != null);

    storage.options.crash_fault_probability = stdx.PRNG.ratio(1, 1);
    b2.stop();
    storage.options.crash_fault_probability = stdx.PRNG.Ratio.zero();
    try b2.open();
    try expect(!faulty(t, b2, limit));
    try expectEqual(b2.op_head(), limit - 1);
    t.run();
    try expectEqual(t.replica(.R_).commit(), limit);
}

test "TLA: recovery: older op in the slot" {
    // The log has wrapped around. First B1 acknowledges op 45, but its disk has lost the prepare:
    // the slot has the prepare of op 13, so it is faulty, and B1 repairs it. Then B1 crashes when
    // the prepares of ops 47 and 48 are on its disk, but not their headers: the slots have the
    // headers of ops 15 and 16, and B1 writes both sectors at the restart.
    const t = try TestContext.init(.{ .replica_count = 3, .client_count = 2 });
    defer t.deinit();

    var c = t.clients(.{});
    try c.request(44, 44);
    t.run();

    const b1 = t.replica(.B1);
    const storage = &t.cluster.storages[b1.index()];
    storage.write_lost = .{ .zone = .wal_prepares, .offset = Writes.prepare(45).offset.? };
    send(t, &c, 0);
    var wait: Wait = .{ .t = t };
    while (on_disk(storage, 45).header == null) try wait.tick();
    try expect(storage.write_lost == null);
    try expect(on_disk(storage, 45 - slot_count).prepare != null);
    b1.stop();

    try b1.open();
    try expect(faulty(t, b1, 45));
    t.run();
    try expect(!faulty(t, b1, 45));
    try expect(on_disk(storage, 45).prepare != null);

    try c.request(46, 46);
    t.run();
    for (0..2) |client_index| send(t, &c, client_index);
    wait = .{ .t = t };
    while (on_disk(storage, 47).prepare == null or on_disk(storage, 48).prepare == null) {
        delay(storage, &.{Writes.headers});
        try wait.tick();
    }
    try expect(on_disk(storage, 47 - slot_count).header != null);
    try expect(on_disk(storage, 48 - slot_count).header != null);
    b1.stop();

    try b1.open();
    try expect(on_disk(storage, 47).header != null);
    try expect(on_disk(storage, 48).header != null);
    try expectEqual(b1.op_head(), 48);

    try c.request(50, 50);
    try expectEqual(t.replica(.R_).commit(), 50);
}

test "TLA: recovery: prepares past the checkpoint" {
    // The superblock write for the first checkpoint hangs on B2. The checkpoint is durable on the
    // others, so B2 accepts prepares that overwrite the ops before it. After a crash, B2 cannot use
    // these prepares: they are too far away from checkpoint 0, which is still in its superblock.
    // The write of the last one is lost, so that only its header is too far away.
    const t = try TestContext.init(.{ .replica_count = 3 });
    defer t.deinit();

    var c = t.clients(.{});
    try c.request(checkpoint_1_trigger - 1, checkpoint_1_trigger - 1);

    const b2 = t.replica(.B2);
    const storage = &t.cluster.storages[b2.index()];
    const b2_op_max = checkpoint_1 + slot_count - 1;
    storage.write_lost = .{
        .zone = .wal_prepares,
        .offset = Writes.prepare(b2_op_max).offset.?,
    };
    demand(t, &c, b2_op_max);
    var wait: Wait = .{ .t = t };
    while (on_disk(storage, b2_op_max).header == null) {
        delay(storage, &.{.{ .zone = .superblock }});
        send_demanded(t, &c);
        try wait.tick();
    }
    try expect(storage.write_lost == null);
    try expectEqual(b2.op_checkpoint(), 0);
    try expectEqual(b2.commit(), checkpoint_1_trigger);
    b2.stop();

    try b2.open();
    const prepare_max = vsr.Checkpoint.prepare_max_for_checkpoint(checkpoint_1).?;
    try expectEqual(b2.op_head(), prepare_max);
    t.run();
    try expectEqual(b2.op_checkpoint(), checkpoint_2);
    try expect(t.cluster.replicas[b2.index()].sync_content_done());
    try expectEqual(t.replica(.R_).commit(), b2_op_max);
}

test "TLA: recovery: op prepared in two views, crash between its writes" {
    // D-4. No storage fault.
    const t = try TestContext.init(.{ .replica_count = 3 });
    defer t.deinit();

    var c = t.clients(.{});
    try c.request(4, 4);

    const a = t.replica(.A0);
    const b1 = t.replica(.B1);
    const b2 = t.replica(.B2);
    const storage = &t.cluster.storages[a.index()];

    // A prepares op 5 alone.
    t.replica(.R_).drop_all(.R_, .bidirectional);
    try c.request(5, 4);
    try expectEqual(a.op_head(), 5);

    // The others elect a new primary. The request does not reach it yet.
    t.replica(.R_).drop(.C_, .incoming, .request);
    b1.pass_all(select(b2.index()), .bidirectional);
    t.run();

    // A joins them and truncates its op 5.
    t.replica(.R_).pass_all(.R_, .bidirectional);
    t.run();
    try expectEqual(t.replica(.R_).status(), .normal);
    try expectEqual(t.replica(.R_).op_head(), 4);

    // The request arrives, and op 5 is prepared in the new view. A crashes between the writes.
    t.replica(.R_).pass(.C_, .incoming, .request);
    var wait: Wait = .{ .t = t };
    while (true) {
        const op = on_disk(storage, 5);
        if (op.prepare != null and op.header != null and op.prepare.? != op.header.?) break;
        delay(storage, &.{Writes.headers});
        try wait.tick();
    }
    const primary = t.replica(.A0);
    try expect(primary.index() != a.index());
    a.stop();

    // The primary is lost. The disk of A is intact, but A does not vote.
    primary.stop();
    try a.open();
    try expectEqual(a.status(), .recovering_head);
    const replies = c.replies();
    for (0..3_000) |_| _ = t.tick();
    try expectEqual(a.status(), .recovering_head);
    try expectEqual(c.replies(), replies);
}

test "TLA: recovery: op of an old view on the disk" {
    // A prepares op 5 alone in view 1. The others prepare it again in view 2. A learns that from
    // the view message and stores it in its superblock, but crashes before it gets the new prepare.
    // At the restart, the superblock tells that the op 5 on the disk does not belong to the log.
    const t = try TestContext.init(.{ .replica_count = 3 });
    defer t.deinit();

    var c = t.clients(.{});
    try c.request(4, 4);

    const a = t.replica(.A0);
    const b1 = t.replica(.B1);
    const b2 = t.replica(.B2);
    const storage = &t.cluster.storages[a.index()];
    t.replica(.R_).drop_all(.R_, .bidirectional);
    try c.request(5, 4);
    try expectEqual(on_disk(storage, 5).prepare, 1);
    try expectEqual(on_disk(storage, 5).header, 1);

    b1.pass_all(select(b2.index()), .bidirectional);
    try c.request(5, 5);
    try expectEqual(b1.commit(), 5);
    try expectEqual(b2.commit(), 5);
    const view = b1.view();
    try expect(view > 1);

    a.pass_all(.R_, .bidirectional);
    a.drop(.R_, .incoming, .prepare);
    const a_state = &t.cluster.replicas[a.index()].superblock.working.vsr_state;
    var wait: Wait = .{ .t = t };
    while (a_state.log_view != view) try wait.tick();
    a.stop();
    try expectEqual(on_disk(storage, 5).prepare, 1);

    try a.open();
    try expectEqual(a.op_head(), 5);
    try expectEqual(t.cluster.replicas[a.index()].journal.header_with_op(5).?.view, view);
    a.pass(.R_, .incoming, .prepare);
    try c.request(6, 6);
    try expectEqual(t.replica(.R_).commit(), 6);
    try expectEqual(on_disk(storage, 5).prepare, view);
}

// -------------------------------------------------------------------------------------------------
// Scenario 2: Rejoining after disk loss

test "TLA: recover: old vote of the lost replica completes a quorum" {
    // D-5, N=5.
    const t = try TestContext.init(.{ .replica_count = 5, .client_count = 2 });
    defer t.deinit();

    var c = t.clients(.{});
    const w = t.replica(.R1); // Primary of views 1 and 6. It has all ops.
    const r = t.replica(.R2); // Primary of view 2. It lags, and it will lose its data file.
    const a = t.replica(.R3);
    const b = t.replica(.R4);
    const s = t.replica(.R0); // Primary of view 5. It lags.

    try c.request(2, 2);
    try expectEqual(t.replica(.R_).view(), 1);

    // R and S fall behind a checkpoint.
    r.drop_all(.__, .bidirectional);
    s.drop_all(.__, .bidirectional);
    const commit_1 = checkpoint_1_trigger + 2;
    try c.request(commit_1, commit_1);
    try expectEqual(w.op_checkpoint(), checkpoint_1);
    try expectEqual(r.op_checkpoint(), 0);

    // R forfeits its view, because the vote of W has the newer checkpoint, and jumps to view 6.
    // Its vote for view 6 reaches W.
    w.drop_all(.__, .bidirectional);
    w.pass(.R2, .bidirectional, .join_view);
    w.pass(.R_, .incoming, .exit_view);
    r.pass(.R_, .incoming, .exit_view);
    r.pass(.R0, .incoming, .join_view);
    s.pass(.R3, .bidirectional, .exit_view);
    s.pass(.R4, .bidirectional, .exit_view);
    s.pass(.R3, .bidirectional, .ping);
    s.pass(.R4, .bidirectional, .ping);
    const w_replica = &t.cluster.replicas[w.index()];
    var wait: Wait = .{ .t = t };
    while (!(w_replica.view == 6 and
        w_replica.join_view_from_all_replicas[r.index()] != null)) try wait.tick();

    // The disk of R is lost and W is cut off. The others go on in an earlier view.
    r.stop();
    s.pass_all(.__, .bidirectional);
    a.pass_all(.__, .bidirectional);
    b.pass_all(.__, .bidirectional);
    w.drop_all(.__, .bidirectional);
    r.drop_all(.__, .bidirectional);
    try c.request(commit_1 + 1, commit_1 + 1);
    try expect(a.view() < 6);

    // `tigerbeetle recover` for R. It rejoins below the view that it has voted for.
    r.pass_all(.__, .bidirectional);
    r.drop_all(.R1, .bidirectional);
    try r.open_reformat();
    t.run();
    try expectEqual(r.health(), .up);
    try expectEqual(r.status(), .normal);
    try expect(r.view() < 6);

    // R, S and A have op Z. S has committed it and answered the client.
    try expectEqual(s.view(), 5);
    try expectEqual(s.role(), .primary);
    b.drop_all(.R_, .bidirectional);
    try c.request(commit_1 + 2, commit_1 + 2);
    const op_z = s.commit();
    try expect(r.op_head() == op_z and b.op_head() < op_z);

    // W is connected again, but only to B, which joins the view of W. The vote of B is delivered
    // after the end of the trace: W decides with it, its own vote and the old one of R, and none
    // of them has op Z.
    b.drop(.R1, .outgoing, .join_view);
    w.pass_all(.R4, .bidirectional);
    b.drop(.R1, .outgoing, .join_view);
    wait = .{ .t = t };
    while (true) {
        const b_replica = &t.cluster.replicas[b.index()];
        if (b_replica.view == 6 and b_replica.superblock.working.vsr_state.view == 6) break;
        try wait.tick();
    }
    try expectEqual(w_replica.status, .view_change);
    try expect(w_replica.join_view_from_all_replicas[r.index()] != null);
    for (0..100) |_| _ = t.tick();
    tla.finding();

    b.pass(.R1, .outgoing, .join_view);
    wait = .{ .t = t };
    while (w_replica.status != .normal) try wait.tick();
    try expectEqual(w_replica.view, 6);
    try expect(w_replica.op < op_z);
}

// -------------------------------------------------------------------------------------------------
// Scenario 3: Checkpoint durability and state-sync acknowledgements

test "TLA: replies: primary cannot read a stored reply" {
    // The primary finds a latent sector error when a client repeats its request, and repairs the
    // reply with the copy of a backup.
    const t = try TestContext.init(.{ .replica_count = 3, .client_count = 1 });
    defer t.deinit();

    var c = t.clients(.{});
    try c.request(2, 2);

    const a0 = t.replica(.A0);
    const replies = &t.cluster.replicas[a0.index()].client_replies;
    t.replica(.R_).drop(.C_, .outgoing, .reply);
    send_full_sector(t, &c, 0);
    var wait: Wait = .{ .t = t };
    while (a0.commit() != 3 or replies.writes.executing() > 0) try wait.tick();
    a0.corrupt(.{ .client_reply = 0 });

    while (!replies.faulty.is_set(0)) try wait.tick();
    while (replies.faulty.is_set(0) or replies.writes.executing() > 0) try wait.tick();

    a0.pass(.C_, .outgoing, .reply);
    t.run();
    try expectEqual(c.replies(), 3);
}

/// B2 is cut off after the clients have registered. A0 reaches checkpoint 2 with the help of B1,
/// which does not learn that the last op has been committed. Then B1 is cut off too.
fn checkpoint_only_on_primary(t: *TestContext) !void {
    const a0 = t.replica(.A0);
    const b1 = t.replica(.B1);
    try expectEqual(a0.op_checkpoint(), checkpoint_2);
    try expectEqual(b1.op_checkpoint(), checkpoint_1);
    try expectEqual(b1.commit(), checkpoint_2_trigger - 1);
    b1.drop_all(.R_, .bidirectional);
}

test "TLA: sync: acknowledged without the replies, reply lost" {
    // D-7. K is client 0, L is client 1.
    const t = try TestContext.init(.{ .replica_count = 3 });
    defer t.deinit();

    const busy = constants.clients_max - 2;
    var c_k = t.clients(.{ .index = 0, .count = 1 });
    var c_l = t.clients(.{ .index = 1, .count = 1 });
    var c_busy = t.clients(.{ .index = 2, .count = busy });
    try c_k.request(1, 1);
    try c_l.request(1, 1);
    try c_busy.request(busy, busy);

    const a0 = t.replica(.A0);
    const b1 = t.replica(.B1);
    const b2 = t.replica(.B2);
    const b1_replica = &t.cluster.replicas[b1.index()];
    const b2_replica = &t.cluster.replicas[b2.index()];
    t.replica(.R_).drop(.R_, .bidirectional, .exit_view);

    // B2 falls behind. The reply of L is stored by A0 and B1.
    b2.drop_all(.R_, .bidirectional);
    try c_l.request(2, 2);
    const commit = checkpoint_2_trigger - 1;
    try c_busy.request(commit - 3, commit - 3);

    // The request of K triggers checkpoint 2. B1 prepares it, but does not learn that it has been
    // committed. K does not see the reply.
    b1.drop(.A0, .incoming, .commit);
    t.replica(.R_).drop(.C0, .outgoing, .reply);
    try c_k.request(2, 1);
    try checkpoint_only_on_primary(t);

    // B2 syncs to this checkpoint. The replies that A0 sends to it get lost.
    b2.pass_all(.A0, .bidirectional);
    b2.drop(.A0, .bidirectional, .exit_view);
    b2.drop(.A0, .incoming, .reply);
    t.run();
    try expectEqual(b2.op_checkpoint(), checkpoint_2);
    try expect(b2_replica.client_replies.faulty.is_set(0));

    // A0 and B2 commit until the op of K is overwritten in their logs. This needs the
    // acknowledgements of B2, which still lacks the reply.
    const durable = checkpoint_2_trigger + pipeline_max;
    const beyond = durable + slot_count + 1;
    try c_busy.request(beyond - 4, beyond - 4);
    try expect(a0.commit() > durable);
    try expect(b2_replica.client_replies.faulty.is_set(0));

    // A0 restarts, so that A0 and B2 change the view.
    b2.pass(.A0, .bidirectional, .exit_view);
    a0.stop();
    t.run();
    try a0.open();
    t.run();

    // B1 is connected again and syncs past the op of K.
    b1.pass_all(.R_, .bidirectional);
    b1.drop(.R_, .bidirectional, .exit_view);
    b1.drop(.R_, .bidirectional, .reply);
    t.run();
    try expect(b1.op_checkpoint() > checkpoint_1);
    try expect(b1_replica.client_replies.faulty.is_set(0));

    // A0 fails for good. All other links are healthy, but nobody has the reply for K.
    a0.stop();
    for (0..200) |_| _ = t.tick(); // What A0 has sent before gets lost too.
    b1.pass_all(.__, .bidirectional);
    b2.pass_all(.__, .bidirectional);
    t.run();
    try expect(t.cluster.clients[0].?.request_inflight != null);
    try expectEqual(c_k.replies(), 1);
    try expect(b1_replica.client_replies.faulty.is_set(0));
    try expect(b2_replica.client_replies.faulty.is_set(0));
}

test "TLA: sync: lowest missing reply unobtainable" {
    // D-8. K is client 0 and stays idle, L is client 1. After a state sync B2 lacks both replies.
    // A0 fails, and the copy of the reply of K on B1 has a latent sector error. B2 asks for this
    // reply again and again, and never for the one of L, which B1 has.
    const t = try TestContext.init(.{ .replica_count = 3, .client_count = 4 });
    defer t.deinit();

    var c_k = t.clients(.{ .index = 0, .count = 1 });
    var c_l = t.clients(.{ .index = 1, .count = 1 });
    var c_busy = t.clients(.{ .index = 2, .count = 2 });
    try c_k.request(1, 1);
    try c_l.request(1, 1);
    try c_busy.request(2, 2);

    const a0 = t.replica(.A0);
    const b1 = t.replica(.B1);
    const b2 = t.replica(.B2);
    const b1_replies = &t.cluster.replicas[b1.index()].client_replies;
    const b2_replies = &t.cluster.replicas[b2.index()].client_replies;

    b2.drop_all(.R_, .bidirectional);
    send_full_sector(t, &c_k, 0);
    try c_k.request(2, 2);
    try c_l.request(2, 2);
    const commit = checkpoint_2_prepare_max + 1;
    try c_busy.request(commit - 4, commit - 4);

    // B2 syncs. The replies that are sent to it get lost.
    b2.pass_all(.R_, .bidirectional);
    b2.drop(.R_, .incoming, .reply);
    t.run();
    try expectEqual(b2.op_checkpoint(), checkpoint_2);
    try expect(b2_replies.faulty.is_set(0) and b2_replies.faulty.is_set(1));

    // A0 fails for good, and from now on all links are healthy.
    a0.stop();
    for (0..200) |_| _ = t.tick(); // What A0 has sent before gets lost too.
    b1.corrupt(.{ .client_reply = 0 });
    b2.pass_all(.__, .bidirectional);
    b1.pass_all(.__, .bidirectional);
    t.run();
    try expect(b1_replies.faulty.is_set(0) and !b1_replies.faulty.is_set(1));
    try expect(b2_replies.faulty.is_set(0) and b2_replies.faulty.is_set(1));
    try expect(t.cluster.clients[0].?.request_inflight == null);
}

test "TLA: sync: reply write in flight across the sync" {
    // D-9. The write of a reply is still running when B2 syncs to a checkpoint whose session has
    // the same reply. The next duplicate of the request stops B2 with a failed assertion in
    // `read_reply_sync()`, so this process is expected to end with a panic.
    const t = try TestContext.init(.{ .replica_count = 3, .client_count = 4 });
    defer t.deinit();

    var c_idle = t.clients(.{ .index = 0, .count = 1 });
    var c_busy = t.clients(.{ .index = 1, .count = 3 });
    try c_idle.request(1, 1);
    try c_busy.request(3, 3);

    const b2 = t.replica(.B2);
    const b2_replica = &t.cluster.replicas[b2.index()];
    const storage = &t.cluster.storages[b2.index()];

    // The client does not hear back, so it repeats its request. The disk of B2 is slow with the
    // write of the reply, and only with this one.
    t.replica(.R_).drop(.C0, .outgoing, .reply);
    send(t, &c_idle, 0);
    var wait: Wait = .{ .t = t };
    while (b2.commit() != 5) {
        delay(storage, &.{Writes.replies});
        try wait.tick();
    }
    for (0..200) |_| {
        delay(storage, &.{Writes.replies});
        try wait.tick();
    }
    try expectEqual(t.replica(.R_).commit(), 5);
    try expectEqual(b2_replica.client_replies.writes.executing(), 1);
    // `ready_at` stays as it is, and no other reply is written on B2 before the sync.

    b2.drop_all(.R_, .bidirectional);
    t.replica(.R_).drop(.C0, .incoming, .request);
    const commit = checkpoint_2_prepare_max + 1;
    try c_busy.request(commit - 2, commit - 2);
    try expectEqual(b2.commit(), 5);

    // B2 syncs. The replies that are sent to it get lost.
    b2.pass_all(.R_, .bidirectional);
    b2.drop(.R_, .incoming, .reply);
    t.run();
    try expectEqual(b2.op_checkpoint(), checkpoint_2);
    try expectEqual(b2_replica.client_replies.writes.executing(), 1);
    try expect(b2_replica.client_replies.faulty.is_set(0));

    tla.finish();
    std.debug.print("expected panic: B2 receives the duplicate request\n", .{});
    t.replica(.R_).pass(.C0, .incoming, .request);
    t.run();
    return error.PanicExpected;
}

test "TLA: sync: acknowledged before the checkpoint blocks are on the disk" {
    // D-10. A long read-only phase: no table lies in the sync range.
    const t = try TestContext.init(.{ .replica_count = 3, .client_count = 4 });
    defer t.deinit();

    var c = t.clients(.{});
    try c.request(4, 4);

    const a0 = t.replica(.A0);
    const b1 = t.replica(.B1);
    const b2 = t.replica(.B2);
    const b2_replica = &t.cluster.replicas[b2.index()];
    const storage = &t.cluster.storages[b2.index()];
    t.replica(.R_).drop(.R_, .bidirectional, .exit_view);

    b2.drop_all(.R_, .bidirectional);
    try commit_noops(t, a0, checkpoint_2_trigger - 1);
    t.run();
    b1.drop(.A0, .incoming, .commit);
    try commit_noops(t, a0, checkpoint_2_trigger);
    t.run();
    try checkpoint_only_on_primary(t);

    // B2 syncs to the checkpoint of A0. Its disk is slow with the blocks of this checkpoint.
    b2.pass_all(.A0, .bidirectional);
    b2.drop(.A0, .bidirectional, .exit_view);
    var wait: Wait = .{ .t = t };
    while (!(b2.op_checkpoint() == checkpoint_2 and b2.state_machine_opened())) {
        delay(storage, &.{Writes.grid});
        try wait.tick();
    }

    // The checkpoint counts as durable as soon as ops beyond the first pipeline are committed.
    // This needs the acknowledgements of B2.
    const durable = checkpoint_2_trigger + pipeline_max;
    while (a0.commit() < durable + 2) {
        for (0..4) |client_index| {
            if (t.cluster.clients[client_index].?.request_inflight == null) {
                send_noop(t, client_index);
            }
        }
        delay(storage, &.{Writes.grid});
        try wait.tick();
        try expect(Writes.grid.pending(storage));
    }
    try expect(b2_replica.sync_tables == null);

    // The disk completes the writes.
    wait = .{ .t = t };
    while (Writes.grid.pending(storage)) {
        delay(storage, &.{});
        try wait.tick();
    }
    b1.pass_all(.R_, .bidirectional);
    t.run();
}

test "TLA: sync: missing table stops the commit, sync to the next checkpoint" {
    // The third reason of `repair_stuck()`: the log is complete, but a compaction reads a table
    // that nobody sends. B2 gives up the commit in progress and syncs again.
    const t = try TestContext.init(.{ .replica_count = 3 });
    defer t.deinit();

    var c = t.clients(.{});
    try c.request(constants.clients_max, constants.clients_max);

    const a0 = t.replica(.A0);
    const b2 = t.replica(.B2);
    const b2_replica = &t.cluster.replicas[b2.index()];

    b2.drop_all(.R_, .bidirectional);
    const commit = checkpoint_2_prepare_max + 1;
    try c.request(commit, commit);

    // B2 syncs to checkpoint 2. It receives all blocks that it needs to open the state machine,
    // but not all tables.
    b2.pass_all(.R_, .bidirectional);
    var wait: Wait = .{ .t = t };
    while (!(b2.op_checkpoint() == checkpoint_2 and b2.state_machine_opened())) try wait.tick();
    b2.drop(.R_, .incoming, .block);
    t.run();
    try expect(b2_replica.sync_tables != null);

    // The next checkpoint becomes durable. B2 has the whole log, but its commit waits for a block.
    const checkpoint_3 = vsr.Checkpoint.checkpoint_after(checkpoint_2);
    const checkpoint_3_trigger = vsr.Checkpoint.trigger_for_checkpoint(checkpoint_3).?;
    var requests: usize = commit;
    wait = .{ .t = t };
    while (b2_replica.syncing == .idle) {
        if (requests < checkpoint_3_trigger + 2 * pipeline_max) requests += 1;
        demand(t, &c, requests);
        send_demanded(t, &c);
        try wait.tick();
    }
    fact("sync_table_missing", .{
        .commit_min = b2_replica.commit_min,
        .commit_max = b2_replica.commit_max,
        .op = b2_replica.op,
    });
    try expect(b2_replica.commit_min < checkpoint_3_trigger);
    try expect(b2_replica.op >= b2_replica.commit_max);

    // The blocks arrive again.
    b2.pass(.R_, .incoming, .block);
    t.run();
    try expect(b2.op_checkpoint() >= checkpoint_3);
    try expectEqual(b2.commit(), a0.commit());
    try expect(b2_replica.sync_tables == null);
}

/// The clients send noops until the primary has committed `commit`.
fn commit_noops(t: *TestContext, primary: TestReplicas, commit: u64) !void {
    var wait: Wait = .{ .t = t };
    while (primary.commit() < commit) {
        var requests: u64 = 0;
        for (t.cluster.clients) |*client| {
            if (client.*) |*c| requests += @intFromBool(c.request_inflight != null);
        }
        for (0..t.cluster.options.client_count) |client_index| {
            if (primary.commit() + requests >= commit) break;
            if (t.cluster.clients[client_index].?.request_inflight != null) continue;
            send_noop(t, client_index);
            requests += 1;
        }
        try wait.tick();
    }
    while (t.cluster.clients[0].?.request_inflight != null) try wait.tick();
}

fn send_noop(t: *TestContext, client_index: usize) void {
    const client = &t.cluster.clients[client_index].?;
    const message = client.get_message().build(.request);
    message.header.* = .{
        .client = client.id,
        .request = 0, // Set by `raw_request()`.
        .cluster = client.cluster,
        .command = .request,
        .release = client.release,
        .operation = .noop,
        .size = @sizeOf(vsr.Header),
        .previous_request_latency = 0,
    };
    client.raw_request(struct {
        fn callback(
            _: u128,
            _: vsr.Operation,
            _: u64,
            _: []align(constants.cache_line_size) const u8,
        ) void {}
    }.callback, 0, message);
}

// -------------------------------------------------------------------------------------------------
// Scenario 4: Stale primary answering clients

/// The backup that sends a reply too, besides the primary (`send_reply_message_to_client()`).
fn replying_backup(op: u64, primary: u8, replica_count: u8) u8 {
    var prng = stdx.PRNG.from_seed(op);
    const offset = prng.range_inclusive(u8, 1, replica_count - 1);
    return (primary + offset) % replica_count;
}

test "TLA: eviction: stale primary does not know the session" {
    // D-13, N=5. R1 is the primary of view 1, R2 the stale one of view 2, R3 the one of view 3.
    const t = try TestContext.init(.{ .replica_count = 5, .client_count = 2 });
    defer t.deinit();

    const old = t.replica(.R1);
    const stale = t.replica(.R2);
    const primary = t.replica(.R3);
    const stale_replica = &t.cluster.replicas[stale.index()];
    const client = &t.cluster.clients[0].?;

    // The other client advances the log until the next op is one for which R1 is the backup that
    // replies while R3 is the primary.
    var c = t.clients(.{ .index = 1, .count = 1 });
    var requests: usize = 1;
    try c.request(requests, requests);
    try expectEqual(t.replica(.R_).view(), 1);
    while (replying_backup(old.op_head() + 1, primary.index(), 5) != old.index()) {
        requests += 1;
        try c.request(requests, requests);
    }
    const op_register = old.op_head() + 1;

    // The registration of client 0 is prepared in view 1 and reaches R1 and R3 only.
    for ([_]TestReplicas{ stale, t.replica(.R4), t.replica(.R0) }) |replica| {
        replica.drop(.R_, .incoming, .prepare);
    }
    t.cluster.register(0);
    var wait: Wait = .{ .t = t };
    while (!(old.op_head() == op_register and primary.op_head() == op_register)) try wait.tick();
    for (0..100) |_| _ = t.tick();
    try expectEqual(stale.op_head(), op_register - 1);

    // R2 starts view 2 with the votes of R2, R4 and R0. The others do not hear that it started.
    stale.drop(.R1, .incoming, .join_view);
    stale.drop(.R3, .incoming, .join_view);
    stale.drop(.R1, .incoming, .headers);
    stale.drop(.R3, .incoming, .headers);
    stale.drop(.R_, .outgoing, .view);
    stale.drop(.R_, .outgoing, .commit);
    old.drop(.R_, .outgoing, .commit);
    old.drop(.R_, .outgoing, .prepare);
    wait = .{ .t = t };
    while (!(stale_replica.status == .normal and stale_replica.log_view == 2 and
        stale_replica.superblock.working.vsr_state.log_view == 2)) try wait.tick();

    // From now on R2 is cut off from the replicas, but not from the clients. R3 starts view 3 and
    // commits the registration. Its own reply gets lost, and R1 is late.
    stale.drop_all(.R_, .bidirectional);
    for ([_]TestReplicas{ old, primary, t.replica(.R4), t.replica(.R0) }) |a| {
        for ([_]TestReplicas{ old, primary, t.replica(.R4), t.replica(.R0) }) |b| {
            if (a.index() != b.index()) a.pass_all(select(b.index()), .bidirectional);
        }
    }
    primary.drop(.C_, .outgoing, .reply);
    old.drop(.R3, .incoming, .view);
    old.drop(.R3, .incoming, .commit);
    old.drop(.R3, .incoming, .prepare);
    wait = .{ .t = t };
    while (primary.commit() < op_register) try wait.tick();
    try expectEqual(primary.view(), 3);
    try expectEqual(client.session, 0);

    // R1 enters view 3, commits, and replies with the view of its superblock, which is older.
    old.pass_all(.R3, .bidirectional);
    wait = .{ .t = t };
    while (client.session == 0) try wait.tick();
    try expectEqual(client.session, op_register);
    try expect(client.view < 2);
    primary.pass(.C_, .outgoing, .reply);

    // The next request reaches R2, which does not know the session and evicts the client.
    // (The state checker looks at all clients, unless a replica has reported an eviction.)
    t.cluster.state_checker.clients_exhaustive = false;
    const client_id = client.id;
    send_next(t, 0);
    wait = .{ .t = t };
    while (t.cluster.client_eviction_reasons[0] == null) try wait.tick();
    try expectEqual(t.cluster.client_eviction_reasons[0], .no_session);
    // The session is alive.
    for (0..500) |_| _ = t.tick();
    try expect(t.cluster.replicas[primary.index()].client_sessions.get(client_id) != null);
}

test "TLA: eviction: session evicted while its request is prepared" {
    // All sessions are in use. A new client registers, and the client with the oldest reply sends
    // its next request, before the register commits. The register evicts this session first. The
    // request is executed nevertheless and gets its reply, but the replicas do not store it.
    const t = try TestContext.init(.{
        .replica_count = 3,
        .client_count = constants.clients_max + 1,
    });
    defer t.deinit();

    var oldest = t.clients(.{ .index = 0, .count = 1 });
    var others = t.clients(.{ .index = 1, .count = constants.clients_max - 1 });
    var late = t.clients(.{ .index = constants.clients_max, .count = 1 });
    try oldest.request(1, 1);
    try others.request(constants.clients_max - 1, constants.clients_max - 1);
    t.run();

    const primary = &t.cluster.replicas[t.replica(.A0).index()];
    const register = constants.clients_max + 1;
    t.replica(.R_).drop(.R_, .bidirectional, .prepare_ok);
    send(t, &late, constants.clients_max);
    var wait: Wait = .{ .t = t };
    while (primary.op < register) try wait.tick();
    send(t, &oldest, 0);
    wait = .{ .t = t };
    while (primary.op < register + 1) try wait.tick();
    try expectEqual(primary.commit_max, register - 1);

    t.replica(.R_).pass(.R_, .bidirectional, .prepare_ok);
    t.run();
    try expectEqual(t.replica(.R_).commit(), register + 1);
    try expectEqual(late.replies(), 1);
    try expectEqual(oldest.replies(), 2);
    // Its next message was a ping.
    try expectEqual(oldest.eviction_reason(), .no_session);
}

test "TLA: eviction: stale primary has an older release" {
    // D-14. The release of the client is the one that the cluster runs.
    const t = try TestContext.init(.{
        .replica_count = 3,
        .client_count = 1,
        .client_release = releases[1].release,
    });
    defer t.deinit();

    // The process of the client does not exist until the upgrade is done.
    t.replica(.R_).drop(.C_, .incoming, .ping_client);

    for ([_]ProcessSelector{ .R2, .R0, .R1 }) |selector| {
        const replica = t.replica(selector);
        replica.stop();
        try replica.open_upgrade(&[_]u8{ 10, 20 });
        for (0..200) |_| _ = t.tick();
    }

    // As soon as the primary has decided for the upgrade it is cut off from the replicas.
    var wait: Wait = .{ .t = t };
    const stale = while (true) {
        const found = for (t.cluster.replicas) |*replica| {
            if (replica.status == .normal and replica.upgrade_release != null and
                replica.replica == replica.primary_index(replica.view)) break replica;
        } else null;
        if (found) |replica| break t.replica(select(replica.replica));
        try wait.tick();
    };
    stale.drop_all(.R_, .bidirectional);

    // The others finish the upgrade.
    wait = .{ .t = t };
    while (true) {
        var upgraded: u32 = 0;
        for (t.cluster.replicas, t.cluster.replica_health) |*replica, health| {
            if (replica.replica == stale.index() or health != .up) continue;
            upgraded += @intFromBool(replica.release.value == releases[1].release.value and
                replica.status == .normal);
        }
        if (upgraded == 2) break;
        try wait.tick();
    }
    try expectEqual(stale.release(), 10);
    try expectEqual(stale.role(), .primary);

    // The client starts. It does not know the view yet. The state checker is told that not all
    // clients survive.
    t.cluster.state_checker.clients_exhaustive = false;
    t.replica(.R_).pass(.C_, .incoming, .ping_client);
    t.cluster.register(0);
    wait = .{ .t = t };
    while (t.cluster.client_eviction_reasons[0] == null) {
        try expectEqual(t.cluster.clients[0].?.session, 0);
        try wait.tick();
    }
    try expectEqual(t.cluster.client_eviction_reasons[0], .client_release_too_high);
}

// -------------------------------------------------------------------------------------------------
// Scenario 5: Time, pulses and a primary that does not step down

test "TLA: abdication: request dropped before the clock synchronized" {
    // D-17. The timer that the dropped request has started goes on after the synchronization.
    const t = try TestContext.init(.{ .replica_count = 3, .client_count = 1 });
    defer t.deinit();

    const a0 = t.replica(.A0);
    const primary = &t.cluster.replicas[a0.index()];
    t.cluster.register(0);
    var wait: Wait = .{ .t = t };
    while (!primary.primary_abdicate_timeout.ticking) try wait.tick();
    try expect(primary.clock.realtime_synchronized() == null);
    fact("clock", .{ .replica = a0.index(), .synchronized = false });

    // The client does not repeat its request.
    t.replica(.R_).drop(.C_, .incoming, .request);
    while (primary.clock.realtime_synchronized() == null) try wait.tick();
    fact("clock", .{ .replica = a0.index(), .synchronized = true });
    try expect(primary.primary_abdicate_timeout.ticking and !primary.primary_abdicating);

    // The primary is healthy and idle, but it stops its heartbeats.
    while (!primary.primary_abdicating) try wait.tick();
    try expect(primary.clock.realtime_synchronized() != null);
    while (primary.view == 1) try wait.tick();
    t.run();
    try expect(t.replica(.R_).view() > 1);

    t.replica(.R_).pass(.C_, .incoming, .request);
    var c = t.clients(.{});
    try c.request(2, 2);
}

test "TLA: abdication: disk of the primary hangs" {
    // D-18.
    const t = try TestContext.init(.{ .replica_count = 3 });
    defer t.deinit();

    var c = t.clients(.{});
    try c.request(constants.clients_max, constants.clients_max);

    const a0 = t.replica(.A0);
    const storage = &t.cluster.storages[a0.index()];
    const view = a0.view();
    const commit = t.replica(.R_).commit();

    // The clients have work for a long time.
    demand(t, &c, 100);
    var commit_last: u64 = commit;
    var ticks_stuck: u32 = 0;
    while (ticks_stuck < 3_000) : (ticks_stuck += 1) {
        hang(storage);
        _ = t.tick();
        send_demanded(t, &c);
        if (a0.commit() != commit_last) ticks_stuck = 0;
        commit_last = a0.commit();
    }
    // 30 seconds without a commit, but the primary still sends heartbeats and keeps its role.
    try expect(a0.commit_max() - commit <= 8);
    try expectEqual(t.replica(.R_).status(), .normal);
    try expectEqual(t.replica(.R_).view(), view);
    try expect(!t.cluster.replicas[a0.index()].primary_abdicating);
    for (t.cluster.clients[0..constants.clients_max]) |*client| {
        try expect(client.*.?.request_inflight != null);
    }
}

test "TLA: get_view: recovering_head without a link to the primary" {
    // D-20.
    const t = try TestContext.init(.{ .replica_count = 3, .client_count = 2 });
    defer t.deinit();

    var c = t.clients(.{});
    try c.request(4, 4);

    const a0 = t.replica(.A0);
    const b2 = t.replica(.B2);
    b2.stop();
    b2.corrupt(.{ .wal_prepare = 4 });
    b2.drop_all(select(a0.index()), .bidirectional);
    try b2.open();
    try expectEqual(b2.status(), .recovering_head);

    // B1 is connected to both and has everything that B2 lacks.
    try c.request(6, 6);
    try expectEqual(b2.status(), .recovering_head);

    // The primary fails. B1 finds no other vote.
    a0.stop();
    try c.request(7, 6);
    try expectEqual(b2.status(), .recovering_head);

    b2.pass_all(.R_, .bidirectional);
    try a0.open();
    t.run();
    try expectEqual(c.replies(), 7);
}

test "TLA: heartbeat: prepare of a stale primary" {
    // D-21, N=5. R1 is the stale primary of view 1, R2 the primary of view 2.
    const t = try TestContext.init(.{ .replica_count = 5, .client_count = 2 });
    defer t.deinit();

    var c = t.clients(.{});
    try c.request(4, 4);
    const stale = t.replica(.R1);
    const current = t.replica(.R2);

    // R1 prepares op 5, but the prepares get lost.
    stale.drop(.R_, .outgoing, .prepare);
    send(t, &c, 0);
    var wait: Wait = .{ .t = t };
    while (stale.op_head() != 5) try wait.tick();

    // R1 is cut off, and the others elect R2. The request does not reach them.
    stale.drop_all(.R_, .bidirectional);
    t.replica(.R_).drop(.C_, .incoming, .request);
    const backups = [_]TestReplicas{ t.replica(.R0), t.replica(.R3), t.replica(.R4) };
    wait = .{ .t = t };
    while (true) {
        const elected = for (backups ++ [_]TestReplicas{current}) |replica| {
            if (replica.view() != 2 or replica.status() != .normal) break false;
        } else true;
        if (elected) break;
        try wait.tick();
    }
    for (0..200) |_| _ = t.tick();
    for (backups) |replica| try expectEqual(replica.op_head(), 4);

    // R2 fails, and the prepares of R1 get through. Nothing that R2 has sent is still on its way.
    current.drop_all(.R_, .outgoing);
    for (0..50) |_| _ = t.tick();
    current.stop();
    stale.pass(.R_, .outgoing, .prepare);
    const Signal = @FieldType(@FieldType(Cluster.Replica, "commit_fault"), "signal_last");
    var signals: [backups.len]Signal = undefined;
    for (&signals, backups) |*signal, replica| {
        signal.* = t.cluster.replicas[replica.index()].commit_fault.signal_last;
    }
    var heartbeats: u32 = 0;
    var ticks: u32 = 0;
    wait = .{ .t = t };
    while (true) : (ticks += 1) {
        const left = for (backups) |replica| {
            if (replica.view() > 2) break true;
        } else false;
        if (left) break;
        const exit_views_before = exit_views(t);
        try wait.tick();
        for (&signals, backups) |*signal, replica| {
            const backup = &t.cluster.replicas[replica.index()];
            if (signal.ns == backup.commit_fault.signal_last.ns) continue;
            signal.* = backup.commit_fault.signal_last;
            // A backup also signals when it sends its own exit_view.
            if (exit_views(t) != exit_views_before) continue;
            heartbeats += 1;
            fact("heartbeat_of_stale_primary", .{
                .replica = replica.index(),
                .view = backup.view,
                .stale_view = stale.view(),
                .op = stale.op_head(),
                .ticks = ticks,
            });
        }
    }
    try expect(heartbeats > 0);
    try expectEqual(stale.view(), 1);
    fact("view_left", .{ .ticks = ticks, .heartbeats = heartbeats });

    // The next primary finds a quorum, and everything goes on.
    stale.pass_all(.R_, .bidirectional);
    t.replica(.R_).pass(.C_, .incoming, .request);
    try current.open();
    current.pass_all(.R_, .bidirectional);
    t.run();
    try expectEqual(c.replies(), 5);
}

/// How many replicas want to leave their view.
fn exit_views(t: *TestContext) usize {
    var count: usize = 0;
    for (t.cluster.replicas, t.cluster.replica_health) |*replica, health| {
        if (health == .up) count += replica.exit_view_from_all_replicas.count();
    }
    return count;
}

// -------------------------------------------------------------------------------------------------
// Scenario 6: Upgrade decision with stale votes

test "TLA: upgrade: vote of a stopped replica counts" {
    // D-22. R0 advertises the new release and stops. The last replica gets the binary after that.
    const t = try TestContext.init(.{ .replica_count = 3, .client_count = 2 });
    defer t.deinit();

    var c = t.clients(.{});
    try c.request(4, 4);

    const primary = t.replica(.A0);
    const late = t.replica(.B1);
    const gone = t.replica(.B2);
    for ([_]TestReplicas{ primary, gone }) |replica| {
        replica.stop();
        try replica.open_upgrade(&[_]u8{ 10, 20 });
    }
    t.run();
    try expectEqual(t.replica(.R_).release(), 10);

    gone.stop();
    t.run();
    late.stop();
    try late.open_upgrade(&[_]u8{ 10, 20 });
    t.run();
    t.run();
    try expectEqual(gone.health(), .down);
    try expectEqual(primary.release(), 20);
    try expectEqual(late.release(), 20);
}

// -------------------------------------------------------------------------------------------------
// Scenario 5 with the accounting state machine, the only one that has pulses

const tb = @import("../tigerbeetle.zig");
const LedgerCluster = @import("../testing/cluster.zig").ClusterType(
    @import("../state_machine.zig").StateMachineType,
);

/// A cluster of three replicas and one client that runs the real state machine.
const Ledger = struct {
    cluster: *LedgerCluster,
    ticks: u32 = 0,

    fn init() !Ledger {
        const allocator = std.testing.allocator;
        const storage_size_limit = vsr.sector_floor(200 * stdx.MiB);
        const cluster = try LedgerCluster.init(allocator, .{
            .cluster = .{
                .cluster_id = 0,
                .replica_count = 3,
                .standby_count = 0,
                .client_count = 1,
                .storage_size_limit = storage_size_limit,
                .seed = 123,
                .releases = &releases,
                .client_release = releases[0].release,
                .reformats_max = 0,
                .state_machine = .{
                    .batch_size_limit = constants.message_body_size_max,
                    .lsm_forest_compaction_block_count = 128 +
                        LedgerCluster.StateMachine.Forest.Options.compaction_block_count_min,
                    .lsm_forest_node_count = 4096,
                    .cache_entries_accounts = 256,
                    .cache_entries_transfers = 256,
                    .cache_entries_transfers_pending = 256,
                    .log_trace = true,
                    .aof_recovery = false,
                },
            },
            // As in `TestContext`.
            .network = .{
                .node_count = 3,
                .client_count = 1,
                .seed = 123,
                .one_way_delay_mean = .ms(50),
                .one_way_delay_min = .ms(10),
                .path_maximum_capacity = 10,
                .path_clog_duration_mean = .{ .ns = 0 },
                .path_clog_probability = stdx.PRNG.Ratio.zero(),
                .recorded_count_max = 0,
            },
            .storage = .{
                .size = storage_size_limit,
                .read_latency_min = .ms(10),
                .read_latency_mean = .ms(50),
                .write_latency_min = .ms(10),
                .write_latency_mean = .ms(50),
            },
            .storage_fault_atlas = .{
                .faulty_superblock = false,
                .faulty_wal_headers = false,
                .faulty_wal_prepares = false,
                .faulty_client_replies = false,
                .faulty_grid = false,
            },
            .callbacks = .{},
        });
        return .{ .cluster = cluster };
    }

    fn deinit(ledger: *Ledger) void {
        ledger.cluster.deinit();
    }

    fn tick(ledger: *Ledger) !void {
        ledger.ticks += 1;
        if (ledger.ticks > 60_000) return error.WaitedTooLong;
        ledger.cluster.tick();
    }

    fn primary(ledger: *Ledger) *LedgerCluster.Replica {
        var newest = &ledger.cluster.replicas[0];
        for (ledger.cluster.replicas) |*replica| {
            if (replica.view > newest.view) newest = replica;
        }
        return &ledger.cluster.replicas[newest.view % 3];
    }

    fn idle(ledger: *Ledger) bool {
        return ledger.cluster.clients[0].?.request_inflight == null;
    }

    /// Waits until the client has its reply and all replicas have committed.
    fn settle(ledger: *Ledger) !void {
        while (!ledger.idle()) try ledger.tick();
        const commit = ledger.primary().commit_min;
        for (ledger.cluster.replicas) |*replica| {
            while (replica.commit_min < commit) try ledger.tick();
        }
    }

    fn send(
        ledger: *Ledger,
        operation: LedgerCluster.StateMachine.Operation,
        events: []const u8,
    ) void {
        const message = ledger.cluster.clients[0].?.get_message();
        stdx.copy_disjoint(.inexact, u8, message.buffer[@sizeOf(vsr.Header)..], events);
        ledger.cluster.request(0, operation, message, events.len);
    }

    fn send_accounts(ledger: *Ledger) void {
        var accounts: [2]tb.Account = undefined;
        for (&accounts, 1..) |*account, id| {
            account.* = std.mem.zeroInit(tb.Account, .{ .id = id, .ledger = 1, .code = 1 });
        }
        ledger.send(.deprecated_create_accounts_unbatched, std.mem.sliceAsBytes(&accounts));
    }

    /// Pending transfers that expire one after the other, one every `interval` seconds.
    fn send_transfers_pending(ledger: *Ledger, count: u32, interval: u32) void {
        var transfers: [16]tb.Transfer = undefined;
        for (transfers[0..count], 1..) |*transfer, id| {
            transfer.* = std.mem.zeroInit(tb.Transfer, .{
                .id = id,
                .debit_account_id = 1,
                .credit_account_id = 2,
                .amount = 1,
                .ledger = 1,
                .code = 1,
                .flags = tb.TransferFlags{ .pending = true },
                .timeout = @as(u32, @intCast(id)) * interval,
            });
        }
        ledger.send(
            .deprecated_create_transfers_unbatched,
            std.mem.sliceAsBytes(transfers[0..count]),
        );
    }
};

fn seconds(ns: i128) i64 {
    return @intCast(@divFloor(ns, std.time.ns_per_s));
}

test "TLA: pulse: clock of the primary is ahead" {
    // D-15. The clock of the operating system of R1 is 40 s ahead when the cluster starts. A pulse
    // is due after every start, and it gets the time stamp of this clock.
    var ledger = try Ledger.init();
    defer ledger.deinit();
    const cluster = ledger.cluster;

    const ahead_ns = 40 * std.time.ns_per_s;
    const primary = ledger.primary();
    // The offset is subtracted from the time.
    cluster.replica_times[primary.replica].offset_coefficient_B = -ahead_ns;

    while (primary.op == 0) try ledger.tick();
    const other = &cluster.replicas[(primary.replica + 1) % 3];
    const pulse = primary.journal.header_with_op(1).?;
    try expectEqual(pulse.operation, .pulse);
    const ahead = @as(i128, pulse.timestamp) - other.clock.realtime();
    try expect(ahead > 30 * std.time.ns_per_s);
    fact("pulse_timestamp", .{
        .replica = primary.replica,
        .op = pulse.op,
        .clock_synchronized = primary.clock.realtime_synchronized() != null,
        .seconds_ahead = seconds(ahead),
    });
    while (other.commit_min < 1) try ledger.tick();

    // The clock is corrected and synchronized, but the time of the cluster stays ahead.
    cluster.replica_times[primary.replica].offset_coefficient_B = 0;
    cluster.register(0);
    try ledger.settle();
    ledger.send_accounts();
    try ledger.settle();
    const header = primary.journal.header_with_op(primary.commit_min).?;
    const ahead_later = @as(i128, header.timestamp) - other.clock.realtime();
    try expect(ahead_later > 0);
    fact("request_timestamp", .{
        .replica = primary.replica,
        .op = header.op,
        .clock_synchronized = primary.clock.realtime_synchronized() != null,
        .seconds_ahead = seconds(ahead_later),
    });
}

test "TLA: pulse: transfers expire while the primary has no clock" {
    // D-16. Every pulse stops the timer that the dropped requests have started.
    var ledger = try Ledger.init();
    defer ledger.deinit();
    const cluster = ledger.cluster;

    cluster.register(0);
    try ledger.settle();
    ledger.send_accounts();
    try ledger.settle();
    const primary = ledger.primary();

    // R1 does not hear pongs any more, so it loses the synchronization of its clock. All other
    // messages arrive.
    for (cluster.replicas) |*replica| {
        if (replica.replica == primary.replica) continue;
        cluster.network.link_filter(.{
            .source = .{ .replica = replica.replica },
            .target = .{ .replica = primary.replica },
        }).remove(.pong);
    }
    ledger.send_transfers_pending(16, 9);
    try ledger.settle();
    while (primary.clock.realtime_synchronized() != null) try ledger.tick();
    fact("clock", .{ .replica = primary.replica, .synchronized = false });

    // The client sends one more request. It is dropped again and again.
    const commit = primary.commit_min;
    const start = ledger.ticks;
    ledger.send_accounts();
    while (ledger.ticks < start + 6_000) try ledger.tick();
    try expect(!ledger.idle());
    try expectEqual(primary.view, 1);
    try expectEqual(primary.status, .normal);
    try expect(primary.commit_min > commit + 3);
    fact("pulses", .{
        .replica = primary.replica,
        .committed = primary.commit_min - commit,
        .seconds = (ledger.ticks - start) / 100,
    });
}
