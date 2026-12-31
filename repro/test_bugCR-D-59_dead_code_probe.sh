#!/usr/bin/env bash
# Can PipelineCache.empty() (src/vsr/replica.zig) or ReplicaReformat.done()
# (src/vsr/replica_reformat.zig) ever hand a caller a wrong answer?
#
# usage: test_bugCR-D-59_dead_code_probe.sh [tigerbeetle-repo] [zig-0.16.0-binary]
#
# The repo is only read (git clone --shared into a temp dir, removed on exit). Runs in about a minute.
# Exit 0: every observation matches the expectation printed next to it. Exit 1: something differed.
#
# Level 0  public surface : the shipped binary through `recover` and a primary failover, plus an
#                           external Zig caller of the exported type.
# Level 1  timing/faults  : the project's own simulator with randomized faults, on several seeds.
# Level 2  direct call    : a caller added inside replica.zig, the only file that can name empty().
# Level 3  source change  : COUNTERFACTUAL ONLY. Repairs the type error in empty() to see what the
#                           remaining logic would return. This is different code from what is in the
#                           tree, so it is not evidence of a reproduction.
set -uo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=${1:-$HERE/../confirmation/shared-worktree}
ZIG=${2:-$HERE/../confirmation/CR-D-59/toolchain/zig/zig}
COMMIT=${COMMIT:-aea893f0298328321d57015d84717082358c2d2d}
SEEDS=${SEEDS:-11 13 14 15 16 18}
T=$(mktemp -d "${TMPDIR:-/tmp}/crd59.XXXXXX"); trap 'rm -rf "$T"' EXIT
export ZIG_GLOBAL_CACHE_DIR=$T/global; L=$T/logs; mkdir -p "$L"; FAILED=0
check() { # description, expected, observed
  if [ "$2" = "$3" ]; then echo "  ok    $1: $3"; else echo "  DIFF  $1: expected [$2], observed [$3]"; FAILED=1; fi; }

git clone -q --shared --no-checkout "$REPO" "$T/tb" && git -C "$T/tb" checkout -q --detach "$COMMIT" || exit 1
E=src/vsr/replica.zig; D=src/vsr/replica_reformat.zig
echo "commit $COMMIT, zig $("$ZIG" version)"

# ---------------------------------------------------------------- probe sources
mkdir -p "$T/ext"
cat > "$T/ext/vsr_options.zig" <<'EOF'
pub const git_commit: ?[40]u8 = "bee71e0000000000000000000000000000bee71e".*;
pub const config_verify: bool = true;
pub const release: []const u8 = "65535.0.0";
pub const release_client_min: []const u8 = "0.16.4";
EOF
cat > "$T/ext/stdx_options.zig" <<'EOF'
pub const LinuxIOBackend = enum { io_uring, epoll };
pub const linux_io_backend: LinuxIOBackend = .io_uring;
pub const benchmark: bool = false;
EOF
ext_source() { cat <<EOF
const std = @import("std");
const vsr = @import("vsr");
const IO = vsr.stdx.IO;
// Same type wiring as src/tigerbeetle/main.zig.
const Storage = vsr.storage.StorageType(IO);
const MessageBus = vsr.message_bus.MessageBusType(IO);
const StateMachine = vsr.state_machine.StateMachineType(Storage);
const ReplicaReformat = vsr.ReplicaReformatType(StateMachine, MessageBus, Storage);
const Replica = vsr.ReplicaType(StateMachine, MessageBus, Storage, vsr.aof.AOFType(IO));
const PipelineCache = @FieldType(@FieldType(Replica, "pipeline"), "cache");
fn reformat_call(r: *const ReplicaReformat) bool {
    return $1;
}
test "external caller" {
    const f: *const fn (*const ReplicaReformat) bool = &reformat_call;
    try std.testing.expect(@intFromPtr(f) != 0);
    $2
}
EOF
}
ext_source 'r.done() == null' ''  > "$T/ext/ext_done.zig"
ext_source 'r.pending()' ''       > "$T/ext/ext_pending.zig"
ext_source 'r.pending()' 'const cache: PipelineCache = .{ .capacity = 8 }; try std.testing.expect(cache.empty());' > "$T/ext/ext_empty.zig"

for v in asis control counterfactual fixed; do
  mkdir -p "$T/in/$v"; cp -r "$T/tb/src" "$T/in/$v/src"
  printf 'test {\n    _ = @import("vsr/replica.zig");\n}\n' > "$T/in/$v/src/probe_root.zig"
done
for v in asis counterfactual fixed; do cat >> "$T/in/$v/$E" <<'EOF'

test "probe: PipelineCache.empty" {
    var cache: PipelineCache = .{ .capacity = constants.pipeline_prepare_queue_max };
    const without_entries = cache.empty();
    cache.prepares[0] = @ptrFromInt(@alignOf(Message.Prepare)); // Never dereferenced.
    const with_an_entry = cache.empty();
    std.debug.print("\nempty(): no entries={} one entry={}\n", .{ without_entries, with_an_entry });
    try std.testing.expect(without_entries and !with_an_entry);
}
EOF
done
cat >> "$T/in/control/$E" <<'EOF'

test "probe: control, sibling method prepare_by_op_and_checksum" {
    var cache: PipelineCache = .{ .capacity = constants.pipeline_prepare_queue_max };
    try std.testing.expect(cache.prepare_by_op_and_checksum(1, 0) == null);
}
EOF
N=$(grep -n 'if (entry) |_| return true;' "$T/tb/$E" | cut -d: -f1); [ "$(echo "$N" | wc -w)" = 1 ] || { echo "empty() has changed"; exit 1; }
sed -i "${N}s/if (entry) |_|/if (entry.*) |_|/" "$T/in/counterfactual/$E"
sed -i -e "${N}s/if (entry) |_| return true;/if (entry.* != null) return false;/" -e "$((N+2))s/return false;/return true;/" "$T/in/fixed/$E"

cat > "$T/e2e.py" <<'EOF'
import os, re, socket, subprocess, sys, time
TB, work = sys.argv[1], sys.argv[2]; os.makedirs(work); t0 = time.time(); null = subprocess.DEVNULL
def say(m): print(f"  [{time.time()-t0:4.1f}s] {m}", flush=True)
socks = [socket.socket() for _ in range(3)]
for s in socks: s.bind(("127.0.0.1", 0))
addrs = ",".join(f"127.0.0.1:{s.getsockname()[1]}" for s in socks)
for s in socks: s.close()
data = [f"{work}/0_{i}.tigerbeetle" for i in range(3)]; procs = [None] * 3; runs = [0] * 3
def logf(i): return f"{work}/r{i}.{runs[i]}.log"
def start(i):
    runs[i] += 1
    procs[i] = subprocess.Popen([TB, "start", f"--addresses={addrs}", "--development", "--experimental", "--log-debug", data[i]],
        stdin=null, stdout=null, stderr=open(logf(i), "wb"), start_new_session=True)
def stop(i):
    if procs[i]: procs[i].kill(); procs[i].wait(); procs[i] = None
def repl(cmd):
    r = subprocess.run([TB, "repl", "--cluster=0", f"--addresses={addrs}", f"--command={cmd}"], stdin=null, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=45, text=True)
    return r.returncode == 0, " ".join(r.stdout.split())
def view(): return max(int(v) for i in range(3) if procs[i] for v in re.findall(r"view=(\d+)", open(logf(i), errors="replace").read()))
rc = 1
try:
    fmt = [subprocess.Popen([TB, "format", "--cluster=0", f"--replica={i}", "--replica-count=3", "--development", data[i]], stdin=null, stdout=null, stderr=null) for i in range(3)]
    assert all(f.wait() == 0 for f in fmt)
    for i in range(3): start(i)
    assert repl("create_accounts id=1 code=10 ledger=700;")[0]; say("3 replicas up, account 1 created")
    stop(2); os.remove(data[2])
    r = subprocess.run([TB, "recover", "--cluster=0", f"--addresses={addrs}", "--replica=2", "--replica-count=3", "--development", data[2]], stdin=null, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60, text=True)
    say(f"replica 2 lost its data file; `tigerbeetle recover` exit={r.returncode}: {r.stdout.strip().splitlines()[-1][25:]}"); assert r.returncode == 0
    start(2); time.sleep(3); before = view(); stop(before % 3)
    ok, out = repl("lookup_accounts id=1;"); assert ok and '"id": "1"' in out, out
    after = view(); say(f"primary {before % 3} killed: view {before} -> {after}, account 1 still returned"); assert after > before
    bad = [i for i in range(3) if procs[i] and procs[i].poll() is not None]; assert not bad, bad
    rc = 0
finally:
    for i in range(3): stop(i)
sys.exit(rc)
EOF

# ---------------------------------------------------------------- run everything that is independent in parallel
build() { ( cd "$T/tb" && timeout -k 10s 4m nice -n 5 "$ZIG" build "$2" -j8 -Dllvm=false --cache-dir "$T/cache/$1" --prefix "$T/out/$1/zig-out" "${@:3}" ) > "$L/build-$1.log" 2>&1 < /dev/null; echo $? > "$L/build-$1.rc"; }
MODS=(--dep stdx --dep abi --dep vsr_options)
OPTS=("-Mvsr_options=$T/ext/vsr_options.zig" "-Mstdx_options=$T/ext/stdx_options.zig")
ext() { ( cd "$T/ext" && timeout -k 10s 4m "$ZIG" test -fno-llvm --cache-dir "$T/cache/$1" --dep vsr "-Mroot=$1.zig" "${MODS[@]}" "-Mvsr=$T/tb/src/vsr.zig" --dep stdx_options "-Mstdx=$T/tb/src/stdx/stdx.zig" "-Mabi=$T/tb/src/abi.zig" "${OPTS[@]}" ) > "$L/$1.log" 2>&1 < /dev/null; echo $? > "$L/$1.rc"; }
inf() { ( cd "$T/in/$1" && timeout -k 10s 4m "$ZIG" test -fno-llvm --cache-dir "$T/cache/in-$1" --test-filter "probe:" "${MODS[@]}" -Mroot=src/probe_root.zig --dep stdx_options -Mstdx=src/stdx/stdx.zig -Mabi=src/abi.zig "${OPTS[@]}" ) > "$L/in-$1.log" 2>&1 < /dev/null; echo $? > "$L/in-$1.rc"; }
( build product install; timeout -k 10s 110s python3 -I "$T/e2e.py" "$T/out/product/zig-out/bin/tigerbeetle" "$T/cluster" > "$L/e2e.log" 2>&1 < /dev/null; echo $? > "$L/e2e.rc" ) &
( build vopr vopr:build -- 1
  for s in $SEEDS; do ( timeout -k 5s 60s nice -n 5 "$T/out/vopr/zig-out/bin/vopr" --requests-max=100 "$s" > "$L/vopr-$s.log" 2>&1 < /dev/null; echo $? > "$L/vopr-$s.rc" ) & done; wait ) &
for p in ext_done ext_pending ext_empty; do ext $p & done
for v in asis control counterfactual fixed; do inf $v & done
wait

# ---------------------------------------------------------------- report
methods() { nm "$1" | grep -oE "$2" | sed -E 's/.*\)\.//; s/.*Cache\.//' | sort -u | tr '\n' ' ' | sed 's/ $//'; }
CACHE='PipelineCache\.(contains_header|deinit|empty|init_from_queue|insert|prepare_by_op_and_checksum)$'
REFORMAT='replica_reformat\.ReplicaReformatType\(.*\)\.(init|deinit|start|pending|format|done)$'
CACHE_WANT='contains_header deinit init_from_queue insert prepare_by_op_and_checksum'; REFORMAT_WANT='deinit format init pending start'
first_error() { grep -m1 -oE "[a-z_/]+\.zig:[0-9]+:[0-9]+: error: [^(]*" "$L/$1.log" | sed -E "s/ in struct.*//; s/.*(src\/)/\1/" ; }

echo; echo "Level 0: the shipped binary, unmodified source"
check "product builds" 0 "$(cat "$L/build-product.rc")"
check "PipelineCache methods in the binary (no empty)" "$CACHE_WANT" "$(methods "$T/out/product/zig-out/bin/tigerbeetle" "$CACHE")"
check "ReplicaReformat methods in the binary (no done)" "$REFORMAT_WANT" "$(methods "$T/out/product/zig-out/bin/tigerbeetle" "$REFORMAT")"
cat "$L/e2e.log"; check "recover + failover on a 3-replica cluster" 0 "$(cat "$L/e2e.rc")"
echo "Level 0: external Zig caller, unmodified source"
check "control, caller of ReplicaReformat.pending() compiles and runs" 0 "$(cat "$L/ext_pending.rc")"
echo "  info  caller of ReplicaReformat.done(): $(first_error ext_done)"; check "caller of ReplicaReformat.done() is rejected at compile time" 1 "$(grep -c "replica_reformat.zig:78:29: error: no field named 'result'" "$L/ext_done.log")"
echo "  info  caller of PipelineCache.empty(): $(first_error ext_empty)"; check "caller of PipelineCache.empty() is rejected (private)" 1 "$(grep -c "error: 'empty' is not marked 'pub'" "$L/ext_empty.log")"
echo "Level 1: simulator with randomized faults and timing, unmodified source"
check "simulator builds" 0 "$(cat "$L/build-vopr.rc")"
check "PipelineCache methods in the simulator (no empty)" "$CACHE_WANT" "$(methods "$T/out/vopr/zig-out/bin/vopr" "$CACHE")"
check "ReplicaReformat methods in the simulator (no done)" "$REFORMAT_WANT" "$(methods "$T/out/vopr/zig-out/bin/vopr" "$REFORMAT")"
for s in $SEEDS; do check "seed $s" "exit 0 PASSED" "exit $(cat "$L/vopr-$s.rc") $(grep -oE 'PASSED' "$L/vopr-$s.log" | tail -1)"; done
echo "Level 2: a caller of empty() placed inside replica.zig"
check "control, caller of a sibling method compiles and runs" "0 1" "$(cat "$L/in-control.rc") $(grep -cE 'probe: control.*OK' "$L/in-control.log")"
echo "  info  caller of empty(): $(grep -m1 -oE 'src/vsr/replica.zig:[0-9]+:[0-9]+: error: .*' "$L/in-asis.log")"
check "caller of empty() is rejected at compile time" 1 "$(grep -cE "replica.zig:$N:17: error: expected optional type, found '\*const \?\*" "$L/in-asis.log")"
echo "Level 3: counterfactual, NOT the code in the tree"
check "type error repaired, logic untouched" "empty(): no entries=false one entry=true" "$(grep -m1 '^empty():' "$L/in-counterfactual.log")"
check "corrected function" "empty(): no entries=true one entry=false" "$(grep -m1 '^empty():' "$L/in-fixed.log")"
echo
if [ $FAILED = 0 ]; then echo "RESULT: neither function is in the product or simulator binary, and a caller of either one does not compile. No wrong answer can reach a caller."
else echo "RESULT: at least one observation differed; see DIFF lines."; for f in "$L"/*.log; do echo "== $f"; tail -5 "$f"; done; fi
echo "elapsed ${SECONDS}s"; exit $FAILED
