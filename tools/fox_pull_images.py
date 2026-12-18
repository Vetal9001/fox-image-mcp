#!/usr/bin/env python3
"""Pull APPROVED images from fox-image-mcp into private project files (run in the render container).

Env:
  FOX_IMAGE_URL   https://fox-image-mcp.<subdomain>.workers.dev  (host allowed in the cloud environment)
  FOX_EXPORT_KEY  export key; leave unset when the environment injects it as a Network secret
                  (the proxy adds header x-export-key to requests for that host)
Usage: fox_pull_images.py [--ping] [dest_dir]     default dest: /mnt/project-files/fox-media/images/inbox/

Rules (FM-IMG-004):
  * the key goes only in a request header, never in a URL, never printed;
  * every image is verified: SHA-256 of the Base64 text against the server's record, Base64 decodes strictly,
    file signature matches the MIME type, the written file and its sidecar JSON are re-read and checked;
  * an existing file is never overwritten; it counts as done only if its bytes and sidecar match the server record;
  * POST /export/<id>/done is sent only after a successful check. Any failure -> exit code 1, nothing marked done.
"""
import base64, hashlib, json, os, sys, tempfile, urllib.error as ue, urllib.request as ur

BASE = os.environ.get("FOX_IMAGE_URL", "").rstrip("/")
KEY = os.environ.get("FOX_EXPORT_KEY")
args = [a for a in sys.argv[1:] if not a.startswith("--")]
DEST = args[0] if args else "/mnt/project-files/fox-media/images/inbox/"
MAGIC = {"image/jpeg": b"\xff\xd8\xff", "image/png": b"\x89PNG\r\n\x1a\n", "image/webp": b"RIFF"}

def req(method, path):
    h = {"User-Agent": "fox-pull/2"}
    if KEY: h["x-export-key"] = KEY
    r = ur.Request(BASE + path, method=method, data=b"" if method == "POST" else None, headers=h)
    with ur.urlopen(r, timeout=60) as resp:
        return resp.read(), {k.lower(): v for k, v in resp.headers.items()}

def sha(b): return hashlib.sha256(b).hexdigest()

def atomic_write(path, data):
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".part-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data); f.flush(); os.fsync(f.fileno())
        if os.path.exists(path): raise FileExistsError(path)   # never overwrite
        os.rename(tmp, path)
    finally:
        if os.path.exists(tmp): os.remove(tmp)

def verify_on_disk(path, meta):
    """True only if file bytes and sidecar JSON both match the server record."""
    try:
        data = open(path, "rb").read()
        side = json.load(open(path + ".json"))
    except (OSError, ValueError):
        return False
    return (sha(base64.b64encode(data)) == meta["b64_sha256"] and side.get("b64_sha256") == meta["b64_sha256"]
            and side.get("file_sha256") == sha(data) and side.get("id") == meta["id"])

def main():
    if not BASE: sys.exit("FOX_IMAGE_URL is not set")
    if "--ping" in sys.argv:
        try:
            body, _ = req("GET", "/export/ping"); print("export key accepted by the Worker:", json.loads(body).get("export_key") == "accepted")
        except ue.HTTPError as e:
            print("export key NOT accepted, HTTP", e.code); sys.exit(1)
        return
    os.makedirs(DEST, exist_ok=True)
    items = json.loads(req("GET", "/export/list")[0])
    ok = failed = 0
    for it in items:
        iid = it["id"]
        try:
            body, hd = req("GET", f"/export/{iid}")
            server_sha = hd.get("x-b64-sha256", "")
            mime = hd.get("x-image-mime", "")
            name = hd.get("x-image-name", "")
            if not (server_sha and server_sha == it.get("b64_sha256") == sha(body)):
                raise ValueError("Base64 SHA-256 does not match the server record")
            data = base64.b64decode(body, validate=True)
            if not data.startswith(MAGIC.get(mime, b"\x00\x00\x00\x00")):
                raise ValueError(f"file signature does not match {mime}")
            if not (name.startswith(iid + ".") and name.replace(".", "").isalnum()):
                raise ValueError("unexpected file name from server")
            path = os.path.join(DEST, f"{it['created'][:10]}_{it['preset']}_{name}")
            meta = {**it, "b64_sha256": server_sha, "file_sha256": sha(data), "bytes": len(data), "mime": mime,
                    "label": "AI illustration - not a real photograph"}
            if os.path.exists(path) or os.path.exists(path + ".json"):
                if not verify_on_disk(path, meta):
                    raise ValueError(f"existing file or sidecar differs from the server record; left untouched: {path}")
                print("already present and verified:", path)
            else:
                atomic_write(path, data)
                atomic_write(path + ".json", json.dumps(meta, indent=1).encode())
                if not verify_on_disk(path, meta):
                    raise ValueError("re-read check failed after writing")
                print("saved and verified:", path)
            req("POST", f"/export/{iid}/done")
            ok += 1
        except Exception as e:   # one bad image must not stop the rest, and must not be marked done
            failed += 1
            print(f"FAILED {iid}: {e}", file=sys.stderr)
    print(f"{ok} verified, {failed} failed, destination {DEST}")
    sys.exit(1 if failed else 0)

if __name__ == "__main__":
    main()
