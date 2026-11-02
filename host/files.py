"""Send files between the phone/tablet and the PC.

Routes (all need the session token, as ?token= or an X-Token header):
  GET  /api/files/list?path=...   folder listing; no path = shortcuts (Desktop, Documents, ...)
  GET  /api/files/get?path=...    download one file
  POST /api/files/upload?dir=...  multipart upload, streamed to disk

Anyone with the PIN can already control the whole PC, so file access doesn't
add new reach; it just makes moving files practical.
"""

import os
import string
import sys
from pathlib import Path
from urllib.parse import quote, unquote

from aiohttp import web

MAX_UPLOAD = 8 * 1024 ** 3  # 8 GB per file


def downloads_dir():
    return Path.home() / "Downloads"


def places():
    home = Path.home()
    out = []
    for name in ("Desktop", "Documents", "Downloads", "Pictures", "Videos", "Music"):
        p = home / name
        if p.is_dir():
            out.append({"name": name, "path": str(p)})
    # OneDrive often moves Desktop/Documents; offer it too when present
    one = os.environ.get("OneDrive")
    if one and Path(one).is_dir():
        out.append({"name": "OneDrive", "path": one})
    out.append({"name": "Home", "path": str(home)})
    if sys.platform == "win32":
        for letter in string.ascii_uppercase:
            root = f"{letter}:\\"
            if os.path.isdir(root):
                out.append({"name": f"Drive {letter}:", "path": root})
    else:
        out.append({"name": "Computer", "path": "/"})
    return out


def safe_name(name):
    """Just the file name, without folders or characters Windows refuses."""
    if "%" in name:  # some clients percent-encode non-ASCII names
        name = unquote(name)
    name = name.replace("\\", "/").split("/")[-1].strip()
    name = "".join("_" if c in '<>:"|?*' or ord(c) < 32 else c for c in name).strip(" .")
    return name or "file"


def unique_path(folder, name):
    p = folder / name
    stem, suffix, n = p.stem, p.suffix, 1
    while p.exists():
        n += 1
        p = folder / f"{stem} ({n}){suffix}"
    return p


def add_routes(app, auth):
    def check(request):
        token = request.headers.get("X-Token") or request.query.get("token", "")
        if not auth.check(token):
            raise web.HTTPUnauthorized()

    async def list_dir(request):
        check(request)
        path = request.query.get("path", "")
        if not path:
            return web.json_response({"path": "", "parent": None, "places": places(), "entries": []})
        p = Path(path)
        if not p.is_dir():
            return web.json_response({"error": "That folder doesn't exist."}, status=404)
        entries = []
        try:
            with os.scandir(p) as it:
                for e in it:
                    if e.name.startswith(".") or e.name.lower() in ("desktop.ini", "thumbs.db", "$recycle.bin"):
                        continue
                    try:
                        is_dir = e.is_dir()
                        st = e.stat()
                    except OSError:
                        continue
                    entries.append({"name": e.name, "dir": is_dir, "size": None if is_dir else st.st_size,
                                    "mtime": int(st.st_mtime)})
        except PermissionError:
            return web.json_response({"error": "Windows doesn't allow opening that folder."}, status=403)
        entries.sort(key=lambda x: (not x["dir"], x["name"].lower()))
        parent = str(p.parent) if p.parent != p else ""
        return web.json_response({"path": str(p), "parent": parent, "entries": entries})

    async def get_file(request):
        check(request)
        p = Path(request.query.get("path", ""))
        if not p.is_file():
            raise web.HTTPNotFound()
        resp = web.FileResponse(p)
        resp.headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(p.name)}"
        return resp

    async def upload(request):
        check(request)
        folder = Path(request.query.get("dir") or downloads_dir())
        if not folder.is_dir():
            return web.json_response({"error": "That folder doesn't exist."}, status=404)
        reader = await request.multipart()
        saved = []
        while True:
            part = await reader.next()
            if part is None:
                break
            if not part.filename:
                continue
            dest = unique_path(folder, safe_name(part.filename))
            tmp = dest.with_name(dest.name + ".part")
            size = 0
            try:
                with open(tmp, "wb") as f:
                    while True:
                        chunk = await part.read_chunk(1024 * 1024)
                        if not chunk:
                            break
                        size += len(chunk)
                        if size > MAX_UPLOAD:
                            raise ValueError("file too large")
                        f.write(chunk)
                os.replace(tmp, dest)
            except Exception as e:
                try:
                    tmp.unlink()
                except OSError:
                    pass
                return web.json_response({"error": f"Upload failed: {e}", "saved": saved}, status=500)
            print(f"received file: {dest} ({size} bytes)")
            saved.append({"name": dest.name, "size": size})
        return web.json_response({"saved": saved, "dir": str(folder)})

    app.router.add_get("/api/files/list", list_dir)
    app.router.add_get("/api/files/get", get_file)
    app.router.add_post("/api/files/upload", upload)
