"""A Rust launcher must bind to the file-level async main's own attribute."""

from pathlib import Path

import pytest

from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _check_main(tmp_path: Path, source: str, *, launcher: bool) -> QueryEngine:
    path = tmp_path / "app.rs"
    path.write_text(source)
    engine = QueryEngine.from_directory(str(tmp_path), language="rust", strict=True)
    surface = engine.attack_surface()
    assert len(surface) == 1
    tag = surface[0]
    assert tag["node_id"] == "app:main"
    assert tag["kind"] == "user_input"
    assert (tag["trust_level"], tag["asset_value"]) == (
        ("untrusted_external", "high") if launcher else ("trusted_internal", "low")
    )
    facts = engine.entrypoint_evidence()
    assert sorted(f["rule"] for f in facts) == (
        ["main_name", "source_pattern"] if launcher else ["main_name"]
    )
    for fact in facts:
        assert fact["node_id"] == "app:main"
        assert fact["location"]["file_path"] == str(path)
        assert fact["location"]["start_line"] == source.count("\n") + 1
        assert fact["location"]["start_col"] == 0
        assert fact["unresolved"] == ["runtime_activation"]
        assert fact["binding"] == "resolved"
        if fact["rule"] == "source_pattern":
            assert fact["details"]["description"] == tag["description"]
            assert "Rust async main" in tag["description"]
    return engine


@pytest.mark.parametrize("crate", ["tokio", "async_std", "actix_web", "rocket", "actix_rt"])
@pytest.mark.parametrize(
    "prefix",
    [
        "#[X::main]",
        "#[::X::main]",
        "#[r#X::r#main]",
        "use X as rt;\n#[rt::main]",
        "use X::main;\n#[main]",
        "use ::X::{main as go};\n#[go]",
        "use X::{self as rt, main as start};\n#[start]",
        "use X::*;\n#[main]",
        "use X::main as start;\n#[crate::start]",
        "mod launcher { pub use X::main as go; }\n#[launcher::go]",
    ],
)
def test_rust_main_follows_the_macro_binding(tmp_path: Path, crate: str, prefix: str) -> None:
    _check_main(tmp_path, prefix.replace("X", crate) + "\nasync fn main() {}", launcher=True)


def test_rust_main_respects_source_shadowing_and_absolute_paths(tmp_path: Path) -> None:
    module = "mod tokio { pub use anodized::spec as main; }\n"
    ordinary = _check_main(
        tmp_path, module + "#[tokio::main(requires: true)]\nfn main() {}", launcher=False
    )
    [clause] = ordinary.annotations_of("app:main")
    assert (clause["source"], clause["description"]) == ("parser:anodized", "requires: true")
    _check_main(
        tmp_path,
        module + '#[::tokio::main(crate = "::tokio")]\nasync fn main() {}',
        launcher=True,
    )


@pytest.mark.parametrize(
    "source",
    [
        "mod app { pub use anodized::spec as main; }\n#[app::main(requires: true)]\nfn main() {}",
        "#[tokio::main]\nfn main() {}",
        "#[other::main]\nasync fn main() {}",
        "mod tokio {}\n#[tokio::main]\nasync fn main() {}",
        "mod rocket {}\n#[rocket::main]\nasync fn main() {}",
        "use other as actix_rt;\n#[actix_rt::main]\nasync fn main() {}",
        "#[rocket::launch]\nasync fn main() {}",
        "use other as tokio;\n#[tokio::main]\nasync fn main() {}",
        "use other::main;\n#[main]\nasync fn main() {}",
        "use tokio::*;\nuse actix_web::*;\n#[main]\nasync fn main() {}",
        "use tokio::*;\nuse unresolved::*;\n#[main]\nasync fn main() {}",
        "use other::main;\nuse tokio::main;\n#[main]\nasync fn main() {}",
        '#[cfg(feature="runtime")]\nuse tokio::main;\n#[main]\nasync fn main() {}',
        '#[cfg_attr(feature="runtime", tokio::main)]\nasync fn main() {}',
        "mod inner { #[tokio::main] async fn main() {} }\nfn main() {}",
        "trait Run { fn main(); }\nfn main() {}",
    ],
)
def test_rust_unconfirmed_attribute_keeps_cli_policy(tmp_path: Path, source: str) -> None:
    _check_main(tmp_path, source, launcher=False)


def test_rust_main_uses_its_own_attribute_only(tmp_path: Path) -> None:
    for target in ("launch", "main"):
        marker = '#[run(flavor = "current_thread")]\n// start\nasync '
        source = (
            "use tokio::main as run;\n"
            + (marker if target == "launch" else "")
            + "fn launch() {}\n"
            + (marker if target == "main" else "")
            + "fn main() { launch() }"
        )
        q = _check_main(tmp_path, source, launcher=target == "main")
        [site] = q.call_sites("app:main")
        assert site["syntax"] == "launch()"
        assert site["bindings"] == [{"target_id": "app:launch", "confidence": "certain"}]
        assert not q.entrypoint_evidence("app:launch")


@pytest.mark.parametrize(
    "prefix",
    [
        'extern crate tokio as rt;\n#[rt::main(crate = "rt")]',
        "#[tokio /* runtime */ ::main]",
        "#[tokio::main]\n#[allow(dead_code)]",
        "use tokio as rt;\nuse rt::main as go;\n#[go]",
    ],
)
def test_rust_main_preserves_the_bound_launcher(tmp_path: Path, prefix: str) -> None:
    _check_main(tmp_path, prefix + "\npub async fn main() {}", launcher=True)
