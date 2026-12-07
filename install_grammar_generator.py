"""Stage CI's pinned generator and parser assets through authenticated release requests."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import platform
import shutil
import subprocess
import tempfile
import tomllib
from importlib.metadata import version as installed_version
from pathlib import Path

_ASSETS = {
    ("Linux", "x86_64"): "tree-sitter-linux-x64.gz",
    ("Darwin", "arm64"): "tree-sitter-macos-arm64.gz",
    ("Darwin", "x86_64"): "tree-sitter-macos-x64.gz",
}
_PARSER_PLATFORMS = {
    ("Linux", "x86_64"): "linux-x86_64",
    ("Darwin", "arm64"): "macos-arm64",
    ("Darwin", "x86_64"): "macos-x86_64",
}


def _asset(system: str, machine: str) -> str:
    try:
        return _ASSETS[system, machine]
    except KeyError as error:
        raise ValueError(
            f"Unsupported CI grammar-generator platform: {system}/{machine}"
        ) from error


def _download(
    version: str,
    asset: str,
    directory: Path,
    *,
    repository: str = "tree-sitter/tree-sitter",
) -> None:
    command = [
        "gh",
        "release",
        "download",
        f"v{version}",
        "--repo",
        repository,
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


def _locked_parser_version(root: Path) -> str:
    lock = tomllib.loads((root / "uv.lock").read_text())
    return next(
        package["version"]
        for package in lock["package"]
        if package["name"] == "tree-sitter-language-pack"
    )


def install_parsers(root: Path, *, version: str | None = None) -> Path:
    """Stage matching parser assets; package smokes supply their installed dependency version."""
    version = _locked_parser_version(root) if version is None else version
    system, machine = platform.system(), platform.machine()
    _asset(system, machine)
    parser_platform = _PARSER_PLATFORMS[system, machine]
    directory = root / "node_modules/.trailmark-parsers"
    directory.mkdir(parents=True, exist_ok=True)
    repository = "xberg-io/tree-sitter-language-pack"
    _download(version, "parsers.json", directory, repository=repository)
    manifest_path = directory / "parsers.json"
    manifest = json.loads(manifest_path.read_text())
    if manifest["version"] != version:
        raise ValueError("Parser manifest does not match the locked language-pack version")
    bundle = manifest["platforms"][parser_platform]
    asset = f"parsers-{parser_platform}.tar.zst"
    _download(version, asset, directory, repository=repository)
    archive = directory / asset
    with archive.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if archive.stat().st_size != bundle["size"] or digest != bundle["sha256"]:
        raise ValueError("Parser bundle does not match its manifest size or SHA-256")
    bundle["url"] = archive.resolve().as_uri()
    manifest_path.write_text(json.dumps(manifest))
    return manifest_path.resolve()


def configure_parsers(root: Path, *, version: str | None = None) -> None:
    """Expose matching local assets to subsequent steps of this CI job."""
    manifest = install_parsers(root, version=version)
    with Path(os.environ["GITHUB_ENV"]).open("a") as environment:
        environment.write(f"TREE_SITTER_LANGUAGE_PACK_MANIFEST_URL={manifest.as_uri()}\n")


def configure_installed_parsers(root: Path) -> None:
    """Stage assets for the dependency resolved in this artifact's environment."""
    configure_parsers(root, version=installed_version("tree-sitter-language-pack"))


if __name__ == "__main__":
    project_root = Path(__file__).resolve().parent
    install(project_root)
    configure_parsers(project_root)
