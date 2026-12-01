#!/usr/bin/env bash
# Build the optional renderer from an explicit manifest, never runtime data.
set -euo pipefail
addon_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
addon_version="$(python3 - "$addon_root/anetbbs/addons/lightbar_doors/__init__.py" <<'PY'
import ast,sys
module=ast.parse(open(sys.argv[1], encoding='utf-8').read())
for node in module.body:
    if isinstance(node, ast.Assign) and any(getattr(t, 'id', '') == '__version__' for t in node.targets):
        print(ast.literal_eval(node.value)); break
else: raise SystemExit('Add-on version not found')
PY
)"
addon_out="${ANETBBS_ADDON_OUT_DIR:-/tmp}"
mkdir -p -- "$addon_out"
addon_name="ANetBBS-LightbarDoors-addon-v${addon_version}"
addon_file="$addon_out/$addon_name.tar.gz"
addon_files=(
    anetbbs/addons/lightbar_doors/__init__.py
    anetbbs/addons/lightbar_doors/renderer.py
    anetbbs/addons/lightbar_doors/README.txt
)
for addon_member in "${addon_files[@]}"; do
    test -f "$addon_root/$addon_member" || { echo "Missing: $addon_member" >&2; exit 1; }
done
tar --create --format=gnu --sort=name --owner=0 --group=0 --numeric-owner \
    --mtime='@0' --mode='go-w' --transform="s|^|$addon_name/|" \
    -C "$addon_root" "${addon_files[@]}" | gzip -n -9 > "$addon_file"
( cd "$addon_out" && sha256sum "$addon_name.tar.gz" > "$addon_name.tar.gz.sha256" )
printf 'Built: %s\nChecksum: %s.sha256\n' "$addon_file" "$addon_file"
