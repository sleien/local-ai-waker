"""local-ai-waker mcp: an MCP server with three tools, generate_image, edit_image and
generate_video.

It forwards to an OpenAI-compatible image API (POST /images/generations and
/images/edits, answers with b64_json) and returns the pictures as MCP image
content. generate_video uses the same upstream's OpenAI video API (POST /videos,
then GET /videos/{id} until done, then GET /videos/{id}/content) and returns a
link to the mp4. In the homelab that API is ai-waker, which wakes the GPU
workstation first, and the MCP client is LiteLLM's MCP gateway.

The server keeps no secret of its own. The caller's `Authorization` header is
passed on to the image API, so whoever may call the image API may call this,
and nobody else gets further than the upstream's 401. IMAGE_API_KEY is only a
fallback for callers that send no header (local use, stdio).

Environment:
  IMAGE_API_BASE     upstream base URL, default http://ai-waker:8080/v1
  IMAGE_API_KEY      fallback bearer key for the upstream, default none
  IMAGE_TIMEOUT      seconds to wait for a picture, default 900
  VIDEO_TIMEOUT      seconds to wait for a video, default 1800
  VIDEO_POLL         seconds between status checks of a video, default 5
  MCP_HOST, MCP_PORT listen address, default 0.0.0.0:8000
  MCP_ALLOWED_HOSTS  comma list of Host headers to accept, e.g.
                     "image-mcp:8000"; empty turns DNS-rebinding checks off
  MCP_TRANSPORT      streamable-http (default) or stdio
  PUBLIC_URL         if set, every picture is also kept under
                     <PUBLIC_URL>/files/<random>.png and the tool's text
                     links it. LiteLLM hands a model only the text of a tool
                     result, so the link is how a picture reaches a chat.
                     Videos are kept the same way as .mp4; MCP has no video
                     content, so without PUBLIC_URL generate_video fails.
  FILES_DIR          where those pictures and videos are kept, default /tmp/pictures
  FILES_TTL_HOURS    how long, default 24
"""
from __future__ import annotations

import asyncio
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

__version__ = "0.3.0"

BASE = os.environ.get("IMAGE_API_BASE", "http://ai-waker:8080/v1").rstrip("/")
FALLBACK_KEY = os.environ.get("IMAGE_API_KEY", "").strip()
# A cold workstation: wake (up to 3 min), then load ~20 GB of weights.
TIMEOUT = httpx.Timeout(float(os.environ.get("IMAGE_TIMEOUT", "900")), connect=30.0)
VIDEO_TIMEOUT = float(os.environ.get("VIDEO_TIMEOUT", "1800"))
VIDEO_POLL = float(os.environ.get("VIDEO_POLL", "5"))
VIDEO_MODEL = "minimax-h3"
MAX_INPUT_BYTES = 20 * 1024 * 1024
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")
FILES_DIR = Path(os.environ.get("FILES_DIR", "/tmp/pictures"))
FILES_TTL = float(os.environ.get("FILES_TTL_HOURS", "24")) * 3600
FILE_NAME = re.compile(r"^[A-Za-z0-9_-]{22}\.(png|mp4)$")
MEDIA_TYPES = {"png": "image/png", "mp4": "video/mp4"}

mcp = MCPServer(
    "images",
    version=__version__,
    instructions=(
        "Pictures and videos from a home GPU server. generate_image makes a new picture "
        "from a text prompt; edit_image changes existing pictures given as URLs; "
        "generate_video makes a short video with sound, from text or from a first frame. "
        "Prompts work best in English. The first call after the server slept can take minutes."
    ),
)

# Tests swap this for an httpx.MockTransport.
_transport: httpx.AsyncBaseTransport | None = None


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=TIMEOUT, transport=_transport)


async def _post(client: httpx.AsyncClient, path: str, **kwargs) -> httpx.Response:
    return await _send(client, "POST", path, **kwargs)


async def _send(client: httpx.AsyncClient, method: str, path: str, **kwargs) -> httpx.Response:
    try:
        return await client.request(method, f"{BASE}{path}", **kwargs)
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


def _keep(blob: bytes, ext: str = "png") -> str:
    """Store a picture or video under an unguessable name, drop expired ones, return its URL."""
    FILES_DIR.mkdir(parents=True, exist_ok=True)
    cutoff = time.time() - FILES_TTL
    for old in FILES_DIR.iterdir():
        try:
            if FILE_NAME.match(old.name) and old.stat().st_mtime < cutoff:
                old.unlink()
        except OSError:
            pass
    name = secrets.token_urlsafe(16) + "." + ext  # 22 characters before the dot
    (FILES_DIR / name).write_bytes(blob)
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
        if not FILE_NAME.match(name) or not name.endswith(".png") or not path.is_file():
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


@mcp.tool(structured_output=False)
async def place_person(
    photo_url: str,
    setting: str,
    size: str = "832x1216",
    quality: Literal["fast", "best"] = "fast",
    n: int = 1,
    seed: int | None = None,
    ctx: Context | None = None,
) -> list:
    """A new photo of the person in a photo, in another setting, keeping their face.

    Use this when the user wants a picture of themselves (or of someone in a
    photo they gave) somewhere else: "me on a beach", "me as an astronaut".
    photo_url is the photo of the person as an http(s) URL or a data: URL; a
    clear, front-facing face works best. setting says in English where they are,
    what they do and the shot, e.g. "hiking on a mountain trail at sunset, full
    body shot" or "at a rooftop bar at night, waist-up". Describe the scene, not
    the face: the face, hair and age come from the photo, the pose and clothes
    are new unless the setting names them. size is WIDTHxHEIGHT (default
    832x1216 portrait, at most about 1.4 MP). quality fast takes about 25 s,
    best about 100 s and keeps the face a bit closer. n is 1-4 variants.
    """
    started = time.monotonic()
    async with _client() as client:
        blob, mime = await _fetch(client, photo_url)
        data = {"model": "portrait", "prompt": setting, "size": size, "n": str(max(1, min(n, 4))),
                "quality": "high" if quality == "best" else "auto"}
        if seed is not None:
            data["seed"] = str(seed)
        resp = await _post(client, "/images/edits", data=data, files=[("image", ("photo", blob, mime))],
                           headers=_auth(ctx))
    return _result(_pngs(resp), "Made with portrait (face kept)", started)


def _video(resp: httpx.Response) -> dict:
    if resp.status_code != 200:
        raise ToolError(f"video API answered {resp.status_code}: {resp.text[:400]}")
    video = resp.json()
    if not video.get("id") or not video.get("status"):
        raise ToolError(f"video API answered without id or status: {resp.text[:400]}")
    return video


@mcp.tool(structured_output=False)
async def generate_video(
    prompt: str,
    seconds: int = 5,
    size: str = "864x480",
    image_url: str | None = None,
    ctx: Context | None = None,
) -> list:
    """Generate a short video with sound (MiniMax H3) on the home GPU server.

    Write the prompt in English like a shot description: subject, action,
    camera, look, and a line "Audio: ..." for sounds, music or dialogue. Several
    shots can be timed, e.g. "[0s-2s] ... [2s-5s] ...". seconds is 2-15 (24 fps,
    stereo audio). size is WIDTHxHEIGHT, multiples of 32, at most 1344x768:
    864x480 (default) takes about 45 s for 5 s of video; 1344x768 is sharper
    but takes about 5 min for 5 s and much longer for more seconds. image_url
    (http(s) or data: URL) makes that picture the first frame: image-to-video.
    Answers with a link to the mp4.
    """
    if not PUBLIC_URL:
        raise ToolError("this server has no PUBLIC_URL, so it cannot hand out videos")
    started = time.monotonic()
    auth = _auth(ctx)
    fields = {"model": VIDEO_MODEL, "prompt": prompt, "seconds": str(max(2, min(seconds, 15))), "size": size}
    files: list = [(k, (None, v)) for k, v in fields.items()]  # always multipart, like OpenAI's API
    async with _client() as client:
        if image_url:
            blob, mime = await _fetch(client, image_url)
            files.append(("input_reference", ("first_frame", blob, mime)))
        video = _video(await _post(client, "/videos", files=files, headers=auth))
        vid = video["id"]
        while video["status"] not in ("completed", "failed"):
            if time.monotonic() - started > VIDEO_TIMEOUT:
                raise ToolError(f"video not done within {VIDEO_TIMEOUT:.0f} s (status {video['status']})")
            await asyncio.sleep(VIDEO_POLL)
            video = _video(await _send(client, "GET", f"/videos/{vid}", headers=auth))
        if video["status"] == "failed":
            err = video.get("error") or {}
            raise ToolError(f"video generation failed: {err.get('message') or err}"[:1000])
        resp = await _send(client, "GET", f"/videos/{vid}/content", headers=auth)
    if resp.status_code != 200 or not resp.content:
        raise ToolError(f"video API answered {resp.status_code} for the mp4: {resp.text[:200]}")
    link = _keep(resp.content, "mp4")
    secs = time.monotonic() - started
    hours = FILES_TTL / 3600
    return [
        f"Generated with {VIDEO_MODEL}: {video.get('seconds') or seconds} s video with sound, "
        f"{video.get('size') or size}, in {secs:.0f} s. Give the user this link to the mp4 "
        f"(valid {hours:.0f} h): {link}"
    ]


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
        media = MEDIA_TYPES[name.rsplit(".", 1)[1]]
        return FileResponse(path, media_type=media, headers={"Cache-Control": "private, max-age=86400"})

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
