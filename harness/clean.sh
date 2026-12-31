#!/bin/bash
# Removes the instrumentation from the source tree. If the tree has other changes, it stops;
# with --force it drops all changes of the files that the patch touches.
set -euo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/env.sh"

case $(tree_state) in
  clean)
    echo "$artifact is clean"
    exit
    ;;
  changed)
    if [ "${1:-}" != --force ]; then
      echo "error: $artifact has changes that are not in the harness, see 'git status' there." >&2
      echo "  bash $harness/save.sh takes them over, --force drops them." >&2
      exit 1
    fi
    ;;
esac
git -C "$artifact" apply --numstat "$patch" | cut -f3 |
  xargs -d '\n' git -C "$artifact" checkout -q HEAD --
for file in "${new_files[@]}"; do rm -f "$artifact/src/vsr/$file"; done
echo "removed from $artifact"
