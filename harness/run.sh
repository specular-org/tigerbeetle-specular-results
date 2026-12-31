#!/bin/bash
# One command: applies the instrumentation, builds, runs the scenarios and collects the traces.
#
#   cd .specular-output && bash harness/run.sh [pattern]
#
# Every line of scenarios.tsv is one test of the test framework of TigerBeetle, runs in a process of
# its own and writes traces/<trace>.ndjson. A test that creates several clusters writes one file for
# each of them (<trace>-2.ndjson). traces/findings/ has the runs that violate an invariant of the
# model, see INSTRUMENTATION.md. With a pattern only the traces run whose names match it.
#
# JOBS  = scenarios at the same time (default: half of the processors)
# LIMIT = seconds for one scenario (default: 300)
#
# Exit status 0: every scenario ended as expected, and all its traces are complete.
set -uo pipefail
ulimit -c 0                                               # one scenario ends in a panic
. "$(dirname "${BASH_SOURCE[0]}")/env.sh"

traces=$output/traces
work=$harness/work
binary=$work/bin/test-tla
export LIMIT=${LIMIT:-300}

# Runs the scenario of one line of scenarios.tsv, and moves its traces to traces/ if all is well.
record() {
  local name releases expected text test problem="" files file events=0
  IFS=$'\t' read -r name releases expected text test <<< "$1"
  rm -rf "$work/$name" "$traces/$name".ndjson "$traces/$name"-[0-9]*.ndjson \
    "$traces/findings/$name.ndjson"
  (cd "$artifact" && TLA_TRACE=$work/$name/$name TLA_RELEASES=$releases \
    timeout "$LIMIT" "$binary" "$test") > "$work/logs/$name.log" 2>&1
  local status=$?
  if [ "$status" != "$expected" ]; then problem="exit status $status instead of $expected"; fi
  if [ "$text" != - ] && ! grep -q -- "$text" "$work/logs/$name.log"; then
    problem="$problem, no \"$text\" in the log"
  fi
  files=$(cd "$work/$name" 2>/dev/null && find . -name '*.ndjson' | sort)
  if [ -z "$files" ]; then problem="$problem, no trace"; fi
  for file in $files; do
    local count
    count=$(grep -c '^{"tag":"trace"' "$work/$name/$file")
    events=$((events + count))
    # The tracer writes this line when the trace is complete.
    if [ "$(tail -n 1 "$work/$name/$file")" != "{\"tag\":\"end\",\"events\":$count}" ]; then
      problem="$problem, $file is not complete"
    fi
  done
  if [ -n "$problem" ]; then
    echo "FAILED   $name: ${problem#, } (work/logs/$name.log)"
    return 1
  fi
  for file in $files; do
    mkdir -p "$traces/$(dirname "$file")"
    mv "$work/$name/$file" "$traces/$file"
  done
  rm -rf "${work:?}/$name"
  echo "recorded $name: $events events"
}

if [ "${1:-}" = --record ]; then
  record "$2"
  exit
fi

pattern=${1:-.}
[ "$(tree_state)" = clean ] && trap 'bash "$harness/clean.sh"' EXIT     # leave the tree as it was
bash "$harness/apply.sh" || exit 1

echo "==> build"
cd "$artifact" || exit 1
[ -x zig/zig ] || ./zig/download.sh || exit 1
timeout 1800 ./zig/zig build test:tla:build --prefix "$work" || exit 1

echo "==> run"
mkdir -p "$traces" "$work/logs"
grep -v '^#' "$harness/scenarios.tsv" | awk -F '\t' -v pattern="$pattern" '$1 ~ pattern' |
  xargs -r -d '\n' -n 1 -P "${JOBS:-$(($(nproc) / 2))}" bash "$harness/run.sh" --record |
  tee "$work/summary.txt"

echo "==> traces"
(cd "$traces" && wc -l $(find . -name '*.ndjson' | sort))
recorded=$(grep -c '^recorded' "$work/summary.txt")
failed=$(grep -c '^FAILED' "$work/summary.txt")
echo "$recorded scenarios recorded, $failed failed"
[ "$failed" = 0 ] && [ "$recorded" != 0 ]
