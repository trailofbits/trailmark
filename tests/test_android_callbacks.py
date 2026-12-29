"""Check the component, parameter types and source site of Android callbacks."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from trailmark.analysis.entrypoint_candidates import discover_entrypoint_candidates
from trailmark.analysis.entrypoints import detect_entrypoints
from trailmark.models.nodes import NodeKind
from trailmark.parse import parse_directory
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _check(tmp_path: Path, ext: str, source: str, *expected: tuple[str, int]) -> None:
    path = tmp_path / f"Routes.{ext}"
    path.write_text(source + "\n")
    graph = parse_directory(str(tmp_path), language="auto")
    assert sorted(
        n.name
        for n in graph.nodes.values()
        if n.kind == NodeKind.METHOD and n.name.startswith("on")
    ) == sorted(re.findall(r"\b(on[A-Z]\w*)\(", source))
    graph.entrypoints.update(detect_entrypoints(graph, str(tmp_path)))
    discover_entrypoint_candidates(graph)
    query = QueryEngine.from_graph(graph)
    assert not query.parse_diagnostics()
    ids = {f"Routes:{owner}": line for owner, line in expected}
    assert {
        row["node_id"]: (
            row["kind"],
            row["trust_level"],
            row["asset_value"],
            row["description"],
        )
        for row in query.attack_surface()
    } == dict.fromkeys(
        ids, ("api", "untrusted_external", "high", "Android component lifecycle method")
    )
    assert sorted(
        (fact["node_id"], fact["location"]["start_line"])
        for fact in query.entrypoint_evidence()
        if fact["reported"]
    ) == sorted(ids.items())


@pytest.mark.parametrize("qualified", [True, False])
@pytest.mark.parametrize(
    ("base", "signature"),
    [
        ("Activity", "void onResume()"),
        ("Activity", "void onStart()"),
        ("Activity", "void onCreate(Bundle state)"),
        ("Activity", "void onCreate(Bundle state, PersistableBundle persistent)"),
        ("Activity", "void onActivityResult(int request, int code, Intent data)"),
        (
            "Activity",
            "void onActivityResult(int request, int code, Intent data, ComponentCaller c)",
        ),
        ("Activity", "void onNewIntent(Intent i)"),
        ("Activity", "void onNewIntent(Intent i, ComponentCaller c)"),
        ("Service", "void onCreate()"),
        ("Service", "void onStart(Intent i, int id)"),
        ("Service", "int onStartCommand(Intent i, int flags, int id)"),
        ("Service", "IBinder onBind(Intent i)"),
        ("IntentService", "void onHandleIntent(Intent i)"),
        ("IntentService", "IBinder onBind(Intent i)"),
        ("JobService", "boolean onStartJob(JobParameters job)"),
        ("JobService", "boolean onStopJob(JobParameters job)"),
        ("BroadcastReceiver", "void onReceive(Context c, Intent i)"),
        ("Application", "void onCreate()"),
        ("ContentProvider", "boolean onCreate()"),
    ],
)
def test_java_platform_callbacks(
    tmp_path: Path, base: str, signature: str, qualified: bool
) -> None:
    module = {
        "BroadcastReceiver": "android.content",
        "ContentProvider": "android.content",
        "JobService": "android.app.job",
    }.get(base, "android.app")
    parent = f"{module}.{base}" if qualified else base
    header = "// qualified" if qualified else f"import {module}.{base};"
    ctor = 'Page() { super("name"); }' if base == "IntentService" else ""
    prefix = f"{header}\nabstract class Page extends {parent} {{ {ctor}\n"
    body = "{ throw new IllegalStateException(); }"
    method = signature.split("(")[0].split()[1]
    _check(tmp_path, "java", f"{prefix} public {signature} {body}\n}}", (f"Page.{method}", 3))
    extra = "long value)" if "()" in signature else ", long value)"
    _check(tmp_path, "java", f"{prefix} public {signature[:-1]}{extra} {body}\n}}")


@pytest.mark.parametrize(
    ("base", "signature"),
    [
        ("android.app.Activity", "public void onReceive(Context c, Intent i)"),
        ("android.app.Activity", "public void onActivityResult(Intent i, int req, int code)"),
        ("android.app.Activity", "public void onCreate()"),
        ("android.app.Activity", "public void onCreate(Bundle... state)"),
        ("android.app.Activity", "public void onCreate(Bundle[] state)"),
        ("android.app.Activity", "public void onNewIntent(other.Intent i)"),
        ("android.app.Activity", "public static void onResume()"),
        ("android.app.Activity", "private void onResume()"),
        ("android.app.Activity", "void onResume()"),
        ("android.app.Activity", "protected void onNewIntent(Intent i, ComponentCaller c)"),
        ("android.app.Service", "public void onResume()"),
        ("android.app.Service", "public void onHandleIntent(Intent i)"),
        ("android.app.Service", "protected void onCreate()"),
        ("android.app.job.JobService", "public IBinder onBind(Intent i)"),
        ("android.app.Application", "public void onCreate(Bundle b)"),
        ("vendor.Activity", "public void onResume()"),
    ],
)
def test_java_lookalikes_do_not_override_a_callback(
    tmp_path: Path, base: str, signature: str
) -> None:
    source = f"class DetailActivity extends {base} {{\n  {signature} {{ throw new Error(); }}\n}}"
    _check(tmp_path, "java", source)


@pytest.mark.parametrize("namespace", ["android.app", "third.party"])
def test_android_import_precedes_the_owner_suffix(tmp_path: Path, namespace: str) -> None:
    source = f"""import {namespace}.Activity;
class DetailActivity extends Activity {{
    protected void onResume() {{}}
}}"""
    expected = [("DetailActivity.onResume", 3)] if namespace == "android.app" else []
    _check(tmp_path, "java", source, *expected)


def test_java_parameter_import_cannot_redirect_a_qualified_name(tmp_path: Path) -> None:
    _check(
        tmp_path,
        "java",
        """import client.Intent;
class Local extends android.app.Activity {
    protected void onNewIntent(Intent i) {}
}
class SystemScreen extends android.app.Activity {
    protected void onNewIntent(android.content.Intent i) {}
}""",
        ("SystemScreen.onNewIntent", 6),
    )


@pytest.mark.parametrize(
    "base",
    [
        "android.app.Activity",
        "androidx.activity.ComponentActivity",
        "androidx.appcompat.app.AppCompatActivity",
        "androidx.fragment.app.FragmentActivity",
    ],
)
def test_kotlin_import_aliases_and_api_35_overloads(tmp_path: Path, base: str) -> None:
    source = f"""import {base} as Parent
import android.content.Intent as Message
import android.app.ComponentCaller as Caller
import android.os.Bundle as State
class Detail : Parent() {{
    override fun onCreate(saved: State?) {{}}
    override fun onActivityResult(code: Int, status: Int, data: Message?, c: Caller) {{}}
    override fun onNewIntent(msg: Message, c: Caller) {{}}
    fun onStart(code: Int) {{}}
}}"""
    _check(
        tmp_path,
        "kt",
        source,
        ("Detail.onCreate", 6),
        ("Detail.onActivityResult", 7),
        ("Detail.onNewIntent", 8),
    )
    _check(
        tmp_path,
        "kt",
        source.replace("android.content.Intent", "other.Intent"),
        ("Detail.onCreate", 6),
    )
    _check(tmp_path, "kt", source.replace(base, "other.Activity"))


def test_kotlin_jobs_are_distinct_from_an_ordinary_service(tmp_path: Path) -> None:
    source = """import android.app.job.JobParameters as Task
class Queue : android.app.job.JobService() {
    override fun onStartJob(job: Task): Boolean = false
    override fun onStopJob(job: Task): Boolean = false
}"""
    _check(tmp_path, "kt", source, ("Queue.onStartJob", 3), ("Queue.onStopJob", 4))
    _check(tmp_path, "kt", source.replace("android.app.job.JobService", "android.app.Service"))


@pytest.mark.parametrize(
    "method",
    [
        "fun onActivityResult(x: Int?, y: Int, i: Intent) {}",
        "fun onStartCommand(i: Intent, a: Int, b: Int): Int = 0",
        "fun String.onResume() {}",
        "suspend fun onResume() {}",
        "private fun onStart() {}",
        "fun onCreate(vararg state: Bundle) {}",
    ],
)
def test_kotlin_unrelated_method_shapes(tmp_path: Path, method: str) -> None:
    _check(tmp_path, "kt", f"class Detail : Activity() {{\n    {method}\n}}")


def test_unresolved_activity_name_remains_a_convention(tmp_path: Path) -> None:
    _check(
        tmp_path,
        "kt",
        """class HomeActivity {
    fun onCreate(state: Bundle?) {}
    fun onStartJob(job: JobParameters) {}
}""",
        ("HomeActivity.onCreate", 2),
    )


@pytest.mark.parametrize(
    ("ext", "source"),
    [
        (
            "java",
            """class Activity {}
class DetailActivity extends Activity {
    public void onResume() {}
}
class Real extends android.app.Activity {
    public void onResume() {}
}""",
        ),
        (
            "kt",
            """open class Activity
class DetailActivity : Activity() {
    fun onResume() {}
}
class Real : android.app.Activity() {
    override fun onResume() {}
}""",
        ),
    ],
)
def test_same_file_component_collision(tmp_path: Path, ext: str, source: str) -> None:
    _check(tmp_path, ext, source, ("Real.onResume", 6))


def test_kotlin_parameter_name_is_not_platform_evidence(tmp_path: Path) -> None:
    _check(
        tmp_path,
        "kt",
        """import android.content.*
class Intent
class Local : BroadcastReceiver() {
    fun onReceive(c: Context, i: Intent) {}
}
class Platform : BroadcastReceiver() {
    override fun onReceive(c: Context, i: android.content.Intent) {}
}""",
        ("Platform.onReceive", 7),
    )
