#!/usr/bin/env bash
# tools/windows/sign-installer.sh -- sign a Windows installer for release.
#
#   bash tools/windows/sign-installer.sh ANetBBS-vX.Y.Z-win64-setup.exe
#
# Writes <installer>.sha256 and <installer>.sig: the same detached OpenSSH
# signature (namespace anetbbs-release) build-release.sh puts on the
# tarball, with the same key. The Windows Control Center's updater only
# installs an update whose signature verifies against deploy/release-signers,
# so publish all three files next to the release tarball:
#   ANetBBS-vX.Y.Z.tar.gz (+ .sha256, .sig)
#   ANetBBS-vX.Y.Z-win64-setup.exe (+ .sha256, .sig)
#
# This is separate from Authenticode (Windows' own code signing, which
# needs a purchased certificate and is applied by build-windows.ps1).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
EXE="${1:?usage: $0 ANetBBS-vX.Y.Z-win64-setup.exe}"
[[ -f "$EXE" ]] || { echo "ERROR: $EXE not found"; exit 1; }
[[ "$(basename "$EXE")" =~ ^ANetBBS-v[0-9]+\.[0-9]+\.[0-9]+-win64-setup\.exe$ ]] \
  || { echo "ERROR: expected a file named ANetBBS-vX.Y.Z-win64-setup.exe"; exit 1; }

SIGNING_KEY="${ANETBBS_SIGNING_KEY:-$HOME/.config/anetbbs/release_signing_key}"
SIGNERS_FILE="$SCRIPT_DIR/deploy/release-signers"
REVOKED_FILE="$SCRIPT_DIR/deploy/release-revoked-keys"
[[ -f "$SIGNING_KEY" ]] || { echo "ERROR: no signing key at $SIGNING_KEY (set ANETBBS_SIGNING_KEY)"; exit 1; }
if ! [[ -f "$SIGNERS_FILE" ]] || ! grep -qv '^\s*\(#\|$\)' "$SIGNERS_FILE"; then
  echo "ERROR: $SIGNERS_FILE lists no key -- refusing to sign"; exit 1
fi

( cd "$(dirname "$EXE")" && sha256sum "$(basename "$EXE")" > "$(basename "$EXE").sha256" )
rm -f "$EXE.sig"
ssh-keygen -Y sign -f "$SIGNING_KEY" -n anetbbs-release "$EXE" >/dev/null
REV_ARGS=()
[[ -f "$REVOKED_FILE" ]] && REV_ARGS=(-r "$REVOKED_FILE")
if ! ssh-keygen -Y verify -f "$SIGNERS_FILE" -I anetbbs-release -n anetbbs-release \
    -s "$EXE.sig" "${REV_ARGS[@]}" < "$EXE" >/dev/null; then
  echo "ERROR: signature does not verify against $SIGNERS_FILE (wrong or revoked key)"
  rm -f "$EXE.sig"; exit 1
fi
chmod 0644 "$EXE" "$EXE.sha256" "$EXE.sig"
echo "Signed: $EXE.sig"
echo "Upload together: $EXE  $EXE.sha256  $EXE.sig"
