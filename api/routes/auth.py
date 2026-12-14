import logging

from fastapi import APIRouter, Form, HTTPException, Request

from api.utils import limiter
from ..auth import (
    SESSION_TTL_SECONDS,
    claim_for_compuch,
    create_session,
    register_or_verify_secret,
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
    """Log in with a compuch.gg ticket in place of a secret (api/auth.py tells the rules).

    Form fields: `ticket` (from compuch.gg's POST /api/game/v1/lvlnet/ticket), optionally the
    game's `secret` (registered when the gsid has none) and `clientVersion`.

    Responses:
      200 -> {"token", "expiresIn", "gsid", "claimed": bool, "secret": "registered" | "verified"
             | "other" | "none"}
      401 -> {"detail": {"reason": "ticket" | "secret" | "compuch", "message"}} (permanent for
             this ticket and secret)
      503 -> compuch.gg logins are off (no COMPUCH_TICKET_KEY)
    """
    payload = verify_compuch_ticket(ticket)
    gsid = payload["gsid"]
    claimed, secret_state = await claim_for_compuch(
        gsid, payload["sub"], str(payload.get("steam", "")), secret.strip()
    )
    await ensure_account(gsid)
    token = await create_session(gsid, clientVersion.strip())
    logger.info("issued session for gsid %s (compuch.gg)", gsid)
    return {
        "token": token,
        "expiresIn": SESSION_TTL_SECONDS,
        "gsid": gsid,
        "claimed": claimed,
        "secret": secret_state,
    }


@router.post("/steam")
async def steam_auth_gone(request: Request):
    """The Steam-ticket flow was removed (it requires a publisher Web API key
    for UCH's appid, which only the game's developer can hold). Old clients
    land here; 410 tells them unambiguously this is not transient."""
    raise HTTPException(410, "Steam auth has been replaced by POST /auth/login")