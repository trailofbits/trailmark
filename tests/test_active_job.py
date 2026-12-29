"""Framework dispatch determines which Ruby instance methods are callbacks."""

from pathlib import Path

import pytest

from trailmark.analysis.entrypoints import detect_entrypoints
from trailmark.models.edges import EdgeKind
from trailmark.parse import parse_directory
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _engine(root: Path, source: str) -> QueryEngine:
    (root / "jobs.rb").write_text(source)
    graph = parse_directory(str(root), language="ruby")
    before = list(graph.edges)
    graph.entrypoints.update(detect_entrypoints(graph, str(root)))
    assert graph.edges == before
    engine = QueryEngine.from_graph(graph)
    assert engine.parse_diagnostics() == []
    return engine


@pytest.mark.parametrize(
    "header",
    [
        "class Web < ActiveJob::Base",
        "class Web < ::ActiveJob::Base",
        "class Web < ApplicationJob",
        "class Web < ::ApplicationJob",
        "class Web\n  include Sidekiq::Job",
        "class Web\n  include Sidekiq::Worker",
    ],
)
@pytest.mark.parametrize(
    ("visibility", "form"),
    [
        ("public", "{}"),
        ("protected", "protected\n  {}"),
        ("private", "private\n  {}"),
        ("private", "private {}"),
        ("protected", "{}\n  protected :perform"),
    ],
)
def test_only_active_job_invokes_nonpublic_perform(
    tmp_path: Path, header: str, visibility: str, form: str
) -> None:
    method = "def perform(id); deliver(id); end"
    source = (
        f"{header}\n"
        "  def self.perform(id); end\n"
        "  def deliver(id); id; end\n"
        f"  {form.format(method)}\n"
        "end\n"
    )
    engine = _engine(tmp_path, source)
    owner = "jobs:Web.perform"
    assert [row["id"] for row in engine.callers_of("jobs:Web.deliver")] == [owner]
    sidekiq = "Sidekiq" in header
    evidence = [fact for fact in engine.entrypoint_evidence() if fact["rule"] == "source_pattern"]
    if sidekiq and visibility != "public":
        assert engine.attack_surface() == []
        assert evidence == []
        return
    surface = engine.attack_surface()
    assert len(surface) == 1
    entry = surface[0]
    assert entry["node_id"] == owner
    assert entry["kind"] == "third_party"
    assert entry["trust_level"] == "semi_trusted_external"
    assert entry["asset_value"] == "medium"
    assert entry["attributes"]["ruby_visibility"] == visibility
    assert entry["attributes"]["ruby_receiver"] == "instance"
    description = "Sidekiq worker perform method" if sidekiq else "Rails Active Job perform method"
    assert entry["description"] == description
    assert len(evidence) == 1
    fact = evidence[0]
    assert fact["node_id"] == owner
    assert fact["reported"] and fact["binding"] == "resolved"
    assert fact["unresolved"] == ["runtime_activation"]
    assert fact["details"]["description"] == description
    prefix = source[: source.index(method)]
    line, column = prefix.count("\n") + 1, len(prefix.split("\n")[-1])
    assert fact["location"] == {
        "file_path": str(tmp_path / "jobs.rb"),
        "start_line": line,
        "end_line": line,
        "start_col": column,
        "end_col": column + len(method),
    }


@pytest.mark.parametrize(
    "header", ["class Web < ActiveJob::Base", "class Web\n  include Sidekiq::Job"]
)
@pytest.mark.parametrize(
    "body", ["def self.perform(id); end", "class << self\n    def perform(id); end\n  end"]
)
def test_singleton_perform_is_not_a_job_handler(tmp_path: Path, header: str, body: str) -> None:
    engine = _engine(tmp_path, f"{header}\n  {body}\nend\n")
    assert engine.attack_surface() == []
    assert not any(f["reported"] for f in engine.entrypoint_evidence())
    graph = parse_directory(str(tmp_path), language="ruby")
    method = graph.nodes["jobs:Web.self.perform"]
    assert dict(method.attributes)["ruby_receiver"] == "singleton"
    assert any(
        edge.kind == EdgeKind.CONTAINS
        and edge.source_id == "jobs:Web"
        and edge.target_id == method.id
        for edge in graph.edges
    )


@pytest.mark.parametrize("separate", [False, True])
@pytest.mark.parametrize("base", ["", " < ActiveJob::Base"])
def test_inspected_namespace_requires_active_job_ancestry(
    tmp_path: Path, separate: bool, base: str
) -> None:
    definition = f"module Mail\n  class ApplicationJob{base}\n  end\nend\n"
    if separate:
        (tmp_path / "mail.rb").write_text(definition)
        definition = "require_relative 'mail'\n"
    source = (
        definition
        + "class SendJob < Mail::ApplicationJob\n"
        + "  private def perform(id); end\nend\n"
    )
    engine = _engine(tmp_path, source)
    assert [row["node_id"] for row in engine.attack_surface()] == (
        ["jobs:SendJob.perform"] if base else []
    )


@pytest.mark.parametrize(
    ("parent", "definition"),
    [
        ("ApplicationJob", "class ApplicationJob; end"),
        ("Mail::ApplicationJob", "module Mail; end\nclass Mail::ApplicationJob; end"),
        ("Mail::ActiveJob::Base", "module Mail; module ActiveJob; end; end"),
        ("Missing::ApplicationJob", ""),
        ("First", "class First < Second; end\nclass Second < First; end"),
        ("First", "class First < ActiveJob::Base; end\nclass First < Other; end"),
    ],
)
def test_active_job_rejects_unrelated_or_ambiguous_bases(
    tmp_path: Path, parent: str, definition: str
) -> None:
    source = f"{definition}\nclass Other < {parent}\n  def perform(id); id; end\nend\n"
    assert _engine(tmp_path, source).attack_surface() == []


def test_nonpublic_job_rule_does_not_expose_other_callbacks(tmp_path: Path) -> None:
    source = """class Api < ActionController::Base
  private def index; end
  protected def perform(id); end
end
class Middleware
  protected def call(env); end
  private def perform; end
end
class Other < ActiveJob::Base
  protected def helper; end
  private def call(env); end
end
"""
    assert _engine(tmp_path, source).attack_surface() == []
