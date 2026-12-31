//! Trace emission for the TLA+ model of VSR (Specular harness, Phase 2.5).
//!
//! `instrumentation-spec.md` defines which line of the code is the trigger point of which action
//! of `base.tla`, how values are encoded, and when a snapshot is taken. This file implements the
//! rules that all trigger points share:
//!
//! - One event is pending for the whole process. `begin()` first writes the pending event together
//!   with a snapshot of its owner that is taken now, and then opens the new one. An action of the
//!   model therefore covers exactly the code from its trigger point to the next one.
//! - `flush()` does the same without opening a new event. It is called before memory is freed.
//!
//! Nothing in this file changes the state of a replica, of a client or of the storage. All of it
//! is compiled into test builds only, and it is idle unless `TLA_TRACE` is set.
//!
//! A file consists of one line with the tag "config", the events (tag "trace"), and a last line
//! with the tag "end". A file without the last line is not complete.
//!
//! Environment:
//! - `TLA_TRACE`: path of the trace without the extension. Every cluster that the test creates
//!   gets a file of its own: `<path>.ndjson`, `<path>-2.ndjson`, ...
//! - `TLA_RELEASES`: 2 if a second release is installed (or used by a client) during the test.
const std = @import("std");
const builtin = @import("builtin");
const assert = std.debug.assert;

const stdx = @import("stdx");
const constants = @import("../constants.zig");
const vsr = @import("../vsr.zig");
const schema = @import("../lsm/schema.zig");
const BlockPtrConst = @import("grid.zig").BlockPtrConst;
const ForestTableIteratorType =
    @import("../lsm/forest_table_iterator.zig").ForestTableIteratorType;
const journal_zig = @import("journal.zig");
const replica_zig = @import("replica.zig");

pub const enabled = builtin.is_test;

const gpa = std.heap.page_allocator;
const Header = vsr.Header;

/// Timer events that the code repeats although nothing has changed. If the same event with the
/// same arguments has left the same replica state unchanged before, it is not written again.
/// (An idle replica checks its journal every 100ms.) All other events are always written.
const events_idle = [_][]const u8{
    "OnJournalRepairTimeout",
    "SendCommit",
    "OnAbdicateTimeout",
    "SendExitView",
    "ResendJoinView",
    "Advertise",
};

const Snapshot = *const fn (owner: *const anyopaque, out: *Out) void;

const Pending = struct {
    name: []const u8,
    replica: ?u8,
    client: ?usize,
    owner: *const anyopaque,
    snapshot: Snapshot,
    /// The snapshot is one of a replica (and not of a client).
    of_replica: bool,
    timestamp: i96,
};

const ReplicaState = struct {
    /// Above 0 while a handler runs that ends with `repair()`, see `Scope`.
    partial: u32 = 0,
    /// The address range of the replica, to find the owner of a superblock or of client replies.
    base: usize = 0,
    size: usize = 0,
    snapshot: ?Snapshot = null,
    /// The snapshot in the last event of this replica, and hashes of the idle events since then.
    last: Out = .{},
    idle: std.AutoHashMapUnmanaged(u64, void) = .empty,
};

const Held = struct { pending: Pending, message: Out };

const State = struct {
    active: bool = false,
    file: std.Io.File = undefined,
    file_offset: u64 = 0,
    files_count: u32 = 0,
    path: []const u8 = "",

    config: Config = undefined,
    clients: std.ArrayList(u128) = .empty,
    /// All event lines of the current file.
    text: Out = .{},
    events_count: u64 = 0,
    events_idle_count: u64 = 0,

    pending: ?Pending = null,
    /// The arguments of the pending event: the members of the JSON object `msg`.
    message: Out = .{},
    /// The snapshot of an event whose replica is not in memory.
    fixed: Out = .{},
    scratch: Out = .{},

    holding: bool = false,
    held: std.ArrayList(Held) = .empty,

    /// The messages that were handed to the network since the last line, see `sent()`.
    sent: Out = .{},
    sent_next: Out = .{},

    /// The storage has just lost the data of a write, see `write_lost()`.
    write_lost: bool = false,

    replicas: [constants.members_max]ReplicaState = @splat(.{}),
    /// From the checksum of a prepare to the prepare. Only for decoding `header.parent`.
    prepares: std.AutoHashMapUnmanaged(u128, Pair) = .empty,
};

var state: State = .{};

pub const Config = struct {
    cluster: u128,
    replica_count: u8,
    pipeline_requests_limit: u32,
    /// The release of the formatted cluster.
    release: vsr.Release,
    /// `cluster.replica_upgrades`: set while a replica stops in order to restart in a new release.
    replica_upgrades: []const ?vsr.Release,
    releases: u8 = 1,
    release_new: ?vsr.Release = null,
};

// -------------------------------------------------------------------------------------------------
// Lifecycle

/// Called by `Cluster.init()` before the first replica is opened.
pub fn cluster_start(config: Config) void {
    if (state.active) finish();

    const path = std.testing.environ.getPosix("TLA_TRACE") orelse return;
    state.path = path;
    state.config = config;
    if (std.testing.environ.getPosix("TLA_RELEASES")) |text| {
        state.config.releases = std.fmt.parseUnsigned(u8, text, 10) catch @panic("TLA_RELEASES");
    }

    state.files_count += 1;
    var name_buffer: [std.fs.max_path_bytes]u8 = undefined;
    file_create(if (state.files_count == 1)
        std.fmt.bufPrint(&name_buffer, "{s}.ndjson", .{path}) catch unreachable
    else
        std.fmt.bufPrint(&name_buffer, "{s}-{}.ndjson", .{ path, state.files_count }) catch
            unreachable);

    state.clients.clearRetainingCapacity();
    state.text.bytes.clearRetainingCapacity();
    state.events_count = 0;
    state.events_idle_count = 0;
    state.pending = null;
    state.holding = false;
    state.held.clearRetainingCapacity();
    state.sent.bytes.clearRetainingCapacity();
    state.write_lost = false;
    for (&state.replicas) |*replica| {
        replica.partial = 0;
        replica.base = 0;
        replica.size = 0;
        replica.snapshot = null;
        replica.last.bytes.clearRetainingCapacity();
        replica.idle.clearRetainingCapacity();
    }
    state.prepares.clearRetainingCapacity();
    const root = Header.Prepare.root(config.cluster);
    prepare_known(&root);

    state.active = true;
    config_write();
}

/// Called by `Cluster.deinit()`, or earlier by a scenario that ends its trace itself.
pub fn finish() void {
    if (!state.active) return;
    flush();
    assert(state.held.items.len == 0);
    state.active = false;
    file_complete();
}

/// The next step of the code will violate a property of the model. This ends the trace, so that
/// it can be accepted, and goes on in `findings/<name>.ndjson` next to it. The second file has
/// the whole run from its beginning, and validating it must report the violation.
pub fn finding() void {
    if (!state.active) return;
    flush();
    assert(state.held.items.len == 0);
    file_complete();

    var name_buffer: [std.fs.max_path_bytes]u8 = undefined;
    file_create(std.fmt.bufPrint(&name_buffer, "{s}/findings/{s}.ndjson", .{
        std.fs.path.dirname(state.path) orelse ".",
        std.fs.path.basename(state.path),
    }) catch unreachable);
    config_write();
    state.file.writePositionalAll(std.testing.io, state.text.bytes.items, config_size) catch |err|
        file_panic(err);
}

fn file_create(name: []const u8) void {
    const cwd = std.Io.Dir.cwd();
    if (std.fs.path.dirname(name)) |directory| {
        cwd.createDirPath(std.testing.io, directory) catch |err|
            std.debug.panic("tla_trace: cannot create {s}: {}", .{ directory, err });
    }
    state.file = cwd.createFile(std.testing.io, name, .{}) catch |err|
        std.debug.panic("tla_trace: cannot create {s}: {}", .{ name, err });
}

/// Until now the first line was padded, so that a client could be added to it. The last line tells
/// that the file is complete.
fn file_complete() void {
    const io = std.testing.io;
    const out = &state.scratch;
    out.bytes.clearRetainingCapacity();
    config_line(out);
    out.raw("\n");
    out.raw(state.text.bytes.items);
    out.raw("{");
    out.field("tag", "end");
    out.field("events", state.events_count);
    out.raw("}\n");
    state.file.writePositionalAll(io, out.bytes.items, 0) catch |err| file_panic(err);
    state.file.setLength(io, out.bytes.items.len) catch |err| file_panic(err);
    state.file.close(io);

    std.debug.print("tla_trace: {s} (file {}): {} events, {} repeated idle events left out\n", .{
        state.path,
        state.files_count,
        state.events_count,
        state.events_idle_count,
    });
}

/// Whether events are being recorded at the moment.
pub fn active() bool {
    return state.active;
}

fn file_panic(err: anyerror) noreturn {
    std.debug.panic("tla_trace: cannot write {s}: {}", .{ state.path, err });
}

const config_size = 1024;

fn config_write() void {
    state.scratch.bytes.clearRetainingCapacity();
    config_line(&state.scratch);
    assert(state.scratch.bytes.items.len < config_size);
    while (state.scratch.bytes.items.len < config_size - 1) state.scratch.raw(" ");
    state.scratch.raw("\n");
    state.file.writePositionalAll(std.testing.io, state.scratch.bytes.items, 0) catch |err|
        file_panic(err);
}

fn config_line(out: *Out) void {
    out.raw("{\"tag\":\"config\",\"config\":{");
    out.field("replica_count", state.config.replica_count);
    out.key("clients");
    out.raw("[");
    for (state.clients.items, 0..) |_, index| out.element(ClientName{ .index = index });
    out.raw("]");
    out.field("journal_slot_count", constants.journal_slot_count);
    out.field("headers_per_sector", @divExact(constants.sector_size, @sizeOf(Header)));
    out.field("journal_iops_write_max", constants.journal_iops_write_max);
    out.field("lsm_compaction_ops", constants.lsm_compaction_ops);
    out.field("pipeline_prepare_queue_max", constants.pipeline_prepare_queue_max);
    out.field(
        "pipeline_cache_capacity",
        constants.pipeline_prepare_queue_max + state.config.pipeline_requests_limit,
    );
    out.field("clients_max", constants.clients_max);
    out.field("releases", state.config.releases);
    out.raw("}}");
}

// -------------------------------------------------------------------------------------------------
// Events

/// Opens an event of a replica.
pub fn begin(replica: anytype, comptime name: []const u8, message: anytype) void {
    if (!state.active) return;
    const Replica = @typeInfo(@TypeOf(replica)).pointer.child;
    const registered = &state.replicas[replica.replica];
    registered.base = @intFromPtr(replica);
    registered.size = @sizeOf(Replica);
    registered.snapshot = snapshot_replica(Replica);
    open(.{
        .name = name,
        .replica = replica.replica,
        .client = null,
        .owner = @ptrCast(replica),
        .snapshot = registered.snapshot.?,
        .of_replica = true,
        .timestamp = now(),
    }, message);
}

/// Opens an event of the replica that contains `address`, for the files that do not know the type
/// of the replica. Nothing happens if no replica of the cluster contains it, for example if a
/// superblock is being formatted.
pub fn begin_at(address: *const anyopaque, comptime name: []const u8, message: anytype) void {
    if (!state.active) return;
    for (&state.replicas, 0..) |*registered, index| {
        const snapshot = registered.snapshot orelse continue;
        if (@intFromPtr(address) < registered.base) continue;
        if (@intFromPtr(address) >= registered.base + registered.size) continue;
        open(.{
            .name = name,
            .replica = @intCast(index),
            .client = null,
            .owner = @ptrFromInt(registered.base),
            .snapshot = snapshot,
            .of_replica = true,
            .timestamp = now(),
        }, message);
        return;
    }
}

/// Opens an event of a client. `replica` is the sender of a pong.
pub fn begin_client(
    sender: anytype,
    comptime name: []const u8,
    replica: ?u8,
    message: anytype,
) void {
    if (!state.active) return;
    const Client = @typeInfo(@TypeOf(sender)).pointer.child;
    // Clients are numbered in the order of their first event: a request, or a pong (a client also
    // sends pings before it registers).
    if (client_index(sender.id) == null) {
        flush();
        state.clients.append(gpa, sender.id) catch @panic("tla_trace: out of memory");
        config_write();
    }
    open(.{
        .name = name,
        .replica = replica,
        .client = client_index(sender.id).?,
        .owner = @ptrCast(sender),
        .snapshot = snapshot_client(Client),
        .of_replica = false,
        .timestamp = now(),
    }, message);
}

/// A replica answers the ping of a client with an eviction: an event of the client with the
/// snapshot of the replica.
pub fn begin_client_ping_evict(replica: anytype, client_id: u128, message: anytype) void {
    if (!state.active) return;
    open(.{
        .name = "ClientPing",
        .replica = replica.replica,
        .client = client_index(client_id).?,
        .owner = @ptrCast(replica),
        .snapshot = snapshot_replica(@typeInfo(@TypeOf(replica)).pointer.child),
        .of_replica = true,
        .timestamp = now(),
    }, message);
}

/// The process of a replica has ended, and the storage has decided about the writes that were in
/// flight. What is left is the data file.
pub fn begin_crash(replica: u8, storage: anytype) void {
    begin_down("Crash", replica, storage, .{});
}

/// `tigerbeetle recover` has written a new data file.
pub fn begin_recover(replica: u8, storage: anytype) void {
    begin_down("Recover", replica, storage, .{});
}

/// A sector of a data file has become unreadable: a fault that a test injects into the storage.
pub fn begin_damage(
    cluster: anytype,
    replica: u8,
    comptime name: []const u8,
    message: anytype,
) void {
    if (!state.active) return;
    if (cluster.replica_health[replica] == .up) {
        begin(&cluster.replicas[replica], name, message);
    } else {
        begin_down(name, replica, &cluster.storages[replica], message);
    }
}

/// There is no replica in memory. Everything in the snapshot is read from the data file.
fn begin_down(
    comptime name: []const u8,
    replica: u8,
    storage: anytype,
    message: anytype,
) void {
    if (!state.active) return;
    flush();
    const superblock = disk_superblock(storage);
    state.fixed.bytes.clearRetainingCapacity();
    state.fixed.field("status", "down");
    superblock_field(&state.fixed, superblock);
    state.fixed.key("disk");
    state.fixed.raw("{");
    disk_members(&state.fixed, storage, state.config.cluster, &superblock.vsr_state.checkpoint);
    state.fixed.raw("}");
    open(.{
        .name = name,
        .replica = replica,
        .client = null,
        .owner = &state.fixed,
        .snapshot = snapshot_fixed,
        .of_replica = true,
        .timestamp = now(),
    }, message);
}

/// Adds arguments to the pending event `name`, for values that the code computes after the
/// trigger point.
pub fn amend(comptime name: []const u8, message: anytype) void {
    if (!state.active) return;
    assert(std.mem.eql(u8, state.pending.?.name, name));
    state.message.members(message);
}

/// `ClientReplies.write_reply()` first answers the reads that wait for the reply, and stores it
/// after that. The model has the opposite order, so an event that begins in between (a repeated
/// request) is held back until the reply has been stored.
pub fn hold() void {
    assert(!state.holding);
    state.holding = true;
}

pub fn release_held() void {
    assert(state.holding);
    state.holding = false;
    for (state.held.items) |*held| {
        flush();
        state.pending = held.pending;
        state.message.bytes.clearRetainingCapacity();
        state.message.raw(held.message.bytes.items);
        held.message.bytes.deinit(gpa);
    }
    state.held.clearRetainingCapacity();
}

fn open(pending: Pending, message: anytype) void {
    assert(state.active);
    if (state.holding) {
        var held: Held = .{ .pending = pending, .message = .{} };
        held.message.members(message);
        state.held.append(gpa, held) catch @panic("tla_trace: out of memory");
        return;
    }
    flush();
    state.pending = pending;
    state.message.bytes.clearRetainingCapacity();
    state.message.members(message);
}

/// Writes the pending event with a snapshot that is taken now.
pub fn flush() void {
    if (!state.active) return;
    const pending = state.pending orelse return;
    state.pending = null;

    const snapshot = &state.scratch;
    snapshot.bytes.clearRetainingCapacity();
    pending.snapshot(pending.owner, snapshot);

    if (pending.of_replica) {
        const replica = &state.replicas[pending.replica.?];
        const unchanged = std.mem.eql(u8, replica.last.bytes.items, snapshot.bytes.items);
        if (!unchanged) {
            replica.last.bytes.clearRetainingCapacity();
            replica.last.raw(snapshot.bytes.items);
            replica.idle.clearRetainingCapacity();
        } else if (is_idle_event(pending.name)) {
            var hasher = std.hash.Wyhash.init(0);
            hasher.update(pending.name);
            hasher.update(state.message.bytes.items);
            hasher.update(state.sent.bytes.items);
            const known = replica.idle.getOrPut(gpa, hasher.final()) catch
                @panic("tla_trace: out of memory");
            if (known.found_existing) {
                state.events_idle_count += 1;
                state.sent.bytes.clearRetainingCapacity();
                return;
            }
        }
    }

    const start = state.text.bytes.items.len;
    const out = &state.text;
    out.raw("{\"tag\":\"trace\",\"ts\":\"");
    out.integer(pending.timestamp);
    out.raw("\",\"event\":{");
    out.field("name", pending.name);
    if (pending.replica) |replica| out.field("nid", replica);
    if (pending.client) |index| out.field("client", ClientName{ .index = index });
    if (state.message.bytes.items.len > 0) {
        out.key("msg");
        out.raw("{");
        out.raw(state.message.bytes.items);
        out.raw("}");
    }
    out.key("state");
    out.raw("{");
    out.raw(snapshot.bytes.items);
    out.raw("}");
    if (state.sent.bytes.items.len > 0) {
        out.key("sent");
        out.raw("[");
        out.raw(state.sent.bytes.items);
        out.raw("]");
        state.sent.bytes.clearRetainingCapacity();
    }
    out.raw("}}\n");
    state.events_count += 1;

    const line = out.bytes.items[start..];
    state.file.writePositionalAll(std.testing.io, line, config_size + start) catch |err|
        file_panic(err);
}

fn is_idle_event(name: []const u8) bool {
    for (events_idle) |idle| {
        if (std.mem.eql(u8, idle, name)) return true;
    }
    return false;
}

fn now() i96 {
    return std.Io.Timestamp.now(std.testing.io, .real).nanoseconds;
}

// -------------------------------------------------------------------------------------------------
// Handlers that end with `repair()`

/// While the depth of a replica is above 0, its snapshots contain `"partial": true`: a handler is
/// still running that ends with `repair()`, and another event has begun inside of it.
pub const Scope = struct {
    replica: u8,
    depth: u32,

    pub fn exit(scope: Scope) void {
        state.replicas[scope.replica].partial = scope.depth;
    }
};

pub fn enter(replica: anytype) Scope {
    return .{
        .replica = replica.replica,
        .depth = state.replicas[replica.replica].partial,
    };
}

pub fn raise(replica: anytype) void {
    state.replicas[replica.replica].partial += 1;
}

/// The callers of `Replica.repair_header()`. `other` includes `on_repair()` if it has opened the
/// event already.
pub const RepairHeaderCaller = enum { on_headers, on_repair, other };

// -------------------------------------------------------------------------------------------------
// Values

/// `[op, view]`; the view is -1 for a reserved or blank header and -2 for a damaged one.
pub const Pair = struct {
    op: u64,
    view: i64,

    pub fn tla_write(pair: Pair, out: *Out) void {
        out.raw("[");
        out.element(pair.op);
        out.element(pair.view);
        out.raw("]");
    }
};

/// A prepare, or the header of a reply.
pub fn prepare(header: anytype) Pair {
    return .{ .op = header.op, .view = header.view };
}

/// A timestamp in nanoseconds as a number that TLC can handle (31 bits): 1000 units for every
/// millisecond of the clock, and 1 for every nanosecond that the code has added to it. The clocks
/// of the simulation run in whole milliseconds, so this keeps the order and every "+ 1".
pub fn time(timestamp: u64) u64 {
    const added = timestamp % std.time.ns_per_ms;
    assert(added < 1000);
    const encoded = @divFloor(timestamp, std.time.ns_per_ms) * 1000 + added;
    assert(encoded <= std.math.maxInt(i32));
    return encoded;
}

/// Records a message that has been handed to the network. It becomes a part of the pending event:
/// an action covers all code from its trigger point to the next one. The same message to several
/// replicas is recorded once.
pub fn sent(message: anytype) void {
    if (!state.active) return;
    const out = &state.sent_next;
    out.bytes.clearRetainingCapacity();
    out.value(message);
    if (std.mem.indexOf(u8, state.sent.bytes.items, out.bytes.items) != null) return;
    state.sent.separate();
    state.sent.raw(out.bytes.items);
}

/// Called by the storage right before the callback of a write whose data it has lost.
pub fn write_lost() void {
    state.write_lost = true;
}

/// The prepare whose write to the disk has completed. The journal does not know whether the
/// storage has lost it.
pub fn prepare_written(header: *const Header.Prepare) struct { op: u64, view: i64, lost: bool } {
    defer state.write_lost = false;
    return .{ .op = header.op, .view = header.view, .lost = state.write_lost };
}

/// The headers of a view or join_view message, or those of the superblock.
pub const ViewHeaders = struct {
    slice: []const Header.Prepare,

    pub fn tla_write(headers: ViewHeaders, out: *Out) void {
        out.raw("[");
        for (headers.slice) |*header| {
            out.element(switch (vsr.Headers.jv_header_type(header)) {
                .blank => Pair{ .op = header.op, .view = -1 },
                .valid => prepare(header),
            });
        }
        out.raw("]");
    }
};

/// One of the two rings of the journal, per slot.
pub const Ring = struct {
    cluster: u128,
    headers: []const Header.Prepare,

    pub fn tla_write(ring: Ring, out: *Out) void {
        out.raw("[");
        for (ring.headers, 0..) |*header, slot| {
            if (journal_zig.header_ok(ring.cluster, .{ .index = slot }, header)) |ok| {
                out.element(if (ok.operation == .reserved)
                    Pair{ .op = slot, .view = -1 }
                else
                    prepare(&ok));
            } else {
                out.element(Pair{ .op = slot, .view = -2 });
            }
        }
        out.raw("]");
    }
};

/// The first `count` bits, as booleans.
pub const Bits = struct {
    bits: u128,
    count: usize,

    pub fn tla_write(bits: Bits, out: *Out) void {
        out.raw("[");
        for (0..bits.count) |index| {
            out.element(bits.bits & (@as(u128, 1) << @intCast(index)) != 0);
        }
        out.raw("]");
    }
};

pub const ClientName = struct {
    index: usize,

    pub fn tla_write(name: ClientName, out: *Out) void {
        out.raw("\"c");
        out.integer(name.index + 1);
        out.raw("\"");
    }
};

fn client_index(id: u128) ?usize {
    return std.mem.indexOfScalar(u128, state.clients.items, id);
}

/// Every client sends a request (an event of its own) before a replica can know it.
pub fn client(id: u128) ClientName {
    if (!state.active) return .{ .index = 0 };
    return .{ .index = client_index(id).? };
}

/// 0 = none, 1 = the release of the formatted cluster, 2 = the newer one.
pub fn release(value: ?vsr.Release) u8 {
    if (!state.active) return 0;
    const release_value = value orelse return 0;
    if (release_value.value == 0) return 0;
    if (release_value.value == state.config.release.value) return 1;
    assert(state.config.releases == 2);
    assert(release_value.value > state.config.release.value);
    if (state.config.release_new) |release_new| {
        assert(release_value.value == release_new.value);
    } else {
        state.config.release_new = release_value;
    }
    return 2;
}

/// Whether events of upgrades (`Advertise`, `OnPing`) are recorded.
pub fn upgrades() bool {
    return state.active and state.config.releases == 2;
}

/// The name of an operation in the model.
pub fn operation(value: vsr.Operation) []const u8 {
    return if (value == .register) "register" else "request";
}

/// Records which prepare has this checksum, for `parent_view()`.
pub fn prepare_known(header: *const Header.Prepare) void {
    state.prepares.put(gpa, header.checksum, prepare(header)) catch
        @panic("tla_trace: out of memory");
}

/// The prepare that a prepare_ok refers to.
pub fn prepare_by_checksum(checksum: u128) Pair {
    return state.prepares.get(checksum).?;
}

/// The view of the prepare that `header.parent` refers to.
pub fn parent_view(header: *const Header.Prepare) i64 {
    if (!state.active) return 0;
    const parent = state.prepares.get(header.parent).?;
    assert(parent.op + 1 == header.op);
    return parent.view;
}

// -------------------------------------------------------------------------------------------------
// Snapshots

fn snapshot_fixed(owner: *const anyopaque, out: *Out) void {
    const fixed: *const Out = @ptrCast(@alignCast(owner));
    out.raw(fixed.bytes.items);
}

fn snapshot_client(comptime Client: type) Snapshot {
    return struct {
        fn write(owner: *const anyopaque, out: *Out) void {
            const self: *const Client = @ptrCast(@alignCast(owner));
            out.field("view", self.view);
            out.field("session", self.session);
            out.field("request", self.request_number -| 1);
            out.field("status", @as([]const u8, if (self.evicted)
                "evicted"
            else if (self.request_inflight != null)
                "waiting"
            else
                "idle"));
        }
    }.write;
}

fn superblock_field(out: *Out, header: *const vsr.superblock.SuperBlockHeader) void {
    out.key("superblock");
    out.raw("{");
    superblock_members(out, &header.vsr_state, header.view_headers().slice);
    out.raw("}");
}

fn superblock_members(
    out: *Out,
    vsr_state: *const vsr.superblock.SuperBlockHeader.VSRState,
    headers: []const Header.Prepare,
) void {
    out.field("view", vsr_state.view);
    out.field("log_view", vsr_state.log_view);
    out.field("commit_max", vsr_state.commit_max);
    out.field("sync_op_min", vsr_state.sync_op_min);
    out.field("sync_op_max", vsr_state.sync_op_max);
    out.field("headers", ViewHeaders{ .slice = headers });
    out.field("checkpoint", prepare(&vsr_state.checkpoint.header));
    out.field("release", release(vsr_state.checkpoint.release));
}

// -------------------------------------------------------------------------------------------------
// The data file: what a process would read from it now

const disk_buffer_size = @max(constants.message_size_max, constants.block_size);
var disk_buffer: [disk_buffer_size]u8 align(constants.sector_size) = undefined;

/// Both rings of the write-ahead log, the client replies, and the blocks of the checkpoint. All of
/// it goes through the same checks that the code applies when it reads the data file.
fn disk_members(
    out: *Out,
    storage: anytype,
    cluster: u128,
    checkpoint: *const vsr.CheckpointState,
) void {
    var headers: [constants.journal_slot_count]Header.Prepare = undefined;
    _ = storage.tla_read(.wal_headers, 0, std.mem.sliceAsBytes(&headers));
    out.field("headers", Ring{ .cluster = cluster, .headers = &headers });

    // Like `recover_prepare_callback()` of the journal.
    for (&headers, 0..) |*header, slot| {
        const message = disk_message(storage, .wal_prepares, Header.Prepare, slot);
        header.* = std.mem.zeroes(Header.Prepare);
        if (message) |found| {
            const padding = disk_buffer[found.size..vsr.sector_ceil(found.size)];
            if (stdx.zeroed(padding)) header.* = found.*;
        }
    }
    out.field("prepares", Ring{ .cluster = cluster, .headers = &headers });

    // Like `read_reply_callback()` of the client replies.
    out.key("replies");
    out.raw("[");
    for (0..constants.clients_max) |slot| {
        const reply = disk_message(storage, .client_replies, Header.Reply, slot) orelse continue;
        out.element(.{
            .client = client(reply.client),
            .slot = slot + 1,
            .header = prepare(reply),
        });
    }
    out.raw("]");

    const complete = disk_checkpoint_complete(storage, checkpoint);
    out.field("checkpoint_blocks", complete);
    out.key("checkpoint_sessions");
    out.raw("[");
    if (complete) disk_checkpoint_sessions(out, storage, checkpoint);
    out.raw("]");
}

/// The working superblock, chosen by the function that chooses it when a replica opens the file.
fn disk_superblock(storage: anytype) *const vsr.superblock.SuperBlockHeader {
    const Copies = [constants.superblock_copies]vsr.superblock.SuperBlockHeader;
    const static = struct {
        var copies: Copies align(constants.sector_size) = undefined;
        var quorums: vsr.superblock.Quorums = .{};
    };
    for (&static.copies, 0..) |*copy, index| {
        const offset = vsr.superblock.superblock_copy_size * index;
        _ = storage.tla_read(.superblock, offset, std.mem.asBytes(copy));
    }
    const quorum = static.quorums.working(&static.copies, .open) catch |err|
        std.debug.panic("tla_trace: superblock: {}", .{err});
    return quorum.header;
}

fn disk_message(
    storage: anytype,
    zone: vsr.Zone,
    comptime MessageHeader: type,
    slot: usize,
) ?*const MessageHeader {
    const buffer = disk_buffer[0..constants.message_size_max];
    if (!storage.tla_read(zone, slot * constants.message_size_max, buffer)) return null;
    const header = std.mem.bytesAsValue(MessageHeader, buffer[0..@sizeOf(MessageHeader)]);
    if (!header.valid_checksum()) return null;
    if (!header.valid_checksum_body(buffer[@sizeOf(MessageHeader)..header.size])) return null;
    return header;
}

/// The block in `disk_buffer`, or null if the data file does not have it, or not intact. Like
/// `read_block_validate()` of the grid.
fn disk_block(storage: anytype, reference: vsr.BlockReference) ?BlockPtrConst {
    const block = disk_buffer[0..constants.block_size];
    const offset = (reference.address - 1) * constants.block_size;
    if (!storage.tla_read(.grid, offset, block)) return null;
    const header = std.mem.bytesAsValue(Header.Block, block[0..@sizeOf(Header.Block)]);
    if (!header.valid_checksum()) return null;
    if (header.checksum != reference.checksum) return null;
    if (!header.valid_checksum_body(block[@sizeOf(Header.Block)..header.size])) return null;
    if (!stdx.zeroed(block[header.size..vsr.sector_ceil(header.size)])) return null;
    return block;
}

/// Whether all blocks are in the grid that the checkpoint itself consists of: both parts of the
/// free set, the client sessions, and the manifest. (Tables are not among them.)
fn disk_checkpoint_complete(storage: anytype, checkpoint: *const vsr.CheckpointState) bool {
    inline for (.{
        "free_set_blocks_acquired",
        "free_set_blocks_released",
        "client_sessions",
    }) |name| {
        var next: ?vsr.BlockReference = disk_trailer(checkpoint, name);
        while (next) |reference| {
            const block = disk_block(storage, reference) orelse return false;
            next = schema.TrailerNode.previous(block);
        }
    }
    var next: ?vsr.BlockReference = .{
        .address = checkpoint.manifest_newest_address,
        .checksum = checkpoint.manifest_newest_checksum,
    };
    for (0..checkpoint.manifest_block_count) |_| {
        const block = disk_block(storage, next.?) orelse return false;
        next = schema.ManifestNode.previous(block);
    }
    return true;
}

/// Whether the block that has just been written to this address is one of those above.
pub fn block_of_checkpoint(storage: anytype, address: u64) bool {
    if (!state.active) return false;
    const block = disk_buffer[0..constants.block_size];
    const written = storage.tla_read(.grid, (address - 1) * constants.block_size, block);
    assert(written);
    const header = std.mem.bytesAsValue(Header.Block, block[0..@sizeOf(Header.Block)]);
    return switch (header.block_type) {
        .free_set, .client_sessions, .manifest => true,
        .index, .value => false,
        .reserved => unreachable,
    };
}

/// The number of tables that a state sync has to bring, see `sync_enqueue_tables()`, and that are
/// not complete in the grid. The ops are the range of the sync.
fn disk_tables_missing(storage: anytype, forest: anytype, op_min: u64, op_max: u64) u32 {
    if (op_max == 0) return 0;
    const snapshot_min = vsr.Snapshot.readable_at_commit(op_min);
    const snapshot_max = vsr.Snapshot.readable_at_commit(op_max);
    var count: u32 = 0;
    var tables: ForestTableIteratorType(@TypeOf(forest.*)) = .{};
    while (tables.next(forest)) |table| {
        if (table.snapshot_min < snapshot_min or table.snapshot_min > snapshot_max) continue;
        if (!disk_table_complete(storage, table.address, table.checksum)) count += 1;
    }
    return count;
}

fn disk_table_complete(storage: anytype, address: u64, checksum: u128) bool {
    const index_block = disk_block(storage, .{ .address = address, .checksum = checksum }) orelse
        return false;
    var values: [constants.lsm_table_value_blocks_max]vsr.BlockReference = undefined;
    const index = schema.TableIndex.from_block_without_schema(index_block);
    const addresses = index.value_addresses_used(index_block);
    const checksums = index.value_checksums_used(index_block);
    for (values[0..addresses.len], addresses, checksums) |*value, value_address, value_checksum| {
        value.* = .{ .address = value_address, .checksum = value_checksum.value };
    }
    for (values[0..addresses.len]) |value| {
        if (disk_block(storage, value) == null) return false;
    }
    return true;
}

fn disk_trailer(
    checkpoint: *const vsr.CheckpointState,
    comptime name: []const u8,
) ?vsr.BlockReference {
    const address = @field(checkpoint, name ++ "_last_block_address");
    if (address == 0) return null;
    return .{ .address = address, .checksum = @field(checkpoint, name ++ "_last_block_checksum") };
}

/// The client sessions in the checkpoint, in the format of `ClientSessions.encode()`.
fn disk_checkpoint_sessions(
    out: *Out,
    storage: anytype,
    checkpoint: *const vsr.CheckpointState,
) void {
    const last = disk_trailer(checkpoint, "client_sessions") orelse return;
    const block = disk_block(storage, last).?;
    assert(schema.TrailerNode.previous(block) == null); // With `clients_max` = 7 there is only one.
    const body = schema.TrailerNode.body(block);
    assert(body.len == checkpoint.client_sessions_size);
    const headers_size = constants.clients_max * @sizeOf(Header.Reply);
    const headers = std.mem.bytesAsSlice(Header.Reply, body[0..headers_size]);
    const sessions = std.mem.bytesAsSlice(u64, body[headers_size..]);
    for (headers, sessions, 1..) |*header, session, slot| {
        if (session == 0) continue;
        out.element(.{
            .client = client(header.client),
            .session = session,
            .header = prepare(header),
            .slot = slot,
        });
    }
}

fn snapshot_replica(comptime Replica: type) Snapshot {
    return struct {
        fn write(owner: *const anyopaque, out: *Out) void {
            const self: *const Replica = @ptrCast(@alignCast(owner));

            // The storage of a replica that stops for an upgrade has been reset already, and the
            // process will be closed as soon as the current step of the storage returns.
            if (state.config.replica_upgrades[self.replica]) |release_next| {
                if (release_next.value != self.release.value) {
                    out.field("status", "down");
                    superblock_field(out, self.superblock.working);
                    write_disk(self, out, .{ .tables = false });
                    return;
                }
            }

            out.field("status", @tagName(self.status));
            out.field("partial", state.replicas[self.replica].partial > 0);
            out.field("view", self.view);
            out.field("log_view", self.log_view);
            write_journal(self, out);
            superblock_field(out, self.superblock.working);
            write_disk(self, out, .{ .tables = tables_known(self) });
            // `Replica.open()` has not computed the rest yet.
            if (self.status == .recovering) return;

            out.field("clock_synchronized", self.clock.epoch.synchronized != null);
            out.field("op", self.op);
            out.field("commit_min", self.commit_min);
            out.field("commit_max", self.commit_max);
            write_journal_writes(self, out);
            write_commit(self, out);
            write_pipeline(self, out);
            write_clients(self, out);
            write_sync(self, out);
            write_upgrade(self, out);
        }

        /// The manifest in the memory has the list of the tables.
        fn tables_known(self: *const Replica) bool {
            return self.state_machine_opened and self.syncing == .idle;
        }

        fn write_disk(self: *const Replica, out: *Out, options: struct { tables: bool }) void {
            const storage = self.superblock.storage;
            const vsr_state = &self.superblock.working.vsr_state;
            out.key("disk");
            out.raw("{");
            disk_members(out, storage, self.cluster, &vsr_state.checkpoint);
            if (options.tables) {
                out.field("tables_missing", disk_tables_missing(
                    storage,
                    &self.state_machine.forest,
                    vsr_state.sync_op_min,
                    vsr_state.sync_op_max,
                ));
            }
            out.raw("}");
        }

        fn write_journal(self: *const Replica, out: *Out) void {
            const journal = &self.journal;
            out.field("headers", Ring{ .cluster = self.cluster, .headers = journal.headers });
            out.field("headers_redundant", Ring{
                .cluster = self.cluster,
                .headers = journal.headers_redundant,
            });

            inline for (.{ "dirty", "faulty" }) |name| {
                out.key(name);
                out.raw("[");
                for (0..journal.headers.len) |slot| {
                    if (@field(journal, name).bit(.{ .index = slot })) out.element(slot);
                }
                out.raw("]");
            }

            out.key("inhabited");
            out.raw("[");
            for (journal.headers, 0..) |*header, slot| {
                out.element(@as(u8, if (!journal.prepare_inhabited[slot])
                    0
                else if (journal.prepare_checksums[slot] == header.checksum)
                    1
                else
                    2));
            }
            out.raw("]");
        }

        fn write_journal_writes(self: *const Replica, out: *Out) void {
            inline for (.{
                .{ "prepare_writes", .prepares },
                .{ "header_writes", .headers },
            }) |entry| {
                out.key(entry[0]);
                out.raw("[");
                // Writes of `recover_fix()` have no message.
                if (self.journal.status == .recovered) {
                    var writes = self.journal.writes.iterate_const();
                    while (writes.next()) |journal_write| {
                        if (journal_write.range.ring == entry[1]) {
                            out.element(prepare(journal_write.message.header));
                        }
                    }
                }
                out.raw("]");
            }
        }

        fn write_commit(self: *const Replica, out: *Out) void {
            out.field("commit_stage", @tagName(self.commit_stage));
            out.key("commit_prepare");
            if (self.commit_prepare) |message| {
                out.value(prepare(message.header));
            } else {
                out.raw("[]");
            }

            out.field("join_view_quorum", self.join_view_quorum);
            out.key("own_join_view");
            if (self.join_view_from_all_replicas[self.replica]) |message| {
                out.value(replica_zig.TlaVote{ .message = message });
            } else {
                out.raw("[]");
            }
            out.key("view_headers");
            out.raw("{");
            out.field("command", @tagName(self.view_headers.command));
            out.field("headers", ViewHeaders{ .slice = self.view_headers.array.const_slice() });
            out.raw("}");
        }

        fn write_pipeline(self: *const Replica, out: *Out) void {
            out.key("pipeline");
            out.raw("[");
            switch (self.pipeline) {
                .queue => |*queue| {
                    var prepares = queue.prepare_queue.iterator();
                    while (prepares.next()) |entry| out.element(prepare(entry.message.header));
                },
                .cache => |*cache| for (cache.prepares) |message_or_null| {
                    const message = message_or_null orelse continue;
                    out.element(prepare(message.header));
                },
            }
            out.raw("]");

            out.key("acks");
            out.raw("[");
            switch (self.pipeline) {
                .queue => |*queue| {
                    var prepares = queue.prepare_queue.iterator();
                    while (prepares.next()) |entry| {
                        var replicas = entry.ok_from_all_replicas.iterate();
                        while (replicas.next()) |replica| {
                            out.separate();
                            out.raw("[");
                            out.element(replica);
                            out.element(entry.message.header.op);
                            out.element(entry.message.header.view);
                            out.raw("]");
                        }
                    }
                },
                .cache => {},
            }
            out.raw("]");

            out.field("primary_abdicating", self.primary_abdicating);
            out.field("primary_abdicate_ticking", self.primary_abdicate_timeout.ticking);
            out.field("prepare_timestamp", time(@max(
                self.state_machine.prepare_timestamp,
                self.state_machine.commit_timestamp,
            )));
        }

        fn write_clients(self: *const Replica, out: *Out) void {
            const sessions = &self.client_sessions;
            out.key("client_sessions");
            out.raw("[");
            for (sessions.entries, 0..) |*entry, index| {
                if (!sessions.entries_present.is_set(index)) continue;
                out.element(.{
                    .client = client(entry.header.client),
                    .session = entry.session,
                    .header = prepare(&entry.header),
                    .slot = index + 1,
                    .body = entry.header.size > @sizeOf(Header),
                });
            }
            out.raw("]");

            const replies = &self.client_replies;
            out.key("replies_faulty");
            out.raw("[");
            var faulty = replies.faulty.iterate();
            while (faulty.next()) |index| {
                assert(sessions.entries_present.is_set(index));
                out.element(client(sessions.entries[index].header.client));
            }
            out.raw("]");

            // First the writes that are running, then those that wait for one, in their order.
            out.key("reply_writes");
            out.raw("[");
            var writes = replies.writes.iterate_const();
            while (writes.next()) |reply_write| {
                var queue = replies.write_queue.iterator();
                const waiting = while (queue.next()) |queued| {
                    if (queued == reply_write) break true;
                } else false;
                if (!waiting) write_reply_write(reply_write, out);
            }
            var queue = replies.write_queue.iterator();
            while (queue.next()) |queued| write_reply_write(queued, out);
            out.raw("]");
        }

        fn write_reply_write(reply_write: anytype, out: *Out) void {
            out.element(.{
                .client = client(reply_write.message.header.client),
                .header = prepare(reply_write.message.header),
                .trigger = @as([]const u8, @tagName(reply_write.trigger)),
            });
        }

        fn write_sync(self: *const Replica, out: *Out) void {
            out.field("state_machine_opened", self.state_machine_opened);
            out.field("syncing", @tagName(self.syncing));
            out.key("sync_checkpoint");
            if (self.sync_view) |message| {
                const checkpoint = std.mem.bytesAsValue(
                    vsr.CheckpointState,
                    message.body_used()[0..@sizeOf(vsr.CheckpointState)],
                );
                out.value(prepare(&checkpoint.header));
            } else switch (self.syncing) {
                .updating_checkpoint => |*checkpoint| out.value(prepare(&checkpoint.header)),
                else => out.raw("[]"),
            }
            out.key("sync_view");
            if (self.sync_view) |message| {
                out.value(replica_zig.TlaView{ .message = message });
            } else {
                out.raw("[]");
            }
            out.key("sync_tables");
            out.raw("[");
            if (self.sync_tables_op_range) |range| {
                out.element(range.min);
                out.element(range.max);
            }
            out.raw("]");
            // After a second state sync, the replica completes the range of the first one before.
            if (self.sync_tables_op_range) |range| {
                if (tables_known(self)) {
                    out.field("sync_tables_missing", disk_tables_missing(
                        self.superblock.storage,
                        &self.state_machine.forest,
                        range.min,
                        range.max,
                    ));
                }
            }
        }

        fn write_upgrade(self: *const Replica, out: *Out) void {
            out.field("release", release(self.release));
            out.field("upgrade_release", release(self.upgrade_release));
            // Without a second release there are no events of pings.
            if (upgrades()) {
                out.key("upgrade_targets");
                out.raw("[");
                for (self.upgrade_targets, 0..) |targets_or_null, replica| {
                    const targets = targets_or_null orelse continue;
                    out.element(.{
                        .replica = replica,
                        .checkpoint = targets.checkpoint,
                        .view = targets.view,
                        .release = release(if (targets.releases.count == 0)
                            self.release
                        else
                            targets.releases.last()),
                    });
                }
                out.raw("]");
            }

            out.key("superblock_writes");
            out.raw("[");
            for ([_]@TypeOf(self.superblock.queue_head){
                self.superblock.queue_head,
                self.superblock.queue_tail,
            }) |context_or_null| {
                const context = context_or_null orelse continue;
                out.separate();
                out.raw("{");
                out.field("kind", @as([]const u8, switch (context.caller) {
                    .view_change => "view",
                    .checkpoint => "ckpt",
                    .open, .format => unreachable,
                }));
                superblock_members(
                    out,
                    &context.vsr_state.?,
                    context.view_headers.?.array.const_slice(),
                );
                out.raw("}");
            }
            out.raw("]");
        }
    }.write;
}

// -------------------------------------------------------------------------------------------------
// JSON

pub const Out = struct {
    bytes: std.ArrayList(u8) = .empty,

    pub fn raw(out: *Out, text: []const u8) void {
        out.bytes.appendSlice(gpa, text) catch @panic("tla_trace: out of memory");
    }

    fn integer(out: *Out, number: anytype) void {
        var buffer: [48]u8 = undefined;
        out.raw(std.fmt.bufPrint(&buffer, "{d}", .{number}) catch unreachable);
    }

    /// A comma, unless nothing precedes in the same array or object.
    fn separate(out: *Out) void {
        const written = out.bytes.items;
        if (written.len == 0) return;
        switch (written[written.len - 1]) {
            '{', '[', ':' => {},
            else => out.raw(","),
        }
    }

    fn key(out: *Out, name: []const u8) void {
        out.separate();
        out.raw("\"");
        out.raw(name);
        out.raw("\":");
    }

    fn field(out: *Out, name: []const u8, member: anytype) void {
        out.key(name);
        out.value(member);
    }

    pub fn element(out: *Out, item: anytype) void {
        out.separate();
        out.value(item);
    }

    fn members(out: *Out, object: anytype) void {
        inline for (@typeInfo(@TypeOf(object)).@"struct".fields) |member| {
            out.field(member.name, @field(object, member.name));
        }
    }

    pub fn value(out: *Out, item: anytype) void {
        const Item = @TypeOf(item);
        switch (@typeInfo(Item)) {
            .int, .comptime_int => out.integer(item),
            .bool => out.raw(if (item) "true" else "false"),
            .@"struct" => {
                if (@hasDecl(Item, "tla_write")) {
                    item.tla_write(out);
                } else {
                    out.raw("{");
                    out.members(item);
                    out.raw("}");
                }
            },
            .pointer => {
                // Only names from the source code, nothing that needs an escape.
                out.raw("\"");
                out.raw(item);
                out.raw("\"");
            },
            else => comptime unreachable,
        }
    }
};
