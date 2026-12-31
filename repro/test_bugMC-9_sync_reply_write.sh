#!/usr/bin/env bash
# Builds test_bugMC-9_sync_reply_write.zig against an UNMODIFIED TigerBeetle tree and runs it.
# Nothing is written to the source tree: all output goes to $OUT.
#
#   TB=<TigerBeetle checkout> ZIG=<zig 0.16.0> OUT=<directory> \
#     ./test_bugMC-9_sync_reply_write.sh [step...]
#
# Steps (default: build natural slow trace classify):
#   build     Compile the harness, ReleaseSafe and Debug.
#   natural   Level 0. Nothing is steered: random latencies in the ranges of the VOPR, one site
#             partition at a random moment. $SEEDS seeds for each scenario.
#   slow      Level 1. Fast disks and links; only replica 2's write of one reply takes 2 s.
#             $SEEDS_SLOW seeds for each scenario.
#   trace     Run the first panicking seed of each scenario again (from `natural`, otherwise from
#             `slow`) with the Debug build. The runs are deterministic, and the Debug build has
#             exact line numbers.
#   classify  Run every panicking seed again with the Debug build, and count the panics by the exact
#             line of the assertion and of its caller. (ReleaseSafe merges the assertions of
#             read_reply_sync into one.)
#   sweep     Level 1. How long must that write take? $SEEDS_SWEEP seeds for each duration.
#   controls  The same seeds as `slow`: crash + restart instead of the panic; the suggested fix.
#   long_log  The `slow` batch again with the production values for the length of the log, the
#             checkpoint interval (960 operations), the pipeline and the I/O limits.
#
# Exit status: 0 = the panic in ClientReplies.read_reply_sync() was reproduced on the unchanged code,
# 1 = it was not, 2 = the build failed.
set -u -o pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
TB=${TB:-$HERE/../confirmation/shared-worktree}
ZIG=${ZIG:-/mnt/run/tigerbeetle/zig/zig}
OUT=${OUT:-$HERE/../confirmation/MC-9/run}
JOBS=${JOBS:-40}
SEEDS=${SEEDS:-2000}
SEEDS_SLOW=${SEEDS_SLOW:-1000}
SEEDS_SWEEP=${SEEDS_SWEEP:-100}
TB=$(cd "$TB" && pwd); mkdir -p "$OUT"; OUT=$(cd "$OUT" && pwd)
NAME=test_bugMC-9_sync_reply_write
reproduced=0

compile() { # <mode> <output> <long_log: true or false>
  echo "pub const long_log = $3;" > "$OUT/$2-options.zig"
  (cd "$OUT" && timeout -k 10s 15m "$ZIG" build-exe --name "$2" -O "$1" -femit-bin="$OUT/$2" \
    -target x86_64-linux -mcpu=x86_64_v3+aes -fno-omit-frame-pointer --stack 4194304 \
    --cache-dir "$OUT/cache" --global-cache-dir "$OUT/global-cache" \
    --dep vsr --dep stdx --dep harness_options -Mroot="$HERE/$NAME.zig" \
    --dep stdx --dep abi --dep vsr_options -Mvsr="$TB/src/vsr.zig" \
    --dep stdx_options -Mstdx="$TB/src/stdx/stdx.zig" -Mabi="$TB/src/abi.zig" \
    -Mvsr_options="$OUT/vsr_options.zig" -Mstdx_options="$OUT/stdx_options.zig" \
    -Mharness_options="$OUT/$2-options.zig" < /dev/null)
}

build() {
  # The two option modules that build.zig generates, with the values of its unit tests and VOPR.
  cat > "$OUT/vsr_options.zig" <<'OPTIONS'
pub const git_commit: ?[40]u8 = "bee71e0000000000000000000000000000bee71e".*;
pub const config_verify: bool = true;
pub const release: []const u8 = "65535.0.0";
pub const release_client_min: []const u8 = "0.16.4";
OPTIONS
  cat > "$OUT/stdx_options.zig" <<'OPTIONS'
pub const @"build.LinuxIOBackend" = enum(u1) { io_uring = 0, epoll = 1 };
pub const linux_io_backend: @"build.LinuxIOBackend" = .io_uring;
pub const benchmark: bool = false;
OPTIONS
  echo "source: $(git -C "$TB" rev-parse HEAD), $(git -C "$TB" status --porcelain | wc -l) modified files"
  compile ReleaseSafe harness false & local release=$!
  compile Debug harness-debug false & local debug=$!
  compile ReleaseSafe harness-long_log true & local long_log=$!
  compile Debug harness-long_log-debug true & local long_log_debug=$!
  wait $release && wait $debug && wait $long_log && wait $long_log_debug ||
    { echo "build failed"; exit 2; }
  (cd "$OUT" && ls -l harness harness-debug harness-long_log harness-long_log-debug) |
    awk '{print $5, $NF}'
}

# Runs one process per seed. Counts the runs that end with the panic of this bug.
batch() { # <name> <seeds> <harness arguments...>
  local name=$1 seeds=$2; shift 2
  local dir=$OUT/logs/$name; mkdir -p "$dir"
  export H=${HARNESS:-$OUT/harness} DIR=$dir ARGS="$*"
  seq 1 "$seeds" | nice -n 10 xargs -P "$JOBS" -I{} bash -c '
    timeout -k 5s 300s "$H" --seed={} $ARGS --verbose < /dev/null > "$DIR/{}.log" 2>&1
    echo "{} $? $(grep -c "is marked missing" "$DIR/{}.log")"' 2> /dev/null |
    sort -n > "$dir/exits.txt" # seed, exit status, was the bad state seen
  local hits=() converged=0 other=0 bad_state=0 seed code seen
  while read -r seed code seen; do
    bad_state=$((bad_state + (seen > 0)))
    [ "$code" = 0 ] && converged=$((converged + 1)) && continue
    if [ "$code" = 134 ] && grep -q "in read_reply_sync" "$dir/$seed.log"; then hits+=("$seed")
    else other=$((other + 1)); fi
  done < "$dir/exits.txt"
  printf '%s\n' "${hits[@]+"${hits[@]}"}" > "$dir/hits.txt"
  echo "$name ($*): panic in read_reply_sync ${#hits[@]}/$seeds," \
    "converged $converged, other $other, bad state seen in $bad_state runs"
  [ ${#hits[@]} -gt 0 ] || return 0
  echo "    seeds: ${hits[*]:0:12}"
  case $name in control-*) ;; *) reproduced=1 ;; esac
}

natural() {
  for scenario in client peer; do
    batch "natural-$scenario" "$SEEDS" --mode=natural --scenario=$scenario
  done
}

trace() {
  for scenario in client peer; do
    local seed='' args=()
    for mode in natural slow; do
      seed=$(head -n 1 "$OUT/logs/$mode-$scenario/hits.txt" 2> /dev/null)
      [ -z "$seed" ] || { args=(--mode=$mode --scenario=$scenario --seed="$seed"); break; }
    done
    [ -n "$seed" ] || { echo "no panic to trace for $scenario"; continue; }
    echo "--- $OUT/harness-debug ${args[*]}"
    timeout -k 5s 300s "$OUT/harness-debug" "${args[@]}" --verbose < /dev/null \
      > "$OUT/logs/trace-$scenario.log" 2>&1
    echo "exit status $?, full log: $OUT/logs/trace-$scenario.log"
    grep -E '^\[ *[0-9]+ ms\] [^ ]' "$OUT/logs/trace-$scenario.log"
    grep -A 13 'panic:' "$OUT/logs/trace-$scenario.log" | sed "s#$TB/##"
  done
}

slow() {
  for scenario in client peer; do
    batch "slow-$scenario" "$SEEDS_SLOW" --mode=slow --scenario=$scenario --reply-write-ms=2000
  done
}

classify() {
  local dir=$OUT/logs/classify name; mkdir -p "$dir"
  for name in natural-client natural-peer slow-client slow-peer long_log-client long_log-peer; do
    [ -n "$(cat "$OUT/logs/$name/hits.txt" 2> /dev/null)" ] || continue
    export DIR=$dir/$name H=$OUT/harness-debug ARGS="--mode=slow --scenario=${name#*-}"
    mkdir -p "$DIR"
    case $name in
      natural-*) ARGS="--mode=natural --scenario=${name#*-}" ;;
      long_log-*) H=$OUT/harness-long_log-debug ;;
    esac
    nice -n 10 xargs -P "$JOBS" -I{} bash -c '
      timeout -k 5s 300s "$H" $ARGS --seed={} < /dev/null > "$DIR/{}.log" 2>&1
      echo "exit status $?," $(grep -oE "client_replies.zig:[0-9]+|replica.zig:(3241|6710)" \
        "$DIR/{}.log" | uniq)' < "$OUT/logs/$name/hits.txt" 2> /dev/null |
      sort | uniq -c | sed "s/^/$name: /"
  done
}

sweep() {
  for write_ms in 10 100 200 300 400 500 1000; do for scenario in client peer; do
    batch "sweep-$scenario-$write_ms" "$SEEDS_SWEEP" --mode=slow --scenario=$scenario \
      --reply-write-ms=$write_ms
  done; done
}

controls() {
  for control in restart fix; do for scenario in client peer; do
    batch "control-$control-$scenario" "$SEEDS_SLOW" --mode=slow --scenario=$scenario \
      --reply-write-ms=2000 --control=$control
  done; done
}

long_log() {
  for scenario in client peer; do
    HARNESS=$OUT/harness-long_log batch "long_log-$scenario" "$SEEDS_SWEEP" --mode=slow \
      --scenario=$scenario --reply-write-ms=2000
  done
}

[ $# -gt 0 ] || set -- build natural slow trace classify
for step in "$@"; do
  case $step in
    build | natural | slow | trace | classify | sweep | controls | long_log) $step ;;
    *) echo "unknown step: $step"; exit 2 ;;
  esac
done
case " $* " in *" natural "* | *" slow "* | *" long_log "*) [ "$reproduced" = 1 ] ;; esac
