#!/bin/bash
# Reproduction: a replica that state syncs acknowledges ops which claim that it has its checkpoint, while a
# block of this checkpoint is still being written to its disk. If it loses power now and the primary is
# lost, the remaining majority of the cluster can never complete a view change again.
#
# Usage:
#   test_bugMC-10_sync_vouches_before_written.sh <tigerbeetle checkout> [--fix <patch>]
#   test_bugMC-10_sync_vouches_before_written.sh <tigerbeetle checkout> [--fix <patch>] \
#       --batch natural|any|targeted <seeds> [--read-only]
#
# Without --batch: runs the scenario, a variant and the controls, and prints a timeline of each. The exit
# status is 0 if all tests pass, i.e. if the cluster always recovers. SYNC_VOUCH_LOG=1 also shows the logs
# of the two remaining replicas in the first test.
# With --batch: runs many seeds in $JOBS (default 8) processes, and counts the outages. See the test for
# the modes. (About 3 CPU seconds per seed.)
#
# Works in a temporary clone, the checkout isn't modified. Needs zig: $ZIG or <checkout>/zig/zig, see
# zig/download.sh. $OPTIMIZE=debug builds without optimizations.
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
repo=$(cd "${1:?usage: $0 <tigerbeetle checkout> [--fix <patch>] [--batch <mode> <seeds> [--read-only]]}" && pwd)
shift
fix='' mode='' seeds=0 read_only=''
while [ $# -gt 0 ]; do
  case $1 in
    --fix) fix=$(realpath "$2"); shift 2 ;;
    --batch) mode=$2 seeds=$3; shift 3 ;;
    --read-only) read_only=1; shift ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done
zig=${ZIG:-$repo/zig/zig}
[ -x "$zig" ] || { echo "no zig at $zig: run zig/download.sh, or set ZIG" >&2; exit 2; }

work=$(mktemp -d "${TMPDIR:-/tmp}/sync-vouch.XXXXXX")
trap 'rm -rf "$work"' EXIT
git clone --quiet --shared --no-checkout "$repo" "$work/src"
git -C "$work/src" checkout --quiet --detach "$(git -C "$repo" rev-parse HEAD)"
echo "revision: $(git -C "$work/src" log -1 --format='%H %cs')${fix:+, with $(basename "$fix")}"
if [ -n "$fix" ]; then git -C "$work/src" apply "$fix"; fi
cat "$here/test_bugMC-10_sync_vouches_before_written.zig" >> "$work/src/src/vsr/replica_test.zig"

# A private cache: clones that share a cache can get the binary of another clone, e.g. the one with the fix.
release=(-Drelease)
[ "${OPTIMIZE:-}" != debug ] || release=()
(cd "$work/src" && timeout -k 10s 10m "$zig" build test:unit:build "${release[@]}" \
  --cache-dir "$work/cache" --prefix "$work/out" -- "sync vouch" < /dev/null)
bin=$work/out/bin/test-unit
grep -aqF "$work/src/src/vsr" "$bin" || { echo "$bin was not built from $work/src" >&2; exit 2; }
cd "$work"

if [ -z "$mode" ]; then
  status=0
  timeout -k 10s 10m "$bin" < /dev/null > "$work/log" 2>&1 || status=$?
  sed "s|$work/src/||g" "$work/log"
  exit "$status"
fi

export BATCH_MODE=$mode
if [ -n "$read_only" ]; then export BATCH_READ_ONLY=1; fi
chunk=5
seq 1 "$chunk" "$seeds" | while read -r first; do
  echo "$first $(( seeds - first + 1 < chunk ? seeds - first + 1 : chunk ))"
done | xargs -P "${JOBS:-8}" -L1 bash -c '
  BATCH_SEED=$2 BATCH_COUNT=$3 timeout -k 10s 10m "$0" < /dev/null > "$1/batch.$2.log" 2>&1' "$bin" "$work" ||
  { echo "a batch process failed:" >&2; grep -h -v '^BATCH' "$work"/batch.*.log | tail -30 >&2; exit 1; }
grep -h '^BATCH' "$work"/batch.*.log | sort -t= -k2 -n | tee "$work/results"
awk -v mode="$mode" -v requests="${read_only:+read-only}" '
  { n++; v += /vouched=true/; l += /checkpoint_block_lost=true/; o += /outage=true/ }
  END { printf "SUMMARY mode=%s requests=%s seeds=%d vouched=%d checkpoint_block_lost=%d outages=%d\n",
        mode, requests == "" ? "write" : requests, n, v, l, o }' "$work/results"
