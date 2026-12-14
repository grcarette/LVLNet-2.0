import logging

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from pydantic import BaseModel, Field

from api.utils import limiter, require_api_key
from ..auth import (
    SESSION_TTL_SECONDS,
    claim_for_compuch,
    create_session,
    register_or_verify_secret,
    set_compuch_claim,
    verify_compuch_ticket,
)
from .packs import ensure_account

logger = logging.getLogger("lvlnet.auth")

# Mounted with NO extra app-level prefix: the client calls exactly POST
# /auth/login (every route it uses is unprefixed, e.g. /packs/...).
router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/login")
@limiter.limit("20/minute")
async def login(
    request: Request,
    gsid: str = Form(...),
    secret: str = Form(...),
    clientVersion: str = Form(""),
):
    """Exchange the mod's (gsid, secret) credential pair for an opaque session
    token. Trust-on-first-use: the first login ever seen for a gsid registers
    the secret; every later login must present the same secret.

    Sent as application/x-www-form-urlencoded (Unity WWWForm):
    `gsid`, `secret` (client-generated 64-char hex), `clientVersion`.

    Responses:
      200 -> {"token": "<opaque>", "expiresIn": 3600, "registered": bool}
      400 -> missing/malformed fields (permanent; client must not retry)
      401 -> secret does not match the registered one (permanent)
      5xx -> transient; client may retry once
    """
    gsid = gsid.strip()
    secret = secret.strip()
    if not gsid or not secret:
        raise HTTPException(400, "gsid and secret are required")

    registered = await register_or_verify_secret(gsid, secret)
    await ensure_account(gsid)

    token = await create_session(gsid, clientVersion.strip())
    logger.info(
        "issued session for gsid %s (%s)",
        gsid,
        "first registration" if registered else "verified",
    )
    return {"token": token, "expiresIn": SESSION_TTL_SECONDS, "registered": registered}


@router.post("/compuch")
@limiter.limit("20/minute")
async def compuch_login(
    request: Request,
    ticket: str = Form(...),
    secret: str = Form(""),
    clientVersion: str = Form(""),
):
    """Log in with a compuch.gg ticket (api/auth.py tells the rules): the compuch.gg account is
    the login, no secret.

    Form fields: `ticket` (from compuch.gg's POST /api/game/v1/lvlnet/ticket) and
    `clientVersion`. A `secret` older clients send is ignored.

    Responses:
      200 -> {"token", "expiresIn", "gsid", "claimed": bool}
      401 -> {"detail": {"reason": "ticket" | "compuch", "message"}} (permanent for this ticket)
      503 -> compuch.gg logins are off (no COMPUCH_TICKET_KEY)
    """
    payload = verify_compuch_ticket(ticket)
    gsid = payload["gsid"]
    claimed = await claim_for_compuch(gsid, payload["sub"], str(payload.get("steam", "")))
    await ensure_account(gsid)
    token = await create_session(gsid, clientVersion.strip())
    logger.info("issued session for gsid %s (compuch.gg)", gsid)
    return {
        "token": token,
        "expiresIn": SESSION_TTL_SECONDS,
        "gsid": gsid,
        "claimed": claimed,
    }


class ClaimMove(BaseModel):
    user: str = Field(min_length=1, max_length=64)
    steam: str = Field("", max_length=32)


@router.put("/compuch/claims/{gsid}", dependencies=[Depends(require_api_key)])
async def move_compuch_claim(gsid: str, body: ClaimMove):
    """compuch.gg's admins (the API key): give `gsid` to compuch.gg account `user`, ending its
    open sessions. 200 {"gsid", "user", "existed": bool}."""
    gsid = gsid.strip()
    if not gsid or len(gsid) > 64:
        raise HTTPException(400, "bad gsid")
    existed = await set_compuch_claim(gsid, body.user, body.steam)
    return {"gsid": gsid, "user": body.user, "existed": existed}


@router.delete("/compuch/claims/{gsid}", dependencies=[Depends(require_api_key)])
async def free_compuch_claim(gsid: str):
    """compuch.gg's admins (the API key): free `gsid`, so the next compuch.gg account to log in
    with it claims it; its open sessions end. 200 {"gsid", "existed": bool}."""
    gsid = gsid.strip()
    if not gsid or len(gsid) > 64:
        raise HTTPException(400, "bad gsid")
    return {"gsid": gsid, "existed": await set_compuch_claim(gsid, None)}


@router.post("/steam")
async def steam_auth_gone(request: Request):
    """The Steam-ticket flow was removed (it requires a publisher Web API key
    for UCH's appid, which only the game's developer can hold). Old clients
    land here; 410 tells them unambiguously this is not transient."""
    raise HTTPException(410, "Steam auth has been replaced by POST /auth/login")