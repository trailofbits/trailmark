"""Share generated grammar inputs between CI jobs. Run before the locked sync."""

from __future__ import annotations

import argparse
import shutil
import tempfile
from pathlib import Path

import hatch_build as build


def _copy(source: Path, target: Path, outputs: tuple[str, ...]) -> None:
    for relative in (*outputs, ".generated.json"):
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / relative, destination)


def _regular_files(cached: Path, outputs: tuple[str, ...]) -> bool:
    for relative in (*outputs, ".generated.json"):
        path = cached / relative
        try:
            if not path.is_file() or path.resolve() != path:
                return False
        except (OSError, RuntimeError):
            return False
    return True


def prepare(root: Path, bundle: Path, *, restore: bool, publish: bool) -> None:
    """Check every input against this checkout and export only fresh build inputs."""
    bundle.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=bundle.parent) as directory:
        incoming = Path(directory) / "incoming"
        if bundle.exists() or bundle.is_symlink():
            bundle.rename(incoming)
        restored = 0
        for name, abi in build.GRAMMARS.items():
            grammar = root / build.GRAMMAR_ROOT / name
            cached = incoming / name
            outputs = build.GENERATED_FILES[name]
            if (
                restore
                and _regular_files(cached, outputs)
                and build._current(cached, build._inputs(grammar, abi), outputs)
            ):
                _copy(cached, grammar, outputs)
                restored += 1
            # This also verifies restored files in place before we pass them on.
            build.generate_grammar(root, name)
            if publish:
                _copy(grammar, bundle / name, outputs)
    print(f"Restored {restored}/{len(build.GRAMMARS)} generated grammars")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--restore", action="store_true")
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args()
    root = Path.cwd()
    prepare(root, root / "coverage/grammars", restore=args.restore, publish=args.publish)
