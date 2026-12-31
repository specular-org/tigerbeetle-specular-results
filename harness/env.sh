# Settings that the scripts of the harness share. All of them can be set in the environment.
harness=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
output=$(dirname "$harness")                              # .specular-output
artifact=${TIGERBEETLE_SOURCE:-/mnt/run/tigerbeetle}      # the source tree that is instrumented

# The instrumentation: a patch for the tracked files, and three new files for src/vsr/.
patch=$harness/patches/instrumentation.patch
base_commit=$(cat "$harness/patches/BASE")
new_files=(tla_trace.zig tla_runner.zig tla_scenarios.zig)

# The changes of the tracked files, in the format of the patch.
tree_diff() {
  git -C "$artifact" diff --no-ext-diff --no-textconv --no-color --full-index HEAD
}

# clean: no instrumentation; applied: exactly the one of this directory; changed: anything else.
tree_state() {
  local changes file present=0 same=0
  changes=$(tree_diff)
  for file in "${new_files[@]}"; do
    [ -e "$artifact/src/vsr/$file" ] || continue
    present=$((present + 1))
    cmp -s "$harness/src/$file" "$artifact/src/vsr/$file" && same=$((same + 1))
  done
  if [ -z "$changes" ] && [ $present = 0 ]; then
    echo clean
  elif [ "$changes" = "$(cat "$patch")" ] && [ $same = ${#new_files[@]} ]; then
    echo applied
  else
    echo changed
  fi
}
