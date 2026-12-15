"""Draw a level's picture from its file, without the game (api/levelrender/render.py).

The renderer reads an art kit exported once from the game. The kit is game art, so it never goes in this
repository and is never served: it is uploaded once into LVLNet's own database (PUT /render-kit with the API
key, api/routes/render_kit.py; tools/upload_render_kit.py does it), and each start unpacks it into a temporary
folder. LEVEL_RENDER_KIT, a folder that holds the kit, wins when set (local runs). Without a kit nothing is
drawn and code submissions fail with a clear reason.

The output matches the game's own Imgur screenshot (QuickSaver.GetCurrentSceneScreenshotHighRes at 50 px per
world unit, at most 2048 px a side, JPG 95). Only Blank Level levels are drawn for now (95% of levels).
"""
import asyncio
import hashlib
import io
import os
import tempfile
import threading
import zipfile
import xml.etree.ElementTree as ET

from .levelrender import render as _render

MAX_XML_BYTES = 8 * 1024 * 1024
MAX_BLOCKS = 30000
DRAWN_SCENES = ("BlankLevel",)
MAX_KIT_ZIP_BYTES = 150 * 1024 * 1024
MAX_KIT_UNPACKED_BYTES = 500 * 1024 * 1024

_kit = None
_stored_kit_dir = None        # the uploaded kit, unpacked (use_stored_kit)
_kit_lock = threading.Lock()
_render_lock = asyncio.Lock()


class RenderRefused(Exception):
    """The level can't be drawn: a reason a person can read."""


def _kit_dir():
    folder = os.getenv("LEVEL_RENDER_KIT", "").strip()
    return folder or _stored_kit_dir


def unpack_kit(data: bytes) -> str:
    """Check a zip of the kit and unpack it into a temporary folder named after its contents. Returns the folder
    that holds kit.json (the zip's root, or its one top folder). RenderRefused for a zip that isn't a kit."""
    if len(data) > MAX_KIT_ZIP_BYTES:
        raise RenderRefused("the kit's zip is too big")
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise RenderRefused("that isn't a zip")
    with z:
        infos = z.infolist()
        if sum(i.file_size for i in infos) > MAX_KIT_UNPACKED_BYTES:
            raise RenderRefused("the kit's zip unpacks too big")
        names = [i.filename for i in infos]
        if "kit.json" in names:
            top = ""
        else:
            tops = {n.split("/", 1)[0] for n in names if n.endswith("/kit.json") and n.count("/") == 1}
            if len(tops) != 1:
                raise RenderRefused("the zip has no kit.json at its root or in its one top folder")
            top = tops.pop()
        target = os.path.join(tempfile.gettempdir(), "lvlnet-render-kit", hashlib.sha256(data).hexdigest()[:16])
        base = os.path.realpath(target)
        for n in names:
            full = os.path.realpath(os.path.join(target, n))
            if full != base and not full.startswith(base + os.sep):
                raise RenderRefused("the kit's zip has a path outside its folder")
        if not os.path.exists(os.path.join(target, top, "kit.json")):
            z.extractall(target)
    return os.path.join(target, top) if top else target


def use_stored_kit(folder: str):
    """Draw with the kit unpacked in `folder` from now on (a kit stored in LVLNet's database)."""
    global _stored_kit_dir, _kit
    with _kit_lock:
        _stored_kit_dir = folder
        _kit = None


def kit_source():
    """Where the kit comes from: "folder" (LEVEL_RENDER_KIT), "database" (uploaded), or None."""
    if os.getenv("LEVEL_RENDER_KIT", "").strip():
        return "folder"
    return "database" if _stored_kit_dir else None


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
    return kit_source() is not None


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
