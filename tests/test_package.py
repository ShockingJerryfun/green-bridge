"""Exercise the release manifest with unrelated local and staged files present."""
import subprocess
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

from scripts import package


class PackageTests(unittest.TestCase):
    def test_only_manifest_blobs_enter_reproducible_archive(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            subprocess.run(["git", "init", "--quiet", str(root)], check=True)
            for name in (*package.FILES, "local/blue.json", "scripts/green.api.json", "state/log.txt"):
                source = root / name
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_bytes(name.encode("ascii"))
            subprocess.run(["git", "add", "--force", "."], cwd=root, check=True)
            (root / "README.md").write_bytes(b"unstaged change")
            target = root / "dist" / "green-bridge.zip"
            first = package.build(target, root)
            with ZipFile(target) as archive:
                self.assertEqual(archive.namelist(), ["green-bridge/" + name for name in package.FILES])
                self.assertEqual(archive.read("green-bridge/README.md"), b"README.md")
                self.assertNotIn("green-bridge/scripts/green.api.json", archive.namelist())
                self.assertIsNone(archive.testzip())
            self.assertEqual(first, package.build(target, root))
            subprocess.run(["git", "rm", "--cached", "--force", "LICENSE"], cwd=root, check=True,
                           stdout=subprocess.PIPE)
            with self.assertRaisesRegex(ValueError, "Incomplete"):
                package.build(target, root)
