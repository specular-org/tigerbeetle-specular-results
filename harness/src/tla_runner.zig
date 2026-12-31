//! A test runner that executes one test, chosen by its name, so that every trace comes from a
//! process of its own. Everything else is as in the runner of the standard library.
//!
//! Usage: test-tla <name of the test>
//!        test-tla --list
//!
//! `TLA_LOG` is the log level (err, warn, info, debug). `tla_trace.zig` reads the other variables.
const builtin = @import("builtin");
const std = @import("std");
const testing = std.testing;

pub const std_options: std.Options = .{ .log_level = .debug, .logFn = log };

var args_buffer: [64 * 1024]u8 = undefined;

pub fn main(init: std.process.Init.Minimal) u8 {
    testing.environ = init.environ;
    var args_allocator: std.heap.FixedBufferAllocator = .init(&args_buffer);
    const args = init.args.toSlice(args_allocator.allocator()) catch @panic("arguments");
    if (args.len != 2) {
        std.debug.print("usage: {s} <name of the test> | --list\n", .{args[0]});
        return 2;
    }

    if (std.mem.eql(u8, args[1], "--list")) {
        for (builtin.test_functions) |test_function| {
            std.debug.print("{s}\n", .{test_name(test_function.name)});
        }
        return 0;
    }

    const test_function = for (builtin.test_functions) |test_function| {
        if (std.mem.eql(u8, test_name(test_function.name), args[1])) break test_function;
    } else {
        std.debug.print("unknown test: {s}\n", .{args[1]});
        return 2;
    };

    testing.log_level = .err;
    if (testing.environ.getPosix("TLA_LOG")) |level| {
        testing.log_level = std.meta.stringToEnum(std.log.Level, level).?;
    }
    testing.allocator_instance = .{};
    testing.io_instance = .init(testing.allocator, .{
        .argv0 = .init(init.args),
        .environ = init.environ,
    });

    var status: u8 = 0;
    test_function.func() catch |err| {
        std.debug.print("{s}: {}\n", .{ args[1], err });
        if (@errorReturnTrace()) |trace| std.debug.dumpErrorReturnTrace(trace);
        status = 1;
    };
    testing.io_instance.deinit();
    if (testing.allocator_instance.deinit() == .leak) {
        std.debug.print("{s}: memory leaked\n", .{args[1]});
        status = 1;
    }
    return status;
}

/// "vsr.replica_test.test.Cluster: smoke" is the test "Cluster: smoke".
fn test_name(name: []const u8) []const u8 {
    const separator = ".test.";
    const index = std.mem.indexOf(u8, name, separator) orelse return name;
    return name[index + separator.len ..];
}

pub fn log(
    comptime message_level: std.log.Level,
    comptime scope: @EnumLiteral(),
    comptime format: []const u8,
    args: anytype,
) void {
    if (@intFromEnum(message_level) <= @intFromEnum(testing.log_level)) {
        std.debug.print(
            "[" ++ @tagName(scope) ++ "] (" ++ @tagName(message_level) ++ "): " ++ format ++ "\n",
            args,
        );
    }
}
