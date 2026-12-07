# Parser plugins

Trailmark uses its built-in parsers unless you explicitly select another
backend. Separately installed Python packages can implement compiler-backed
parsers for existing language keys and return ordinary `CodeGraph` objects.
Storage, queries, entrypoint detection, augmentation, snapshots, and diagrams
then use the same graph pipeline. This implements [issue #269](https://github.com/trailofbits/trailmark/issues/269).

The interface was added in Trailmark **v0.10.0**. It replaces parsers for
existing languages; it does not register new language keys or file extensions.

## Selecting a backend

Install the plugin in the **same Python environment** as Trailmark. Installing
a plugin does not activate it. For a checkout of the companion Clang package:

```bash
uv pip install -e . -e ../trailmark-plugin-clang
trailmark analyze ./project --language auto --parser c=clang --parser cpp=clang --summary
```

`--parser LANGUAGE=BACKEND` is repeatable. Each language gets one backend;
unselected languages keep their built-in parsers. `builtin` explicitly selects
the default. `--parser-options LANGUAGE=JSON` passes a JSON object to an
explicitly selected plugin:

```bash
trailmark analyze ./project --language cpp --parser cpp=clang \
  --parser-options 'cpp={"compile_commands":"build/compile_commands.json","arguments":["-std=c++20"]}'
```

Source-reading commands accept these options, including `diff`, `diagram`, and
the `constraints` subcommands. `diff` applies selections to source inputs;
historical snapshots retain their saved graphs without loading parsers.
Language detection still uses Trailmark's extension table. Selecting a parser
does not select its language: use `--language cpp`, `c,cpp`, or `auto` as needed.

The Python APIs accept the keyword-only `parsers` mapping:

```python
from trailmark import parse_directory, parse_file
from trailmark.plugins import ParserConfig
from trailmark.query.api import QueryEngine

parsers = {"cpp": ParserConfig("clang", {"arguments": ["-std=c++20"]})}
graph = parse_file("project/main.cpp", parsers=parsers)
graph = parse_directory("project", language="auto", parsers=parsers)
engine = QueryEngine.from_directory("project", language="auto", parsers={"cpp": "clang"})
# parse_roots(policy, language="auto", parsers=parsers) uses the same selection.
```

Missing plugins, duplicate entry-point names, incompatible API versions,
unsupported languages, and plugin failures raise `ValueError` (CLI exit 2).
Trailmark never silently falls back after you select a plugin. Unselected
plugins are neither discovered nor imported. Selections apply to one call;
they do not modify a global registry.

## Implementing a plugin

Publish an entry point in the `trailmark.parsers` group. Its name is the backend
name users select. It must export a `ParserPlugin` **object**, rather than a
factory or parser class:

```toml
[project.entry-points."trailmark.parsers"]
example = "your_package:plugin"
```

```python
from hashlib import sha256
from pathlib import Path

from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import CodeUnit, NodeKind, SourceLocation
from trailmark.plugins import ParseRequest, ParserPlugin

def extract(request: ParseRequest) -> CodeGraph:
    graph = CodeGraph(language=request.language, root_path=request.root_path)
    for source in request.files:
        data = Path(source.path).read_bytes()
        graph.source_digests[source.path] = sha256(data).hexdigest()
        lines = len(data.splitlines())
        graph.nodes[source.module_id] = CodeUnit(
            id=source.module_id,
            name=Path(source.path).name,
            kind=NodeKind.MODULE,
            location=SourceLocation(source.path, 1, max(1, lines)),
        )
        # Add the declarations and edges your backend extracts from this file.
    return graph

plugin = ParserPlugin(languages=("c", "cpp"), parse=extract, api_version=1)
```

This example retains modules and source fingerprints; it does not extract
functions or call-site evidence.

`PARSER_API_VERSION` is currently **1**. Incrementing this version denotes an
incompatible interface change. Pin the Trailmark package versions your plugin
tests; API compatibility does not promise support for private parser helpers.
Declare the literal API version your code implements; importing the current
version constant as your declaration would claim compatibility with future APIs.
Keep compiler bindings, tool discovery, compiler configuration, extraction,
and backend-specific tests in the plugin repository.

Trailmark calls the plugin once per selected language per source root, with a
`ParseRequest` containing:

| Field | Contract |
| --- | --- |
| `language` | One existing public language key, such as `c` or `cpp`. |
| `root_path` | Absolute lexical source root, or the parent for a single-file parse. |
| `files` | Tuple of `ParserSource(path, module_id)` values selected for this language. May be empty. |
| `options` | A separate copy of the options from `ParserConfig`; the plugin validates their meaning. |
| `single_file` | Whether the request came from `parse_file()`. |

Selection happens before extraction. The request already reflects source
policy exclusions, named roots, canonical-file deduplication, and shared-header
ownership. Use the supplied module IDs: Trailmark plans collision-safe IDs
across all selected languages before invoking any parser. Multiple source roots
receive their `root_name::` prefixes after extraction. A plugin must not walk
the directory again to enlarge the selected file set.

A compiler may read included files to understand a translation unit. Those
files are context unless they appear in `request.files`; do not emit source
nodes for them. Trailmark rejects source nodes outside the selected files.
This validation enforces graph scope, not a sandbox: installed plugins execute
as ordinary Python code with the process's permissions.

## Graph contract

Return a mutable `trailmark.models.graph.CodeGraph`. Use the public model
classes, node kinds, edge confidence, and source-location conventions described
in the [graph model](graph-model.md). Emit module nodes for selected files,
including declaration-free files. Use the supplied path spelling in source
locations, one-based lines, and zero-based columns. Node dictionary keys must
match node IDs. Keep overloads and file-local declarations distinct, and
represent uncertainty rather than inventing exact call targets.

Trailmark sets the graph language, root, and inspected-file counts from the
request. Plugins must process every supplied file or retain a `ParseDiagnostic`
for an input they could not analyze. Counts describe selected inputs, not
complete extraction. Put syntax, configuration, and explicitly unsupported
construct diagnostics in `graph.parse_diagnostics`; `strict=True` rejects
them through the normal public API. Raise an exception when the backend cannot
run at all. Do not convert initialization failures into a successful empty graph.

For source-verified snapshots, populate `graph.source_digests` with SHA-256
digests of the exact bytes the backend parsed, keyed by the supplied source paths.
Capture these bytes during extraction rather than rereading files during export.
Snapshots without those digests still reload normally, but
`QueryEngine.from_snapshot(..., verify_sources=True)` rejects unfingerprinted
source nodes. Digests cover selected inputs, not compiler configuration or
unselected include files.

To expose operand evidence, populate `graph.call_sites` with public `CallSite`
records. Populate `graph.parameter_bindings` with `ParameterBinding` records
only for signatures whose binding rules the backend supports. These models live
in `trailmark.models.constraints`; see [constraint evidence](graph-model.md#constraint-evidence-v0100).
Core does not infer these records from plugin call edges. Without call-site
records, caller inventories retain the edges with missing site fields, constraint
summaries retain evidence gaps, and diffs cannot compare the omitted operands.

Leave unresolved calls as call edges with absent targets, or use explicit proxy
nodes. Trailmark materializes absent call targets as proxies after merging.
For compiler results that must not undergo heuristic cross-file lookup, set
`("binding_blocked", True)` on unresolved call edges. Type linking and repository
links still run through the standard pipeline. Compiler-specific inter-file
resolution belongs in the plugin; the plugin API does not require tree-sitter
or access to private `graph._parse_state` fields.

Trailmark adds `parser_backend` and `parser_language` attributes to plugin source
nodes. They survive JSON and snapshot export. Built-in exception capability
profiles do not establish plugin capabilities: languages with plugin source
nodes report **unverified** exception support, including when merged with a
built-in parse of that language. A plugin must document its extraction limits
and retain evidence gaps even when its compiler accepts the input.
Built-in constraint capability profiles likewise do not certify plugin output.

Run plugin integration tests through the installed entry point as well as the
extractor. Check source exclusions, shared headers, stable identities, unresolved
calls, strict diagnostics, mixed-language merging, and snapshot round trips.
Core's plugin tests use small test backends and require no compiler dependency.
