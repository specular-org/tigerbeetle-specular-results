#!/bin/bash
# Applies the instrumentation to the source tree of TigerBeetle. Can be repeated.
set -euo pipefail
. "$(dirname "${BASH_SOURCE[0]}")/env.sh"

if [ "$(git -C "$artifact" rev-parse HEAD)" != "$base_commit" ]; then
  echo "warning: the patch was made for commit $base_commit" >&2
fi
case $(tree_state) in
  applied)
    echo "already applied to $artifact"
    ;;
  clean)
    git -C "$artifact" apply "$patch"
    for file in "${new_files[@]}"; do cp "$harness/src/$file" "$artifact/src/vsr/$file"; done
    echo "applied to $artifact"
    ;;
  changed)
    cat >&2 <<END
error: $artifact has changes that are not in the harness:
$(git -C "$artifact" status --short)
  bash $harness/save.sh            takes them over into the harness
  bash $harness/clean.sh --force   drops them
END
    exit 1
    ;;
esac
