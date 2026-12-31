#!/bin/bash
# Takes the instrumentation over from the source tree into this directory, after it was edited there.
set -euo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/env.sh"

for file in "${new_files[@]}"; do
  if [ ! -e "$artifact/src/vsr/$file" ]; then
    echo "error: $artifact/src/vsr/$file is missing, the instrumentation is not applied" >&2
    exit 1
  fi
done
tree_diff > "$patch"
git -C "$artifact" rev-parse HEAD > "$harness/patches/BASE"
for file in "${new_files[@]}"; do cp "$artifact/src/vsr/$file" "$harness/src/$file"; done
git -C "$artifact" diff --stat HEAD
