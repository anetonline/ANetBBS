#!/usr/bin/env bash
# Build the ANetBBS Console add-on: the console's own files plus a
# bundled, hash-pinned copy of Textual and its pure-Python dependencies
# under _vendor/. Install target: DATA_DIR/addons/console (Admin -> Add-ons).
#
# Output: $ANETBBS_ADDON_OUT_DIR (default /tmp)/ANetBBS-Console-addon.tar.gz
# (+ .sha256). The asset name has no version in it, so CONSOLE_ADDON_URL's
# default keeps working after a rebuild; the version is in README.txt and
# __init__.py inside the archive.
set -euo pipefail
addon_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
src="$addon_root/anetbbs/addons/console"
reqs="$addon_root/tools/console_addon_requirements.txt"
addon_out="${ANETBBS_ADDON_OUT_DIR:-/tmp}"
addon_name="ANetBBS-Console-addon"
addon_files=(__init__.py app.py data.py dialogs.py config_specs.py console.tcss README.txt)

for f in "${addon_files[@]}"; do
    test -f "$src/$f" || { echo "Missing: anetbbs/addons/console/$f" >&2; exit 1; }
done

work="$(mktemp -d)"
trap 'rm -rf -- "$work"' EXIT
stage="$work/$addon_name/anetbbs/addons/console"
mkdir -p "$stage/_vendor" "$work/wheels"

python3 -m pip download --quiet --no-deps --require-hashes \
    --only-binary=:all: --python-version 3.10 --implementation py \
    --abi none --platform any -r "$reqs" -d "$work/wheels"

python3 - "$work/wheels" "$stage/_vendor" <<'PY'
import os, sys, zipfile
wheels, dest = sys.argv[1], sys.argv[2]
names = sorted(n for n in os.listdir(wheels) if n.endswith('.whl'))
if not names:
    raise SystemExit('no wheels downloaded')
for name in names:
    if not name.endswith('-py3-none-any.whl'):
        raise SystemExit(f'not a pure-Python wheel: {name}')
    with zipfile.ZipFile(os.path.join(wheels, name)) as z:
        for info in z.infolist():
            path = info.filename
            parts = path.split('/')
            # Never write outside _vendor, and skip scripts/bytecode.
            if path.startswith('/') or '..' in parts or info.is_dir():
                continue
            if '.data' in parts[0] or '__pycache__' in parts or path.endswith('.pyc'):
                continue
            out = os.path.join(dest, path)
            os.makedirs(os.path.dirname(out), exist_ok=True)
            with z.open(info) as fh, open(out, 'wb') as w:
                w.write(fh.read())
print(f'vendored {len(names)} wheels')
PY

for f in "${addon_files[@]}"; do
    cp -- "$src/$f" "$stage/$f"
done

mkdir -p -- "$addon_out"
addon_file="$addon_out/$addon_name.tar.gz"
tar --create --format=gnu --sort=name --owner=0 --group=0 --numeric-owner \
    --mtime='@0' --mode='go-w' -C "$work" "$addon_name" | gzip -n -9 > "$addon_file"
( cd "$addon_out" && sha256sum "$addon_name.tar.gz" > "$addon_name.tar.gz.sha256" )
count="$(tar -tzf "$addon_file" | grep -vc '/$')"
printf 'Built: %s (%s files, %s)\nChecksum: %s.sha256\n' \
    "$addon_file" "$count" "$(du -h "$addon_file" | cut -f1)" "$addon_file"
