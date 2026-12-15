"""Draw a level's picture from its file, without the game (api/levelrender/render.py).

The renderer reads an art kit exported once from the game. The kit is game art, so it never goes in this
repository: point LEVEL_RENDER_KIT at its folder, or LEVEL_RENDER_KIT_URL at a zip of it, which is downloaded
once into a temporary folder. Without either, nothing is drawn and code submissions fail with a clear reason.

The output matches the game's own Imgur screenshot (QuickSaver.GetCurrentSceneScreenshotHighRes at 50 px per
world unit, at most 2048 px a side, JPG 95). Only Blank Level levels are drawn for now (95% of levels).
"""
import asyncio
import io
import os
import tempfile
import threading
import urllib.request
import zipfile
import xml.etree.ElementTree as ET

from .levelrender import render as _render

MAX_XML_BYTES = 8 * 1024 * 1024
MAX_BLOCKS = 30000
DRAWN_SCENES = ("BlankLevel",)

_kit = None
_kit_lock = threading.Lock()
_render_lock = asyncio.Lock()


class RenderRefused(Exception):
    """The level can't be drawn: a reason a person can read."""


def _kit_dir():
    folder = os.getenv("LEVEL_RENDER_KIT", "").strip()
    if folder:
        return folder
    url = os.getenv("LEVEL_RENDER_KIT_URL", "").strip()
    if not url:
        return None
    target = os.path.join(tempfile.gettempdir(), "lvlnet-render-kit")
    if not os.path.exists(os.path.join(target, "kit.json")):
        with urllib.request.urlopen(url, timeout=120) as r:
            data = r.read()
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for name in z.namelist():
                full = os.path.realpath(os.path.join(target, name))
                if not full.startswith(os.path.realpath(target) + os.sep):
                    raise RenderRefused("the art kit's zip has a path outside its folder")
            z.extractall(target)
        # A zip of the kit folder itself holds one top folder: use it.
        if not os.path.exists(os.path.join(target, "kit.json")):
            subs = [d for d in os.listdir(target) if os.path.isdir(os.path.join(target, d))]
            if len(subs) == 1 and os.path.exists(os.path.join(target, subs[0], "kit.json")):
                return os.path.join(target, subs[0])
    return target


def _get_kit():
    global _kit
    with _kit_lock:
        if _kit is None:
            d = _kit_dir()
            if d is None or not os.path.exists(os.path.join(d, "kit.json")):
                raise RenderRefused("level pictures aren't set up on this server (no art kit)")
            _kit = _render.Kit(d)
        return _kit


def available() -> bool:
    return bool(os.getenv("LEVEL_RENDER_KIT", "").strip() or os.getenv("LEVEL_RENDER_KIT_URL", "").strip())


def parse_level(xml_text: str):
    """The level's XML, checked: size, no DTD (no entities), a <scene> root, a sane block count."""
    raw = xml_text.encode("utf-8")
    if len(raw) > MAX_XML_BYTES:
        raise RenderRefused("the level file is too big")
    upper = raw.upper()
    if b"<!DOCTYPE" in upper or b"<!ENTITY" in upper:
        raise RenderRefused("the level file isn't a level")
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        raise RenderRefused("the level file couldn't be read")
    if root.tag != "scene":
        raise RenderRefused("the level file isn't a level")
    if sum(1 for e in root if e.tag == "block") > MAX_BLOCKS:
        raise RenderRefused("the level has too many pieces to draw")
    return root


def scene_of(root) -> str:
    return root.get("levelSceneName") or ""


def _draw(root) -> bytes:
    if scene_of(root) not in DRAWN_SCENES:
        raise RenderRefused("only Blank Level levels can be pictured so far (this one is %s): post it with an Imgur link instead" % (scene_of(root) or "unknown"))
    kit = _get_kit()
    try:
        image = _render.render(root, kit, 50.0, 2048, 2048, 0, {})
    except SystemExit as e:  # the renderer refuses by SystemExit when run as a script
        raise RenderRefused(str(e))
    out = io.BytesIO()
    image.convert("RGB").save(out, format="JPEG", quality=95)
    return out.getvalue()


async def draw(root) -> bytes:
    """The level's picture as JPEG bytes. One at a time, off the event loop."""
    async with _render_lock:
        return await asyncio.to_thread(_draw, root)
