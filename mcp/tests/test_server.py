"""End-to-end through the real ASGI app: JSON-RPC in, a mocked image API behind."""
import base64
import importlib
import json
import os
import re
import sys
from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


class Upstream:
    """Records what reached the image API and answers like ai-waker does."""

    def __init__(self, status=200):
        self.status = status
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "pictures.example":
            return httpx.Response(200, content=PNG, headers={"content-type": "image/png"})
        if self.status != 200:
            return httpx.Response(self.status, json={"error": {"message": "invalid api key"}})
        n = 1
        if request.url.path.endswith("/generations"):
            n = json.loads(request.content)["n"]
        b64 = base64.b64encode(PNG).decode()
        return httpx.Response(200, json={"created": 1, "data": [{"b64_json": b64}] * n})


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setenv("IMAGE_API_BASE", "http://ai-waker.test/v1")
    monkeypatch.delenv("IMAGE_API_KEY", raising=False)
    monkeypatch.delenv("MCP_ALLOWED_HOSTS", raising=False)
    import server as mod

    return importlib.reload(mod)


def rpc(client, method, params=None, headers=None, rid=1):
    resp = client.post(
        "/mcp",
        headers={**HEADERS, **(headers or {})},
        json={"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def call(client, tool, args, headers=None):
    return rpc(client, "tools/call", {"name": tool, "arguments": args}, headers)["result"]


def test_lists_both_tools_without_ctx_argument(server):
    with TestClient(server.app()) as client:
        tools = {t["name"]: t for t in rpc(client, "tools/list")["result"]["tools"]}
    assert set(tools) == {"generate_image", "edit_image", "place_person", "generate_video"}
    props = tools["generate_image"]["inputSchema"]["properties"]
    assert "ctx" not in props
    assert props["model"]["enum"] == ["z-image-turbo", "ming-image", "hidream-o1"]
    assert tools["edit_image"]["inputSchema"]["required"] == ["prompt", "image_urls"]
    assert tools["place_person"]["inputSchema"]["required"] == ["photo_url", "setting"]


def test_generate_passes_caller_key_and_returns_pngs(server):
    upstream = Upstream()
    server._transport = httpx.MockTransport(upstream)
    with TestClient(server.app()) as client:
        result = call(
            client,
            "generate_image",
            {"prompt": "a fox", "size": "768x512", "n": 2, "seed": 7},
            headers={"Authorization": "Bearer waker-key"},
        )
    assert not result.get("isError"), result
    kinds = [c["type"] for c in result["content"]]
    assert kinds == ["text", "image", "image"]
    assert result["content"][1]["mimeType"] == "image/png"
    assert base64.b64decode(result["content"][1]["data"]) == PNG

    (req,) = upstream.requests
    assert str(req.url) == "http://ai-waker.test/v1/images/generations"
    assert req.headers["authorization"] == "Bearer waker-key"
    assert json.loads(req.content) == {
        "model": "z-image-turbo", "prompt": "a fox", "size": "768x512", "n": 2, "seed": 7,
    }


def test_edit_sends_multipart_with_all_inputs(server):
    upstream = Upstream()
    server._transport = httpx.MockTransport(upstream)
    data_url = "data:image/png;base64," + base64.b64encode(PNG).decode()
    with TestClient(server.app()) as client:
        result = call(
            client,
            "edit_image",
            {"prompt": "add a hat", "image_urls": [data_url, "https://pictures.example/a.png"]},
            headers={"Authorization": "Bearer waker-key"},
        )
    assert not result.get("isError"), result
    assert [c["type"] for c in result["content"]] == ["text", "image"]

    edit = upstream.requests[-1]
    assert str(edit.url) == "http://ai-waker.test/v1/images/edits"
    assert edit.headers["authorization"] == "Bearer waker-key"
    body = edit.content
    assert body.count(b'name="image[]"') == 2
    assert b"qwen-image-edit" in body and b"add a hat" in body
    # The fetched input carries no upstream credentials.
    fetch = next(r for r in upstream.requests if r.url.host == "pictures.example")
    assert "authorization" not in fetch.headers


def test_place_person_sends_the_photo_to_the_portrait_model(server):
    upstream = Upstream()
    server._transport = httpx.MockTransport(upstream)
    with TestClient(server.app()) as client:
        result = call(
            client,
            "place_person",
            {"photo_url": "https://pictures.example/me.jpg", "setting": "surfing in Hawaii, full body",
             "quality": "best", "seed": 4},
            headers={"Authorization": "Bearer waker-key"},
        )
    assert not result.get("isError"), result
    assert [c["type"] for c in result["content"]] == ["text", "image"]
    edit = upstream.requests[-1]
    assert str(edit.url) == "http://ai-waker.test/v1/images/edits"
    assert edit.headers["authorization"] == "Bearer waker-key"
    body = edit.content
    assert body.count(b'name="image"') == 1
    for part in (b"portrait", b"surfing in Hawaii, full body", b"832x1216", b"high"):
        assert part in body
    assert re.search(rb'name="seed"\r\n\r\n4\r\n', body)


def test_upstream_rejection_is_a_tool_error(server):
    server._transport = httpx.MockTransport(Upstream(status=401))
    with TestClient(server.app()) as client:
        result = call(client, "generate_image", {"prompt": "a fox"})
    assert result["isError"] is True
    assert "401" in result["content"][0]["text"]


def test_fallback_key_only_without_caller_header(server, monkeypatch):
    monkeypatch.setattr(server, "FALLBACK_KEY", "fallback")
    upstream = Upstream()
    server._transport = httpx.MockTransport(upstream)
    with TestClient(server.app()) as client:
        call(client, "generate_image", {"prompt": "a"})
        call(client, "generate_image", {"prompt": "b"}, headers={"Authorization": "Bearer caller"})
    assert [r.headers["authorization"] for r in upstream.requests] == ["Bearer fallback", "Bearer caller"]


def test_bad_edit_input_is_a_tool_error(server):
    server._transport = httpx.MockTransport(Upstream())
    with TestClient(server.app()) as client:
        result = call(client, "edit_image", {"prompt": "x", "image_urls": ["file:///etc/passwd"]})
    assert result["isError"] is True
    assert "not an http(s) or data: URL" in result["content"][0]["text"]


def test_allowed_hosts_rejects_other_host_headers(server, monkeypatch):
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", "image-mcp:8000")
    with TestClient(server.app(), base_url="http://image-mcp:8000") as client:
        assert rpc(client, "tools/list")["result"]["tools"]
    with TestClient(server.app(), base_url="http://evil.example") as client:
        resp = client.post("/mcp", headers=HEADERS, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert resp.status_code in (400, 403, 421)


def test_healthz(server):
    with TestClient(server.app()) as client:
        assert client.get("/healthz").text == "ok\n"


def test_public_url_keeps_pictures_and_links_them(server, monkeypatch, tmp_path):
    monkeypatch.setattr(server, "PUBLIC_URL", "https://pictures.example")
    monkeypatch.setattr(server, "FILES_DIR", tmp_path)
    server._transport = httpx.MockTransport(Upstream())
    old = tmp_path / ("x" * 22 + ".png")
    old.write_bytes(b"old")
    os.utime(old, (0, 0))
    with TestClient(server.app()) as client:
        result = call(client, "generate_image", {"prompt": "a fox"}, headers={"Authorization": "Bearer k"})
        text = result["content"][0]["text"]
        (url,) = re.findall(r"\((https://pictures\.example/files/[^)]+)\)", text)
        got = client.get(url.replace("https://pictures.example", ""))
        assert got.status_code == 200 and got.content == PNG
        assert got.headers["content-type"] == "image/png"
        assert client.get("/files/../server.py").status_code == 404
        assert client.get("/files/nope.png").status_code == 404
    assert not old.exists(), "expired picture not removed"
    assert [c["type"] for c in result["content"]] == ["text", "image"]


def test_without_public_url_nothing_is_stored(server, tmp_path, monkeypatch):
    monkeypatch.setattr(server, "FILES_DIR", tmp_path)
    server._transport = httpx.MockTransport(Upstream())
    with TestClient(server.app()) as client:
        result = call(client, "generate_image", {"prompt": "a fox"})
    assert "files/" not in result["content"][0]["text"]
    assert list(tmp_path.iterdir()) == []


def test_edit_reads_its_own_links_from_disk(server, monkeypatch, tmp_path):
    # Inside Docker the server's public route is often unreachable (Traefik
    # refuses containers), so its own links must never go over the network.
    monkeypatch.setattr(server, "PUBLIC_URL", "https://pictures.example")
    monkeypatch.setattr(server, "FILES_DIR", tmp_path)
    upstream = Upstream()
    server._transport = httpx.MockTransport(upstream)
    with TestClient(server.app()) as client:
        made = call(client, "generate_image", {"prompt": "a fox"}, headers={"Authorization": "Bearer k"})
        (url,) = re.findall(r"\((https://pictures\.example/files/[^)]+)\)", made["content"][0]["text"])
        result = call(client, "edit_image", {"prompt": "add a hat", "image_urls": [url]},
                      headers={"Authorization": "Bearer k"})
        assert not result.get("isError"), result
        assert not any(r.url.host == "pictures.example" for r in upstream.requests)
        assert PNG in upstream.requests[-1].content

        gone = call(client, "edit_image",
                    {"prompt": "x", "image_urls": ["https://pictures.example/files/" + "y" * 22 + ".png"]},
                    headers={"Authorization": "Bearer k"})
        assert gone.get("isError") and "gone" in gone["content"][0]["text"]


MP4 = b"\x00\x00\x00\x18ftypmp42fake-video"


class VideoUpstream:
    """Answers like LiteLLM's OpenAI video API: queued, in_progress, completed, then the mp4."""

    def __init__(self, final="completed"):
        self.final = final
        self.requests: list[httpx.Request] = []
        self.polls = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if request.url.host == "pictures.example":
            return httpx.Response(200, content=PNG, headers={"content-type": "image/png"})
        if request.method == "POST" and path.endswith("/videos"):
            return httpx.Response(200, json={"id": "video_abc", "object": "video", "status": "queued"})
        if path.endswith("/videos/video_abc/content"):
            return httpx.Response(200, content=MP4, headers={"content-type": "video/mp4"})
        if path.endswith("/videos/video_abc"):
            self.polls += 1
            status = "in_progress" if self.polls < 2 else self.final
            body = {"id": "video_abc", "object": "video", "status": status, "seconds": "5.17", "size": "864x480"}
            if status == "failed":
                body["error"] = {"message": "out of memory"}
            return httpx.Response(200, json=body)
        return httpx.Response(404)


@pytest.fixture
def video_server(server, monkeypatch, tmp_path):
    monkeypatch.setattr(server, "PUBLIC_URL", "https://pictures.example")
    monkeypatch.setattr(server, "FILES_DIR", tmp_path)
    monkeypatch.setattr(server, "VIDEO_POLL", 0)
    return server


def test_video_polls_until_done_and_links_the_mp4(video_server, tmp_path):
    upstream = VideoUpstream()
    video_server._transport = httpx.MockTransport(upstream)
    with TestClient(video_server.app()) as client:
        result = call(client, "generate_video", {"prompt": "a fox in snow", "seconds": 99},
                      headers={"Authorization": "Bearer caller-key"})
        assert not result.get("isError"), result
        text = result["content"][0]["text"]
        link = re.search(r"https://pictures\.example/files/(\S+\.mp4)", text)
        assert link, text
        served = client.get(f"/files/{link.group(1)}")
    assert served.status_code == 200
    assert served.content == MP4
    assert served.headers["content-type"] == "video/mp4"
    create = upstream.requests[0]
    assert create.url.path == "/v1/videos"
    assert create.headers["Authorization"] == "Bearer caller-key"
    assert create.headers["content-type"].startswith("multipart/form-data")
    assert b'name="model"\r\n\r\nminimax-h3' in create.content
    assert b'name="seconds"\r\n\r\n15' in create.content  # clamped to 2-15
    assert all(r.headers["Authorization"] == "Bearer caller-key" for r in upstream.requests)
    assert upstream.polls == 2


def test_video_first_frame_is_sent_as_input_reference(video_server):
    upstream = VideoUpstream()
    video_server._transport = httpx.MockTransport(upstream)
    with TestClient(video_server.app()) as client:
        result = call(client, "generate_video", {"prompt": "it starts to rain",
                                                 "image_url": "https://pictures.example/cat.png"})
    assert not result.get("isError"), result
    create = next(r for r in upstream.requests if r.method == "POST")
    assert b'name="input_reference"; filename="first_frame"' in create.content
    assert PNG in create.content


def test_failed_video_is_a_tool_error(video_server):
    video_server._transport = httpx.MockTransport(VideoUpstream(final="failed"))
    with TestClient(video_server.app()) as client:
        result = call(client, "generate_video", {"prompt": "x"})
    assert result["isError"]
    assert "out of memory" in result["content"][0]["text"]


def test_video_needs_public_url(server):
    server._transport = httpx.MockTransport(VideoUpstream())
    with TestClient(server.app()) as client:
        result = call(client, "generate_video", {"prompt": "x"})
    assert result["isError"]
    assert "PUBLIC_URL" in result["content"][0]["text"]
