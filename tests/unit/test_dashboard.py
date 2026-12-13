"""Tableau de bord : page, en-têtes de sécurité, API de lecture, garde-fous, paquet."""

import io
import re
import tomllib
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from hatchling.builders.wheel import WheelBuilder

from k3s_ai_ops import dashboard
from k3s_ai_ops.config import Settings
from k3s_ai_ops.ops import Ops
from k3s_ai_ops.registry import ALLOWLIST, Level
from k3s_ai_ops.server import OPEN_PATHS, build_http_app

ROOT = Path(__file__).parents[2]
WEB = ROOT / "src/k3s_ai_ops/web"
TOKEN = "jeton-de-test-factice"  # noqa: S105
BEARER = {"authorization": f"Bearer {TOKEN}"}
API = [
    "/ui/api/guardrails",
    "/ui/api/namespaces",
    "/ui/api/nodes",
    "/ui/api/namespaces/demo/diagnostic",
    "/ui/api/namespaces/demo/security",
    "/ui/api/namespaces/demo/resources",
    "/ui/api/audit",
]
PAGES = ["/", "/ui/static/app.css", "/ui/static/app.js", "/ui/static/favicon.svg"]
# Seule adresse tolérée dans les fichiers servis : l'espace de noms XML du SVG, que le
# navigateur ne télécharge pas.
SVG_NAMESPACE = "http://www.w3.org/2000/svg"


def make(kube, **overrides) -> Ops:
    defaults = {"kube_mode": "fake", "cache_ttl_seconds": 0, "rate_limit_per_minute": 0}
    return Ops(Settings(**(defaults | overrides)), kube, audit_stream=io.StringIO())


def http(ops: Ops) -> TestClient:
    return TestClient(build_http_app(ops, ops.settings), base_url="http://localhost:8080")


def api_routes(ops: Ops) -> dict[str, set[str]]:
    """Routes de l'appli sous /ui/api, avec leurs méthodes, lues dans son schéma."""
    paths = build_http_app(ops, ops.settings).openapi()["paths"]
    return {path: set(verbs) for path, verbs in paths.items() if path.startswith("/ui/api")}


# --- la page et ses en-têtes -------------------------------------------------------------


def test_root_serves_the_page_with_security_headers(kube):
    with http(make(kube)) as client:
        page = client.get("/")
    assert page.status_code == 200
    assert page.headers["content-type"] == "text/html; charset=utf-8"
    assert "Garde-fous actifs" in page.text and 'lang="fr"' in page.text
    csp = page.headers["content-security-policy"]
    assert csp.startswith("default-src 'self'")
    assert "unsafe" not in csp and "*" not in csp and "http" not in csp
    assert page.headers["x-content-type-options"] == "nosniff"
    assert page.headers["referrer-policy"] == "no-referrer"
    assert page.headers["x-frame-options"] == "DENY"


@pytest.mark.parametrize("path", [*PAGES, *API, "/ui/api/inconnu", "/ui/static/inconnu.js"])
def test_every_dashboard_answer_carries_the_security_headers(kube, path):
    with http(make(kube)) as client:
        answer = client.get(path)
    for name, value in dashboard.SECURITY_HEADERS.items():
        assert answer.headers[name] == value, (path, name)


def test_page_has_no_inline_script_nor_style():
    page = (WEB / "index.html").read_text(encoding="utf-8")
    assert not re.search(r"<script(?![^>]*\bsrc=)", page)  # tout script vient d'un fichier
    assert "<style" not in page and not re.search(r"\sstyle\s*=", page)
    assert not re.search(r"\son[a-z]+\s*=", page)  # aucun gestionnaire d'événement en ligne
    script = (WEB / "app.js").read_text(encoding="utf-8")
    assert "innerHTML" not in script and "eval(" not in script and "document.write" not in script


def test_assets_reference_no_external_url():
    assert sorted(p.name for p in WEB.iterdir()) == sorted(dashboard.ASSETS)
    for name in dashboard.ASSETS:
        text = (WEB / name).read_text(encoding="utf-8").replace(SVG_NAMESPACE, "")
        assert not re.search(r"(?:https?:|wss?:|ftp:)?//[\w.-]+\.\w", text, re.I), name
        assert "@import" not in text and "url(" not in text, name


def test_static_route_serves_only_the_known_files(kube):
    with http(make(kube)) as client:
        assert client.get("/ui/static/app.js").headers["content-type"].startswith("text/javascript")
        assert client.get("/ui/static/app.css").headers["content-type"].startswith("text/css")
        for name in ("index.html", "inconnu.js", "..%2Fserver.py", "%2e%2e/server.py"):
            assert client.get(f"/ui/static/{name}").status_code == 404, name


def test_dashboard_refuses_an_unknown_host(kube):
    ops = make(kube, allowed_hosts="ops.example.invalid")
    with http(ops) as client:
        assert client.get("/", headers={"host": "ops.example.invalid"}).status_code == 200
        for path in ("/", "/ui/api/nodes"):
            assert client.get(path, headers={"host": "autre.example.invalid"}).status_code == 421
    assert ops.audit.read() == []


# --- identité : comme /mcp ---------------------------------------------------------------


@pytest.mark.parametrize("authorization", [None, "Bearer faux-jeton", f"Basic {TOKEN}"])
def test_dashboard_is_refused_without_the_token_when_one_is_required(kube, authorization):
    headers = {} if authorization is None else {"authorization": authorization}
    ops = make(kube, mcp_auth_token=TOKEN)
    with http(ops) as client:
        for path in [*PAGES, *API]:
            refused = client.get(path, headers=headers)
            assert refused.status_code == 401, path
            assert TOKEN not in refused.text and "Garde-fous" not in refused.text
        for path in OPEN_PATHS:  # les sondes restent ouvertes
            assert client.get(path).status_code == 200
    assert ops.audit.read() == []  # aucun outil n'a été appelé


def test_dashboard_answers_with_the_right_token(kube):
    with http(make(kube, mcp_auth_token=TOKEN)) as client:
        for path in [*PAGES, *API]:
            assert client.get(path, headers=BEARER).status_code == 200, path


def test_dashboard_paths_are_not_open_paths():
    assert frozenset({"/healthz", "/readyz"}) == OPEN_PATHS
    assert not any(dashboard.concerns(path) for path in OPEN_PATHS)


def test_actor_of_the_dashboard_comes_from_the_trusted_header(kube):
    ops = make(kube, trusted_user_header="X-Auth-Request-Email")
    with http(ops) as client:
        who = {"x-auth-request-email": "alice@example.invalid"}
        shown = client.get("/ui/api/guardrails", headers=who).json()
        client.get("/ui/api/nodes", headers=who)
        client.get("/ui/api/nodes")
    assert shown["actor"] == "alice@example.invalid"
    assert shown["trusted_user_header"] == "X-Auth-Request-Email"
    actors = [e["actor"] for e in ops.audit.read()]
    assert actors == ["alice@example.invalid", "alice@example.invalid", "inconnu"]


# --- l'API passe par les garde-fous ------------------------------------------------------


def test_every_api_call_leaves_one_audit_line(kube):
    ops = make(kube)
    with http(ops) as client:
        for count, path in enumerate(API, start=1):
            assert client.get(path).status_code == 200, path
            assert len(ops.audit.read()) == count, path
    assert [(e["tool"], e["level"], e["outcome"]) for e in ops.audit.read()] == [
        (dashboard.AUDIT_NAME, "lecture", "ok"),
        ("list_namespaces", "lecture", "ok"),
        ("list_nodes", "lecture", "ok"),
        ("diagnose_namespace", "lecture", "ok"),
        ("audit_security", "lecture", "ok"),
        ("recommend_resources", "lecture", "ok"),
        ("read_audit_log", "lecture", "ok"),
    ]


@pytest.mark.parametrize("view", ["diagnostic", "security", "resources"])
def test_denied_namespace_is_refused_and_audited(kube, view):
    ops = make(kube, deny_namespaces="kube-system")
    with http(ops) as client:
        refused = client.get(f"/ui/api/namespaces/kube-system/{view}")
    assert refused.status_code == 403
    assert refused.json()["error"] == "namespace_refuse"
    assert [(e["outcome"], e["error"]) for e in ops.audit.read()] == [
        ("refuse", "namespace_refuse")
    ]


def test_namespace_outside_the_read_list_is_refused(kube):
    with http(make(kube, read_namespaces="demo")) as client:
        assert client.get("/ui/api/namespaces/default/diagnostic").status_code == 403
        assert client.get("/ui/api/namespaces/demo/diagnostic").status_code == 200


def test_namespace_list_holds_only_the_readable_ones(kube):
    with http(make(kube, deny_namespaces="kube-system")) as client:
        assert client.get("/ui/api/namespaces").json() == {"namespaces": ["default", "demo"]}
    with http(make(kube, read_namespaces="demo,kube-system", deny_namespaces="kube-system")) as c:
        assert c.get("/ui/api/namespaces").json() == {"namespaces": ["demo"]}


def test_api_is_rate_limited_like_the_tools(kube):
    ops = make(kube, rate_limit_per_minute=3)
    with http(ops) as client:
        assert client.get("/ui/api/nodes").status_code == 200
        limited = client.get("/ui/api/nodes")
    assert limited.status_code == 429 and limited.json()["error"] == "debit_depasse"
    assert [e["outcome"] for e in ops.audit.read()] == ["ok", "refuse"]


def test_api_reads_go_through_the_short_cache(kube):
    calls = []
    inner = kube.list_nodes
    kube.list_nodes = lambda: calls.append(1) or inner()
    with http(make(kube, cache_ttl_seconds=60)) as client:
        for _ in range(3):
            assert client.get("/ui/api/nodes").status_code == 200
    assert len(calls) == 1


def test_api_answers_are_bounded_and_say_so(kube):
    with http(make(kube, max_items=1)) as client:
        nodes = client.get("/ui/api/nodes").json()
    assert len(nodes["nodes"]) == 1 and nodes["truncated"] is True


def test_diagnostic_shows_the_findings_of_the_detectors(kube):
    with http(make(kube)) as client:
        report = client.get("/ui/api/namespaces/demo/diagnostic").json()
    codes = {f["code"] for f in report["findings"]}
    assert {"CRASH_LOOP", "OOM_KILLED", "PENDING_UNSCHEDULABLE", "NODE_PRESSURE"} <= codes
    assert all(f["message"] and f["suggestion"] for f in report["findings"])
    assert report["healthy"] is False


# --- ni écriture, ni log, ni Secret ------------------------------------------------------


def test_no_write_route_under_the_api_even_with_write_tools_exposed(kube):
    ops = make(kube, write_namespaces="demo", expose_write_tools="always")
    assert ops.settings.write_tools_exposed
    routes = api_routes(ops)
    assert set(routes) == set(dashboard.API_TOOLS)
    assert all(verbs == {"get"} for verbs in routes.values()), routes
    for tool in dashboard.API_TOOLS.values():
        assert tool is None or ALLOWLIST[tool] is Level.READ
    with http(ops) as client:
        for method in ("post", "put", "patch", "delete"):
            for path in [*API, "/ui/api/scale_workload", "/ui/api/confirm_action"]:
                answer = getattr(client, method)(path)
                assert answer.status_code in (404, 405), (method, path)
        for name, level in ALLOWLIST.items():
            if level is not Level.READ:
                assert client.get(f"/ui/api/{name}").status_code == 404, name
    assert kube.writes == []
    assert all(e["level"] == "lecture" for e in ops.audit.read())


def test_a_route_to_a_write_tool_does_not_start(kube, monkeypatch):
    monkeypatch.setitem(dashboard.API_TOOLS, "/ui/api/scale", "scale_workload")
    ops = make(kube)
    with pytest.raises(Exception, match="scale_workload"):
        build_http_app(ops, ops.settings)


def test_dashboard_never_reads_nor_returns_logs(kube):
    read = []
    inner = kube.get_logs
    kube.get_logs = lambda *args, **kwargs: read.append(args) or inner(*args, **kwargs)
    ops = make(kube, log_namespaces="demo")  # logs ouverts par MCP
    assert ops.diagnose_namespace("demo")["logs"] and read  # le témoin : MCP les lit
    read.clear()
    with http(ops) as client:
        report = client.get("/ui/api/namespaces/demo/diagnostic")
        for path in API:
            client.get(path)
        assert client.get("/ui/api/namespaces/demo/logs").status_code == 404
    assert read == []
    assert "logs" not in report.json() and "logs_note" not in report.json()
    assert "get_logs" not in dashboard.API_TOOLS.values()
    assert "get_logs" not in {e["tool"] for e in ops.audit.read()[1:]}


def test_gateway_behind_the_dashboard_cannot_read_secrets(kube):
    ops = make(kube)
    assert not any("secret" in name.lower() for name in dir(ops.gw) if not name.startswith("_"))
    assert not any("secret" in path for path in dashboard.API_TOOLS)


# --- l'encart « Garde-fous actifs » lit la configuration ---------------------------------


def test_guardrails_reflect_a_read_only_configuration(kube):
    ops = make(kube, deny_namespaces="kube-system", rate_limit_per_minute=60, dry_run=True)
    with http(ops) as client:
        shown = client.get("/ui/api/guardrails").json()
    assert shown["read_only"] is True and shown["write_tools_exposed"] is False
    assert shown["write_namespaces"] == [] and shown["log_namespaces"] == []
    assert shown["deny_namespaces"] == ["kube-system"] and shown["read_namespaces"] == []
    assert shown["dry_run"] is True and shown["rate_limit_per_minute"] == 60
    assert shown["token_required"] is False and shown["trusted_user_header"] is None
    assert shown["dashboard"] == {"writes": False, "logs": False}


def test_guardrails_reflect_an_open_configuration_without_leaking_the_token(kube):
    ops = make(
        kube,
        write_namespaces="demo",
        log_namespaces="demo,kube-system",
        read_namespaces="demo,default",
        deny_namespaces="kube-system",
        mcp_auth_token=TOKEN,
        max_items=7,
    )
    with http(ops) as client:
        answer = client.get("/ui/api/guardrails", headers=BEARER)
    shown = answer.json()
    assert shown["read_only"] is False and shown["write_tools_exposed"] is True
    assert shown["write_namespaces"] == ["demo"] and shown["log_namespaces"] == ["demo"]
    assert shown["read_namespaces"] == ["default", "demo"]
    assert shown["dry_run"] is False and shown["max_items"] == 7
    assert shown["token_required"] is True and TOKEN not in answer.text
    assert shown["dashboard"] == {"writes": False, "logs": False}  # quoi qu'il arrive


# --- les fichiers de la page sont dans le paquet et dans l'image -------------------------


def test_assets_are_inside_the_built_wheel(tmp_path):
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"] == ["src/k3s_ai_ops"]
    wheel = next(WheelBuilder(str(ROOT)).build(directory=str(tmp_path)))
    with zipfile.ZipFile(wheel) as archive:
        names = set(archive.namelist())
        for name in dashboard.ASSETS:
            assert f"k3s_ai_ops/web/{name}" in names, name
            assert archive.read(f"k3s_ai_ops/web/{name}") == (WEB / name).read_bytes()
    assert "k3s_ai_ops/dashboard.py" in names


def test_image_installs_the_package_with_its_assets():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    # L'image installe le paquet construit (pas un lien vers les sources) depuis src/.
    assert "COPY src ./src" in dockerfile
    assert "uv sync --frozen --no-dev --no-editable" in dockerfile
    ignored = (ROOT / ".dockerignore").read_text(encoding="utf-8").split()
    assert not any(re.search(r"^src|web|\.(html|css|js|svg)$", line) for line in ignored)
