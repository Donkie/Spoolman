"""Tests for the Cache-Control headers on the web client's files."""

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from spoolman.client import SinglePageApplication

NO_CACHE = "no-cache"
IMMUTABLE = "public, max-age=31536000, immutable"

FALLBACK_HTML = """
<link rel="icon" href="/favicon.svg"><link rel="apple-touch-icon" href="/apple-touch-icon.png">
<link rel="manifest" href="/manifest.webmanifest">
<script>base: ""; import("/_app/immutable/entry/app.abc123.js")</script>
"""


def _write(root: Path, files: dict[str, str]) -> None:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)


@pytest.fixture(params=["", "/spoolman"])
def base_path(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture
def client(tmp_path: Path, base_path: str) -> TestClient:
    """Serve a build laid out like the Svelte client's, with and without a base path."""
    _write(
        tmp_path,
        {
            "index.html": "index",
            "settings.html": "settings",
            "200.html": FALLBACK_HTML,
            "sw.js": "worker",
            "_app/version.json": "{}",
            "_app/immutable/entry/app.abc123.js": "app",
        },
    )
    app = FastAPI()
    app.mount(
        base_path,
        SinglePageApplication(str(tmp_path), base_path, fallback_document="200.html", rewrite_asset_paths=False),
    )
    return TestClient(app)


@pytest.mark.parametrize("path", ["/", "/settings", "/settings.html", "/spool/show/1"])
def test_html_is_always_revalidated(client: TestClient, base_path: str, path: str):
    """The entry page, a prerendered route, and a deep route that falls back to 200.html."""
    response = client.get(base_path + path)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["cache-control"] == NO_CACHE


def test_hashed_bundles_are_immutable(client: TestClient, base_path: str):
    response = client.get(base_path + "/_app/immutable/entry/app.abc123.js")
    assert response.status_code == 200
    assert response.headers["cache-control"] == IMMUTABLE


@pytest.mark.parametrize(("path", "expected"), [("/", NO_CACHE), ("/_app/immutable/entry/app.abc123.js", IMMUTABLE)])
def test_not_modified_carries_the_same_header(client: TestClient, base_path: str, path: str, expected: str):
    etag = client.get(base_path + path).headers["etag"]
    response = client.get(base_path + path, headers={"If-None-Match": etag})
    assert response.status_code == 304
    assert response.headers["cache-control"] == expected


@pytest.mark.parametrize("path", ["/sw.js", "/_app/version.json"])
def test_other_files_get_no_header(client: TestClient, base_path: str, path: str):
    response = client.get(base_path + path)
    assert response.status_code == 200
    assert "cache-control" not in response.headers


def test_a_missing_bundle_is_not_cached_as_immutable(client: TestClient, base_path: str):
    response = client.get(base_path + "/_app/immutable/entry/app.gone.js")
    assert response.status_code == 404
    assert "cache-control" not in response.headers


def test_legacy_client_only_revalidates_its_html(tmp_path: Path):
    _write(tmp_path, {"index.html": '<script src="./assets/index-abc123.js">', "assets/index-abc123.js": "app"})
    app = FastAPI()
    app.mount("/", SinglePageApplication(str(tmp_path), ""))
    client = TestClient(app)
    assert client.get("/").headers["cache-control"] == NO_CACHE
    assert client.get("/spool/show/1").headers["cache-control"] == NO_CACHE
    assert "cache-control" not in client.get("/assets/index-abc123.js").headers
