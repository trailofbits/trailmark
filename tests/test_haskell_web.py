"""Test the binding that owns a Servant server or Yesod route."""

from pathlib import Path

import pytest

from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _check(tmp_path: Path, source: str, names: set[str], description: str) -> None:
    (tmp_path / "Web.hs").write_text(source)
    engine = QueryEngine.from_directory(str(tmp_path), language="haskell")
    assert not engine.parse_diagnostics()
    assert sorted(engine.attack_surface(), key=lambda item: item["node_id"]) == [
        {
            "node_id": f"Web:{name}",
            "description": description,
            "kind": "api",
            "asset_value": "high",
            "trust_level": "untrusted_external",
        }
        for name in sorted(names)
    ]
    sites = engine.entrypoint_evidence()
    assert len(sites) == len(names)
    for site in sites:
        assert site["binding"] == "resolved" and site["reported"]
        assert site["unresolved"] == ["runtime_activation"]
        line = source.splitlines()[site["location"]["start_line"] - 1]
        assert site["node_id"] == "Web:" + line.split()[0]
    assert not engine.entrypoint_candidates()


@pytest.mark.parametrize(
    ("imports", "result"),
    [
        ("import Servant (Server)", "Server Api"),
        ("import Servant (Server)", "(Server Api)"),
        ("import Servant (Server)", "(Server) Api"),
        ("import Servant (Server)", "Server (Api (Int -> String))"),
        ("import Servant (ServerT)", "(ServerT Api IO)"),
        ("import Servant (HasServer(..))", "ServerT Api IO"),
        ("import Servant (HasServer(ServerT))", "ServerT Api IO"),
        ("import qualified Servant as S", "S.Server Api"),
        ("import Servant as Http (Server)", "Http.Server Api"),
        ("import Servant as Http (Server)", "Server Api"),
        ("import Servant.Server qualified as App", "App.Server Api"),
        ("import qualified Servant.Server as Server", "Server.ServerT Api IO"),
        ("import qualified Servant.Server", "Servant.Server.Server Api"),
        ("import Servant hiding (Server)", "ServerT Api IO"),
    ],
)
def test_servant_result_binding(tmp_path: Path, imports: str, result: str) -> None:
    source = f"""module Web where
{imports}
a, b :: forall x. Eq x => x -> {result}
a _ = undefined
b _ = undefined
nested :: Maybe ({result})
nested = Nothing
input :: ({result}) -> Bool
input _ = True
"""
    _check(tmp_path, source, {"a", "b"}, "Servant server declaration")


@pytest.mark.parametrize(
    ("imports", "local", "result"),
    [
        ("import Servant hiding (Server)", "type Server a = Int", "Server Api"),
        ("import qualified Servant", "type Server a = Int", "Server Api"),
        ("import Servant (Proxy)", "data Server a = Local", "Server Api"),
        ("import Servant.API", "newtype Server a = L a", "Server Api"),
        ("import Servant", "type Server a = Int", "Server Api"),
        ("import Servant hiding (HasServer(..))", "", "ServerT Api IO"),
        ("import Servant (Server)", "", "ServerT Api IO"),
        ("import Servant as Http", "", "Servant.Server Api"),
        ("import Servant", "", "Other.Server Api"),
        ("import Servant", "", "ServerError"),
        ("import Servant", "", "ServerT Api"),
        ("import Servant", "", "Server"),
    ],
)
def test_servant_lookalikes(tmp_path: Path, imports: str, local: str, result: str) -> None:
    source = f"module Web where\n{imports}\n{local}\nserver :: {result}\nserver = undefined\n"
    _check(tmp_path, source, set(), "")


def test_server_binding_is_file_local(tmp_path: Path) -> None:
    (tmp_path / "Other.hs").write_text(
        "module Other where\nimport qualified Servant as App\n"
        "serve :: App.Server Api\nserve = undefined\n"
    )
    (tmp_path / "Web.hs").write_text(
        "module Web where\nimport qualified Local as App\nimport Servant\n"
        "serve :: App.Server Api\nserve = undefined\n"
    )
    engine = QueryEngine.from_directory(str(tmp_path), language="haskell")
    assert [row["node_id"] for row in engine.attack_surface()] == ["Other:serve"]


_YESOD = """module Web where
{imports}
data Site = Site
{table}
getHealth = undefined
handleAlsoR = undefined
postUsersR = undefined
getUsersR = undefined
getGhostR = undefined
getAlsoR = undefined
"""


@pytest.mark.parametrize(
    ("imports", "prefix"),
    [
        ("import Yesod.Core", ""),
        ("import Yesod (mkYesod, parseRoutes)", ""),
        ("import qualified Yesod.Core as Y", "Y."),
    ],
)
@pytest.mark.parametrize("method", ["GET", "POST", "GET POST"])
def test_yesod_route_table(tmp_path: Path, imports: str, prefix: str, method: str) -> None:
    table = f"""{prefix}mkYesod "Site" [{prefix}parseRoutes|
-- /ghost GhostR GET
/ok UsersR {method}
/also AlsoR
/health/#Int Health GET -- a name without the R suffix
|]"""
    _check(
        tmp_path,
        _YESOD.format(imports=imports, table=table),
        {"getHealth", "handleAlsoR"} | {m.lower() + "UsersR" for m in method.split()},
        "Yesod route handler",
    )


@pytest.mark.parametrize(
    ("imports", "table"),
    [
        ("import Yesod", 'mkYesod "Site" $(parseRoutesFile "routes")'),
        ("import Yesod", 'mkYesod "Site" [parseRoutes|/admin AdminR:\n /ok UsersR GET\n|]'),
        ("import Yesod", 'mkYesod "Site" [parseRoutes|/blog BlogR Blog getBlog|]'),
        ("import Yesod", 'mkYesod "Site" [parseRoutes|/orphan|]'),
        ("import Yesod", "other [parseRoutes|/ok UsersR GET|]"),
        ("import Yesod", 'mkYesod "Site" [parseRoutes|/ok UsersR GET|]\nmkYesod "More" routes'),
        ("import Yesod", 'mkYesod "Site" [other|/ok UsersR GET|]'),
        ("import Yesod", 'other "Site" [parseRoutes|/ok UsersR GET|]'),
        ("import Yesod hiding (mkYesod)", 'mkYesod "Site" [parseRoutes|/ok UsersR GET|]'),
        ("import Yesod (mkYesod)", 'mkYesod "Site" [parseRoutes|/ok UsersR GET|]'),
        ("import Yesod", 'parseRoutes = stub\nmkYesod "Site" [parseRoutes|/ok UsersR GET|]'),
    ],
)
def test_yesod_preserves_convention_when_the_table_is_unknown(
    tmp_path: Path, imports: str, table: str
) -> None:
    _check(
        tmp_path,
        _YESOD.format(imports=imports, table=table),
        {"getAlsoR", "getGhostR", "getUsersR", "postUsersR"},
        "Yesod route handler",
    )
