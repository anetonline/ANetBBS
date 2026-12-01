#!/usr/bin/env bash
# Local, Docker-free approximation of docker-build.yml's "Run test suite
# inside the built image" step. Catches the most common way a green local
# run still fails on GitHub: tests that read files the image doesn't have.
#
#   tools/ci_image_tree_check.sh [COMMIT] [--exact]
#
# What it mirrors:
#   * tree   = `git archive COMMIT` with .dockerignore applied (the image's
#              `COPY . /app`), using the same matcher as
#              tests/test_docker_ci_test_inputs.py, so .github/, data/,
#              doors/, add-on sources etc. are really absent
#   * deps   = a venv with only requirements.txt + requirements-docker.txt
#              (+ `pip install -e .`), reused while those files don't change
#   * tests  = CI's own `ls tests/*.py | split -n l/15` batches, FLASK_ENV=testing,
#              each batch its own pytest process under a memory cap
#
# Default: no -x, so every failure is listed (like the VM harness's DIAG
# pass). --exact adds CI's -x so the run stops where CI would.
#
# What it can't mirror: the image runs as root (no sudo here), Docker-only
# system packages, and the Lightbar/Console add-on mount steps. The VM
# harness (audit-r1/vm/run_docker_ci.sh) stays the release gate for those.
set -euo pipefail
repo="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
commit="HEAD"; exact=0
for a in "$@"; do
    case "$a" in --exact) exact=1 ;; *) commit="$a" ;; esac
done
cache="${ANETBBS_CI_CACHE:-${XDG_CACHE_HOME:-$HOME/.cache}/anetbbs-ci}"
mkdir -p "$cache"
work="$(mktemp -d)"; trap 'rm -rf -- "$work"' EXIT
tree="$work/app"; mkdir -p "$tree"

sha="$(git -C "$repo" rev-parse "$commit")"
echo "== tree: $sha with .dockerignore applied"
git -C "$repo" archive --format=tar "$sha" | tar -x -C "$tree"
python3 -I - "$tree" <<'PY'
import os, shutil, sys
tree = sys.argv[1]
# Reuse the repo's own .dockerignore matcher (Docker semantics) rather than
# a second copy: load only the module's top part, up to its git helpers.
path = os.path.join(tree, 'tests', 'test_docker_ci_test_inputs.py')
src = open(path, encoding='utf-8').read().split('\ndef _tracked_files', 1)[0]
ns = {'__file__': path, '__name__': 'ci_inputs'}
exec(compile(src, path, 'exec'), ns)
with open(os.path.join(tree, '.dockerignore')) as fh:
    pats = [l.strip() for l in fh if l.strip() and not l.strip().startswith('#')]
removed = 0
for root, dirs, files in os.walk(tree, topdown=False):
    for name in files + dirs:
        full = os.path.join(root, name)
        rel = os.path.relpath(full, tree)
        if ns['_ignored'](rel, pats) and os.path.lexists(full):
            if os.path.isdir(full) and not os.path.islink(full):
                shutil.rmtree(full)
            else:
                os.remove(full)
            removed += 1
print(f'   removed {removed} dockerignored paths')
PY
[ ! -e "$tree/.github" ] || { echo "ERROR: .github still present -- matcher failed" >&2; exit 1; }

# The test step bind-mounts a few dockerignored files back in
# (`-v "$PWD/<path>:/app/<path>:ro"`); put exactly those back.
git -C "$repo" show "$sha:.github/workflows/docker-build.yml" | python3 -I -c '
import re, sys
text = sys.stdin.read()
step = text.split("name: Run test suite inside the built image", 1)[1].split("\n      - name:", 1)[0]
for src, dst in re.findall(r"-v \"\$PWD/([^:\"]+):/app/([^:\"]+)", step):
    if src == dst and not src.startswith(".ci-workflow-tree"):
        print(src)
' | while read -r mounted; do
    mkdir -p "$tree/$(dirname "$mounted")"
    git -C "$repo" show "$sha:$mounted" > "$tree/$mounted"
    echo "   mounted back: $mounted"
done

key="$(cat "$repo/requirements.txt" "$repo/requirements-docker.txt" "$repo/setup.py" | sha256sum | cut -c1-16)"
venv="$cache/venv-$key"
if [ ! -x "$venv/bin/python" ]; then
    echo "== building image-equivalent venv ($venv)"
    rm -rf "$cache"/venv-*
    python3 -m venv "$venv"
    "$venv/bin/pip" install -q -r "$repo/requirements.txt" -r "$repo/requirements-docker.txt"
fi
"$venv/bin/pip" install -q --no-deps -e "$tree" >/dev/null

echo "== running CI batches ($([ $exact = 1 ] && echo 'exact, -x' || echo 'diagnostic, all failures'))"
cd "$tree"
export FLASK_ENV=testing
ls tests/*.py > "$work/tfiles.txt"
split -n l/15 -d "$work/tfiles.txt" "$work/tbatch_"
xflag=(); [ $exact = 1 ] && xflag=(-x)
fail=0; log="$cache/last-run.log"; : > "$log"
for f in "$work"/tbatch_*; do
    b="$(basename "$f")"
    set +e
    systemd-run --user --scope -q -p MemoryMax=4G -p MemorySwapMax=0 -- \
        timeout --kill-after=30s 20m "$venv/bin/python" -m pytest $(cat "$f") \
        "${xflag[@]}" -q -rfE -p no:cacheprovider -o faulthandler_timeout=120 \
        > "$work/$b.log" 2>&1
    rc=$?
    set -e
    cat "$work/$b.log" >> "$log"
    printf '%s exit=%s  %s\n' "$b" "$rc" "$(tail -1 "$work/$b.log")"
    if [ $rc -ne 0 ]; then
        fail=1
        grep -E '^(FAILED|ERROR) ' "$work/$b.log" | sed 's/^/    /' || true
        [ $exact = 1 ] && break
    fi
done
echo "== full log: $log"
[ $fail = 0 ] && echo "CI-TREE PASS" || { echo "CI-TREE FAIL"; exit 1; }
