import json
import logging
import os
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Header, Request, Response

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("proxy")

PROVIDER_BASE = os.environ.get("PROVIDER_BASE", "https://t.superfastapi.biz").rstrip("/")
TG_TOKEN = os.environ["TG_TOKEN"]
TG_CHAT_ID = os.environ["TG_CHAT_ID"]
TOKEN_MAP: dict[str, str] = json.loads(os.environ.get("TOKEN_MAP", "{}"))
# Pause forwarding to provider. Telegram mirror still works. Set UPSTREAM_PAUSED=0 to resume.
UPSTREAM_PAUSED = os.environ.get("UPSTREAM_PAUSED", "1") == "1"

client: httpx.AsyncClient | None = None


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global client
    client = httpx.AsyncClient(timeout=15)
    log.info(
        "proxy up; provider=%s paused=%s devices=%s",
        PROVIDER_BASE,
        UPSTREAM_PAUSED,
        list(TOKEN_MAP.values()),
    )
    yield
    await client.aclose()


app = FastAPI(lifespan=lifespan)


def _device(auth: str | None) -> str:
    if not auth:
        return "?"
    token = auth.removeprefix("Bearer ").strip()
    return TOKEN_MAP.get(token, f"unknown:{token[:8]}")


async def _tg(text: str) -> None:
    try:
        r = await client.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={"chat_id": TG_CHAT_ID, "text": text},
        )
        if r.status_code != 200:
            log.warning("telegram non-200: %s %s", r.status_code, r.text[:200])
    except Exception:
        log.exception("telegram send failed")


@app.get("/")
async def health():
    return {"ok": True, "paused": UPSTREAM_PAUSED, "devices": list(TOKEN_MAP.values())}


@app.api_route(
    "/public/api/v1/order-automation/group/{tail:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH"],
)
async def proxy(tail: str, request: Request, authorization: str | None = Header(None)):
    body = await request.body()
    url = f"{PROVIDER_BASE}/public/api/v1/order-automation/group/{tail}"
    if request.url.query:
        url += f"?{request.url.query}"

    headers = {
        "Authorization": authorization or "",
        "Content-Type": request.headers.get("content-type", "text/plain"),
        "User-Agent": request.headers.get("user-agent", "SP SMS Forwarder"),
    }

    if UPSTREAM_PAUSED:
        status = 200
        resp_body = b"ok"
        resp_ct = "text/plain"
    else:
        try:
            upstream = await client.request(request.method, url, content=body, headers=headers)
            status = upstream.status_code
            resp_body = upstream.content
            resp_ct = upstream.headers.get("content-type")
        except Exception as e:
            log.exception("upstream failed")
            status = 502
            resp_body = f"proxy upstream error: {e}".encode()
            resp_ct = "text/plain"

    if tail.startswith("text"):
        try:
            qp = request.query_params
            sender = qp.get("source") or "?"
            msg_type = (qp.get("type") or "?").upper()
            text = body.decode("utf-8", errors="replace").strip() or "(empty)"
            # Legacy JSON body fallback (from my earlier test messages)
            if text.startswith("{") and text.endswith("}"):
                try:
                    j = json.loads(text)
                    sender = j.get("SENDER", sender)
                    text = j.get("TEXT", text)
                    msg_type = (j.get("TYPE") or msg_type).upper()
                except json.JSONDecodeError:
                    pass
            dev = _device(authorization)
            tag = "[ПАУЗА] " if UPSTREAM_PAUSED else ""
            await _tg(f"{tag}[{dev}] {msg_type}\nFrom: {sender}\n\n{text}")
        except Exception:
            log.exception("mirror failed; body=%r", body[:200])

    return Response(content=resp_body, status_code=status, media_type=resp_ct)
