//! A replica panics because its message pool runs empty (src/message_pool.zig:263).
//!
//! The pool is sized for `members_count - 1 + clients_limit` connections (src/message_pool.zig:91).
//! The message bus allocates one more (src/message_bus.zig:117), and the extra one stays in use if
//! it was accepted while another replica was not connected yet. A connection can hold 5 messages:
//! its receive buffer and 4 queued sends.
//!
//! Two replicas and their clients run in this process. Replica, MessageBus, MessagePool, Client,
//! StateMachine and the simulated Storage are the project's own, unmodified. This file adds a
//! simulated TCP layer, and it decides
//! - how long disk and network operations take, and when the clients send their requests,
//! - when a replica crashes and restarts,
//! - which sectors of a data file go bad while the other replica still has a good copy.
//! It never builds a protocol message and never calls the internals of a replica. It reads replica
//! state, to choose the timing and to print where the messages are. The only field that it sets is
//! `event_callback`, the project's hook for tests, which is used to measure the peak.
//!
//! With `production = true` this uses the production configuration and the defaults of
//! `tigerbeetle start`, except for a smaller block cache (`--cache-grid=32MiB`), so that the
//! database can be small too. A run takes about a minute and up to 11 GB of memory. Otherwise it
//! uses the project's small configuration `test_min`, without the request queue of a primary
//! (`--limit-pipeline-requests=0`). Such a run takes a few seconds.
//!
//! Usage: <binary> bug|no-extra-client|bigger-pool [seed] [bad block interval] [account batches]
//! - bug:             the pool and the number of connections are as shipped.
//! - no-extra-client: control, one client fewer, so that no connection is in excess of the pool.
//! - bigger-pool:     control, the pool counts the extra connection.
//! One of `bad block interval` table blocks on the disk of the restarted replica goes bad. Any
//! further argument turns on the warnings of the replicas.
//!
//! Exit status: 134 = panic. 0 = no panic, and the cluster recovered. 2 = the schedule did not get
//! as far as planned, which depends on the seed; the output says where it stopped.
//!
//! Build on x86-64 Linux with the project's Zig. SRC is the root of the source tree.
//!
//!   echo 'pub const linux_io_backend: enum { io_uring, epoll } = .io_uring;
//!       pub const benchmark = false;' >stdx_options.zig
//!   echo 'pub const config_verify = false;
//!       pub const git_commit: ?[40]u8 = null;
//!       pub const release: []const u8 = "0.0.1";
//!       pub const release_client_min: []const u8 = "0.0.1";' >vsr_options.zig
//!   echo 'pub const production = true;' >harness_options.zig
//!   zig build-exe -O ReleaseSafe -fllvm -mcpu x86_64_v3+aes -femit-bin=repro \
//!       --dep stdx --dep vsr --dep harness_options -Mroot=<this file> \
//!       --dep stdx --dep abi --dep vsr_options -Mvsr=$SRC/src/vsr.zig \
//!       --dep stdx_options -Mstdx=$SRC/src/stdx/stdx.zig -Mabi=$SRC/src/abi.zig \
//!       -Mvsr_options=vsr_options.zig -Mstdx_options=stdx_options.zig \
//!       -Mharness_options=harness_options.zig
const std = @import("std");
const assert = std.debug.assert;
const stdx = @import("stdx");
const vsr = @import("vsr");
const tb = vsr.tigerbeetle;

/// The production configuration, or the small one "for testing code that would be otherwise hard to
/// reach" (src/config.zig).
const production = @import("harness_options").production;
pub const tigerbeetle_config = if (production)
    vsr.configs.default_production
else
    vsr.configs.test_min;

const constants = vsr.constants;
const fixtures = vsr.testing.fixtures;
const MessagePool = vsr.message_pool.MessagePool;
const MessageBus = vsr.message_bus.MessageBusType(IO);
const Storage = @typeInfo(
    @typeInfo(@TypeOf(fixtures.init_storage)).@"fn".return_type.?,
).error_union.payload;
const StateMachine = vsr.state_machine.StateMachineType(Storage);
const Operation = StateMachine.Operation;
const Replica = vsr.ReplicaType(StateMachine, MessageBus, Storage, vsr.aof.AOFType(stdx.IO));
const Client = vsr.ClientType(Operation, MessageBus);
const Zone = vsr.Zone;

const tick_ns = constants.tick_ms * std.time.ns_per_ms;
const replica_count = 2;
/// `--limit-pipeline-requests`: the default of `tigerbeetle start` (src/tigerbeetle/cli.zig) with
/// the production configuration, and the minimum with the small one.
const pipeline_requests_limit = if (production)
    stdx.div_ceil(constants.clients_max, 2) - constants.pipeline_prepare_queue_max
else
    0;
/// Same expression as `clients_limit` in src/tigerbeetle/main.zig.
const clients_limit = constants.pipeline_prepare_queue_max + pipeline_requests_limit;

/// The replica that runs out of messages. It is a backup first, then the new primary.
const V = 0;
/// Its only peer: the primary, which restarts.
const P = 1;

const addresses = [replica_count]stdx.SocketAddress{
    .{ .ip = .from_v4(.{ 127, 0, 0, 1 }), .port = 3000 },
    .{ .ip = .from_v4(.{ 127, 0, 0, 1 }), .port = 3001 },
};

/// WAL reads on behalf of peers. The other two are for the commit path (src/vsr/journal.zig).
const wal_reads_repair_max = constants.journal_iops_read_max - 2;

/// How long the network and the disk may be slow. TCP keepalive gives up after 17 s.
const slow_ticks_max = 15 * std.time.ms_per_s / constants.tick_ms;

const event_size = 128;
comptime {
    assert(@sizeOf(tb.Account) == event_size);
    assert(@sizeOf(tb.Transfer) == event_size);
}
const events_max = Operation.create_accounts.event_max(constants.message_body_size_max);
/// The initial load is long enough for several checkpoints, or for the first one in production.
const initial_ops = if (production)
    constants.vsr_checkpoint_ops + 3 * constants.lsm_compaction_ops
else
    15 * constants.vsr_checkpoint_ops;
const grid_blocks_count = if (production) 4 * 1024 else 32 * 1024;
const cache_grid_blocks = @FieldType(Replica, "grid").Cache.value_count_max_multiple;

/// Simulated TCP, modeled on the simulated network of src/message_bus_fuzz.zig but without random
/// faults. One direction of a connection can be `stalled`: sends stay pending, as they do when the
/// socket buffer is full because the receiver is slow.
const IO = struct {
    const Real = stdx.IO;
    pub const AcceptError = Real.AcceptError;
    pub const CloseError = Real.CloseError;
    pub const ConnectError = Real.ConnectError;
    pub const RecvError = Real.RecvError;
    pub const SendError = Real.SendError;
    pub const TimeoutError = Real.TimeoutError;
    pub const NextTickSource = Real.NextTickSource;
    pub const NextTickResult = void;
    pub const socket_t = i32;
    pub const fd_t = i32;

    pub const Completion = struct {
        context: *MessageBus,
        callback: union(enum) {
            accept: *const fn (*MessageBus, *Completion, AcceptError!socket_t) void,
            close: *const fn (*MessageBus, *Completion, CloseError!void) void,
            connect: *const fn (*MessageBus, *Completion, ConnectError!void) void,
            recv: *const fn (*MessageBus, *Completion, RecvError!usize) void,
            send: *const fn (*MessageBus, *Completion, SendError!usize) void,
            timeout: *const fn (*MessageBus, *Completion, TimeoutError!void) void,
            next_tick: *const fn (*MessageBus, *Completion, NextTickResult) void,
        },
        operation: union(enum) {
            accept: socket_t,
            close: socket_t,
            connect: struct { socket: socket_t, address: stdx.SocketAddress },
            recv: struct { socket: socket_t, buffer: []u8 },
            send: struct { socket: socket_t, buffer: []const u8 },
            timeout: u64,
            next_tick,
        },
    };

    const Socket = struct {
        remote: ?socket_t = null,
        listening: ?stdx.SocketAddress = null,
        closed: bool = false,
        shutdown: bool = false,
        stalled: bool = false,
        inbox: std.ArrayList(u8) = .empty,
        inbox_read: usize = 0,

        fn gone(socket: *const Socket) bool {
            return socket.closed or socket.shutdown;
        }
    };

    gpa: std.mem.Allocator,
    now_ns: u64 = 0,
    sockets: std.ArrayList(Socket) = .empty, // Indexed by file descriptor.
    pending: std.ArrayList(*Completion) = .empty,

    fn at(io: *IO, socket: socket_t) *Socket {
        return &io.sockets.items[@intCast(socket)];
    }

    fn enqueue(io: *IO, completion: *Completion) void {
        io.pending.append(io.gpa, completion) catch @panic("OOM");
    }

    fn remove(io: *IO, completion: *Completion) void {
        const index = std.mem.indexOfScalar(*Completion, io.pending.items, completion).?;
        _ = io.pending.orderedRemove(index);
    }

    /// Completes one operation, if any is ready.
    fn step(io: *IO) bool {
        for (io.pending.items) |completion| if (io.complete(completion)) return true;
        return false;
    }

    fn listener(io: *IO, address: stdx.SocketAddress) ?socket_t {
        for (io.sockets.items, 0..) |*socket, fd| {
            if (socket.closed) continue;
            if (socket.listening) |other| if (std.meta.eql(other, address)) return @intCast(fd);
        }
        return null;
    }

    fn complete(io: *IO, completion: *Completion) bool {
        const context = completion.context;
        switch (completion.operation) {
            .timeout => |ready_at| {
                if (ready_at > io.now_ns) return false;
                io.remove(completion);
                completion.callback.timeout(context, completion, {});
            },
            .next_tick => {
                io.remove(completion);
                completion.callback.next_tick(context, completion, {});
            },
            .close => {
                io.remove(completion);
                completion.callback.close(context, completion, {});
            },
            .connect => |operation| {
                // Completed by accept(), unless nobody listens.
                if (!io.at(operation.socket).gone() and io.listener(operation.address) != null) {
                    return false;
                }
                io.remove(completion);
                completion.callback.connect(context, completion, error.ConnectionRefused);
            },
            .accept => |socket| {
                const address = io.at(socket).listening.?;
                const connect_completion = for (io.pending.items) |other| {
                    if (other.operation == .connect and
                        !io.at(other.operation.connect.socket).gone() and
                        std.meta.eql(other.operation.connect.address, address)) break other;
                } else return false;
                io.remove(completion);
                io.remove(connect_completion);
                const remote = connect_completion.operation.connect.socket;
                const local = io.open_socket_tcp(.IPv4, undefined) catch unreachable;
                io.at(local).remote = remote;
                io.at(remote).remote = local;
                completion.callback.accept(context, completion, local);
                connect_completion.callback.connect(
                    connect_completion.context,
                    connect_completion,
                    {},
                );
            },
            .recv => |operation| {
                const socket = io.at(operation.socket);
                const unread = socket.inbox.items[socket.inbox_read..];
                const result: RecvError!usize = if (socket.shutdown)
                    0
                else if (unread.len > 0) result: {
                    const size = @min(unread.len, operation.buffer.len);
                    @memcpy(operation.buffer[0..size], unread[0..size]);
                    socket.inbox_read += size;
                    if (socket.inbox_read == socket.inbox.items.len) {
                        socket.inbox.clearRetainingCapacity();
                        socket.inbox_read = 0;
                    }
                    break :result size;
                } else if (io.at(socket.remote.?).gone())
                    0
                else
                    return false;
                io.remove(completion);
                completion.callback.recv(context, completion, result);
            },
            .send => |operation| {
                const result: SendError!usize = if (io.at(operation.socket).shutdown or
                    io.at(io.at(operation.socket).remote.?).gone())
                    error.BrokenPipe
                else
                    io.send_now(operation.socket, operation.buffer) orelse return false;
                io.remove(completion);
                completion.callback.send(context, completion, result);
            },
        }
        return true;
    }

    /// The process that owns `context` is gone, so its operations never complete.
    fn forget(io: *IO, context: *MessageBus) void {
        var index: usize = 0;
        while (index < io.pending.items.len) {
            if (io.pending.items[index].context == context) {
                _ = io.pending.orderedRemove(index);
            } else index += 1;
        }
    }

    pub fn open_socket_tcp(io: *IO, _: stdx.IPAddress.Family, _: Real.TCPOptions) !socket_t {
        try io.sockets.append(io.gpa, .{});
        return @intCast(io.sockets.items.len - 1);
    }

    pub fn listen(
        io: *IO,
        fd: socket_t,
        address: stdx.SocketAddress,
        _: Real.ListenOptions,
    ) !stdx.SocketAddress {
        io.at(fd).listening = address;
        return address;
    }

    pub fn close_socket(io: *IO, socket: socket_t) void {
        assert(!io.at(socket).closed);
        io.at(socket).closed = true;
    }

    pub fn shutdown(
        io: *IO,
        socket: socket_t,
        _: stdx.posix.ShutdownHow,
    ) stdx.posix.ShutdownError!void {
        io.at(socket).shutdown = true;
    }

    pub fn accept(
        io: *IO,
        comptime Context: type,
        context: Context,
        comptime callback: fn (Context, *Completion, AcceptError!socket_t) void,
        completion: *Completion,
        socket: socket_t,
    ) void {
        completion.* = .{
            .context = context,
            .callback = .{ .accept = callback },
            .operation = .{ .accept = socket },
        };
        io.enqueue(completion);
    }

    pub fn close(
        io: *IO,
        comptime Context: type,
        context: Context,
        comptime callback: fn (Context, *Completion, CloseError!void) void,
        completion: *Completion,
        fd: fd_t,
    ) void {
        io.close_socket(fd);
        completion.* = .{
            .context = context,
            .callback = .{ .close = callback },
            .operation = .{ .close = fd },
        };
        io.enqueue(completion);
    }

    pub fn connect(
        io: *IO,
        comptime Context: type,
        context: Context,
        comptime callback: fn (Context, *Completion, ConnectError!void) void,
        completion: *Completion,
        socket: socket_t,
        address: stdx.SocketAddress,
    ) void {
        completion.* = .{
            .context = context,
            .callback = .{ .connect = callback },
            .operation = .{ .connect = .{ .socket = socket, .address = address } },
        };
        io.enqueue(completion);
    }

    pub fn recv(
        io: *IO,
        comptime Context: type,
        context: Context,
        comptime callback: fn (Context, *Completion, RecvError!usize) void,
        completion: *Completion,
        socket: socket_t,
        buffer: []u8,
    ) void {
        completion.* = .{
            .context = context,
            .callback = .{ .recv = callback },
            .operation = .{ .recv = .{ .socket = socket, .buffer = buffer } },
        };
        io.enqueue(completion);
    }

    pub fn send(
        io: *IO,
        comptime Context: type,
        context: Context,
        comptime callback: fn (Context, *Completion, SendError!usize) void,
        completion: *Completion,
        socket: socket_t,
        buffer: []const u8,
    ) void {
        completion.* = .{
            .context = context,
            .callback = .{ .send = callback },
            .operation = .{ .send = .{ .socket = socket, .buffer = buffer } },
        };
        io.enqueue(completion);
    }

    pub fn send_now(io: *IO, socket: socket_t, buffer: []const u8) ?usize {
        const local = io.at(socket);
        if (local.stalled or io.at(local.remote.?).gone()) return null;
        io.at(local.remote.?).inbox.appendSlice(io.gpa, buffer) catch @panic("OOM");
        return buffer.len;
    }

    pub fn timeout(
        io: *IO,
        comptime Context: type,
        context: Context,
        comptime callback: fn (Context, *Completion, TimeoutError!void) void,
        completion: *Completion,
        nanoseconds: u63,
    ) void {
        completion.* = .{
            .context = context,
            .callback = .{ .timeout = callback },
            .operation = .{ .timeout = io.now_ns + nanoseconds },
        };
        io.enqueue(completion);
    }

    pub fn next_tick(
        io: *IO,
        comptime Context: type,
        context: Context,
        comptime callback: fn (Context, *Completion, NextTickResult) void,
        completion: *Completion,
        _: NextTickSource,
    ) void {
        completion.* = .{
            .context = context,
            .callback = .{ .next_tick = callback },
            .operation = .next_tick,
        };
        io.enqueue(completion);
    }
};

/// Where V's messages are, next to the budgets that `messages_max_replica()` adds up.
const Usage = struct {
    receive: usize = 0,
    send: usize = 0,
    wal_reads: usize = 0,
    wal_writes: usize = 0,
    reply_reads: usize = 0,
    reply_writes: usize = 0,
    block_reads: usize = 0,
    pipeline: usize = 0,
    commit: usize = 0,
    join_views: usize = 0,
    total: usize = 0,

    fn of(replica: *const Replica) Usage {
        const pool = replica.message_bus.pool;
        var usage: Usage = .{
            .wal_reads = replica.journal.reads.executing(),
            .wal_writes = replica.journal.writes.executing(),
            .reply_reads = replica.client_replies.reads.executing(),
            .reply_writes = replica.client_replies.writes.executing(),
            .block_reads = replica.grid_reads.executing(),
            .commit = @intFromBool(replica.commit_prepare != null),
            .total = pool.messages_max - pool.free_list.count(),
        };
        for (replica.message_bus.connections) |*connection| {
            usage.receive += @intFromBool(connection.recv_buffer != null);
            usage.send += connection.send_queue.count;
        }
        if (replica.pipeline == .cache) {
            for (replica.pipeline.cache.prepares) |prepare| {
                usage.pipeline += @intFromBool(prepare != null);
            }
        }
        for (replica.join_view_from_all_replicas) |message| {
            usage.join_views += @intFromBool(message != null);
        }
        return usage;
    }

    /// Messages that V holds only while it handles an event. Negative if some messages count for
    /// two budgets, e.g. a prepare that is in the pipeline and also being written to the WAL.
    fn other(usage: *const Usage) i64 {
        const listed = usage.receive + usage.send + usage.wal_reads + usage.wal_writes +
            usage.reply_reads + usage.reply_writes + usage.block_reads + usage.pipeline +
            usage.commit + usage.join_views;
        return @as(i64, @intCast(usage.total)) - @as(i64, @intCast(listed));
    }

    fn print(usage: *const Usage, pool: *const MessagePool) void {
        // Loopback queue, sync_view, burst, and the reply of the op that is being committed.
        const budget_other = 4;
        const budget_connections = pool.messages_max - constants.journal_iops_read_max -
            constants.journal_iops_write_max - constants.client_replies_iops_read_max -
            constants.client_replies_iops_write_max - constants.grid_repair_reads_max -
            clients_limit - 1 - replica_count - budget_other;
        const connections = @divExact(
            budget_connections,
            1 + constants.connection_send_queue_max_replica,
        );
        std.debug.print("{}/{} messages: receive {}/{}, send {}/{}, WAL read {}/{} write {}/{}, " ++
            "reply read {}/{} write {}/{}, block read {}/{}, pipeline {}/{}, commit {}/1, " ++
            "join_view {}/{}, other {}/{}\n", .{
            usage.total,        pool.messages_max,
            usage.receive,      connections,
            usage.send,         connections * constants.connection_send_queue_max_replica,
            usage.wal_reads,    constants.journal_iops_read_max,
            usage.wal_writes,   constants.journal_iops_write_max,
            usage.reply_reads,  constants.client_replies_iops_read_max,
            usage.reply_writes, constants.client_replies_iops_write_max,
            usage.block_reads,  constants.grid_repair_reads_max,
            usage.pipeline,     clients_limit,
            usage.commit,       usage.join_views,
            replica_count,      usage.other(),
            budget_other,
        });
    }
};

const ClientProcess = struct {
    client: Client,
    pool: MessagePool,
    time: stdx.TimeSim,
    state: enum { down, busy, idle } = .down,
    replies: u32 = 0,
    body: [constants.message_body_size_max]u8 align(constants.cache_line_size) = undefined,
};

const Cluster = struct {
    gpa: std.mem.Allocator,
    io: IO,
    prng: stdx.PRNG,
    ticks: u64 = 0,
    /// Set while the network or the disk is slow.
    slow_since: ?u64 = null,

    storages: [replica_count]Storage = undefined,
    pools: [replica_count]MessagePool = undefined,
    times: [replica_count]stdx.TimeSim = @splat(fixtures.init_time(.{})),
    tracers: [replica_count]vsr.trace.Tracer = undefined,
    replicas: [replica_count]Replica = undefined,
    up: [replica_count]bool = @splat(false),
    nonce: u128 = 1,

    /// Operations of V's disk in these areas stay pending until the area is fast again.
    slow_reads: std.EnumSet(Zone) = .{},
    slow_writes: std.EnumSet(Zone) = .{},
    /// So do its writes to sectors that went bad.
    slow_rewrites: bool = true,

    clients: []ClientProcess,
    client_id: u128 = 100,
    accounts_count: u64 = 0,
    accounts_count_min: u64,
    /// One of so many table blocks on P's disk goes bad.
    bad_block_interval: u32,
    /// Whether the clients create accounts although there are enough of them.
    accounts_more: bool = false,
    /// How many of the regular clients may have a request in flight at once.
    concurrency: usize = 0,
    /// The client that P refused because it is above the limit, if there is one. (Otherwise any
    /// client.) It sends one request when the network stalls, and then only repeats it.
    extra: usize = 0,
    extra_requests: bool = true,

    peak: Usage = .{},

    fn replica_start(c: *Cluster, index: u8) !void {
        assert(!c.up[index]);
        c.nonce += 1;
        const release = vsr.Release.minimum;
        try c.replicas[index].open(
            c.gpa,
            c.times[index].interface(),
            &c.storages[index],
            &c.pools[index],
            .{
                .node_count = replica_count,
                .pipeline_requests_limit = pipeline_requests_limit,
                .storage_size_limit = c.storages[index].size,
                .random_nonce = c.nonce,
                .aof = null,
                .aof_recovery = false,
                // The smallest that `--cache-grid` accepts, so that the database can be small too.
                .grid_cache_blocks_count = cache_grid_blocks,
                // The defaults of `tigerbeetle start` (src/tigerbeetle/cli.zig).
                .state_machine_options = .{
                    .batch_size_limit = constants.message_body_size_max,
                    .lsm_forest_compaction_block_count = StateMachine.Forest.Options
                        .compaction_block_count_min + constants.lsm_compaction_iops_write_max,
                    .lsm_forest_node_count = @divExact(
                        constants.lsm_manifest_memory_size_default,
                        constants.lsm_manifest_node_size,
                    ),
                    .cache_entries_accounts = @divExact(
                        constants.cache_accounts_size_default,
                        @sizeOf(tb.Account),
                    ),
                    .cache_entries_transfers = 0,
                    .cache_entries_transfers_pending = 0,
                    .log_trace = false,
                    .aof_recovery = false,
                },
                .message_bus_options = .{
                    .configuration = &addresses,
                    .io = &c.io,
                    .trace = null,
                    .clients_limit = clients_limit,
                    .time = c.times[index].interface(),
                },
                .tracer = &c.tracers[index],
                .release = release,
                .release_client_min = release,
                .multiversion = .single_release(vsr.Release.minimum),
            },
        );
        c.replicas[index].event_callback = on_event;
        c.up[index] = true;
    }

    /// The process dies: pending IO is lost and the kernel closes its sockets.
    fn replica_stop(c: *Cluster, index: u8) void {
        assert(c.up[index]);
        c.storages[index].reset();
        c.io.forget(&c.replicas[index].message_bus);
        c.replicas[index].deinit(c.gpa);
        c.up[index] = false;
        assert(c.pools[index].free_list.count() == c.pools[index].messages_max);
    }

    fn client_start(c: *Cluster, index: usize) !void {
        const process = &c.clients[index];
        assert(process.state == .down);
        process.time = fixtures.init_time(.{});
        process.pool = try MessagePool.init(c.gpa, .client);
        c.client_id += 1;
        process.client = try Client.init(c.gpa, process.time.interface(), &process.pool, .{
            .id = c.client_id,
            .cluster = 0,
            .replica_count = replica_count,
            .aof_recovery = false,
            .message_bus_options = .{
                .configuration = &addresses,
                .io = &c.io,
                .trace = null,
                .time = process.time.interface(),
            },
        });
        process.client.release = vsr.Release.minimum;
        process.state = .busy;
        process.replies = 0;
        process.client.register(on_register, @intFromPtr(process));
    }

    fn client_stop(c: *Cluster, index: usize) void {
        const process = &c.clients[index];
        if (process.state == .down) return;
        c.io.forget(&process.client.message_bus);
        process.client.deinit(c.gpa);
        process.pool.deinit(c.gpa);
        process.state = .down;
    }

    fn on_register(user_data: u128, _: *const vsr.RegisterResult) void {
        const process: *ClientProcess = @ptrFromInt(@as(usize, @intCast(user_data)));
        process.state = .idle;
    }

    fn on_reply(
        user_data: u128,
        _: vsr.Operation,
        _: u64,
        _: []align(constants.cache_line_size) const u8,
    ) void {
        const process: *ClientProcess = @ptrFromInt(@as(usize, @intCast(user_data)));
        process.state = .idle;
        process.replies += 1;
    }

    /// Increasing, as recommended (docs/coding/data-modeling.md), and known without keeping a list.
    fn account_id(index: u64) u128 {
        var prng = stdx.PRNG.from_seed(index);
        return (@as(u128, index + 1) << 64) + prng.int(u64);
    }

    /// Creates a full batch of accounts, or a batch of transfers once there are enough accounts.
    fn client_request(c: *Cluster, process: *ClientProcess) void {
        var encoder = vsr.multi_batch.MultiBatchEncoder.init(
            &process.body,
            .{ .element_size = event_size },
        );
        const buffer = encoder.writable().?;
        const operation: Operation = if (c.accounts_count < c.accounts_count_min or
            c.accounts_more)
        operation: {
            const accounts = std.mem.bytesAsSlice(tb.Account, buffer)[0..events_max];
            for (accounts) |*account| {
                account.* = std.mem.zeroes(tb.Account);
                account.id = account_id(c.accounts_count);
                account.ledger = 1;
                account.code = 1;
                c.accounts_count += 1;
            }
            encoder.add(@intCast(accounts.len * event_size));
            break :operation .create_accounts;
        } else operation: {
            // Small batches keep the run short. The first ones after a checkpoint are larger, so
            // that a replica that replays them needs many blocks at once. (Requests are created up
            // to `clients_limit` ops ahead.)
            const large = (c.replicas[V].op + 2 * clients_limit) % constants.vsr_checkpoint_ops <
                2 * clients_limit + 16;
            const count = @min(events_max, @as(usize, if (large) 500 else 30));
            const transfers = std.mem.bytesAsSlice(tb.Transfer, buffer)[0..count];
            for (transfers) |*transfer| {
                const debit = c.prng.int_inclusive(u64, c.accounts_count_min - 1);
                const credit = (debit + c.prng.range_inclusive(u64, 1, c.accounts_count_min - 1)) %
                    c.accounts_count_min;
                transfer.* = std.mem.zeroes(tb.Transfer);
                transfer.id = c.prng.range_inclusive(u128, 1, std.math.maxInt(u128) - 1);
                transfer.debit_account_id = account_id(debit);
                transfer.credit_account_id = account_id(credit);
                transfer.amount = c.prng.range_inclusive(u128, 1, 1_000_000);
                transfer.ledger = 1;
                transfer.code = 1;
            }
            encoder.add(@intCast(transfers.len * event_size));
            break :operation .create_transfers;
        };
        const size = encoder.finish();
        process.state = .busy;
        process.client.request(
            on_reply,
            @intFromPtr(process),
            operation,
            process.body[0..size],
        );
    }

    /// The number of regular clients that wait for a reply.
    fn clients_busy(c: *const Cluster) usize {
        var count: usize = 0;
        for (c.clients, 0..) |*process, index| {
            count += @intFromBool(index != c.extra and process.state == .busy);
        }
        return count;
    }

    /// Completes one disk operation, if any is ready.
    fn disk_step(c: *Cluster, index: u8) bool {
        const storage = &c.storages[index];
        if (index == V) {
            schedule(&storage.reads, c.slow_reads, null);
            schedule(&storage.writes, c.slow_writes, if (c.slow_rewrites) storage else null);
        }
        return storage.step();
    }

    fn schedule(queue: anytype, slow: std.EnumSet(Zone), storage_slow_rewrites: ?*Storage) void {
        var requests: [256]@TypeOf(queue.pop().?) = undefined;
        var count: usize = 0;
        while (queue.pop()) |request| : (count += 1) requests[count] = request;
        for (requests[0..count]) |request| {
            const rewrite = if (storage_slow_rewrites) |storage| storage.faults.isSet(
                @divExact(request.zone.offset(request.offset), constants.sector_size),
            ) else false;
            request.ready_at.ns = if (slow.contains(request.zone) or rewrite)
                std.math.maxInt(u64)
            else
                0;
            queue.push(request);
        }
    }

    fn sample(c: *Cluster) void {
        if (!c.up[V]) return;
        const usage = Usage.of(&c.replicas[V]);
        if (usage.total > c.peak.total) c.peak = usage;
    }

    /// Called while the replica holds the message it handles plus the response it sends.
    fn on_event(replica: *const Replica, event: vsr.ReplicaEvent) void {
        if (replica.replica == V and event == .message_sent) cluster_global.sample();
    }

    fn tick(c: *Cluster) void {
        c.ticks += 1;
        c.io.now_ns += tick_ns;
        for (0..1_000_000) |_| {
            var advanced = false;
            for (0..1_000_000) |_| {
                if (!c.io.step()) break;
                advanced = true;
            } else @panic("network livelock");
            for (0..replica_count) |index| {
                if (!c.up[index]) continue;
                while (c.disk_step(@intCast(index))) advanced = true;
            }
            c.sample();
            if (!advanced) break;
        } else @panic("disk livelock");
        for (0..c.clients.len) |offset| { // Round-robin, so that every client gets its turn.
            const index = (c.ticks + offset) % c.clients.len;
            const process = &c.clients[index];
            if (process.state == .down) continue;
            process.time.tick();
            process.client.tick();
            if (process.state != .idle) continue;
            if (if (index == c.extra)
                c.extra_requests and c.concurrency > 0
            else
                c.clients_busy() < c.concurrency) c.client_request(process);
        }
        for (0..replica_count) |index| {
            c.times[index].tick();
            c.storages[index].tick();
            if (c.up[index]) c.replicas[index].tick();
        }
        c.sample();
    }

    fn run(c: *Cluster, ticks: usize) void {
        for (0..ticks) |_| c.tick();
    }

    fn run_until(
        c: *Cluster,
        comptime what: []const u8,
        comptime done: fn (*Cluster) bool,
    ) void {
        for (0..10_000) |_| {
            if (done(c)) return;
            if (c.slow_since) |since| if (c.ticks - since > slow_ticks_max) break;
            c.tick();
        }
        c.show("SCHEDULE NOT REACHED, waited for: " ++ what);
        std.process.exit(2);
    }

    /// Sends requests one by one. Each is committed by P, and journaled by V, before the next.
    fn requests_send(c: *Cluster, count: usize) void {
        for (0..count) |_| {
            c.concurrency = 1;
            c.tick();
            c.concurrency = 0;
            c.run_until("request committed", clients_idle);
        }
    }

    fn show(c: *Cluster, label: []const u8) void {
        std.debug.print("[{d:>6.2} s] {s}\n", .{ seconds(c.ticks), label });
        if (c.up[V]) {
            std.debug.print("  V holds ", .{});
            Usage.of(&c.replicas[V]).print(&c.pools[V]);
        }
        for (&c.replicas, c.up, [_]u8{ 'V', 'P' }) |*r, up, name| if (up) {
            std.debug.print("  {c}: {s}{s} view={} op={} commit={}/{} checkpoint={} stage={s}", .{
                name,
                @tagName(r.status),
                if (r.view % replica_count == r.replica) " (primary)" else "",
                r.view,
                r.op,
                r.commit_min,
                r.commit_max,
                r.superblock.working.vsr_state.checkpoint.header.op,
                @tagName(r.commit_stage),
            });
            const missing = r.grid.read_global_queue.count();
            if (missing > 0) std.debug.print(", waits for {} blocks", .{missing});
            std.debug.print("\n", .{});
        };
    }

    fn seconds(ticks: u64) f64 {
        return @as(f64, @floatFromInt(ticks * constants.tick_ms)) / 1000;
    }

    fn checkpoint(c: *const Cluster, index: usize) u64 {
        return c.replicas[index].superblock.working.vsr_state.checkpoint.header.op;
    }

    const Peer = union(enum) { replica: u8, client: u128 };
    const Connection = std.meta.Child(@FieldType(MessageBus, "connections"));

    fn connection(c: *Cluster, index: u8, peer: Peer) ?*Connection {
        const bus = &c.replicas[index].message_bus;
        const result = switch (peer) {
            .replica => |replica| bus.replicas[replica],
            .client => |client| bus.clients.get(client),
        } orelse return null;
        return if (result.state == .connected) result else null;
    }

    /// Stops the bytes that flow from a replica to one of its peers.
    fn stall(c: *Cluster, index: u8, peer: Peer) void {
        c.io.at(c.connection(index, peer).?.fd.?).stalled = true;
    }

    /// The number of messages that V queues for a peer.
    fn send_queue(c: *Cluster, peer: Peer) usize {
        return if (c.connection(V, peer)) |found| found.send_queue.count else 0;
    }

    /// Bit rot in the first sector of a message or block of one replica. The other replica keeps
    /// its good copy. Storage flips one byte per bad sector; returns false if it would only hit
    /// padding.
    fn corrupt(c: *Cluster, index: u8, zone: Zone, offset: u64) bool {
        const storage = &c.storages[index];
        const sector = storage.memory[zone.offset(offset)..][0..constants.sector_size];
        const header = std.mem.bytesAsValue(vsr.Header, sector[0..@sizeOf(vsr.Header)]);
        var prng = stdx.PRNG.from_seed(@bitCast(sector[0..@sizeOf(u64)].*));
        if (prng.index(sector) >= header.size) return false;
        storage.faults.set(@divExact(zone.offset(offset), constants.sector_size));
        return true;
    }

    fn corrupt_prepare(c: *Cluster, index: u8, op: u64) bool {
        const slot = op % constants.journal_slot_count;
        return c.corrupt(index, .wal_prepares, slot * constants.message_size_max);
    }

    fn corrupt_tables(c: *Cluster, index: u8) usize {
        const storage = &c.storages[index];
        const grid = Zone.grid.start();
        var count: usize = 0;
        for (0..@divFloor(storage.size - grid, constants.block_size)) |block| {
            const offset = block * constants.block_size;
            if (!storage.memory_written.isSet(@divExact(grid + offset, constants.sector_size))) {
                continue;
            }
            const header = std.mem.bytesAsValue(
                vsr.Header.Block,
                storage.memory[grid + offset ..][0..@sizeOf(vsr.Header)],
            );
            if (header.command != .block or header.block_type != .value) continue;
            if (c.prng.int_inclusive(u32, c.bad_block_interval - 1) != 0) continue;
            count += @intFromBool(c.corrupt(index, .grid, offset));
        }
        return count;
    }
};

var cluster_global: *Cluster = undefined;

pub const panic = std.debug.FullPanic(struct {
    var panicking = false;
    fn panic(message: []const u8, address: ?usize) noreturn {
        if (!panicking) {
            panicking = true;
            const c = cluster_global;
            c.show("PANIC");
            if (c.slow_since) |since| {
                std.debug.print("  network slow for {d:.2} s\n", .{
                    Cluster.seconds(c.ticks - since),
                });
            }
        }
        std.debug.defaultPanic(message, address);
    }
}.panic);

pub const std_options: std.Options = .{ .log_level = .warn, .logFn = log };
var log_enabled = false;
fn log(
    comptime level: std.log.Level,
    comptime scope: @EnumLiteral(),
    comptime format: []const u8,
    args: anytype,
) void {
    if (!log_enabled) return;
    const prefix = .{ @tagName(level), @tagName(scope) };
    std.debug.print("  {s}({s}): " ++ format ++ "\n", prefix ++ args);
}

pub fn main(init: std.process.Init.Minimal) !void {
    const gpa = std.heap.smp_allocator;
    var args = try init.args.iterateAllocator(gpa);
    _ = args.next();
    const Mode = enum { bug, @"no-extra-client", @"bigger-pool" };
    const mode = std.meta.stringToEnum(Mode, args.next() orelse "bug") orelse return error.Usage;
    const seed = try std.fmt.parseInt(u64, args.next() orelse "1", 10);
    // `clients_limit` clients, plus the other replica, is what the pool is sized for.
    const clients_count: usize = clients_limit + @intFromBool(mode != .@"no-extra-client");
    const c = try gpa.create(Cluster);
    cluster_global = c;
    c.* = .{
        .gpa = gpa,
        .io = .{ .gpa = gpa },
        .prng = stdx.PRNG.from_seed(seed),
        .clients = try gpa.alloc(ClientProcess, clients_count),
        .bad_block_interval = try std.fmt.parseInt(
            u32,
            args.next() orelse (if (production) "16" else "8"),
            10,
        ),
        .accounts_count_min = events_max *
            try std.fmt.parseInt(u64, args.next() orelse "128", 10),
    };
    log_enabled = args.next() != null;
    for (c.clients) |*process| process.state = .down;

    for (0..replica_count) |index| {
        c.storages[index] = try fixtures.init_storage(gpa, .{
            .size = vsr.superblock.data_file_size_min + grid_blocks_count * constants.block_size,
            .replica_index = @intCast(index),
            // Formatting writes the whole WAL at once.
            .iops_write_max = constants.journal_slot_count + constants.iops_write_max,
        });
        // A new data file reads as zeros. The simulated storage checks that everything that is read
        // was written before, but formatting does not write all of the WAL in production.
        const wal = Zone.wal_prepares;
        const wal_size = wal.size().?;
        @memset(c.storages[index].memory[wal.start()..][0..wal_size], 0);
        c.storages[index].memory_written.setRangeValue(.{
            .start = @divExact(wal.start(), constants.sector_size),
            .end = @divExact(wal.start() + wal_size, constants.sector_size),
        }, true);
        try vsr.format(Storage, gpa, &c.storages[index], .{
            .cluster = 0,
            .release = vsr.Release.minimum,
            .replica = @intCast(index),
            .replica_count = replica_count,
            .view = null,
        });
        // Same call as in src/tigerbeetle/main.zig.
        c.pools[index] = try MessagePool.init(gpa, .{ .replica = .{
            .members_count = replica_count,
            .pipeline_requests_limit = pipeline_requests_limit,
            .message_bus = .tcp,
        } });
        c.tracers[index] = try fixtures.init_tracer(gpa, c.times[index].interface(), .{});
    }
    if (mode == .@"bigger-pool") {
        // What the pool would be if it counted the extra connection too.
        const messages_max: u32 = @intCast(c.pools[V].messages_max + 1 +
            constants.connection_send_queue_max_replica);
        c.pools[V].deinit(gpa);
        c.pools[V] = try MessagePool.init_capacity(gpa, messages_max);
    }
    std.debug.print("mode={s} seed={} configuration={s} replicas={} clients_limit={} clients={} " ++
        "pool={}\n", .{
        @tagName(mode),
        seed,
        if (production) "default_production" else "test_min",
        replica_count,
        clients_limit,
        clients_count,
        c.pools[V].messages_max,
    });

    try scenario(c);
}

fn scenario(c: *Cluster) !void {
    // Fill both data files, with V as the primary. Then the cluster stops.
    try c.replica_start(V);
    try c.replica_start(P);
    for (0..clients_limit) |index| try c.client_start(index);
    c.concurrency = clients_limit;
    c.run_until("initial load", initial_load);
    c.concurrency = 0;
    c.run_until("initial load done", settled);
    if (c.replicas[V].view % replica_count == P) {
        c.replica_stop(P);
        try c.replica_start(P);
        c.run_until("V is the primary", settled);
    }
    c.show("initial load done");
    const replay_start = c.checkpoint(V) + 1;
    for (0..c.clients.len) |index| c.client_stop(index);
    c.replica_stop(P);
    c.replica_stop(V);

    // Some prepares in V's WAL go bad while it is down. V will get them from P, and rewriting the
    // bad sectors takes long. This is only needed if there are more WAL writes than new prepares
    // can keep busy.
    const wal_writes_new = @min(
        constants.journal_iops_write_max,
        constants.pipeline_prepare_queue_max,
        c.clients.len - 1,
    );
    const wal_writes_repair = constants.journal_iops_write_max - wal_writes_new;
    for (0..wal_writes_repair) |index| assert(c.corrupt_prepare(V, replay_start + index));

    // V starts first. All clients connect to it, including the one above the limit: V keeps that
    // connection because its peer is not connected yet. Then P starts, and becomes the primary.
    try c.replica_start(V);
    c.run(10);
    for (0..c.clients.len) |index| try c.client_start(index);
    c.run_until("V accepted all clients", clients_accepted);
    try c.replica_start(P);
    c.run_until("all clients registered", all_registered);
    c.run_until("cluster is healthy", settled);
    const v = &c.replicas[V];
    assert(v.view % replica_count == P);
    assert(v.journal.writes.executing() == wal_writes_repair);
    c.show("the cluster is healthy");
    std.debug.print("  V uses {} of {} connections; its pool is sized for {}\n", .{
        v.message_bus.connections_used,
        v.message_bus.connections.len,
        replica_count - 1 + clients_limit,
    });

    // The network from V to all clients stalls. Requests still arrive, so V keeps queueing replies:
    // a new one for every request of the regular clients, and one more whenever the extra client,
    // which P refuses because it is above the limit, repeats its request.
    for (c.clients, 0..) |*process, index| {
        if (c.connection(P, .{ .client = process.client.id }) == null) c.extra = index;
    }
    const extra = &c.clients[c.extra];
    c.slow_since = c.ticks;
    c.client_request(extra);
    c.extra_requests = false;
    for (c.clients) |*process| c.stall(V, .{ .client = process.client.id });
    if (c.connection(P, .{ .client = extra.client.id }) != null) {
        c.stall(P, .{ .client = extra.client.id });
    }
    c.concurrency = clients_limit;
    c.run_until("V's queues to the regular clients are full", regular_queues_full);
    c.concurrency = 0;
    c.run_until("load paused", replicas_idle);
    c.run_until("V's queues to all clients are full", client_queues_full);
    c.show("V cannot send to its clients");

    // V's disk gets slow, first where replies are stored. The extra client repeats its request once
    // more, and V reads the reply again.
    c.slow_reads.insert(.client_replies);
    c.run_until("V reads a reply", reply_read);

    // Then V's disk writes more slowly than requests arrive. The two writes of replies that V
    // allows are always in flight, and writes of tables pile up until a compaction has to wait for
    // them. The requests are full batches of accounts, because small tables are not written at all.
    while (checkpoint_soon(c)) c.requests_send(1);
    c.slow_writes.insert(.client_replies);
    while (v.client_replies.writes.available() > 0) c.requests_send(1);
    c.slow_writes.insert(.grid);
    c.accounts_more = true;
    while (!commit_stuck(c)) {
        if (v.commit_stage == .reply_setup) {
            // V waits for one of the writes of replies, and it completes.
            c.slow_writes.remove(.client_replies);
            assert(c.disk_step(V));
            c.slow_writes.insert(.client_replies);
        } else {
            c.requests_send(1);
        }
    }
    c.accounts_more = false;
    c.slow_reads.insert(.grid);
    const slow_op = v.commit_min;

    // V still journals and acknowledges prepares, so P and the clients make progress.
    // V falls so far behind that the prepares it keeps in memory are all still to be committed.
    c.requests_send(slow_op + clients_limit - v.op);
    c.run_until("V journaled the prepares that follow the slow commit", journal_ahead);
    assert(v.journal.writes.executing() == wal_writes_repair);
    c.show("V commits slowly");

    // V's WAL gets slow too, and more requests arrive.
    c.slow_writes.insert(.wal_prepares);
    c.slow_reads.insert(.wal_prepares);
    c.concurrency = wal_writes_new;
    c.run_until("all of V's WAL writes are busy", wal_writes_busy);
    c.concurrency = 0;
    c.show("V's WAL is slow too");

    // P crashes and restarts. Some sectors of its disk went bad; V has a good copy of each. V keeps
    // the last `clients_limit` prepares in memory. The bad prepares are older, so V must read them.
    c.replica_stop(P);
    var op = @min(slow_op, v.op - clients_limit);
    const bad_prepares = @min(2, wal_reads_repair_max);
    for (0..bad_prepares) |_| {
        op -= 1;
        while (!c.corrupt_prepare(P, op)) op -= 1;
    }
    std.debug.print("P restarts. Bad on its disk: {} prepares, {} table blocks\n", .{
        bad_prepares,
        c.corrupt_tables(P),
    });
    try c.replica_start(P);
    c.run_until("V is the new primary", new_primary);
    c.run_until("P joined the new view", peer_joined);
    c.show("V is the new primary, but still in view change");

    // P asks V for what it misses, for a few blocks every 100 ms. V sends what it has in memory and
    // reads the rest from disk. That takes 0.3 s, or longer once V reads as much as it can.
    c.run_until("P asks for blocks", blocks_requested);
    while (v.grid_reads.available() > 0) {
        for (0..300 / constants.tick_ms) |_| {
            if (v.grid_reads.available() == 0) break;
            c.tick();
        } else {
            c.slow_reads.remove(.grid);
            while (c.disk_step(V)) {}
            c.slow_reads.insert(.grid);
        }
        c.run_until("P asks for more blocks", blocks_requested);
    }
    c.run_until("all reads on behalf of P are busy", reads_busy);
    c.show("V reads prepares and blocks for P");

    // The network from V to P stalls.
    c.stall(V, .{ .replica = P });
    c.show("V cannot send to P");
    var usage = Usage.of(v);
    for (0..2 * std.time.ms_per_s / constants.tick_ms) |_| {
        c.tick();
        const now = Usage.of(v);
        if (!std.meta.eql(usage, now)) {
            std.debug.print("[{d:>6.2} s]   ", .{Cluster.seconds(c.ticks)});
            now.print(&c.pools[V]);
        }
        usage = now;
    }
    std.debug.print("NO PANIC. Peak: ", .{});
    c.peak.print(&c.pools[V]);

    // The network and the disk recover, and the clients continue.
    std.debug.print("  network slow for {d:.2} s\n", .{Cluster.seconds(c.ticks - c.slow_since.?)});
    c.slow_since = null;
    c.slow_reads = .{};
    c.slow_writes = .{};
    c.slow_rewrites = false;
    for (c.io.sockets.items) |*socket| socket.stalled = false;
    for (c.clients) |*process| process.replies = 0;
    c.extra_requests = true;
    c.concurrency = clients_limit;
    const recovery_start = c.ticks;
    while (!clients_served(c)) {
        if (c.ticks - recovery_start > 0 and (c.ticks - recovery_start) % 1000 == 0) {
            c.show("recovering");
        }
        if (c.ticks - recovery_start > 20_000) @panic("the cluster did not recover");
        c.tick();
    }
    c.concurrency = 0;
    c.run_until("the cluster recovered", settled);
    c.show("RECOVERED, every client got 3 more replies");
}

fn initial_load(c: *Cluster) bool {
    return c.replicas[V].commit_min >= initial_ops;
}

fn all_registered(c: *Cluster) bool {
    for (c.clients) |*process| if (process.state == .busy) return false;
    return true;
}

/// Both replicas are in the same view and have committed everything.
fn settled(c: *Cluster) bool {
    const v = &c.replicas[V];
    const p = &c.replicas[P];
    return v.status == .normal and p.status == .normal and v.view == p.view and replicas_idle(c);
}

fn replicas_idle(c: *Cluster) bool {
    const v = &c.replicas[V];
    const p = &c.replicas[P];
    return c.clients_busy() == 0 and v.op == p.op and
        v.commit_min == v.op and p.commit_min == p.op and
        v.commit_stage == .idle and p.commit_stage == .idle and
        v.client_replies.writes.executing() == 0 and p.client_replies.writes.executing() == 0;
}

fn clients_accepted(c: *Cluster) bool {
    var count: usize = 0;
    for (c.replicas[V].message_bus.connections) |*connection| {
        count += @intFromBool(connection.state == .connected and connection.peer != .replica);
    }
    return count == c.clients.len;
}

fn clients_idle(c: *Cluster) bool {
    return c.clients_busy() == 0;
}

fn clients_served(c: *Cluster) bool {
    for (c.clients) |*process| if (process.replies < 3) return false;
    return true;
}

fn client_queue_full(c: *Cluster, index: usize) bool {
    return c.send_queue(.{ .client = c.clients[index].client.id }) ==
        constants.connection_send_queue_max_replica;
}

fn regular_queues_full(c: *Cluster) bool {
    for (0..c.clients.len) |index| {
        if (index != c.extra and !client_queue_full(c, index)) return false;
    }
    return true;
}

fn client_queues_full(c: *Cluster) bool {
    return regular_queues_full(c) and client_queue_full(c, c.extra);
}

fn reply_read(c: *Cluster) bool {
    return c.replicas[V].client_replies.reads.available() == 0;
}

/// Whether there is a checkpoint among the ops that follow.
fn checkpoint_soon(c: *Cluster) bool {
    const op = c.replicas[P].op;
    const trigger = c.checkpoint(V) + constants.lsm_compaction_ops;
    const margin = clients_limit + constants.pipeline_prepare_queue_max + 4;
    return op <= trigger or op + margin >= trigger + constants.vsr_checkpoint_ops;
}

/// V has executed an op, and waits for writes of tables. Two replies are being written.
fn commit_stuck(c: *Cluster) bool {
    const v = &c.replicas[V];
    return v.commit_stage == .compact and v.client_replies.writes.available() == 0;
}

fn journal_ahead(c: *Cluster) bool {
    const v = &c.replicas[V];
    if (v.op != v.commit_min + clients_limit) return false;
    for (v.commit_min + 1..v.op + 1) |op| {
        if (v.journal.dirty.bit(v.journal.slot_for_op(op))) return false;
    }
    return true;
}

fn wal_writes_busy(c: *Cluster) bool {
    return c.replicas[V].journal.writes.available() == 0;
}

fn new_primary(c: *Cluster) bool {
    const v = &c.replicas[V];
    return v.status == .view_change and v.view % replica_count == V and v.join_view_quorum;
}

fn peer_joined(c: *Cluster) bool {
    const p = &c.replicas[P];
    return p.status == .normal and p.view == c.replicas[V].view;
}

/// V reads at least one block for P from its disk.
fn blocks_requested(c: *Cluster) bool {
    return c.replicas[V].grid_reads.available() < constants.grid_repair_reads_max;
}

fn reads_busy(c: *Cluster) bool {
    const v = &c.replicas[V];
    return v.grid_reads.available() == 0 and v.journal.reads_repair_count == wal_reads_repair_max;
}
