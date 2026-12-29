"""Servlet callback identity across the Java EE and Jakarta EE APIs."""

from pathlib import Path

import pytest

from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _engine(folder: Path, source: str) -> QueryEngine:
    (folder / "Web.java").write_text(source)
    engine = QueryEngine.from_directory(str(folder), language="java")
    assert not engine.parse_diagnostics()
    return engine


def _servlets(engine: QueryEngine) -> set[str]:
    return {
        row["node_id"]
        for row in engine.attack_surface()
        if row["description"] == "HttpServlet method"
    }


def test_patch_requires_the_jakarta_base_even_across_files(tmp_path: Path) -> None:
    for package in ("javax", "jakarta"):
        (tmp_path / "Base.java").write_text(
            f"import {package}.servlet.http.HttpServlet;\nclass Base extends HttpServlet {{}}\n"
        )
        engine = _engine(
            tmp_path,
            f"import {package}.servlet.http.*;\n"
            "class Web extends Base {\n"
            " protected void doGet(HttpServletRequest req, HttpServletResponse res) {}\n"
            " protected void doPatch(HttpServletRequest req, HttpServletResponse res) {}\n"
            "}\n",
        )
        assert {m["node_id"] for m in engine.call_metrics()} >= {"Web:Web.doGet", "Web:Web.doPatch"}
        get_facts = engine.entrypoint_evidence("Web:Web.doGet")
        assert [f["unresolved"] for f in get_facts] == [["runtime_activation"]]
        facts = engine.entrypoint_evidence("Web:Web.doPatch")
        if package == "javax":
            assert _servlets(engine) == {"Web:Web.doGet"}
            assert not facts
        else:
            assert _servlets(engine) == {"Web:Web.doGet", "Web:Web.doPatch"}
            assert len(facts) == 1
            fact = facts[0]
            assert fact["rule"] == "source_pattern" and fact["reported"]
            assert fact["location"]["start_line"] == 4
            assert fact["unresolved"] == ["runtime_activation", "servlet_version"]


@pytest.mark.parametrize("prefix", ["javax", "jakarta"])
def test_public_service_accepts_both_pairs_of_request_types(tmp_path: Path, prefix: str) -> None:
    engine = _engine(
        tmp_path,
        f"""import {prefix}.servlet.*;
import {prefix}.servlet.http.*;
class Web extends HttpServlet {{
 public void service(ServletRequest req, ServletResponse res) {{}}
 protected void service(HttpServletRequest req, HttpServletResponse res) {{}}
 public void service(HttpServletRequest req, ServletResponse res) {{}}
 public void doGet(ServletRequest req, ServletResponse res) {{}}
}}
""",
    )
    assert _servlets(engine) == {"Web:Web.service@4_1", "Web:Web.service@5_1"}
    assert {f["location"]["start_line"] for f in engine.entrypoint_evidence() if f["reported"]} == {
        4,
        5,
    }


@pytest.mark.parametrize("qualified", [True, False])
def test_foreign_parameter_does_not_form_an_override(tmp_path: Path, qualified: bool) -> None:
    imported = "" if qualified else "import local.HttpServletRequest;\n"
    request = "local.HttpServletRequest" if qualified else "HttpServletRequest"
    engine = _engine(
        tmp_path,
        "import jakarta.servlet.http.*;\n"
        + imported
        + f"""class Web extends HttpServlet {{
 protected void doGet({request} req, HttpServletResponse res) {{}}
 protected void doPost(jakarta.servlet.http.HttpServletRequest req, HttpServletResponse res) {{}}
}}
""",
    )
    assert _servlets(engine) == {"Web:Web.doPost"}
    assert not engine.entrypoint_evidence("Web:Web.doGet")


@pytest.mark.parametrize(
    "change",
    [
        (
            "import jakarta.servlet.http.*;",
            "import jakarta.servlet.http.*; import other.HttpServlet;",
        ),
        (
            "import jakarta.servlet.http.*;",
            "import jakarta.servlet.http.*; import javax.servlet.http.HttpServletResponse;",
        ),
        (
            "import jakarta.servlet.http.*;",
            "import jakarta.servlet.http.*; import javax.servlet.http.*;",
        ),
        ("HttpServletResponse res", "javax.servlet.http.HttpServletResponse res"),
        ("HttpServletResponse res", "HttpServletResponse[] res"),
        ("void doPatch", "static void doPatch"),
        ("protected void", "private void"),
        ("void doPatch", "int doPatch"),
    ],
)
def test_patch_rejects_lookalikes(tmp_path: Path, change: tuple[str, str]) -> None:
    text = """import jakarta.servlet.http.*;
class Web extends HttpServlet {
 protected void doPatch(HttpServletRequest req, HttpServletResponse res) {}
}
"""
    assert _servlets(_engine(tmp_path, text)) == {"Web:Web.doPatch"}
    changed = _engine(tmp_path, text.replace(*change))
    assert "Web:Web.doPatch" in {m["node_id"] for m in changed.call_metrics()}
    assert not _servlets(changed)


def test_qualified_base_and_parameters_take_priority_over_other_imports(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        """import javax.servlet.http.*;
class Web extends jakarta.servlet.http.HttpServlet {
 protected void doPatch(jakarta.servlet.http.HttpServletRequest req,
                        jakarta.servlet.http.HttpServletResponse res) {}
 protected void doGet(HttpServletRequest req, HttpServletResponse res) {}
 public void service(jakarta.servlet.ServletRequest req, jakarta.servlet.ServletResponse res) {}
}
""",
    )
    assert _servlets(engine) == {"Web:Web.doPatch", "Web:Web.service"}
    copy = QueryEngine.from_snapshot(engine.to_snapshot())
    assert copy.entrypoint_evidence() == engine.entrypoint_evidence()


@pytest.mark.parametrize(
    ("prefix", "header", "body"),
    [
        ("class HttpServletRequest {}", "Web", ""),
        ("class HttpServletResponse {}", "Web", ""),
        ("", "Web<HttpServletRequest>", ""),
        ("", "Web", "static class HttpServletResponse {}"),
    ],
)
def test_wildcard_import_yields_to_visible_types(
    tmp_path: Path, prefix: str, header: str, body: str
) -> None:
    engine = _engine(
        tmp_path,
        f"""import jakarta.servlet.http.*;
{prefix}
class {header} extends HttpServlet {{
 {body}
 protected void doGet(HttpServletRequest req, HttpServletResponse res) {{}}
 protected void doPost(jakarta.servlet.http.HttpServletRequest req,
                       jakarta.servlet.http.HttpServletResponse res) {{}}
}}
""",
    )
    assert _servlets(engine) == {"Web:Web.doPost"}


def test_same_package_type_can_hide_the_base_but_an_explicit_import_wins(tmp_path: Path) -> None:
    (tmp_path / "HttpServlet.java").write_text("package app; class HttpServlet {}")
    source = """package app;
import jakarta.servlet.http.*;
class Web extends HttpServlet {
 protected void doGet(HttpServletRequest req, HttpServletResponse res) {}
}
"""
    assert not _servlets(_engine(tmp_path, source))
    imported = source.replace(
        "package app;", "package app; import jakarta.servlet.http.HttpServlet;"
    )
    assert _servlets(_engine(tmp_path, imported)) == {"Web:Web.doGet"}


def test_member_type_is_outside_the_scope_of_its_owners_extends_clause(tmp_path: Path) -> None:
    source = """import jakarta.servlet.http.*;
class Web extends HttpServlet {
 static class HttpServlet {}
 @Override protected void doGet(HttpServletRequest req, HttpServletResponse res) {}
}
"""
    assert _servlets(_engine(tmp_path, source)) == {"Web:Web.doGet"}


def test_override_requires_the_correct_visibility_and_inherited_parameter_name(
    tmp_path: Path,
) -> None:
    (tmp_path / "Base.java").write_text(
        "class Base extends jakarta.servlet.http.HttpServlet {"
        " protected static class HttpServletResponse {} }"
    )
    engine = _engine(
        tmp_path,
        """import jakarta.servlet.*;
import jakarta.servlet.http.*;
class Web extends Base {
 protected void doGet(HttpServletRequest req, HttpServletResponse res) {}
 void doPatch(HttpServletRequest req, jakarta.servlet.http.HttpServletResponse res) {}
 protected void service(ServletRequest req, ServletResponse res) {}
 public void service(HttpServletRequest req, jakarta.servlet.http.HttpServletResponse res) {}
}
""",
    )
    assert _servlets(engine) == {"Web:Web.service@7_1"}
