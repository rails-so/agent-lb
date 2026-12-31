from __future__ import annotations

import json
import re

import pytest

from tests.e2e.reserve_support import AGENT, REGULAR, RESERVE, Upstream, balancer_service

__all__ = ["balancer_service"]

PAGE = "<!doctype html><title>Plan</title><p>One</p>"


class Pages:
    def __init__(self) -> None:
        self.stored: dict[str, dict] = {}
        self.calls: list[tuple[str, str, dict[str, str]]] = []
        self.sharing = "owner"

    def answer(self, request) -> None:
        headers = {key.lower(): value for key, value in request.headers.items()}
        path = request.path.split("?")[0]
        self.calls.append((request.command, path, headers))
        raw = request.rfile.read(int(headers.get("content-length", "0")))
        if path == "/api/frame/deploy/direct":
            asked = json.loads(raw)
            slug = asked.get("slug") or f"00000000-0000-4000-8000-{len(self.stored) + 1:012d}"
            seen = self.stored.get(slug, {"n": 0})
            self.stored[slug] = {**asked, "n": seen["n"] + 1}
            reply = {"slug": slug, "title": asked["title"], "version": f"v{seen['n'] + 1}"}
            return self.send(request, 200, {**reply, "public": False, "read": "owner"})
        if content := re.fullmatch(r"/content/([\w-]+)/v\d+", path):
            assert headers["x-frame-asset-token"] == "view-only"
            return self.send(request, 200, self.stored[content[1]]["content"])
        page = self.stored.get(path.removeprefix("/api/frame/"))
        if page is None:
            return self.send(request, 404, {"error": {"message": "secret detail"}})
        perm = {"role": "owner", "mode": self.sharing}
        self.send(
            request,
            200,
            {"title": page["title"], "ver": f"v{page['n']}", "assetToken": "view-only", "perm": perm},
        )

    def send(self, request, status: int, value) -> None:
        body = (value if isinstance(value, str) else json.dumps(value)).encode()
        request.send_response(status)
        request.send_header("content-type", "application/json")
        request.send_header("content-length", str(len(body)))
        request.end_headers()
        request.wfile.write(body)


@pytest.fixture(name="pages")
def page_service(monkeypatch):
    Upstream.pages = pages = Pages()
    monkeypatch.setenv("AGENT_LB_ANTHROPIC_FRAME_ACCOUNT_ID", RESERVE)
    return pages


@pytest.fixture(name="service")
def paused_owner(pages, balancer):
    balancer.limit(RESERVE, "paused", 0)
    balancer.read(REGULAR, 10)
    balancer.settle()
    return balancer


@pytest.mark.e2e
def test_a_paused_owner_publishes_pages_and_never_chats(pages, service):
    client = service.client
    made = client.post("/v1/artifacts", json={"html": PAGE, "title": "Plan"})
    assert made.status_code == 200, made.text
    first = made.json()
    assert first["private"] is True and first["version"] == "v1"
    assert first["url"].startswith("https://claude.ai/artifact/")
    short = first["url"].rsplit("/", 1)[1]

    changed = client.put(f"/v1/artifacts/{short}", json={"html": PAGE + "Two", "version": "v1"})
    assert changed.status_code == 200, changed.text
    assert changed.json() | {"version": "v1"} == first
    assert pages.stored[first["id"]]["content"] == PAGE + "Two"

    late = client.put(f"/v1/artifacts/{first['id']}", json={"html": "old", "version": "v1"})
    assert late.status_code == 409 and pages.stored[first["id"]]["content"] == PAGE + "Two"

    pages.sharing = "public"
    shared = client.put(f"/v1/artifacts/{first['id']}", json={"html": "x", "version": "v2"})
    assert shared.status_code == 409 and pages.stored[first["id"]]["content"] == PAGE + "Two"

    for _, _, headers in pages.calls:
        assert headers["authorization"] == f"Bearer token-{RESERVE}"
        assert headers["user-agent"] == "agent-lb/artifacts"

    for _ in range(4):
        response, served = service.ask(AGENT)
        assert response.status_code == 200 and served == REGULAR
    assert service.db.execute("SELECT status FROM accounts WHERE id = ?", (RESERVE,)).fetchone() == ("paused",)


@pytest.mark.e2e
def test_nothing_but_publish_update_and_read_reaches_a_paused_owner(pages, service):
    client = service.client
    page = client.post("/v1/artifacts", json={"html": PAGE, "title": "Plan"}).json()["id"]
    before = len(pages.calls)
    assert client.delete(f"/v1/artifacts/{page}").status_code == 405
    assert client.post("/v1/artifacts", json={"html": PAGE, "title": "P", "public": True}).status_code in (400, 422)
    assert client.get("/v1/artifacts/..%2F..%2Fv1").status_code in (400, 404)
    assert client.get("/v1/artifacts/not_an_id!").status_code == 400
    for method, path in (("POST", f"/api/frame/perm/{page}"), ("DELETE", f"/api/frame/{page}")):
        refused = client.request(method, path, headers={"user-agent": AGENT}, json={})
        assert refused.status_code == 503, refused.text
    assert len(pages.calls) == before

    missing = client.get("/v1/artifacts/00000000-0000-4000-8000-999999999999")
    assert missing.status_code == 404 and "secret detail" not in missing.text

    service.limit(RESERVE, "deactivated", 0)
    before = len(pages.calls)
    assert client.get(f"/v1/artifacts/{page}").status_code == 503 and len(pages.calls) == before
    log = (service.home / "agent-lb.log").read_text()
    assert f"token-{RESERVE}" not in log and "view-only" not in log and "<p>One" not in log


@pytest.mark.e2e
def test_a_page_reads_back_as_written(monkeypatch, pages, request):
    from http.server import ThreadingHTTPServer
    from threading import Thread

    content = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    Thread(target=content.serve_forever, daemon=True).start()
    monkeypatch.setenv(
        "AGENT_LB_ARTIFACT_CONTENT_URL", f"http://127.0.0.1:{content.server_port}/content/{{id}}/{{version}}"
    )
    service = request.getfixturevalue("balancer")
    made = service.client.post("/v1/artifacts", json={"html": PAGE, "title": "Plan"}).json()
    seen = service.client.get(f"/v1/artifacts/{made['id']}")
    content.shutdown()
    assert seen.status_code == 200, seen.text
    assert seen.json() == {**made, "html": PAGE}
    assert "authorization" not in pages.calls[-1][2]
