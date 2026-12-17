"""Web server request guard and `serve` binding (audit book-B-B5, B10, B11)."""

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from book_memex import server
from book_memex.cli import app as cli_app
from book_memex.library_db import Library
from book_memex.web_security import is_loopback_host, normalize_bind_host, split_host

runner = CliRunner()

EVIL = "https://evil.example"


@pytest.fixture
def client(tmp_path):
    lib = Library.open(tmp_path / "lib")
    server.set_library(lib)
    server.opds.set_library(lib)
    server.configure_guard()
    yield TestClient(server.app), lib
    server.configure_guard()
    lib.close()


# --- helpers ---------------------------------------------------------------


@pytest.mark.parametrize(
    "host,expected",
    [
        ("127.0.0.1", True), ("localhost", True), ("::1", True), ("[::1]", True),
        ("127.0.0.2", True), ("app.localhost", True),
        ("", False), ("0.0.0.0", False), ("::", False), ("192.168.1.5", False),
        ("attacker.example", False), (None, False),
    ],
)
def test_is_loopback_host(host, expected):
    assert is_loopback_host(host) is expected


def test_normalize_bind_host_and_split_host():
    assert normalize_bind_host("") == "127.0.0.1"
    assert normalize_bind_host("  ") == "127.0.0.1"
    assert normalize_bind_host(None) == "127.0.0.1"
    assert normalize_bind_host("localhost") == "localhost"
    assert split_host("[::1]:8000") == ("::1", 8000)
    assert split_host("LocalHost:9") == ("localhost", 9)
    assert split_host("example.org", 80) == ("example.org", 80)


# --- Host check (DNS rebinding) -------------------------------------------


@pytest.mark.parametrize("host", ["127.0.0.1:8000", "localhost:8000", "[::1]:8000"])
def test_loopback_host_headers_pass(client, host):
    c, _ = client
    assert c.get("/api/stats", headers={"Host": host}).status_code == 200


@pytest.mark.parametrize("host", ["attacker.example:8000", "attacker.example", "192.168.1.5:8000"])
def test_foreign_host_header_rejected(client, host):
    c, _ = client
    r = c.get("/api/stats", headers={"Host": host})
    assert r.status_code == 400
    assert r.json() == {"detail": "Invalid host header"}


def test_allow_remote_accepts_any_host(client):
    c, _ = client
    server.configure_guard(allow_remote=True)
    assert c.get("/api/stats", headers={"Host": "nas.lan:8000"}).status_code == 200
    # The Origin check still applies to state-changing requests.
    r = c.post("/api/views/import", data={"yaml_content": "name: x\nselect: all\n"},
               headers={"Host": "nas.lan:8000", "Origin": EVIL})
    assert r.status_code == 403


# --- Origin check (CSRF) --------------------------------------------------


def test_cross_origin_form_post_rejected(client):
    c, lib = client
    r = c.post(
        "/api/views/import",
        data={"yaml_content": "name: evil\nselect: all\n"},
        headers={"Origin": EVIL},
    )
    assert r.status_code == 403
    from book_memex.db.models import View
    assert lib.session.query(View).filter_by(name="evil").count() == 0


def test_cross_origin_upload_rejected(client, tmp_path):
    c, lib = client
    r = c.post(
        "/api/books/import",
        files={"file": ("planted.txt", b"planted text", "text/plain")},
        headers={"Origin": EVIL},
    )
    assert r.status_code == 403
    assert lib.query().count() == 0


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "null"},
        {"Origin": "http://127.0.0.1:9999"},
        {"Origin": "http://attacker.example"},
        {"Sec-Fetch-Site": "cross-site"},
    ],
)
def test_other_cross_origin_markers_rejected(client, headers):
    c, _ = client
    r = c.delete("/api/books/1?hard=true&delete_files=true", headers=headers)
    assert r.status_code == 403


def test_same_origin_and_non_browser_mutations_pass(client):
    c, _ = client
    body = {"yaml_content": "name: mine\nselect: all\n"}
    r = c.post("/api/views/import", data=body,
               headers={"Host": "127.0.0.1:8000", "Origin": "http://127.0.0.1:8000"})
    assert r.status_code != 403
    r = c.post("/api/views/import", data={"yaml_content": "name: cli\nselect: all\n"})
    assert r.status_code != 403  # no Origin: curl / scripts


@pytest.mark.parametrize(
    "host,origin",
    [
        # A JS dev server or Grafana on :3000 must not drive the API (review R2).
        ("127.0.0.1:8000", "http://localhost:3000"),
        ("127.0.0.1:8000", "http://127.0.0.1:3000"),
        # Nor another local service on the old default port when book-memex
        # runs elsewhere.
        ("127.0.0.1:9000", "http://localhost:8000"),
        ("localhost:9000", "http://127.0.0.1:8000"),
    ],
)
def test_other_local_ports_are_not_trusted(client, host, origin):
    c, lib = client
    r = c.post("/api/views/import", data={"yaml_content": "name: dev\nselect: all\n"},
               headers={"Host": host, "Origin": origin})
    assert r.status_code == 403
    from book_memex.db.models import View
    assert lib.session.query(View).filter_by(name="dev").count() == 0
    r = c.delete("/api/books/1?hard=true&delete_files=true",
                 headers={"Host": host, "Origin": origin})
    assert r.status_code == 403


def test_no_cors_grant_for_foreign_origins(client):
    """Reads stay same-origin: no Access-Control-Allow-Origin for other pages."""
    c, _ = client
    for origin in ("http://localhost:3000", "http://127.0.0.1:8000", EVIL):
        r = c.get("/api/stats", headers={"Host": "127.0.0.1:8000", "Origin": origin})
        assert r.status_code == 200
        assert "access-control-allow-origin" not in r.headers
        pre = c.options("/api/books/1", headers={
            "Host": "127.0.0.1:8000", "Origin": origin,
            "Access-Control-Request-Method": "DELETE",
        })
        assert "access-control-allow-origin" not in pre.headers


def test_tls_proxy_origin_matches_forwarded_scheme(client):
    c, _ = client
    server.configure_guard(allow_remote=True)
    body = {"yaml_content": "name: proxied\nselect: all\n"}
    headers = {"Host": "books.example", "Origin": "https://books.example"}
    assert c.post("/api/views/import", data=body, headers=headers).status_code == 403
    headers["X-Forwarded-Proto"] = "https"
    assert c.post("/api/views/import", data=body, headers=headers).status_code != 403
    headers["Origin"] = "https://evil.example"
    assert c.post("/api/views/import", data=body, headers=headers).status_code == 403


def test_opds_get_ignores_origin(client):
    c, _ = client
    r = c.get("/opds/", headers={"Origin": EVIL})
    assert r.status_code == 200


# --- serve command --------------------------------------------------------


@pytest.fixture
def serve_env(tmp_path, monkeypatch):
    import uvicorn

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "home" / ".config"))
    for var in (server.ENV_SERVE_LIBRARY, server.ENV_SERVE_ALLOW_REMOTE, server.ENV_SERVE_HOST):
        monkeypatch.setenv(var, "placeholder")
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: calls.append((a, k)))
    lib_path = tmp_path / "lib"
    Library.open(lib_path).close()
    yield lib_path, calls
    server.configure_guard()


def test_serve_empty_host_binds_loopback(serve_env):
    lib_path, calls = serve_env
    r = runner.invoke(cli_app, ["serve", str(lib_path), "--host", "", "--no-open"])
    assert r.exit_code == 0, r.output
    (args, kwargs), = calls
    assert kwargs["host"] == "127.0.0.1"


def test_serve_refuses_all_interfaces_without_allow_remote(serve_env):
    lib_path, calls = serve_env
    r = runner.invoke(cli_app, ["serve", str(lib_path), "--host", "0.0.0.0", "--no-open"])
    assert r.exit_code == 1
    assert "Refusing to bind" in r.output
    assert calls == []


def test_serve_reload_uses_factory(serve_env):
    import os

    lib_path, calls = serve_env
    r = runner.invoke(cli_app, ["serve", str(lib_path), "--reload", "--no-open"])
    assert r.exit_code == 0, r.output
    (args, kwargs), = calls
    assert args == ("book_memex.server:create_app_from_env",)
    assert kwargs["factory"] is True and kwargs["reload"] is True
    assert os.environ[server.ENV_SERVE_LIBRARY] == str(lib_path.resolve())
    built = server.create_app_from_env()
    assert built is server.app
    assert server.get_library().library_path == lib_path.resolve()
    assert server.guard_config.any_host is False
    server.get_library().close()
