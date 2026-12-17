"""The update scripts' code snapshot leaves out the caches pip, Rust and
npm keep in the service account's home, which is the install folder.
Copying a Rust package cache (thousands of files) made a FreeBSD update's
backup step run for many minutes; the rollback, which reuses the
excludes with --delete, must also leave those caches alone."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CACHES = ("/.cache/", "/.cargo/", "/.rustup/", "/.npm/")


class UpdateSnapshotExcludeTests(unittest.TestCase):
    def test_linux_snapshot_and_rollback_skip_caches(self):
        text = (ROOT / "update.sh").read_text()
        snapshot = text[text.index('info "Snapshotting current application code'):]
        snapshot = snapshot[:snapshot.index('"$CODE_BACKUP_DIR/"')]
        rollback = text[text.index('Restoring application code from pre-update snapshot'):]
        rollback = rollback[:rollback.index('"$BACKUP_DIR/code/" "$INSTALL_DIR/"')]
        for block in (snapshot, rollback):
            for c in CACHES:
                self.assertIn(f"--exclude='{c}'", block)

    def test_freebsd_code_excludes_skip_caches(self):
        text = (ROOT / "update-freebsd.sh").read_text()
        excludes = re.search(r'CODE_EXCLUDES="([^"]*)"', text).group(1)
        for c in CACHES:
            self.assertIn(f"--exclude={c}", excludes)
        # both the snapshot and the rollback use that one list
        self.assertGreaterEqual(text.count("$CODE_EXCLUDES"), 2)


if __name__ == "__main__":
    unittest.main()
