"""CI generator installation retries downloads and preserves valid executables on failure."""

from __future__ import annotations

import gzip
import json
import subprocess
from pathlib import Path

import pytest

from tests import install_grammar_generator as installer


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "devDependencies": {"tree-sitter-cli": "0.27.2"},
            }
        )
    )
    (tmp_path / "package-lock.json").write_text(
        json.dumps(
            {
                "packages": {"node_modules/tree-sitter-cli": {"version": "0.27.2"}},
            }
        )
    )
    destination = tmp_path / "node_modules/tree-sitter-cli/tree-sitter"
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"previous valid generator")
    return tmp_path


def _runner(
    monkeypatch: pytest.MonkeyPatch,
    *,
    failures: int = 0,
    version: str = "0.27.2",
    timeout: bool = False,
) -> list[list[str]]:
    commands: list[list[str]] = []

    def run(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        if command[0] == "gh":
            if len(commands) <= failures:
                if timeout:
                    raise subprocess.TimeoutExpired(command, 120)
                raise subprocess.CalledProcessError(1, command)
            directory = Path(command[command.index("--dir") + 1])
            asset = command[command.index("--pattern") + 1]
            (directory / asset).write_bytes(gzip.compress(b"downloaded generator"))
        return subprocess.CompletedProcess(command, 0, stdout=f"tree-sitter {version}\n")

    monkeypatch.setattr(installer.subprocess, "run", run)
    return commands


@pytest.mark.parametrize(
    ("system", "machine", "asset"),
    [
        ("Linux", "x86_64", "tree-sitter-linux-x64.gz"),
        ("Darwin", "arm64", "tree-sitter-macos-arm64.gz"),
        ("Darwin", "x86_64", "tree-sitter-macos-x64.gz"),
    ],
)
def test_install_uses_the_locked_asset_and_verifies_the_executable(
    project: Path, monkeypatch: pytest.MonkeyPatch, system: str, machine: str, asset: str
) -> None:
    monkeypatch.setattr(installer.platform, "system", lambda: system)
    monkeypatch.setattr(installer.platform, "machine", lambda: machine)
    commands = _runner(monkeypatch)
    destination = installer.install(project)
    assert commands[0][:6] == [
        "gh",
        "release",
        "download",
        "v0.27.2",
        "--repo",
        "tree-sitter/tree-sitter",
    ]
    assert commands[0][commands[0].index("--pattern") + 1] == asset
    assert commands[1][1:] == ["--version"]
    assert destination.read_bytes() == b"downloaded generator"
    assert destination.stat().st_mode & 0o111


@pytest.mark.parametrize("timeout", [False, True])
def test_install_retries_a_failed_download_before_succeeding(
    project: Path, monkeypatch: pytest.MonkeyPatch, timeout: bool
) -> None:
    commands = _runner(monkeypatch, failures=2, timeout=timeout)
    assert installer.install(project).read_bytes() == b"downloaded generator"
    assert len([command for command in commands if command[0] == "gh"]) == 3


def test_download_stops_after_three_failures_without_replacing_existing_tool(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands = _runner(monkeypatch, failures=3)
    with pytest.raises(subprocess.CalledProcessError):
        installer.install(project)
    assert len(commands) == 3
    assert (
        project / "node_modules/tree-sitter-cli/tree-sitter"
    ).read_bytes() == b"previous valid generator"


def test_wrong_download_version_preserves_existing_generator(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _runner(monkeypatch, version="0.1.0")
    with pytest.raises(ValueError, match="does not match locked version"):
        installer.install(project)
    assert (
        project / "node_modules/tree-sitter-cli/tree-sitter"
    ).read_bytes() == b"previous valid generator"


def test_mismatched_package_pin_fails_before_any_download(project: Path) -> None:
    (project / "package.json").write_text(
        json.dumps(
            {
                "devDependencies": {"tree-sitter-cli": "0.1.0"},
            }
        )
    )
    with pytest.raises(ValueError, match="package and lock versions do not match"):
        installer.install(project)


def test_unknown_runner_architecture_fails_before_any_download(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(installer.platform, "machine", lambda: "unknown")
    with pytest.raises(ValueError, match="Unsupported CI grammar-generator platform"):
        installer.install(project)
