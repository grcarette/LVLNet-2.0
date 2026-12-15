"""Upload the level-picture art kit to LVLNet (PUT /render-kit), where it is kept in LVLNet's database.

    python tools/upload_render_kit.py <LVLNet base URL> <path to the kit's zip>

The API key (PACKS_API_KEY on the server) is read from the PACKS_API_KEY environment variable, or asked for
(the typed key is shown). The kit is game art: never commit it, and keep the zip on your own computer.
Afterwards it prints LVLNet's GET /render-kit/status.
"""
import json
import os
import sys
import urllib.error
import urllib.request


def call(method, url, key, data=None):
    req = urllib.request.Request(url, data=data, method=method, headers={"X-API-Key": key, "Content-Type": "application/zip"})
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def main():
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    base, path = sys.argv[1].rstrip("/"), sys.argv[2]
    data = open(path, "rb").read()
    key = os.environ.get("PACKS_API_KEY") or input("LVLNet API key (PACKS_API_KEY): ").strip()
    print(f"Uploading {len(data) / 1048576:.1f} MB ...")
    status, body = call("PUT", base + "/render-kit", key, data)
    print(status, body)
    if status != 200:
        sys.exit(1)
    status, body = call("GET", base + "/render-kit/status", key)
    print("status:", json.dumps(json.loads(body), indent=1) if status == 200 else (status, body))


if __name__ == "__main__":
    main()
