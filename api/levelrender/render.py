#!/usr/bin/env python3
"""Draw an Ultimate Chicken Horse level file without the game.

    python render.py LEVEL.snapshot --kit KITDIR -o out.jpg [--ppu 50 --max 2048] [--quality 95]

LEVEL is a level file as the game stores it (LZMA, .c.snapshot) or its XML. KITDIR is an art kit made in a test copy
by export.cs (pieces, kit.json, scene.json) and backgrounds.cs (backgrounds.json, bg/). Game art lives only in the kit,
never in this repo. Only Blank Level is drawn for now. README.md has the lighting model and what is left out.
"""
import argparse
import json
import lzma
import math
import os
import sys
import xml.etree.ElementTree as ET

import numpy as np
from PIL import Image

LIT_ADDITIVE = "LitSprite_Material Additive"
WRAP = 13000  # GameState.CurrentSortOrderNumber: +100 per call, back to 0 at 13000
SCENE_IDS = {"GoalBlock": 2, "StartPlank": 11}  # Blank Level's own pieces' placeableIDs (kits before scene "id")


def read_level(path):
    data = open(path, "rb").read()
    if data.lstrip()[:1] != b"<":
        data = lzma.decompress(data, format=lzma.FORMAT_ALONE)
    return ET.fromstring(data.decode("utf-8"))


def f32(x):
    return float(np.float32(x))


def ceil_f32(x):
    return int(math.ceil(np.float32(x)))


class Kit:
    def __init__(self, d):
        self.dir = d
        k = json.load(open(os.path.join(d, "kit.json"), encoding="utf-8"))
        self.ppu = float(k["ppu"])
        self.light_scale = float(k.get("lightScale", 1.0))
        self.pieces = {p["index"]: p for p in k["pieces"] if "error" not in p}
        scene = k.get("scene", [])
        sp = os.path.join(d, "scene.json")
        if os.path.exists(sp):
            scene = json.load(open(sp, encoding="utf-8"))["scene"]
        self.scene = {s["path"]: s for s in scene if "error" not in s}
        self.markers = k["markers"]
        b = json.load(open(os.path.join(d, "backgrounds.json"), encoding="utf-8"))
        self.bg_ppu = float(b["ppu"])
        self.bg_area = b["area"]
        self.backgrounds = {x["type"]: x for x in b["backgrounds"] if "error" not in x}
        self.edges, self.edge_ppu = [], 1.0
        ep = os.path.join(d, "edges.json")
        if os.path.exists(ep):
            ej = json.load(open(ep, encoding="utf-8"))
            self.edges, self.edge_ppu = ej["edges"], float(ej["ppu"])
        self._comps = {}
        self._bg = {}

    def _png(self, name):
        p = os.path.join(self.dir, "img", name + ".png")
        return np.asarray(Image.open(p).convert("RGBA"), dtype=np.float32) / 255.0

    def comps(self, img, colourable):
        """The parts of one render group, each premultiplied, flipped so row 0 is the top:
        a alpha; U unlit; A lit-additive albedo; P plain-lit albedo; G gradient coverage; *k the same coloured black."""
        key = (img, colourable)
        c = self._comps.get(key)
        if c is not None:
            return c
        ls = self.light_scale
        r0, rh, rl, rg = (self._png(img + s) for s in ("_r0", "_rh", "_rl", "_rg"))
        c = {"a": r0[..., 3:4].copy(), "U": r0[..., :3], "A": (rh - rl)[..., :3] / (0.6 * ls)}
        c["P"] = (rl - r0)[..., :3] / ls - 0.4 * c["A"]
        c["G"] = (rg - rl)[..., :3] / (0.8 * ls)
        if colourable and os.path.exists(os.path.join(self.dir, "img", img + "_r0k.png")):
            r0k, rhk, rlk = (self._png(img + s) for s in ("_r0k", "_rhk", "_rlk"))
            c["Uk"] = r0k[..., :3]
            c["Ak"] = (rhk - rlk)[..., :3] / (0.6 * ls)
            c["Pk"] = (rlk - r0k)[..., :3] / ls - 0.4 * c["Ak"]
        self._comps[key] = c
        return c

    def background(self, t):
        b = self.backgrounds.get(t) or self.backgrounds[1]
        im = self._bg.get(b["type"])
        if im is None:
            im = Image.open(os.path.join(self.dir, "bg", b["img"] + ".png")).convert("RGB")
            self._bg[b["type"]] = im
        return b, im


def orient(arr, sx, sy, quarter):
    if sx < 0:
        arr = arr[:, ::-1]
    if sy < 0:
        arr = arr[::-1]
    return np.rot90(arr, quarter) if quarter else arr


def orient_rect(x0, y0, w, h, sx, sy, quarter):
    """A local pixel rect (x0, y0 = bottom-left, y up) after scale then a quarter-turn rotation, as Unity applies them."""
    if sx < 0:
        x0 = -(x0 + w)
    if sy < 0:
        y0 = -(y0 + h)
    for _ in range(quarter):  # (x, y) -> (-y, x)
        x0, y0, w, h = -(y0 + h), x0, h, w
    return x0, y0, w, h


def interp_weights(src, size, shrink=1.0):
    """Tent-filter weights sampling texel centres 0..size-1 (outside is transparent), cropped to the texels they touch:
    returns (W, lo) with W len(src) x (hi - lo). shrink = source texels per output pixel: at 1 or less this is bilinear;
    above, the tent widens to cover them all, like the game's mip-mapped sampling."""
    n = len(src)
    r = max(1.0, float(shrink))
    k = np.arange(-int(math.ceil(r)), int(math.ceil(r)) + 1)
    idx = np.floor(src).astype(np.int64)[:, None] + k[None, :]
    wt = np.maximum(0.0, 1.0 - np.abs(idx - src[:, None]) / r).astype(np.float32)
    wt /= np.maximum(wt.sum(axis=1, keepdims=True), 1e-12)
    ok = (idx >= 0) & (idx < size) & (wt > 0)
    if not ok.any():
        return np.zeros((n, 1), np.float32), 0
    lo, hi = int(idx[ok].min()), int(idx[ok].max()) + 1
    W = np.zeros((n, hi - lo), np.float32)
    rows = np.broadcast_to(np.arange(n)[:, None], idx.shape)
    np.add.at(W, (rows[ok], idx[ok] - lo), wt[ok])
    return W, lo


class Frame:
    """The game's screenshot camera (QuickSaver.GetCurrentSceneScreenshotHighRes) over Blank Level's thumbnail bounds."""

    def __init__(self, left, right, top, bottom, ppu, max_x=0, max_y=0):
        sx, sy = f32(right - left), f32(top - bottom)
        self.cx, self.cy = (left + right) / 2.0, (top + bottom) / 2.0
        W, H = ceil_f32(sx * ppu), ceil_f32(sy * ppu)
        ppu = f32(ppu)
        if max_x > 0 and W > max_x:
            s = np.float32(max_x) / np.float32(W)
            W, H, ppu = ceil_f32(np.float32(W) * s), ceil_f32(np.float32(H) * s), f32(np.float32(ppu) * s)
        if max_y > 0 and H > max_y:
            s = np.float32(max_y) / np.float32(H)
            W, H, ppu = ceil_f32(np.float32(W) * s), ceil_f32(np.float32(H) * s), f32(np.float32(ppu) * s)
        W += W % 2
        H += H % 2
        self.W, self.H, self.ppu = W, H, ppu
        self.canvas = np.ones((H, W, 3), np.float32)  # the camera clears to white

    def world_x(self, X):
        return self.cx + (X + 0.5 - self.W / 2.0) / self.ppu

    def world_y(self, Y):
        return self.cy + (self.H / 2.0 - Y - 0.5) / self.ppu

    def draw(self, img, left, top, src_ppu):
        """Composite premultiplied RGBA img (row 0 at world y = top, column 0 at world x = left) over the canvas."""
        h, w = img.shape[:2]
        right, bottom = left + w / src_ppu, top - h / src_ppu
        pad = 1.0 / src_ppu
        X0 = max(0, int(math.floor((left - pad - self.cx) * self.ppu + self.W / 2.0)))
        X1 = min(self.W, int(math.ceil((right + pad - self.cx) * self.ppu + self.W / 2.0)) + 1)
        Y0 = max(0, int(math.floor((self.cy - top - pad) * self.ppu + self.H / 2.0)))
        Y1 = min(self.H, int(math.ceil((self.cy - bottom + pad) * self.ppu + self.H / 2.0)) + 1)
        if X0 >= X1 or Y0 >= Y1:
            return
        Wx, xl = interp_weights((self.world_x(np.arange(X0, X1)) - left) * src_ppu - 0.5, w, src_ppu / self.ppu)
        Wy, yl = interp_weights((top - self.world_y(np.arange(Y0, Y1))) * src_ppu - 0.5, h, src_ppu / self.ppu)
        sub = img[yl:yl + Wy.shape[1], xl:xl + Wx.shape[1]]
        tmp = np.tensordot(Wy, sub, axes=(1, 0))  # (nY, w, 4)
        out = np.einsum("yxc,Xx->yXc", tmp, Wx)
        dst = self.canvas[Y0:Y1, X0:X1]
        self.canvas[Y0:Y1, X0:X1] = out[..., :3] + dst * (1.0 - out[..., 3:4])

    def draw_opaque(self, im, left, top, src_ppu):
        """Replace the canvas with an opaque Pillow RGB image (row 0 at world y = top), white outside it, bilinear like
        the game's own sampling; Pillow samples at pixel centres."""
        a = src_ppu / self.ppu
        c = (self.cx - left - self.W / (2.0 * self.ppu)) * src_ppu
        f = (top - self.cy - self.H / (2.0 * self.ppu)) * src_ppu
        out = im.transform((self.W, self.H), Image.AFFINE, (a, 0.0, c, 0.0, a, f), resample=Image.BILINEAR, fillcolor=(255, 255, 255))
        self.canvas = np.asarray(out, dtype=np.float32) / 255.0

    def draw_edge(self, img, side, mx, my, src_ppu):
        """One level edge: its cross-section (img, size x size around the marker mx, my) stretched along the edge."""
        n = img.shape[0]
        half = n / 2.0 / src_ppu
        if side in ("Left", "Right"):
            prof = img[n // 2]  # (n, 4), along x
            X0 = max(0, int(math.floor((mx - half - self.cx) * self.ppu + self.W / 2.0)))
            X1 = min(self.W, int(math.ceil((mx + half - self.cx) * self.ppu + self.W / 2.0)) + 1)
            if X0 >= X1:
                return
            Wx, xl = interp_weights((self.world_x(np.arange(X0, X1)) - (mx - half)) * src_ppu - 0.5, n, src_ppu / self.ppu)
            line = Wx @ prof[xl:xl + Wx.shape[1]]  # (nX, 4)
            dst = self.canvas[:, X0:X1]
            self.canvas[:, X0:X1] = line[None, :, :3] + dst * (1.0 - line[None, :, 3:4])
        else:
            prof = img[:, n // 2]
            Y0 = max(0, int(math.floor((self.cy - (my + half)) * self.ppu + self.H / 2.0)))
            Y1 = min(self.H, int(math.ceil((self.cy - (my - half)) * self.ppu + self.H / 2.0)) + 1)
            if Y0 >= Y1:
                return
            Wy, yl = interp_weights(((my + half) - self.world_y(np.arange(Y0, Y1))) * src_ppu - 0.5, n, src_ppu / self.ppu)
            line = Wy @ prof[yl:yl + Wy.shape[1]]  # (nY, 4)
            dst = self.canvas[Y0:Y1]
            self.canvas[Y0:Y1] = line[:, None, :3] + dst * (1.0 - line[:, None, 3:4])

    def image(self):
        return Image.fromarray(np.clip(np.rint(self.canvas * 255.0), 0, 255).astype(np.uint8), "RGB")


class Light:
    def __init__(self, bg):
        L = np.zeros(3, np.float32)
        for l in bg.get("lights", []):
            L += np.array(l["colour"], np.float32) * float(l["intensity"]) * float(l["ndotl"])
        self.L = L
        m = bg.get("materials", {}).get(LIT_ADDITIVE, {"gradient": [0, 0, 0], "top": -1e6, "bottom": -2e6})
        self.g = np.array(m["gradient"], np.float32)
        self.top, self.bottom = float(m["top"]), float(m["bottom"])

    def t(self, y):
        span = self.top - self.bottom
        return np.clip((y - self.bottom) / span if span != 0 else 1.0, 0.2, 1.0)


def shade(c, colour, light, ys):
    """Premultiplied RGBA of a group under the level's light; ys = world y of each row."""
    U, A, P = c["U"], c["A"], c["P"]
    if colour is not None and "Uk" in c:
        col = np.asarray(colour, np.float32)
        U = c["Uk"] + col * (U - c["Uk"])
        A = c["Ak"] + col * (A - c["Ak"])
        P = c["Pk"] + col * (P - c["Pk"])
    t = light.t(ys).astype(np.float32)[:, None, None]
    L = light.L
    rgb = U + L * (2.0 * t * A + (1.0 - t) * light.g * c["G"]) + L * P
    a = c["a"]
    return np.concatenate([np.clip(rgb, 0.0, 1.0), a], axis=2)


def quarter_of(rz):
    return int(round(float(rz) / 90.0)) % 4


def attr(e, name, default=0.0):
    v = e.get(name)
    try:
        return float(v) if v is not None else default
    except ValueError:
        return default


def render(root, kit, ppu=50.0, max_x=2048, max_y=2048, sort_start=0, report=None, game_order=False):
    """game_order False (the default): the start plank and the goal draw under every piece on their sorting layer,
    so pieces built over them show on top. True: the game's own order (the plank above the pieces), to compare
    with the game's screenshots."""
    if root.get("levelSceneName") != "BlankLevel":
        raise SystemExit("only Blank Level is drawn so far (this level is %s)" % root.get("levelSceneName"))
    moved, destroyed, blocks = {}, set(), []
    for e in root:
        if e.tag == "moved":
            moved[e.get("path")] = e
        elif e.tag == "destroyed":
            destroyed.add(e.get("path"))
        elif e.tag == "block":
            blocks.append(e)

    # Frame: the walls' and ceiling's markers, moved with their owners.
    edge = {}
    for name, m in kit.markers.items():
        mx, my = m["pos"]
        e = moved.get(m["owner"])
        if e is not None:
            mx += attr(e, "pX") - m["ownerPos"][0]
            my += attr(e, "pY") - m["ownerPos"][1]
        edge[name] = (mx, my)
    frame = Frame(edge["Left"][0], edge["Right"][0], edge["Top"][1], edge["Bottom"][1], ppu, max_x, max_y)

    bgtype = int(attr(root, "customLevelBackground", 1)) if root.get("customLevelBackground") else 1
    bg, bgimg = kit.background(bgtype if bgtype in kit.backgrounds else 1)
    light = Light(bg)
    area = kit.bg_area
    frame.draw_opaque(bgimg, area[0], area[3], kit.bg_ppu)

    # Draw list: (sorting layer, order, sequence, what).
    items = []
    seq = 0
    # The level's own pieces. A block with a scene piece's placeableID is that piece, placed like any block
    # (QuickSaver.RestoreSaveables reuses it), so the scene copy is skipped. The start plank is placed again after
    # every block, with the walls, in no fixed order among them: 100-500 above the last block's base (seen in 11 levels).
    block_ids = {e.get("placeableID") for e in blocks}
    scene_items = []
    first = []   # the start plank's and the goal's groups, wherever they come from (game_order False)
    first_ids = {str(s.get("id", SCENE_IDS.get(path))) for path, s in kit.scene.items() if path in SCENE_IDS}
    for path, s in kit.scene.items():
        if path in destroyed or str(s.get("id", SCENE_IDS.get(path))) in block_ids:
            continue
        x, y = s["home"]
        rz = s.get("homeRot", 0)
        e = moved.get(path)
        if e is not None:
            x, y, rz = attr(e, "pX"), attr(e, "pY"), attr(e, "rZ")
        for g in s["groups"]["list"]:
            it = [g["layer"], s["base"] + g["order"][0], seq, g, (x, y, quarter_of(rz), 1, 1), None, False]
            if path == "StartPlank":
                scene_items.append(it)
            if path in SCENE_IDS:
                first.append(it)
            items.append(it)
            seq += 1

    by_scene_id = {}
    for e in blocks:
        by_scene_id[e.get("sceneID")] = e
    subs_of = {}
    for e in blocks:
        if e.get("subElementName") and e.get("mainID") is not None:
            subs_of.setdefault(e.get("mainID"), {})[e.get("subElementName")] = e

    counter = sort_start
    missing = {}
    bases = {}
    base_of = {}

    def next_base():
        nonlocal counter
        counter += 100
        if counter >= WRAP:
            counter = 0
        return counter

    for e in blocks:
        if e.get("subElementName"):
            continue
        bid = int(attr(e, "blockID", -1))
        piece = kit.pieces.get(bid)
        if piece is None:
            missing[bid] = missing.get(bid, 0) + 1
            continue
        base = next_base()
        bases[e.get("placeableID")] = base
        base_of[e.get("sceneID")] = base
        colour = (attr(e, "colR"), attr(e, "colG"), attr(e, "colB")) if piece["colourable"] else None
        tf = (attr(e, "pX"), attr(e, "pY"), quarter_of(attr(e, "rZ")), 1 if attr(e, "sX", 1) >= 0 else -1, 1 if attr(e, "sY", 1) >= 0 else -1)
        for g in piece["groups"]["list"]:
            it = [g["layer"], base + g["order"][0], seq, g, tf, colour, piece["colourable"], e.get("sceneID"), g["order"][0]]
            if e.get("placeableID") in first_ids:
                first.append(it)
            items.append(it)
            seq += 1
        mine = subs_of.get(e.get("sceneID"), {})
        for s in piece["subs"]:
            off = ((s["base"] - piece["base"]) % WRAP) // 100
            sb = next_base() if off > 0 else base
            se = mine.get(s["name"])
            if se is None:
                continue  # a sub-element the file doesn't place is not drawn
            bases[se.get("placeableID")] = sb
            base_of[se.get("sceneID")] = sb
            scol = (attr(se, "colR"), attr(se, "colG"), attr(se, "colB")) if piece["colourable"] else None
            stf = (attr(se, "pX"), attr(se, "pY"), quarter_of(attr(se, "rZ")), 1 if attr(se, "sX", 1) >= 0 else -1, 1 if attr(se, "sY", 1) >= 0 else -1)
            for g in s["groups"]["list"]:
                items.append([g["layer"], sb + g["order"][0], seq, g, stf, scol, piece["colourable"], se.get("sceneID"), g["order"][0]])
                seq += 1

    # Linking (QuickSaver.LinkPlaceables, then Placeable.UpdateSortOrder): a piece attached to a parent takes the
    # parent's base + 1, + 2, ... in file order.
    count = {}
    for e in blocks:
        pid, sid = e.get("parentID"), e.get("sceneID")
        if pid is None or pid not in base_of or sid not in base_of:
            continue
        count[pid] = count.get(pid, 0) + 1
        base_of[sid] = base_of[pid] + count[pid]
        bases[e.get("placeableID")] = base_of[sid]
    for it in items:
        if len(it) > 7 and it[7] in base_of:
            it[1] = base_of[it[7]] + it[8]

    after = counter
    for _ in range(3):
        after = after + 100 if after + 100 < WRAP else 0
    for it in scene_items:
        it[1] = after + it[3]["order"][0]
    if not game_order:
        # Under everything on their layer: below the lowest base any piece can have (0), keeping their own order.
        for it in first:
            it[1] = -WRAP + it[3]["order"][0]

    # The level's edges (the walls', ceiling's and death pit's lines), at their markers.
    for e in kit.edges:
        mx, my = edge.get(e["side"], e["marker"])
        items.append((e["layer"], e["order"], seq, {"edge": e}, (mx, my, 0, 1, 1), None, False))
        seq += 1

    items.sort(key=lambda it: (it[0], it[1], it[2]))
    cache = {}
    kp = kit.ppu
    for layer, order, _, g, tf, colour, colourable, *_ in items:
        if "edge" in g:
            e = g["edge"]
            img = np.asarray(Image.open(os.path.join(kit.dir, "img", e["img"] + ".png")).convert("RGBA"), dtype=np.float32) / 255.0
            frame.draw_edge(img, e["side"], tf[0], tf[1], kit.edge_ppu)
            continue
        x, y, q, sx, sy = tf
        x0, y0, w, h = g["px"]
        ox0, oy0, ow, oh = orient_rect(x0, y0, w, h, sx, sy, q)
        left, top = x + ox0 / kp, y + (oy0 + oh) / kp
        ckey = (g["img"], sx, sy, q, colourable)
        c = cache.get(ckey)
        if c is None:
            base = kit.comps(g["img"], colourable)
            c = {k: np.ascontiguousarray(orient(v, sx, sy, q)) for k, v in base.items()}
            cache[ckey] = c
        ys = top - (np.arange(oh) + 0.5) / kp
        frame.draw(shade(c, colour, light, ys), left, top, kp)

    if report is not None:
        report.update({"counter": counter, "pieces": seq, "missing": missing, "bases": bases, "size": (frame.W, frame.H), "ppu": frame.ppu, "background": bg["name"]})
    return frame.image()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("level")
    ap.add_argument("--kit", required=True)
    ap.add_argument("-o", "--out", required=True)
    ap.add_argument("--ppu", type=float, default=50.0, help="pixels per world unit before the size cap (game: 50)")
    ap.add_argument("--max", type=int, default=2048, help="largest width/height, 0 for none (game: 2048)")
    ap.add_argument("--quality", type=int, default=95, help="JPG quality (game: 95)")
    ap.add_argument("--sort-start", type=int, default=0, help="the game's sort-order counter before the level loads")
    ap.add_argument("--game-order", action="store_true", help="the game's own draw order (start plank above the pieces); "
                    "by default the start plank and goal draw under the pieces")
    a = ap.parse_args(argv)
    kit = Kit(a.kit)
    rep = {}
    im = render(read_level(a.level), kit, a.ppu, a.max, a.max, a.sort_start, rep, a.game_order)
    if a.out.lower().endswith((".jpg", ".jpeg")):
        im.save(a.out, quality=a.quality)
    else:
        im.save(a.out)
    print("%s: %dx%d at %.3f px/unit, %s, %d groups%s" % (a.out, rep["size"][0], rep["size"][1], rep["ppu"], rep["background"], rep["pieces"],
                                                     (", unknown blockIDs %s" % rep["missing"]) if rep["missing"] else ""))


if __name__ == "__main__":
    main()
