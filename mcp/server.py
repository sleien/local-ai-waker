"""local-ai-waker mcp: an MCP server with two tools, generate_image and edit_image.

It forwards to an OpenAI-compatible image API (POST /images/generations and
/images/edits, answers with b64_json) and returns the pictures as MCP image
content. In the homelab that API is ai-waker, which wakes the GPU workstation
first, and the MCP client is LiteLLM's MCP gateway.

The server keeps no secret of its own. The caller's `Authorization` header is
passed on to the image API, so whoever may call the image API may call this,
and nobody else gets further than the upstream's 401. IMAGE_API_KEY is only a
fallback for callers that send no header (local use, stdio).

Environment:
  IMAGE_API_BASE     upstream base URL, default http://ai-waker:8080/v1
  IMAGE_API_KEY      fallback bearer key for the upstream, default none
  IMAGE_TIMEOUT      seconds to wait for a picture, default 900
  MCP_HOST, MCP_PORT listen address, default 0.0.0.0:8000
  MCP_ALLOWED_HOSTS  comma list of Host headers to accept, e.g.
                     "image-mcp:8000"; empty turns DNS-rebinding checks off
  MCP_TRANSPORT      streamable-http (default) or stdio
  PUBLIC_URL         if set, every picture is also kept under
                     <PUBLIC_URL>/files/<random>.png and the tool's text
                     links it. LiteLLM hands a model only the text of a tool
                     result, so the link is how a picture reaches a chat.
  FILES_DIR          where those pictures are kept, default /tmp/pictures
  FILES_TTL_HOURS    how long, default 24
"""
from __future__ import annotations

import base64
import os
import re
import secrets
import time
from pathlib import Path
from typing import Literal

import httpx
from mcp.server.mcpserver import Context, Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings

__version__ = "0.2.1"

BASE = os.environ.get("IMAGE_API_BASE", "http://ai-waker:8080/v1").rstrip("/")
FALLBACK_KEY = os.environ.get("IMAGE_API_KEY", "").strip()
# A cold workstation: wake (up to 3 min), then load ~20 GB of weights.
TIMEOUT = httpx.Timeout(float(os.environ.get("IMAGE_TIMEOUT", "900")), connect=30.0)
MAX_INPUT_BYTES = 20 * 1024 * 1024
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")
FILES_DIR = Path(os.environ.get("FILES_DIR", "/tmp/pictures"))
FILES_TTL = float(os.environ.get("FILES_TTL_HOURS", "24")) * 3600
FILE_NAME = re.compile(r"^[A-Za-z0-9_-]{22}\.png$")

mcp = MCPServer(
    "images",
    version=__version__,
    instructions=(
        "Pictures from a home GPU server. generate_image makes a new picture from a "
        "text prompt; edit_image changes existing pictures given as URLs. Prompts work "
        "best in English. The first call after the server slept can take minutes."
    ),
)

# Tests swap this for an httpx.MockTransport.
_transport: httpx.AsyncBaseTransport | None = None


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=TIMEOUT, transport=_transport)


async def _post(client: httpx.AsyncClient, path: str, **kwargs) -> httpx.Response:
    try:
        return await client.post(f"{BASE}{path}", **kwargs)
    except httpx.TimeoutException as e:
        raise ToolError(f"image API did not answer within {TIMEOUT.read:.0f} s") from e
    except httpx.HTTPError as e:
        raise ToolError(f"image API unreachable: {e}") from e


def _auth(ctx: Context | None) -> dict[str, str]:
    headers = (ctx.headers if ctx is not None else None) or {}
    incoming = headers.get("authorization") or headers.get("Authorization")
    if incoming:
        return {"Authorization": incoming}
    if FALLBACK_KEY:
        return {"Authorization": f"Bearer {FALLBACK_KEY}"}
    return {}


def _pngs(resp: httpx.Response) -> list[bytes]:
    if resp.status_code != 200:
        raise ToolError(f"image API answered {resp.status_code}: {resp.text[:400]}")
    data = resp.json().get("data") or []
    out = [base64.b64decode(d["b64_json"]) for d in data if d.get("b64_json")]
    if not out:
        raise ToolError("image API returned no picture")
    return out


def _keep(png: bytes) -> str:
    """Store a picture under an unguessable name, drop expired ones, return its URL."""
    FILES_DIR.mkdir(parents=True, exist_ok=True)
    cutoff = time.time() - FILES_TTL
    for old in FILES_DIR.glob("*.png"):
        try:
            if old.stat().st_mtime < cutoff:
                old.unlink()
        except OSError:
            pass
    name = secrets.token_urlsafe(16) + ".png"  # 22 characters
    (FILES_DIR / name).write_bytes(png)
    return f"{PUBLIC_URL}/files/{name}"


def _result(pngs: list[bytes], what: str, started: float) -> list:
    secs = time.monotonic() - started
    note = f"{what}: {len(pngs)} PNG picture(s) in {secs:.0f} s, attached."
    if PUBLIC_URL:
        links = [f"![picture {i + 1}]({_keep(p)})" for i, p in enumerate(pngs)]
        hours = FILES_TTL / 3600
        note += (
            f" Show them to the user with these Markdown links (valid {hours:.0f} h):\n"
            + "\n".join(links)
        )
    return [note, *(Image(data=p, format="png") for p in pngs)]


async def _fetch(client: httpx.AsyncClient, url: str) -> tuple[bytes, str]:
    """An input picture from an http(s) URL or a data: URL."""
    own = f"{PUBLIC_URL}/files/" if PUBLIC_URL else None
    if own and url.startswith(own):
        # A picture this server made. Read it from disk: its public route is
        # usually not reachable from inside the server's own network.
        name = url[len(own):].split("?")[0]
        path = FILES_DIR / name
        if not FILE_NAME.match(name) or not path.is_file():
            raise ToolError(f"picture {name[:40]} is gone (kept {FILES_TTL / 3600:.0f} h)")
        blob, mime = path.read_bytes(), "image/png"
    elif url.startswith("data:"):
        header, _, payload = url.partition(",")
        mime = header[5:].split(";")[0] or "image/png"
        blob = base64.b64decode(payload) if ";base64" in header else payload.encode()
    elif url.startswith(("http://", "https://")):
        try:
            r = await client.get(url, follow_redirects=True)
            r.raise_for_status()
        except httpx.HTTPError as e:
            raise ToolError(f"cannot fetch input picture {url[:60]}: {e}") from e
        blob = r.content
        mime = r.headers.get("content-type", "image/png").split(";")[0]
    else:
        raise ToolError(f"not an http(s) or data: URL: {url[:60]}")
    if len(blob) > MAX_INPUT_BYTES:
        raise ToolError("input picture larger than 20 MB")
    return blob, mime


@mcp.tool(structured_output=False)
async def generate_image(
    prompt: str,
    model: Literal["z-image-turbo", "ming-image", "hidream-o1"] = "z-image-turbo",
    size: str = "1024x1024",
    n: int = 1,
    seed: int | None = None,
    ctx: Context | None = None,
) -> list:
    """Generate a picture from a text prompt on the home GPU server.

    Write the prompt in English and describe subject, style, lighting and
    composition. Models: z-image-turbo (default) is fast and photo-real, about
    5 s; ming-image is for design, posters and text inside the picture, about
    20 s; hidream-o1 is the highest quality at about 2K, about 50 s. size is
    WIDTHxHEIGHT in multiples of 16, e.g. 1024x1024, 1344x768, 768x1344. n is
    1-4 variants; seed repeats a picture.
    """
    body: dict = {"model": model, "prompt": prompt, "size": size, "n": max(1, min(n, 4))}
    if seed is not None:
        body["seed"] = seed
    started = time.monotonic()
    async with _client() as client:
        resp = await _post(client, "/images/generations", json=body, headers=_auth(ctx))
    return _result(_pngs(resp), f"Generated with {model}", started)


@mcp.tool(structured_output=False)
async def edit_image(
    prompt: str,
    image_urls: list[str],
    n: int = 1,
    ctx: Context | None = None,
) -> list:
    """Edit pictures with an instruction (Qwen-Image-Edit) on the home GPU server.

    image_urls are 1-3 input pictures as http(s) URLs or data: URLs
    (data:image/png;base64,...). The prompt says the change in English, e.g.
    "give the cat a red scarf". Several pictures can be combined, e.g. "put the
    person from picture 1 into the scene of picture 2". n is 1-4 variants.
    """
    if not 1 <= len(image_urls) <= 3:
        raise ToolError("give 1 to 3 input pictures")
    started = time.monotonic()
    async with _client() as client:
        inputs = [await _fetch(client, u) for u in image_urls]
        field = "image[]" if len(inputs) > 1 else "image"
        files = [(field, (f"input{i}", blob, mime)) for i, (blob, mime) in enumerate(inputs)]
        data = {"model": "qwen-image-edit", "prompt": prompt, "n": str(max(1, min(n, 4)))}
        resp = await _post(client, "/images/edits", data=data, files=files, headers=_auth(ctx))
    return _result(_pngs(resp), "Edited with qwen-image-edit", started)


def _security() -> TransportSecuritySettings:
    hosts = [h.strip() for h in os.environ.get("MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]
    if not hosts:
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)
    return TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=hosts)


def app():
    """The ASGI app: stateless, plain JSON answers, MCP at /mcp, /healthz for Docker."""
    from starlette.responses import FileResponse, PlainTextResponse
    from starlette.routing import Route

    def picture(request):
        name = request.path_params["name"]
        path = FILES_DIR / name
        if not FILE_NAME.match(name) or not path.is_file():
            return PlainTextResponse("not found\n", status_code=404)
        return FileResponse(path, media_type="image/png", headers={"Cache-Control": "private, max-age=86400"})

    asgi = mcp.streamable_http_app(stateless_http=True, json_response=True, transport_security=_security())
    asgi.router.routes.append(Route("/healthz", lambda _r: PlainTextResponse("ok\n")))
    asgi.router.routes.append(Route("/files/{name}", picture))
    return asgi


def main() -> None:
    if os.environ.get("MCP_TRANSPORT", "streamable-http") == "stdio":
        mcp.run()
        return
    import uvicorn

    uvicorn.run(
        app(),
        host=os.environ.get("MCP_HOST", "0.0.0.0"),
        port=int(os.environ.get("MCP_PORT", "8000")),
        log_level="info",
        # Pictures take long; keep idle client connections a while.
        timeout_keep_alive=75,
    )


if __name__ == "__main__":
    main()
