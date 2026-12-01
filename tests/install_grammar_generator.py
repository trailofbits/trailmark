"""Install CI's pinned grammar generator through authenticated release-asset requests."""

from __future__ import annotations

import gzip
import json
import platform
import shutil
import subprocess
import tempfile
from pathlib import Path

_ASSETS = {
    ("Linux", "x86_64"): "tree-sitter-linux-x64.gz",
    ("Darwin", "arm64"): "tree-sitter-macos-arm64.gz",
    ("Darwin", "x86_64"): "tree-sitter-macos-x64.gz",
}


def _asset(system: str, machine: str) -> str:
    try:
        return _ASSETS[system, machine]
    except KeyError as error:
        raise ValueError(
            f"Unsupported CI grammar-generator platform: {system}/{machine}"
        ) from error


def _download(version: str, asset: str, directory: Path) -> None:
    command = [
        "gh",
        "release",
        "download",
        f"v{version}",
        "--repo",
        "tree-sitter/tree-sitter",
        "--pattern",
        asset,
        "--dir",
        str(directory),
        "--clobber",
    ]
    for attempt in range(3):
        try:
            subprocess.run(command, check=True, timeout=120)  # noqa: S603
            return
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            if attempt == 2:
                raise


def install(root: Path) -> Path:
    """Download the locked platform asset and verify it before replacing the executable."""
    package = json.loads((root / "package.json").read_text())
    lock = json.loads((root / "package-lock.json").read_text())
    version = lock["packages"]["node_modules/tree-sitter-cli"]["version"]
    if package["devDependencies"]["tree-sitter-cli"] != version:
        raise ValueError("Tree-sitter generator package and lock versions do not match")
    asset = _asset(platform.system(), platform.machine())
    destination = root / "node_modules/tree-sitter-cli/tree-sitter"
    with tempfile.TemporaryDirectory(prefix=".tree-sitter-", dir=destination.parent) as temporary:
        directory = Path(temporary)
        _download(version, asset, directory)
        executable = directory / "tree-sitter"
        with gzip.open(directory / asset, "rb") as compressed, executable.open("wb") as output:
            shutil.copyfileobj(compressed, output)
        executable.chmod(0o755)
        result = subprocess.run(  # noqa: S603
            [str(executable), "--version"],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.stdout.split()[:2] != ["tree-sitter", version]:
            raise ValueError(
                f"Downloaded grammar generator does not match locked version {version}"
            )
        executable.replace(destination)
    return destination


if __name__ == "__main__":
    install(Path(__file__).resolve().parents[1])
