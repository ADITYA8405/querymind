"""The browser interface (/ui, /login and /static): served safely,
same-origin only, and unable to bypass sign-in or the approval workflow.

No database or Gemini access: these routes only serve files. Being signed in
is simulated for /ui (ui_auth_service is overridden); real sign-in is tested
in test_auth.py and test_app_role.py.
"""

import hashlib
import os
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest
from app.api.routes import ui as ui_routes
from app.api.routes.ui import CONTENT_SECURITY_POLICY, STATIC_DIR
from app.core import config
from app.main import app
from tests.conftest import browser_client, missing_service

ROOT = Path(__file__).resolve().parents[1]
JS_DIR = STATIC_DIR / "js"
BOOTSTRAP_CSS = STATIC_DIR / "vendor" / "bootstrap-5.3.9" / "bootstrap.min.css"
# dist/css/bootstrap.min.css from the npm release bootstrap@5.3.9, whose
# tarball matched the registry's published sha512 integrity when vendored.
BOOTSTRAP_CSS_SHA256 = "9caac977a0af0c2229abd397eee3345899c4020da2a1a0b711c1cc543fe3719d"


# Captured at import, before fixtures blank anything. Values are never printed:
# failures report only the setting's name.
_REAL_SECRETS = {
    name: value
    for name, value in {
        "QUERY_APPROVAL_SECRET": config.QUERY_APPROVAL_SECRET,
        "GEMINI_API_KEY": config.GEMINI_API_KEY,
        **{name: os.getenv(name) for name in ("DB_PASSWORD", "APP_DB_PASSWORD", "OWNER_DB_PASSWORD",
                                              "QUERY_DB_PASSWORD", "QUERYMIND_AUTH_SECRET")},
    }.items()
    if isinstance(value, str) and len(value) >= 6
}


class _SignedIn:
    """Stands in for a signed-in session on /ui without a database."""

    settings = None

    def resolve(self, token):
        return object()


@pytest.fixture
def client():
    from app.auth.web import get_auth_settings

    _SignedIn.settings = get_auth_settings()
    app.dependency_overrides[ui_routes.ui_auth_service] = _SignedIn
    with browser_client(app) as test_client:
        test_client.cookies.set(_SignedIn.settings.cookie_name, "x")
        yield test_client
    app.dependency_overrides.pop(ui_routes.ui_auth_service, None)


@pytest.fixture
def anonymous():
    with browser_client(app) as test_client:
        yield test_client


class _Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = []  # (tag, attrs)
        self.inline_script_text = []
        self._in_script = False

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))
        self._in_script = tag == "script"

    def handle_endtag(self, tag):
        if tag == "script":
            self._in_script = False

    def handle_data(self, data):
        if self._in_script and data.strip():
            self.inline_script_text.append(data)


def parse_page(html: str) -> _Page:
    page = _Page()
    page.feed(html)
    return page


def static_files():
    return sorted(p for p in STATIC_DIR.rglob("*") if p.is_file())


# ------------------------------------------------------------ serving


def test_ui_page_is_served_with_security_headers(client):
    response = client.get("/ui")

    assert response.status_code == 200
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    assert response.headers["content-security-policy"] == CONTENT_SECURITY_POLICY
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert "<title>QueryMind</title>" in response.text


def test_content_security_policy_allows_only_this_origin():
    directives = dict(d.split(" ", 1) for d in CONTENT_SECURITY_POLICY.split("; "))
    assert directives["default-src"] == "'none'"
    assert directives["script-src"] == "'self'"  # no inline scripts, no eval, no CDNs
    assert directives["style-src"] == "'self'"
    assert directives["connect-src"] == "'self'"
    assert directives["frame-ancestors"] == "'none'"
    assert directives["form-action"] == "'none'"
    assert "unsafe" not in CONTENT_SECURITY_POLICY
    assert "http" not in CONTENT_SECURITY_POLICY


def test_page_loads_only_local_assets_and_has_no_inline_code(client):
    page = parse_page(client.get("/ui").text)

    references = [attrs.get("src") or attrs.get("href") for tag, attrs in page.tags if tag in ("script", "link", "img")]
    assert references, "page references no assets"
    assert all(ref.startswith("/static/") for ref in references), references
    assert page.inline_script_text == []
    for tag, attrs in page.tags:
        assert "style" not in attrs, tag
        assert not [name for name in attrs if name.startswith("on")], tag
    scripts = [attrs for tag, attrs in page.tags if tag == "script"]
    assert scripts == [{"type": "module", "src": "/static/js/app.js"}]


class _Ancestry(HTMLParser):
    """Records the ancestors (tag, attrs) of every element that has an id."""

    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}

    def __init__(self):
        super().__init__()
        self.stack = []
        self.ancestors = {}  # id -> list of (tag, attrs), outermost first
        self.attrs = {}  # id -> attrs

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "id" in attrs:
            self.ancestors[attrs["id"]] = list(self.stack)
            self.attrs[attrs["id"]] = attrs
        if tag not in self.VOID:
            self.stack.append((tag, attrs))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break


def test_live_status_region_is_never_inside_the_busy_container(client):
    # Screen readers may hold back live-region updates inside aria-busy="true",
    # so "Generating..." and "Running..." must be outside the busy element.
    page = _Ancestry()
    page.feed(client.get("/ui").text)
    assert page.attrs["status-area"]["aria-live"] == "polite"
    assert not [a for _, a in page.ancestors["status-area"] + [(None, page.attrs["status-area"])] if "aria-busy" in a]
    busy = [i for i, a in page.attrs.items() if "aria-busy" in a]
    assert busy == ["workspace-content"]
    for content in ("proposal-placeholder", "clarification-card", "proposal-card", "results-card"):
        assert any(a.get("id") == "workspace-content" for _, a in page.ancestors[content]), content
    app_js = (JS_DIR / "app.js").read_text()
    assert '$("workspace-content")' in app_js and 'ui.workspaceContent.setAttribute("aria-busy"' in app_js


def test_sql_panel_is_a_region_named_by_its_visible_heading(client):
    page = _Ancestry()
    page.feed(client.get("/ui").text)
    regions = [a for _, a in page.ancestors["proposal-sql"] if a.get("role") == "region"]
    assert len(regions) == 1 and regions[0]["aria-labelledby"] == "sql-heading"
    assert "sql-heading" in page.attrs
    assert "aria-label" not in page.attrs["proposal-sql"]  # a <pre> cannot be named


@pytest.mark.parametrize(("path", "content_type"), [
    ("/static/js/app.js", "javascript"),
    ("/static/js/login.js", "javascript"),
    ("/static/js/api.js", "javascript"),
    ("/static/js/format.js", "javascript"),
    ("/static/js/history.js", "javascript"),
    ("/static/js/charts.js", "javascript"),
    ("/static/js/results.js", "javascript"),
    ("/static/js/sql.js", "javascript"),
    ("/static/css/querymind.css", "text/css"),
    ("/static/vendor/bootstrap-5.3.9/bootstrap.min.css", "text/css"),
    ("/static/img/favicon.svg", "image/svg+xml"),
])
def test_every_asset_is_served_with_its_type_and_security_headers(client, path, content_type):
    response = client.get(path)
    assert response.status_code == 200
    assert content_type in response.headers["content-type"]
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-security-policy"] == CONTENT_SECURITY_POLICY


def test_every_module_import_resolves_to_a_served_file(client):
    for js in JS_DIR.glob("*.js"):
        for target in re.findall(r'from\s+"(\./[^"]+)"', js.read_text()):
            assert (JS_DIR / target).is_file(), f"{js.name} imports missing {target}"
            assert client.get(f"/static/js/{target[2:]}").status_code == 200


@pytest.mark.parametrize("path", [
    "/static/../main.py",
    "/static/%2e%2e/main.py",
    "/static/..%2fmain.py",
    "/static/%2e%2e/core/config.py",
    "/static/../../.env",
    "/static/%2e%2e/%2e%2e/.env",
    "/static/",
    "/static/js/",
    "/static/missing.js",
])
def test_nothing_outside_the_static_directory_is_served(client, path):
    response = client.get(path)
    assert response.status_code == 404
    assert "import" not in response.text and "DATABASE_URL" not in response.text


def test_vendored_bootstrap_is_the_unmodified_release():
    digest = hashlib.sha256(BOOTSTRAP_CSS.read_bytes()).hexdigest()
    assert digest == BOOTSTRAP_CSS_SHA256
    assert BOOTSTRAP_CSS.read_text().startswith('@charset "UTF-8";/*!\n * Bootstrap  v5.3.9')
    assert (BOOTSTRAP_CSS.parent / "LICENSE").is_file()


# ------------------------------------------------------------ existing API unchanged


def test_existing_routes_are_unchanged(client):
    assert client.get("/").json() == {"message": "Welcome to QueryMind", "status": "operational"}
    paths = app.openapi()["paths"]
    assert {"/queries/proposals", "/queries/executions", "/health/database", "/health/live",
            "/auth/login", "/auth/logout", "/auth/session"} <= set(paths)
    assert not [p for p in paths if p.startswith(("/ui", "/login", "/static"))]  # UI routes stay out of the schema
    assert not [p for p in paths if "register" in p or "signup" in p]  # no public registration


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"])
def test_api_docs_are_disabled_by_default(anonymous, path):
    assert config.ENABLE_API_DOCS is False
    assert anonymous.get(path).status_code == 404


def test_pages_do_not_link_to_disabled_api_docs(client):
    for path in ("/ui", "/login"):
        assert "/docs" not in client.get(path).text and "/openapi" not in client.get(path).text


def test_ui_does_not_accept_writes(client):
    for method in ("post", "put", "delete"):
        assert getattr(client, method)("/ui").status_code == 405


def test_ui_redirects_to_login_without_a_session(anonymous):
    response = anonymous.get("/ui", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login"
    assert response.headers["cache-control"] == "no-store"
    assert "QueryMind" not in response.text


def test_login_page_is_public_and_served_with_security_headers(anonymous):
    response = anonymous.get("/login")
    assert response.status_code == 200
    assert response.headers["content-security-policy"] == CONTENT_SECURITY_POLICY
    assert response.headers["x-frame-options"] == "DENY"
    page = parse_page(response.text)
    assert page.inline_script_text == []
    assert [attrs for tag, attrs in page.tags if tag == "script"] == [{"type": "module", "src": "/static/js/login.js"}]
    for tag, attrs in page.tags:
        assert "style" not in attrs and not [n for n in attrs if n.startswith("on")], tag
    inputs = {attrs.get("id"): attrs for tag, attrs in page.tags if tag == "input"}
    assert inputs["password"]["type"] == "password"
    assert inputs["password"]["autocomplete"] == "current-password"
    assert inputs["email"]["autocomplete"] == "username"
    assert not [attrs for tag, attrs in page.tags if tag == "form" and ("action" in attrs or "method" in attrs)]
    assert "register" not in response.text.lower() and "sign up" not in response.text.lower()


# ------------------------------------------------------------ what the frontend code may do


def _js_sources():
    return {path.name: path.read_text() for path in JS_DIR.glob("*.js")}


def test_frontend_never_renders_html_or_evaluates_code():
    forbidden = ["innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function",
                 "setTimeout(\"", "setInterval(\"", "DOMParser", "createContextualFragment", "srcdoc"]
    for name, source in _js_sources().items():
        assert [f for f in forbidden if f in source] == [], name


def test_frontend_sets_no_inline_styles():
    # style-src 'self' blocks style attributes; colours and layout come from querymind.css classes.
    forbidden = ['setAttribute("style"', "setAttribute('style'", ".style.", ".style =", "cssText"]
    for name, source in _js_sources().items():
        assert [f for f in forbidden if f in source] == [], name


def test_frontend_stores_nothing_in_the_browser():
    for name, source in _js_sources().items():
        found = [s for s in ("localStorage", "sessionStorage", "indexedDB", "document.cookie", "caches.") if s in source]
        assert found == [], name


def test_only_the_api_module_talks_to_the_server_and_only_to_the_two_endpoints():
    sources = _js_sources()
    for name, source in sources.items():
        if name != "api.js":
            assert "fetch(" not in source and "XMLHttpRequest" not in source and "WebSocket" not in source, name
    api = sources["api.js"]
    assert api.count("fetch(") == 1
    assert re.findall(r'_URL = "([^"]+)"', api) == [
        "/auth/session", "/auth/login", "/auth/logout", "/queries/proposals", "/queries/executions"]
    assert "http://" not in api and "https://" not in api


def test_execution_request_carries_only_the_approval_token():
    api = _js_sources()["api.js"]
    calls = re.findall(r"send\(EXECUTIONS_URL, \{ body: (\{[^}]*\}) \}\)", api)
    assert calls == ["{ approval_token: approvalToken }"]
    # No SQL is ever sent for execution, and the browser has no way to run SQL itself.
    assert not re.search(r"send\(EXECUTIONS_URL[^)]*sql", api)


def test_credentials_are_kept_in_memory_only():
    sources = _js_sources()
    # The CSRF token lives in a module variable of api.js; the password only in the login request.
    assert "let csrfToken = null;" in sources["api.js"]
    assert "document.cookie" not in "".join(sources.values())
    login = sources["login.js"]
    assert login.count('password.value = ""') >= 2  # cleared after success and after failure
    for name, source in sources.items():
        assert "console.log" not in source, name


def test_no_secret_reaches_the_browser(client):
    served = [client.get("/ui").text, client.get("/login").text] + [path.read_bytes().decode("utf-8", "replace") for path in static_files()]
    leaked = sorted({name for name, value in _REAL_SECRETS.items() for text in served if value in text})
    assert leaked == []  # names only, never values


# ------------------------------------------------------------ JavaScript unit tests


def test_javascript_unit_tests_pass():
    """tests/js with Node's built-in runner (no npm packages)."""
    node = shutil.which("node")
    if node is None:
        missing_service("node is not installed; run `node --test \"tests/js/*.test.mjs\"` where it is")
    result = subprocess.run(
        [node, "--test", "tests/js/*.test.mjs"], cwd=ROOT, capture_output=True, text=True, timeout=120,
    )
    summary = {key: int(value) for key, value in re.findall(r"^ℹ (tests|pass|fail|skipped) (\d+)$", result.stdout, re.M)}
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-2000:]
    assert summary["fail"] == 0 and summary["skipped"] == 0 and summary["pass"] == summary["tests"] > 0
    assert "Warning" not in result.stderr, result.stderr
