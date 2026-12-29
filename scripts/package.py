"""Build the distributable from explicitly listed Git index entries."""
from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
FILES = (
    "README.md", "SKILL.md", "LICENSE", "agents/openai.yaml",
    "assets/blue_config.example.json", "assets/green_config.example.json", "assets/command.example.json",
    "references/setup.md", "references/green_service.md", "references/sources.md",
    "scripts/api_channel.py", "scripts/api_service.py", "scripts/green_bridge.py",
    "scripts/green_bridge_mcp.py", "scripts/requirements_mcp.txt", "scripts/setup_bridge.py",
    "scripts/run_green_service.ps1", "scripts/install_green_task.ps1", "scripts/codeagent_adapter.py",
)


def build(target: Path, root: Path = ROOT) -> str:
    entries = subprocess.check_output(["git", "ls-files", "--stage", "-z", "--", *FILES], cwd=root)
    blobs = {}
    for row in entries.decode().strip("\0").split("\0"):
        meta, name = row.split("\t", 1)
        mode, oid, stage = meta.split()
        if mode not in {"100644", "100755"} or stage != "0":
            raise ValueError("Expected a regular staged file: " + name)
        blobs[name] = subprocess.check_output(["git", "cat-file", "blob", oid], cwd=root)
    if set(blobs) != set(FILES):
        raise ValueError("Incomplete release manifest")
    target.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(target, "w") as archive:
        for name in FILES:
            info = ZipInfo("green-bridge/" + name)
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, blobs[name], compress_type=ZIP_DEFLATED)
    return hashlib.sha256(target.read_bytes()).hexdigest()


if __name__ == "__main__":
    destination = ROOT / "dist" / "green-bridge.zip"
    print(build(destination), destination.name)
