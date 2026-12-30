# CI and releases

For local development, start with [setup and checks](../CONTRIBUTING.md#setup).
Use this guide to diagnose differences between a checkout and an installed
package, or to [prepare a release](#preparing-a-release).

## Building and verifying parsers

**Generator.** CI runs `npm ci --ignore-scripts`. The `setup-tree-sitter`
action downloads the pinned CLI through the authenticated GitHub release API.
It makes up to three attempts per download and verifies the executable version
against the npm lockfile. For a mismatch, compare `package.json`,
`package-lock.json` and the installed generator.

**Parser bundles.** Tests in the checkout use the language-pack version in
`uv.lock`. The installer checks the version in the manifest and the size and
SHA-256 of the platform bundle. It sets `TREE_SITTER_LANGUAGE_PACK_MANIFEST_URL`
to the verified local manifest. Tests load parsers from these verified local
assets.

Wheel and source distribution (sdist) installs resolve dependencies separately.
If only a package smoke test fails, check which version that environment
installed. The `stage-installed-parsers` action stages assets for that
installed language-pack version before loading parsers. The publication
workflow uses the same staging action. When updating the lockfile, check
both platform hashes in `flake.nix` against the new release.

**Generated sources.** Test and type-check jobs can reuse generated C sources,
headers and stamps. The key includes the platform, generator, build scripts
and grammar inputs. Only the first mutation baseline on a push to main writes
this cache. Each campaign also shares a bundle from its first baseline with
its shards. Consumers check stamps and file hashes and regenerate missing or
stale inputs. Compiled bindings, environments and test evidence stay local
to the job. Package and release builds generate their own sources.

## Preparing a release

1. Start a `release/vX.Y.Z` branch. Set the same version in `pyproject.toml`
   and `src/trailmark/__init__.py` and refresh `uv.lock`.
2. Compare the changes since the previous tag with the [Unreleased notes](../CHANGELOG.md).
   Consolidate additions, changed behavior, fixes and upgrade steps under
   `## X.Y.Z (YYYY-MM-DD)`. Update the version notes in the [CLI](cli.md#version-notes)
   and [Python API](python-api.md#version-notes) guides.
3. Run the [contributor checks](../CONTRIBUTING.md#running-checks) and the
   [manual mutation audit](mutation-testing.md#compare-test-pools) on the
   release candidate. Review the [skills compatibility notes](skills-compatibility.md).
4. Check that the PyPI metadata lists the tested Python versions and the
   documentation URL. Confirm that the distributions contain the bundled
   grammar sources and license notices.

### Build and check the artifacts

Run from the repository root. Replace `vX.Y.Z` with the intended tag.
Start with a fresh output directory so preflight finds exactly one wheel
and one sdist.

```bash
uv run python tests/release_preflight.py --tag vX.Y.Z
uv build --out-dir dist/release
uv run python tests/release_preflight.py --tag vX.Y.Z --dist dist/release
```

Preflight checks the tag, package version, runtime version and dated changelog
entry. With `--dist` it also checks the wheel metadata and root sdist
`PKG-INFO`. These commands run locally without creating a tag or publishing.

### Test each distribution

Install the two artifacts into separate environments. CI repeats these checks
on Linux and macOS with Python 3.13 and 3.15.

```bash
work=$(mktemp -d)
uv venv --python 3.15 "$work/wheel"
uv pip install --python "$work/wheel" dist/release/*.whl
"$work/wheel/bin/python" tests/package_smoke.py tests/fixtures/kat

uv venv --python 3.15 "$work/sdist"
uv pip install --python "$work/sdist" dist/release/*.tar.gz
"$work/sdist/bin/python" tests/package_smoke.py tests/fixtures/kat
```

### Publish

After review and merge, a maintainer creates the tag and publishes the GitHub
release. Publication triggers the [PyPI workflow](https://github.com/trailofbits/trailmark/actions/workflows/publish.yml).
It repeats preflight before and after building, tests the installed wheel and
publishes the checked artifacts.
