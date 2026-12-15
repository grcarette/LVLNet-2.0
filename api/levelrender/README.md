# Level pictures

`render.py` draws a level file the way the game's Imgur screenshot looks. It is a copy of
`tools/levelrender/render.py` in the CompUCH repository (branch `tools/level-render`): change it
there and copy it here, unchanged.

It needs the art kit, exported once from the game (`export.cs`, `backgrounds.cs` in that folder).
The kit is the game's art, so it is never committed here. On the server, set one of:

- `LEVEL_RENDER_KIT`: the kit's folder (holds `kit.json`, `backgrounds.json`, `bg/`, pieces), or
- `LEVEL_RENDER_KIT_URL`: a zip of that folder, downloaded once into a temporary folder.

Without either, `POST /levels/by-code` answers 503 and nothing else changes.
Only Blank Level levels are drawn for now; others fail with "post it with an Imgur link instead".

`api/level_render.py` wraps it for the API; `api/routes/fetch.py` is the by-code flow.
