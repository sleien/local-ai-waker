# local-ai-waker-mcp

MCP-Server mit vier Tools für Bilder und Videos von der Workstation:

| Tool | Macht | Modelle |
|---|---|---|
| `generate_image` | Bild aus Text | `z-image-turbo` (Standard, ~5 s), `ming-image` (Design, Text im Bild, ~20 s), `hidream-o1` (beste Qualität, ~2K, ~50 s) |
| `edit_image` | 1–3 Bilder nach Anweisung ändern oder kombinieren | `qwen-image-edit` |
| `place_person` | neues Foto der Person auf einem Foto, in einer anderen Umgebung, Gesicht bleibt (~25 s, `best` ~100 s) | `portrait` |
| `generate_video` | Video mit Ton, 2–15 s, aus Text oder ab einem Startbild | `minimax-h3` (864×480: ~45 s für 5 s Video; 1344×768: ~5 min) |

Er ruft die OpenAI-Bild-API des Wakers auf (`/v1/images/generations`,
`/v1/images/edits`), also weckt jedes Bild die Workstation wie eine
Chat-Anfrage. Gedacht ist er als MCP-Server hinter dem MCP-Gateway von LiteLLM:
Dann kann jedes Modell und jeder MCP-Client, der über LiteLLM geht, Bilder
erzeugen.

```
Modell/Client ──► LiteLLM (/mcp, /v1/responses) ──► local-ai-waker-mcp ──► ai-waker /v1 ──► LiteLLM + ComfyUI auf der Workstation
```

Image: `ghcr.io/sleien/local-ai-waker-mcp`, gebaut von derselben CI wie der
Waker, mit denselben Tags (`v1.2.3` → `:1.2.3`).

## Videos

`generate_video` spricht die OpenAI-Video-API des Wakers an, einen Auftrag statt
einer langen Anfrage: `POST /v1/videos` (multipart: `model`, `prompt`,
`seconds`, `size`, optional `input_reference` als Startbild), dann alle
`VIDEO_POLL` Sekunden `GET /v1/videos/{id}`, bis `completed` oder `failed`, dann
`GET /v1/videos/{id}/content`. Auf der Workstation beantwortet LiteLLM das mit
`minimax-h3` (`model_info: {mode: video_generation}`) vor der ComfyUI-API.
MCP kennt keinen Videoinhalt, also kommt das mp4 nur als Link: ohne
`PUBLIC_URL` schlägt das Tool fehl. Ein Video braucht mehr als die 60 s, die
LiteLLM einem MCP-Aufruf standardmäßig gibt: `timeout` beim MCP-Server in
LiteLLM mindestens so hoch wie `VIDEO_TIMEOUT` setzen.

Nur eine LiteLLM-Instanz darf zwischen Tool und Workstation stehen: LiteLLM
verpackt Video-IDs mit Anbieter und Deployment und packt eine schon verpackte
ID nicht noch einmal ein, also fände eine zweite Instanz ihr Deployment nicht.

MiniMax H3 steht unter der MiniMax H3 Community License: nicht für die EU, das
Vereinigte Königreich, die USA und Südkorea.

## Person in neuer Umgebung

`place_person` schickt das Foto an das Modell `portrait` der Workstation
(`/v1/images/edits`, `pipeline/portrait.py` in love_dirk): qwen3-vl auf Ollama
findet das Gesicht, ein Ausschnitt davon geht als zweite Referenz an
Qwen-Image-Edit-2511, das ein neues Bild in der beschriebenen Umgebung malt;
ist das Gesicht darin klein (Ganzkörper), wird es vergrößert gegen den
Ausschnitt nachgezeichnet und zurückgesetzt. Alles mit kommerziell nutzbaren
Lizenzen, kein InsightFace/inswapper. Das Foto kommt wie bei `edit_image` als
http(s)- oder data:-URL.

## Kein eigenes Geheimnis

Der Server hält keinen Key. Den `Authorization`-Header des Aufrufers reicht er
an die Bild-API weiter. LiteLLM schickt dort den `WAKER_API_KEY`
(`auth_type: bearer_token`), also kommt nur durch, wer auch den Waker direkt
aufrufen dürfte. `IMAGE_API_KEY` ist nur ein Ersatz für Aufrufer ohne Header,
etwa beim lokalen Testen.

## Bilder als Link

Liefert LiteLLM ein Tool-Ergebnis an ein Modell (`/v1/responses` mit
`server_url: litellm_proxy`), sieht das Modell nur den Text; das Bild ersetzt
LiteLLM durch `[Generated Image]`, und beim Aufrufer kommt es nicht an. Mit
`PUBLIC_URL` legt der Server deshalb jedes Bild zusätzlich unter
`<PUBLIC_URL>/files/<zufällig>.png` ab und schreibt Markdown-Links in den Text.
Das Modell gibt sie weiter, Open WebUI zeigt sie als Bild. Die Namen sind 128
Bit zufällig, nach `FILES_TTL_HOURS` (Standard 24) werden die Dateien
gelöscht. `FILES_DIR` sollte ein tmpfs sein. MCP-Clients, die direkt mit dem
Gateway sprechen, bekommen das Bild außerdem als MCP-Bildinhalt (PNG).

Nur `/files/*` gehört nach außen geroutet, nicht `/mcp`: Dort entscheidet
allein der weitergereichte Key.

## Konfiguration

| Variable | Standard | Zweck |
|---|---|---|
| `IMAGE_API_BASE` | `http://ai-waker:8080/v1` | Bild-API |
| `IMAGE_API_KEY` | leer | Ersatz-Key, wenn der Aufrufer keinen schickt |
| `IMAGE_TIMEOUT` | `900` | Sekunden pro Bild: Aufwachen plus ~20 GB Gewichte laden |
| `VIDEO_TIMEOUT` | `1800` | Sekunden pro Video, vom Auftrag bis zum mp4 |
| `VIDEO_POLL` | `5` | Sekunden zwischen zwei Statusabfragen |
| `MCP_ALLOWED_HOSTS` | leer | erlaubte `Host`-Header, z. B. `local-ai-waker-mcp:8000`; leer schaltet den DNS-Rebinding-Schutz ab |
| `PUBLIC_URL` | leer | Basis-URL für die Bild-Links, z. B. `https://bilder.example.org` |
| `FILES_DIR` | `/tmp/pictures` | wo die verlinkten Bilder und Videos liegen |
| `FILES_TTL_HOURS` | `24` | wie lange |
| `MCP_TRANSPORT` | `streamable-http` | oder `stdio` |

Endpunkte auf Port 8000: `/mcp` (Streamable HTTP, zustandslos, JSON-Antworten),
`/files/<name>.png` und `.mp4`, `/healthz`.

## LiteLLM

```yaml
mcp_servers:
  images:
    url: http://local-ai-waker-mcp:8000/mcp
    transport: http
    description: "Generate and edit pictures on the home GPU server"
    allow_all_keys: true
    auth_type: bearer_token
    auth_value: os.environ/WAKER_API_KEY
```

Getestet mit LiteLLM v1.110.2 (dieselbe `mcp`-Version 2.3.0 wie hier): die
Tools heißen dort `images-generate_image`, `images-edit_image` und `images-place_person`. Ein Modell
benutzt sie serverseitig über

```json
{"model": "smart", "input": "Zeichne …",
 "tools": [{"type": "mcp", "server_label": "litellm", "server_url": "litellm_proxy", "require_approval": "never"}]}
```

an `POST /v1/responses`. MCP-Clients verbinden sich mit
`https://litellm.<domain>/mcp` und dem Header `x-litellm-api-key: Bearer <key>`.

## Entwickeln

```bash
cd mcp
docker run --rm -v "$PWD":/src -w /src python:3.13-slim sh -c 'pip install -q -r requirements-dev.txt && python -m pytest -q'
docker build -t local-ai-waker-mcp:dev .
docker run --rm -p 8000:8000 -e IMAGE_API_BASE=https://litellm.example.org/v1 local-ai-waker-mcp:dev
```

Die Tests laufen gegen die echte ASGI-App mit einer gemockten Bild-API.
