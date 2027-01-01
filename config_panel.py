"""config_panel.py - Full-featured /config File Manager & Real-Time Editor for Hermes.

Stdlib only, low-RAM streaming (256 KB chunks), atomic saves, HTTP Range support for video/audio.
Mounted on keep_alive.py under /config and protected by webguard (UI_BASIC_AUTH).

Default root directory: /root (override via CONFIG_FS_ROOT env var).
Shows all hidden files and folders (dotfiles) by default, organized folder-wise.
"""
import errno
import fnmatch
import json
import mimetypes
import os
import re
import shutil
import socket
import stat
import threading
import time
from collections import deque
from urllib.parse import parse_qs, quote, urlsplit

try:
    import termd
except Exception:  # noqa: BLE001
    termd = None

CHUNK = 256 * 1024
MAX_TEXT_READ = 4 * 1024 * 1024  # 4 MB cap for inline text editor
MAX_LIST = 2000
MAX_TREE_DIRS = 500

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp", ".ico", ".avif"}
VIDEO_EXTS = {".mp4", ".webm", ".mov", ".m4v", ".ogv", ".mkv", ".avi"}
AUDIO_EXTS = {".mp3", ".wav", ".ogg", ".m4a", ".flac", ".aac", ".opus"}
PDF_EXTS = {".pdf"}
CODE_EXTS = {
    ".py", ".sh", ".bash", ".zsh", ".fish", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx",
    ".json", ".jsonc", ".yml", ".yaml", ".toml", ".ini", ".cfg", ".conf", ".env",
    ".html", ".htm", ".css", ".scss", ".less", ".xml", ".sql", ".go", ".rs", ".c", ".h",
    ".cpp", ".hpp", ".java", ".kt", ".rb", ".php", ".pl", ".lua", ".r", ".swift", ".dart",
    ".md", ".markdown", ".txt", ".log", ".csv", ".tsv", ".dockerfile", ".makefile",
    ".gitignore", ".dockerignore", ".editorconfig", ".bashrc", ".profile", ".zshrc",
    ".vimrc", ".gitconfig", ".npmrc", ".pypirc", ".service", ".timer", ".rules", ".lock",
}
TEXT_NAMES = {
    "dockerfile", "makefile", "procfile", "readme", "license", "changelog",
    ".env", ".bashrc", ".profile", ".bash_profile", ".bash_logout", ".zshrc",
    ".gitignore", ".dockerignore", ".gitconfig", ".vimrc", ".nanorc", ".npmrc",
    "authorized_keys", "known_hosts", "config", "hosts", "crontab",
}

# Ensure common modern MIME types are registered
mimetypes.add_type("video/mp4", ".mp4")
mimetypes.add_type("video/webm", ".webm")
mimetypes.add_type("video/quicktime", ".mov")
mimetypes.add_type("image/webp", ".webp")
mimetypes.add_type("image/svg+xml", ".svg")
mimetypes.add_type("image/avif", ".avif")
mimetypes.add_type("audio/mpeg", ".mp3")
mimetypes.add_type("audio/wav", ".wav")
mimetypes.add_type("audio/ogg", ".ogg")
mimetypes.add_type("application/pdf", ".pdf")


class CfgErr(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code
        self.msg = msg


def _backup_soon():
    try:
        if termd is not None:
            termd.request_backup()
    except Exception:
        pass


def get_root():
    raw = os.environ.get("CONFIG_FS_ROOT", "/root") or "/root"
    return os.path.realpath(raw)


def resolve_path(rel_path):
    """Resolve a virtual path relative to CONFIG_FS_ROOT, preventing directory traversal."""
    root = get_root()
    p = (rel_path or "").strip()
    if p in ("", "/", "."):
        return root
    # Strip leading slashes so os.path.join stays inside root
    clean = p.lstrip("/")
    full = os.path.normpath(os.path.join(root, clean))
    if root != "/":
        if full != root and not full.startswith(root + os.sep):
            raise CfgErr(403, "Path outside root directory")
        # Check realpath if target exists, or parent realpath if creating
        check = full if os.path.lexists(full) else os.path.dirname(full)
        if os.path.lexists(check):
            real = os.path.realpath(check)
            if real != root and not real.startswith(root + os.sep):
                raise CfgErr(403, "Symlink points outside root directory")
    return full


def to_virt(full):
    root = get_root()
    rel = os.path.relpath(full, root)
    if rel == ".":
        return ""
    return rel.replace(os.sep, "/")


def _os_err(e):
    code = {
        errno.ENOENT: 404,
        errno.EEXIST: 409,
        errno.ENOTEMPTY: 409,
        errno.EACCES: 403,
        errno.EPERM: 403,
        errno.ENOSPC: 507,
        errno.EISDIR: 400,
        errno.ENOTDIR: 400,
    }.get(e.errno, 500)
    return CfgErr(code, e.strerror or str(e))


def classify_file(name, is_dir=False):
    if is_dir:
        return "dir", "inode/directory"
    low = name.lower()
    _, ext = os.path.splitext(low)
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    if ext in IMAGE_EXTS or mime.startswith("image/"):
        return "image", mime
    if ext in VIDEO_EXTS or mime.startswith("video/"):
        return "video", mime
    if ext in AUDIO_EXTS or mime.startswith("audio/"):
        return "audio", mime
    if ext in PDF_EXTS or mime == "application/pdf":
        return "pdf", "application/pdf"
    if ext in CODE_EXTS or low in TEXT_NAMES or low.startswith(".env.") or mime.startswith("text/"):
        return "code", mime if mime.startswith("text/") else "text/plain"
    return "binary", mime


def _looks_like_text(sample):
    if not sample:
        return True
    if b"\x00" in sample:
        return False
    try:
        sample.decode("utf-8")
        return True
    except UnicodeDecodeError:
        # Allow mostly printable bytes (latin-1 scripts/logs)
        non_text = sum(1 for b in sample if b < 9 or (13 < b < 32))
        return (non_text / max(len(sample), 1)) < 0.15


def _fmt_perms(mode):
    try:
        return stat.filemode(mode), oct(stat.S_IMODE(mode))[2:]
    except Exception:
        return "----------", "000"


def api_info():
    root = get_root()
    free, total = 0, 0
    exists = os.path.isdir(root)
    if exists:
        try:
            s = os.statvfs(root)
            free = s.f_bavail * s.f_frsize
            total = s.f_blocks * s.f_frsize
        except OSError:
            pass
    return {
        "ok": True,
        "root": root,
        "exists": exists,
        "host": socket.gethostname(),
        "free": free,
        "total": total,
        "ts": int(time.time()),
    }


def api_list(rel_path="", show_hidden=True):
    full = resolve_path(rel_path)
    if not os.path.exists(full):
        raise CfgErr(404, f"Directory not found: {rel_path or '/'}")
    if not os.path.isdir(full):
        raise CfgErr(400, "Not a directory")
    items = []
    truncated = False
    try:
        with os.scandir(full) as it:
            for e in it:
                if len(items) >= MAX_LIST:
                    truncated = True
                    break
                name = e.name
                is_hidden = name.startswith(".")
                if not show_hidden and is_hidden:
                    continue
                try:
                    st = e.stat(follow_symlinks=False)
                    is_link = stat.S_ISLNK(st.st_mode)
                    is_dir = e.is_dir(follow_symlinks=True) if is_link else stat.S_ISDIR(st.st_mode)
                    if is_link:
                        try:
                            st = e.stat()
                        except OSError:
                            pass
                    cat, mime = classify_file(name, is_dir)
                    perms_str, perms_oct = _fmt_perms(st.st_mode)
                    items.append({
                        "name": name,
                        "path": to_virt(os.path.join(full, name)),
                        "is_dir": is_dir,
                        "is_hidden": is_hidden,
                        "is_symlink": is_link,
                        "size": 0 if is_dir else st.st_size,
                        "mtime": int(st.st_mtime),
                        "category": cat,
                        "mime": mime,
                        "perms": perms_str,
                        "octal": perms_oct,
                    })
                except OSError:
                    items.append({
                        "name": name,
                        "path": to_virt(os.path.join(full, name)),
                        "is_dir": False,
                        "is_hidden": is_hidden,
                        "is_symlink": False,
                        "size": 0,
                        "mtime": 0,
                        "category": "binary",
                        "mime": "application/octet-stream",
                        "perms": "??????????",
                        "octal": "000",
                        "unreadable": True,
                    })
    except OSError as e:
        raise _os_err(e)

    # Sort folders first, then files, case-insensitive
    items.sort(key=lambda x: (0 if x["is_dir"] else 1, x["name"].lower()))
    cur_virt = to_virt(full)
    parent = None if cur_virt == "" else to_virt(os.path.dirname(full))
    return {
        "ok": True,
        "root": get_root(),
        "path": cur_virt,
        "parent": parent,
        "items": items,
        "truncated": truncated,
    }


def api_tree(rel_path="", show_hidden=True):
    """Return immediate child directories of rel_path for lazy sidebar tree."""
    full = resolve_path(rel_path)
    if not os.path.isdir(full):
        raise CfgErr(400, "Not a directory")
    dirs = []
    try:
        with os.scandir(full) as it:
            for e in it:
                if len(dirs) >= MAX_TREE_DIRS:
                    break
                name = e.name
                is_hidden = name.startswith(".")
                if not show_hidden and is_hidden:
                    continue
                try:
                    if e.is_dir(follow_symlinks=False):
                        sub_full = os.path.join(full, name)
                        has_children = False
                        try:
                            with os.scandir(sub_full) as sub_it:
                                for se in sub_it:
                                    if not show_hidden and se.name.startswith("."):
                                        continue
                                    try:
                                        if se.is_dir(follow_symlinks=False):
                                            has_children = True
                                            break
                                    except OSError:
                                        pass
                        except OSError:
                            pass
                        dirs.append({
                            "name": name,
                            "path": to_virt(sub_full),
                            "is_hidden": is_hidden,
                            "has_children": has_children,
                        })
                except OSError:
                    continue
    except OSError as e:
        raise _os_err(e)
    dirs.sort(key=lambda d: d["name"].lower())
    return {"ok": True, "path": to_virt(full), "dirs": dirs}


def api_search(rel_path="", q="", show_hidden=True, limit=300):
    full = resolve_path(rel_path)
    q_low = (q or "").strip().lower()
    if not q_low:
        return {"ok": True, "path": to_virt(full), "items": [], "truncated": False}
    use_glob = any(c in q_low for c in "*?[")
    limit = max(1, min(int(limit or 300), 1000))
    out = []
    truncated = False
    t0 = time.time()
    todo = deque([full])
    while todo and not truncated:
        if time.time() - t0 > 6.0:
            truncated = True
            break
        cur = todo.popleft()
        try:
            with os.scandir(cur) as it:
                entries = list(it)
        except OSError:
            continue
        entries.sort(key=lambda e: e.name.lower())
        for e in entries:
            name = e.name
            is_hidden = name.startswith(".")
            if not show_hidden and is_hidden:
                continue
            fp = os.path.join(cur, name)
            try:
                is_link = e.is_symlink()
                is_dir = e.is_dir(follow_symlinks=False)
            except OSError:
                continue
            if is_dir and not is_link:
                todo.append(fp)
            matched = fnmatch.fnmatchcase(name.lower(), q_low) if use_glob else (q_low in name.lower())
            if matched:
                try:
                    st = e.stat(follow_symlinks=False)
                    size, mt = (0 if is_dir else st.st_size), int(st.st_mtime)
                    perms_str, perms_oct = _fmt_perms(st.st_mode)
                except OSError:
                    size, mt, perms_str, perms_oct = 0, 0, "----------", "000"
                cat, mime = classify_file(name, is_dir)
                out.append({
                    "name": name,
                    "path": to_virt(fp),
                    "is_dir": is_dir,
                    "is_hidden": is_hidden,
                    "is_symlink": is_link,
                    "size": size,
                    "mtime": mt,
                    "category": cat,
                    "mime": mime,
                    "perms": perms_str,
                    "octal": perms_oct,
                })
                if len(out) >= limit:
                    truncated = True
                    break
    return {"ok": True, "path": to_virt(full), "items": out, "truncated": truncated}


def api_read(rel_path, force_text=False):
    full = resolve_path(rel_path)
    try:
        st = os.stat(full)
    except OSError as e:
        raise _os_err(e)
    if not stat.S_ISREG(st.st_mode):
        raise CfgErr(400, "Not a regular file")
    name = os.path.basename(full)
    cat, mime = classify_file(name, False)
    perms_str, perms_oct = _fmt_perms(st.st_mode)
    size = st.st_size

    # Read a sample first to detect binary vs text
    try:
        with open(full, "rb") as f:
            sample = f.read(8192)
    except OSError as e:
        raise _os_err(e)

    is_text_cat = cat in ("code",) or name.lower().endswith(".svg")
    is_binary = not (is_text_cat or _looks_like_text(sample))
    if force_text:
        is_binary = False

    if is_binary:
        # Return metadata + hex preview (first 512 bytes)
        hex_bytes = sample[:512]
        hex_lines = []
        for off in range(0, len(hex_bytes), 16):
            chunk = hex_bytes[off:off + 16]
            hx = " ".join(f"{b:02x}" for b in chunk)
            asc = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
            hex_lines.append(f"{off:08x}  {hx:<47}  |{asc}|")
        return {
            "ok": True,
            "path": to_virt(full),
            "name": name,
            "size": size,
            "mtime": int(st.st_mtime),
            "category": cat,
            "mime": mime,
            "perms": perms_str,
            "octal": perms_oct,
            "is_binary": True,
            "hex_preview": "\n".join(hex_lines),
        }

    if size > MAX_TEXT_READ:
        raise CfgErr(413, f"File too large for inline editor ({size} bytes; max {MAX_TEXT_READ} bytes). Use Download/Replace.")

    try:
        with open(full, "rb") as f:
            raw = f.read(MAX_TEXT_READ + 1)
    except OSError as e:
        raise _os_err(e)

    try:
        text = raw.decode("utf-8")
        encoding = "utf-8"
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
        encoding = "latin-1"

    return {
        "ok": True,
        "path": to_virt(full),
        "name": name,
        "size": size,
        "mtime": int(st.st_mtime),
        "category": "code" if force_text else (cat if cat != "binary" else "code"),
        "mime": mime,
        "perms": perms_str,
        "octal": perms_oct,
        "is_binary": False,
        "encoding": encoding,
        "content": text,
    }


def api_save(rel_path, content, create=False):
    full = resolve_path(rel_path)
    if full == get_root():
        raise CfgErr(400, "Cannot overwrite root directory")
    exists = os.path.lexists(full)
    if exists and os.path.isdir(full):
        raise CfgErr(400, "Target path is a directory")
    if not exists and not create:
        raise CfgErr(404, "File does not exist")
    parent = os.path.dirname(full)
    if not os.path.isdir(parent):
        raise CfgErr(404, "Parent directory does not exist")

    data = (content if isinstance(content, str) else "").encode("utf-8")
    tmp = os.path.join(parent, f".{os.path.basename(full)}.cfg{os.getpid()}-{threading.get_ident()}.tmp")
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        if exists:
            try:
                shutil.copymode(full, tmp)
            except OSError:
                pass
        os.replace(tmp, full)
        st = os.stat(full)
    except OSError as e:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise _os_err(e)

    _backup_soon()
    return {
        "ok": True,
        "path": to_virt(full),
        "size": st.st_size,
        "mtime": int(st.st_mtime),
    }


def api_mkdir(rel_path):
    full = resolve_path(rel_path)
    if full == get_root():
        raise CfgErr(400, "Invalid folder path")
    try:
        os.makedirs(full, exist_ok=False)
    except OSError as e:
        raise _os_err(e)
    _backup_soon()
    return {"ok": True, "path": to_virt(full)}


def api_rename(rel_path, new_name):
    full = resolve_path(rel_path)
    if full == get_root():
        raise CfgErr(400, "Cannot rename root directory")
    new_name = (new_name or "").strip()
    if not new_name or "/" in new_name or "\\" in new_name or new_name in (".", "..") or "\0" in new_name:
        raise CfgErr(400, "Invalid new name")
    dst = os.path.join(os.path.dirname(full), new_name)
    if os.path.lexists(dst):
        raise CfgErr(409, "A file or folder with that name already exists")
    try:
        os.rename(full, dst)
    except OSError as e:
        raise _os_err(e)
    _backup_soon()
    return {"ok": True, "old_path": to_virt(full), "new_path": to_virt(dst)}


def api_delete(rel_path):
    full = resolve_path(rel_path)
    if full == get_root() or full == "/":
        raise CfgErr(400, "Refusing to delete root directory")
    if not os.path.lexists(full):
        raise CfgErr(404, "Not found")
    try:
        if os.path.islink(full) or not os.path.isdir(full):
            os.remove(full)
        else:
            shutil.rmtree(full)
    except OSError as e:
        raise _os_err(e)
    _backup_soon()
    return {"ok": True, "deleted": to_virt(full)}


def _send_json(handler, obj, code=200):
    body = json.dumps(obj, separators=(",", ":")).encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    if handler.command != "HEAD":
        handler.wfile.write(body)


def _read_json_body(handler, limit=16 * 1024 * 1024):
    cl = handler.headers.get("Content-Length")
    try:
        n = int(cl or 0)
    except ValueError:
        raise CfgErr(400, "Invalid Content-Length")
    if n > limit:
        raise CfgErr(413, "Payload too large")
    raw = handler.rfile.read(n) if n > 0 else b"{}"
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError:
        raise CfgErr(400, "Invalid JSON body")


def _stream_raw(handler, q):
    full = resolve_path(q.get("path", ""))
    try:
        st = os.stat(full)
    except OSError as e:
        raise _os_err(e)
    if not stat.S_ISREG(st.st_mode):
        raise CfgErr(400, "Not a regular file")
    name = os.path.basename(full) or "file"
    _, mime = classify_file(name, False)
    size = st.st_size
    try:
        f = open(full, "rb")
    except OSError as e:
        raise _os_err(e)

    with f:
        start, end, code = 0, max(size - 1, 0), 200
        rng = handler.headers.get("Range")
        if rng and size > 0:
            m = re.match(r"bytes=(\d*)-(\d*)$", rng.strip())
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
                else:
                    start = max(size - int(m.group(2)), 0)
                if start >= size or start > end:
                    handler.send_response(416)
                    handler.send_header("Content-Range", f"bytes */{size}")
                    handler.send_header("Content-Length", "0")
                    handler.end_headers()
                    return
                code = 206
        length = 0 if size == 0 else max(end - start + 1, 0)
        handler.send_response(code)
        handler.send_header("Content-Type", mime)
        handler.send_header("Content-Length", str(length))
        handler.send_header("Accept-Ranges", "bytes")
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("X-Content-Type-Options", "nosniff")
        disp = "attachment" if q.get("dl") == "1" else "inline"
        handler.send_header("Content-Disposition", f"{disp}; filename*=UTF-8''{quote(name)}")
        if code == 206:
            handler.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        handler.end_headers()
        if handler.command == "HEAD" or length == 0:
            return
        f.seek(start)
        left = length
        while left > 0:
            buf = f.read(min(CHUNK, left))
            if not buf:
                break
            handler.wfile.write(buf)
            left -= len(buf)


def _stream_upload(handler, q):
    """Stream raw request body directly to target file path (used for both Upload New and Replace File)."""
    rel_path = q.get("path", "")
    overwrite = q.get("overwrite", "1") == "1"
    full = resolve_path(rel_path)
    if full == get_root():
        raise CfgErr(400, "Target file path required")
    cl = handler.headers.get("Content-Length")
    if cl is None or not cl.isdigit():
        raise CfgErr(411, "Content-Length required")
    total_len = int(cl)
    exists = os.path.lexists(full)
    if exists and not overwrite:
        raise CfgErr(409, "File already exists")
    if exists and os.path.isdir(full):
        raise CfgErr(400, "Target path is a directory")
    parent = os.path.dirname(full)
    if not os.path.isdir(parent):
        raise CfgErr(404, "Parent directory missing")

    tmp = os.path.join(parent, f".{os.path.basename(full)}.up{os.getpid()}-{threading.get_ident()}.tmp")
    left = total_len
    try:
        with open(tmp, "wb") as out:
            while left > 0:
                buf = handler.rfile.read(min(CHUNK, left))
                if not buf:
                    raise CfgErr(400, "Upload interrupted")
                out.write(buf)
                left -= len(buf)
        if exists:
            try:
                shutil.copymode(full, tmp)
            except OSError:
                pass
        os.replace(tmp, full)
        st = os.stat(full)
    except OSError as e:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise _os_err(e)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise

    _backup_soon()
    return {
        "ok": True,
        "path": to_virt(full),
        "name": os.path.basename(full),
        "size": st.st_size,
        "mtime": int(st.st_mtime),
        "replaced": exists,
    }


def _route_prefix(route):
    if route == "/config/files" or route.startswith("/config/files/"):
        return "/config/files"
    if route == "/files" or route.startswith("/files/"):
        return "/files"
    return None


def is_config_path(path):
    route = path.split("?", 1)[0]
    return _route_prefix(route) is not None


def handle(handler, method):
    """Main entrypoint called by keep_alive.PingHandler after authentication passes."""
    u = urlsplit(handler.path)
    route = u.path
    prefix = _route_prefix(route) or "/config/files"
    q = {k: v[0] for k, v in parse_qs(u.query, keep_blank_values=True).items()}
    try:
        if method in ("GET", "HEAD") and route in (prefix, prefix + "/"):
            body = CONFIG_HTML.encode("utf-8")
            handler.send_response(200)
            handler.send_header("Content-Type", "text/html; charset=utf-8")
            handler.send_header("Content-Length", str(len(body)))
            handler.send_header("Cache-Control", "no-store")
            handler.end_headers()
            if method != "HEAD":
                handler.wfile.write(body)
            return

        api_prefix = prefix + "/api/"
        if not route.startswith(api_prefix):
            raise CfgErr(404, "Not found")

        ep = route[len(api_prefix):]
        if method == "GET":
            if ep == "info":
                return _send_json(handler, api_info())
            if ep == "list":
                show_hidden = q.get("show_hidden", "1") != "0"
                return _send_json(handler, api_list(q.get("path", ""), show_hidden=show_hidden))
            if ep == "tree":
                show_hidden = q.get("show_hidden", "1") != "0"
                return _send_json(handler, api_tree(q.get("path", ""), show_hidden=show_hidden))
            if ep == "search":
                show_hidden = q.get("show_hidden", "1") != "0"
                return _send_json(handler, api_search(q.get("path", ""), q.get("q", ""), show_hidden=show_hidden))
            if ep == "read":
                force = q.get("force", "0") == "1"
                return _send_json(handler, api_read(q.get("path", ""), force_text=force))
            if ep == "raw":
                return _stream_raw(handler, q)
            raise CfgErr(404, "Unknown endpoint")

        if method == "HEAD" and ep == "raw":
            return _stream_raw(handler, q)

        if method in ("PUT", "POST") and ep == "upload":
            return _send_json(handler, _stream_upload(handler, q))

        if method == "POST":
            body = _read_json_body(handler)
            if ep == "save":
                return _send_json(handler, api_save(body.get("path", ""), body.get("content", ""), create=bool(body.get("create"))))
            if ep == "create":
                return _send_json(handler, api_save(body.get("path", ""), body.get("content", ""), create=True))
            if ep == "mkdir":
                return _send_json(handler, api_mkdir(body.get("path", "")))
            if ep == "rename":
                return _send_json(handler, api_rename(body.get("path", ""), body.get("new_name", "")))
            if ep == "delete":
                return _send_json(handler, api_delete(body.get("path", "")))
            raise CfgErr(404, "Unknown endpoint")

        raise CfgErr(405, "Method not allowed")
    except CfgErr as e:
        _send_json(handler, {"ok": False, "error": e.msg}, e.code)
    except (BrokenPipeError, ConnectionResetError, socket.timeout):
        handler.close_connection = True
    except Exception as e:  # noqa: BLE001
        _send_json(handler, {"ok": False, "error": f"{type(e).__name__}: {e}"[:240]}, 500)


# ── Self-contained SPA UI for /config ──
CONFIG_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Hermes /config/files — File Manager</title>
<style>
:root {
  --bg: #0b1120;
  --panel: #111827;
  --panel-2: #1e293b;
  --border: #263449;
  --border-hi: #38bdf8;
  --text: #f1f5f9;
  --muted: #94a3b8;
  --dim: #64748b;
  --accent: #38bdf8;
  --accent-bg: rgba(56, 189, 248, 0.14);
  --green: #34d399;
  --amber: #fbbf24;
  --red: #f87171;
  --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace;
  --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
}
* { box-sizing: border-box; margin: 0; padding: 0; }
html, body { height: 100%; background: var(--bg); color: var(--text); font-family: var(--sans); font-size: 13px; overflow: hidden; }
a { color: var(--accent); text-decoration: none; }
a:hover { text-decoration: underline; }
button { font-family: inherit; font-size: 12px; cursor: pointer; border: 1px solid var(--border); background: var(--panel-2); color: var(--text); border-radius: 6px; padding: 6px 10px; display: inline-flex; align-items: center; gap: 5px; transition: background .12s, border-color .12s; white-space: nowrap; }
button:hover { background: #29384f; border-color: #475569; }
button:disabled { opacity: .45; cursor: not-allowed; }
button.primary { background: #0284c7; border-color: #0ea5e9; color: #fff; font-weight: 600; }
button.primary:hover { background: #0ea5e9; }
button.success { background: #059669; border-color: #10b981; color: #fff; font-weight: 600; }
button.success:hover { background: #10b981; }
button.danger { background: #7f1d1d; border-color: #ef4444; color: #fecaca; }
button.danger:hover { background: #991b1b; }
button.icon-btn { padding: 4px 7px; font-size: 12px; background: transparent; border-color: transparent; }
button.icon-btn:hover { background: var(--panel-2); border-color: var(--border); }

.app { display: flex; flex-direction: column; height: 100vh; }

/* Top Bar */
.topbar { display: flex; align-items: center; gap: 10px; padding: 8px 14px; background: var(--panel); border-bottom: 1px solid var(--border); flex-wrap: wrap; }
.brand { display: flex; align-items: center; gap: 8px; font-weight: 700; font-size: 15px; color: var(--accent); margin-right: 4px; }
.root-pill { font-family: var(--mono); font-size: 11px; background: var(--accent-bg); color: var(--accent); border: 1px solid rgba(56,189,248,.35); border-radius: 999px; padding: 2px 9px; }
.disk-pill { font-size: 11px; color: var(--muted); background: var(--panel-2); border-radius: 999px; padding: 3px 9px; border: 1px solid var(--border); }
.search-wrap { flex: 1; min-width: 180px; max-width: 340px; position: relative; display: flex; align-items: center; }
.search-wrap input { width: 100%; background: var(--bg); color: var(--text); border: 1px solid var(--border); border-radius: 6px; padding: 6px 28px 6px 10px; font-size: 12px; outline: none; }
.search-wrap input:focus { border-color: var(--accent); }
.search-clear { position: absolute; right: 5px; background: transparent; border: 0; color: var(--muted); padding: 2px 5px; font-size: 13px; display: none; }
.topbar-actions { display: flex; align-items: center; gap: 6px; margin-left: auto; flex-wrap: wrap; }
.toggle-lbl { display: inline-flex; align-items: center; gap: 5px; font-size: 12px; color: var(--muted); cursor: pointer; padding: 4px 8px; border-radius: 6px; border: 1px solid var(--border); background: var(--bg); user-select: none; }
.toggle-lbl input { accent-color: var(--accent); }
.nav-links { display: flex; align-items: center; gap: 10px; font-size: 12px; padding-left: 6px; border-left: 1px solid var(--border); }

/* Main 3-pane workspace */
.workspace { flex: 1; display: grid; grid-template-columns: 220px minmax(300px, 1fr) minmax(380px, 1.35fr); min-height: 0; }
@media (max-width: 1024px) {
  .workspace { grid-template-columns: 180px 1fr 1.1fr; }
}
@media (max-width: 780px) {
  .workspace { grid-template-columns: 1fr; grid-template-rows: auto 42% 1fr; }
  .sidebar { display: none; }
}

/* Sidebar Tree */
.sidebar { background: var(--panel); border-right: 1px solid var(--border); display: flex; flex-direction: column; min-height: 0; }
.pane-hdr { padding: 8px 12px; font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: .06em; color: var(--muted); border-bottom: 1px solid var(--border); display: flex; align-items: center; justify-content: space-between; background: rgba(15,23,42,.5); }
.tree-scroll { flex: 1; overflow: auto; padding: 6px 4px; }
.tree-item { display: flex; align-items: center; gap: 4px; padding: 4px 6px; border-radius: 5px; cursor: pointer; color: #cbd5e1; user-select: none; font-size: 12px; }
.tree-item:hover { background: var(--panel-2); color: #fff; }
.tree-item.active { background: var(--accent-bg); color: var(--accent); font-weight: 600; }
.tree-item.hidden-entry { color: #94a3b8; }
.tree-chev { width: 16px; text-align: center; font-size: 10px; color: var(--dim); flex-shrink: 0; }
.tree-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.tree-children { padding-left: 14px; }

/* Middle File List */
.filelist-pane { display: flex; flex-direction: column; min-height: 0; border-right: 1px solid var(--border); background: var(--bg); position: relative; }
.breadcrumbs { display: flex; align-items: center; gap: 4px; padding: 8px 12px; background: var(--panel); border-bottom: 1px solid var(--border); overflow-x: auto; font-family: var(--mono); font-size: 12px; }
.crumb { color: var(--accent); cursor: pointer; padding: 2px 5px; border-radius: 4px; }
.crumb:hover { background: var(--panel-2); }
.crumb.current { color: var(--text); font-weight: 700; }
.crumb-sep { color: var(--dim); }
.list-meta { display: flex; align-items: center; justify-content: space-between; padding: 5px 12px; font-size: 11px; color: var(--muted); border-bottom: 1px solid var(--border); background: rgba(17,24,39,.6); }
.list-scroll { flex: 1; overflow: auto; }
.file-row { display: grid; grid-template-columns: 24px minmax(110px, 1fr) 68px 82px auto; align-items: center; gap: 8px; padding: 7px 12px; border-bottom: 1px solid rgba(38,52,73,.55); cursor: pointer; transition: background .08s; }
.file-row:hover { background: rgba(30,41,59,.7); }
.file-row.selected { background: var(--accent-bg); }
.file-row.hidden-entry .fname { color: #94a3b8; }
.ficon { font-size: 15px; text-align: center; }
.fname-wrap { min-width: 0; display: flex; align-items: center; gap: 6px; }
.fname { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-weight: 500; }
.fpath-sub { font-family: var(--mono); font-size: 10px; color: var(--dim); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.badge-hidden { font-size: 9px; padding: 1px 5px; border-radius: 4px; background: rgba(148,163,184,.15); color: #94a3b8; border: 1px solid rgba(148,163,184,.25); flex-shrink: 0; text-transform: uppercase; }
.badge-cat { font-size: 9px; padding: 1px 5px; border-radius: 4px; background: rgba(56,189,248,.12); color: var(--accent); flex-shrink: 0; text-transform: uppercase; }
.fsize { text-align: right; color: var(--muted); font-family: var(--mono); font-size: 11px; }
.fmtime { text-align: right; color: var(--dim); font-size: 11px; }
.factions { display: flex; gap: 2px; opacity: .75; }
.file-row:hover .factions, .file-row.selected .factions { opacity: 1; }
.drop-overlay { position: absolute; inset: 0; background: rgba(2,132,199,.22); border: 2px dashed var(--accent); display: none; align-items: center; justify-content: center; font-size: 16px; font-weight: 700; color: #fff; z-index: 20; pointer-events: none; backdrop-filter: blur(2px); }
.filelist-pane.dragover .drop-overlay { display: flex; }
.empty-state { padding: 40px 20px; text-align: center; color: var(--dim); }

/* Right Viewer / Editor Pane */
.viewer-pane { display: flex; flex-direction: column; min-height: 0; background: var(--panel); }
.viewer-hdr { display: flex; align-items: center; gap: 8px; padding: 8px 12px; border-bottom: 1px solid var(--border); background: rgba(15,23,42,.75); flex-wrap: wrap; }
.viewer-title { font-family: var(--mono); font-size: 12px; font-weight: 700; color: var(--text); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; flex: 1; min-width: 120px; }
.save-status { font-size: 11px; padding: 2px 8px; border-radius: 999px; font-weight: 600; }
.save-status.saved { background: rgba(52,211,153,.14); color: var(--green); }
.save-status.dirty { background: rgba(251,191,36,.15); color: var(--amber); }
.save-status.saving { background: rgba(56,189,248,.16); color: var(--accent); }
.save-status.error { background: rgba(248,113,113,.16); color: var(--red); }
.viewer-toolbar { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.viewer-body { flex: 1; min-height: 0; display: flex; flex-direction: column; position: relative; overflow: hidden; }
.viewer-placeholder { flex: 1; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 10px; color: var(--dim); padding: 24px; text-align: center; }

/* Code Editor */
.editor-wrap { flex: 1; display: flex; min-height: 0; background: #0d1526; position: relative; }
.line-nums { width: 48px; padding: 12px 8px 12px 4px; text-align: right; font-family: var(--mono); font-size: 12.5px; line-height: 1.55; color: #475569; background: #0a101d; border-right: 1px solid var(--border); overflow: hidden; user-select: none; flex-shrink: 0; white-space: pre; }
.code-area { flex: 1; width: 100%; height: 100%; border: 0; outline: none; resize: none; background: transparent; color: #e2e8f0; font-family: var(--mono); font-size: 12.5px; line-height: 1.55; padding: 12px; tab-size: 2; white-space: pre; overflow: auto; }
.code-area.wrap { white-space: pre-wrap; word-break: break-word; }
.editor-footer { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 5px 12px; font-size: 11px; color: var(--muted); border-top: 1px solid var(--border); background: var(--panel); font-family: var(--mono); flex-wrap: wrap; }

/* Media Viewers */
.media-stage { flex: 1; overflow: auto; display: flex; flex-direction: column; align-items: center; justify-content: center; padding: 18px; gap: 12px; background: radial-gradient(circle at center, #131f35 0%, #0b1120 100%); }
.img-frame { max-width: 100%; max-height: 70vh; border-radius: 8px; border: 1px solid var(--border); background: repeating-conic-gradient(#1e293b 0% 25%, #0f172a 0% 50%) 50% / 16px 16px; object-fit: contain; }
.video-player { max-width: 100%; max-height: 72vh; width: 100%; border-radius: 8px; background: #000; border: 1px solid var(--border); }
.audio-player { width: 100%; max-width: 460px; }
.pdf-frame { flex: 1; width: 100%; height: 100%; border: 0; background: #fff; }
.hex-box { width: 100%; max-width: 720px; background: #0a101d; border: 1px solid var(--border); border-radius: 8px; padding: 12px; font-family: var(--mono); font-size: 11.5px; color: #cbd5e1; overflow: auto; max-height: 48vh; white-space: pre; }
.media-meta { font-size: 12px; color: var(--muted); font-family: var(--mono); }

/* Modals & Toast */
.modal-bg { position: fixed; inset: 0; background: rgba(2,6,23,.72); display: none; align-items: center; justify-content: center; z-index: 50; }
.modal-bg.open { display: flex; }
.modal { background: var(--panel); border: 1px solid var(--border); border-radius: 10px; width: 420px; max-width: 92vw; padding: 18px; box-shadow: 0 20px 50px rgba(0,0,0,.5); }
.modal h3 { font-size: 15px; color: var(--accent); margin-bottom: 10px; }
.modal label { display: block; font-size: 12px; color: var(--muted); margin-bottom: 6px; }
.modal input[type=text], .modal textarea { width: 100%; background: var(--bg); color: var(--text); border: 1px solid var(--border); border-radius: 6px; padding: 8px 10px; font-family: var(--mono); font-size: 12.5px; outline: none; margin-bottom: 12px; }
.modal input[type=text]:focus, .modal textarea:focus { border-color: var(--accent); }
.modal-btns { display: flex; justify-content: flex-end; gap: 8px; }
.toast { position: fixed; bottom: 18px; right: 18px; background: #1e293b; color: #f8fafc; border: 1px solid var(--accent); border-radius: 8px; padding: 9px 14px; font-size: 12.5px; box-shadow: 0 8px 24px rgba(0,0,0,.45); z-index: 80; opacity: 0; transform: translateY(10px); transition: opacity .18s, transform .18s; pointer-events: none; }
.toast.show { opacity: 1; transform: translateY(0); }
.toast.err { border-color: var(--red); color: #fecaca; }
</style>
</head>
<body>
<div class="app">
  <div class="topbar">
    <div class="brand">&#9889; Hermes /config/files</div>
    <span class="root-pill" id="root-pill">/root</span>
    <span class="disk-pill" id="disk-pill">Disk: ...</span>
    <div class="search-wrap">
      <input type="text" id="search-input" placeholder="Search files &amp; hidden items in /root... (Enter)">
      <button class="search-clear" id="search-clear" title="Clear search">&times;</button>
    </div>
    <div class="topbar-actions">
      <label class="toggle-lbl" title="Show dotfiles and hidden folders">
        <input type="checkbox" id="chk-hidden" checked> Hidden (.*)
      </label>
      <button class="primary" id="btn-new-file">+ New File</button>
      <button id="btn-new-folder">+ Folder</button>
      <button id="btn-upload">&#8679; Upload</button>
      <button id="btn-refresh" title="Refresh">&#8635;</button>
      <div class="nav-links">
        <a href="/config">&larr; Config</a>
        <a href="/memory">Stats</a>
        <a href="/_logout">Log out</a>
      </div>
    </div>
  </div>

  <div class="workspace">
    <!-- Left Folder Tree -->
    <aside class="sidebar">
      <div class="pane-hdr">
        <span>Folders</span>
        <button class="icon-btn" id="btn-tree-refresh" title="Reload tree">&#8635;</button>
      </div>
      <div class="tree-scroll" id="tree-root"></div>
    </aside>

    <!-- Middle File Manager List -->
    <section class="filelist-pane" id="filelist-pane">
      <div class="breadcrumbs" id="breadcrumbs"></div>
      <div class="list-meta">
        <span id="list-summary">Loading...</span>
        <span id="list-hint">Drop files here to upload</span>
      </div>
      <div class="list-scroll" id="file-list"></div>
      <div class="drop-overlay">Drop files to upload into this folder</div>
    </section>

    <!-- Right Live Viewer & Real-Time Editor -->
    <section class="viewer-pane">
      <div class="viewer-hdr">
        <div class="viewer-title" id="viewer-title">No file selected</div>
        <span class="save-status" id="save-status" style="display:none"></span>
        <div class="viewer-toolbar" id="viewer-toolbar"></div>
      </div>
      <div class="viewer-body" id="viewer-body">
        <div class="viewer-placeholder">
          <div style="font-size:36px">&#128194;</div>
          <div style="font-size:14px;color:#cbd5e1;font-weight:600">Select any file to view or edit in real time</div>
          <div>Supports code, scripts, hidden configs (<code>.env</code>, <code>.bashrc</code>), images, videos, audio &amp; PDFs.</div>
        </div>
      </div>
    </section>
  </div>
</div>

<!-- Hidden File Inputs for Upload & Replace -->
<input type="file" id="input-upload" multiple style="display:none">
<input type="file" id="input-replace" style="display:none">

<!-- Modal -->
<div class="modal-bg" id="modal-bg">
  <div class="modal">
    <h3 id="modal-title">New</h3>
    <label id="modal-label" for="modal-input">Name</label>
    <input type="text" id="modal-input" autocomplete="off" spellcheck="false">
    <div id="modal-extra" style="display:none">
      <label for="modal-content">Initial content (optional)</label>
      <textarea id="modal-content" rows="5" spellcheck="false"></textarea>
    </div>
    <div class="modal-btns">
      <button id="modal-cancel">Cancel</button>
      <button class="primary" id="modal-ok">Confirm</button>
    </div>
  </div>
</div>

<div class="toast" id="toast"></div>

<script>
(function() {
  const $ = id => document.getElementById(id);
  const BASE = location.pathname.startsWith('/files') ? '/files' : '/config/files';

  const state = {
    root: '/root',
    cwd: '',
    showHidden: true,
    items: [],
    searchMode: false,
    searchQuery: '',
    selected: null,       // item object currently open
    originalContent: '',
    dirty: false,
    autoSave: true,
    saveTimer: null,
    saving: false,
    replaceTarget: null,
    treeExpanded: new Set(['']),
    wordWrap: false,
  };

  function toast(msg, isErr) {
    const t = $('toast');
    t.textContent = msg;
    t.className = 'toast show' + (isErr ? ' err' : '');
    clearTimeout(t._tm);
    t._tm = setTimeout(() => t.className = 'toast', 2800);
  }

  function fmtBytes(n) {
    n = Number(n) || 0;
    if (n < 1024) return n + ' B';
    const u = ['KB', 'MB', 'GB', 'TB'];
    let i = -1;
    do { n /= 1024; i++; } while (n >= 1024 && i < u.length - 1);
    return n.toFixed(n >= 100 ? 0 : 1) + ' ' + u[i];
  }

  function fmtTime(ts) {
    if (!ts) return '-';
    const d = new Date(ts * 1000);
    const pad = x => String(x).padStart(2, '0');
    return `${d.getFullYear()}-${pad(d.getMonth()+1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function iconFor(item) {
    if (item.is_dir) return item.is_hidden ? '&#128193;' : '&#128193;';
    const cat = item.category;
    if (cat === 'image') return '&#128444;&#65039;';
    if (cat === 'video') return '&#127916;';
    if (cat === 'audio') return '&#127925;';
    if (cat === 'pdf') return '&#128213;';
    const n = (item.name || '').toLowerCase();
    if (n.endsWith('.py')) return '&#128013;';
    if (n.endsWith('.sh') || n.endsWith('.bash')) return '&#9881;&#65039;';
    if (n.endsWith('.json') || n.endsWith('.yml') || n.endsWith('.yaml')) return '&#128295;';
    if (n.startsWith('.env')) return '&#128273;';
    if (cat === 'code') return '&#128196;';
    return '&#128230;';
  }

  async function apiJson(url, opts) {
    const res = await fetch(url, Object.assign({ cache: 'no-store', credentials: 'same-origin' }, opts || {}));
    if (res.status === 401) {
      location.href = '/_login?next=' + encodeURIComponent(BASE);
      throw new Error('Login required');
    }
    const data = await res.json().catch(() => ({ ok: false, error: 'HTTP ' + res.status }));
    if (!res.ok || data.ok === false) {
      throw new Error(data.error || ('HTTP ' + res.status));
    }
    return data;
  }

  async function loadInfo() {
    try {
      const info = await apiJson(BASE + '/api/info');
      state.root = info.root || '/root';
      $('root-pill').textContent = state.root;
      $('search-input').placeholder = `Search all files & hidden items in ${state.root}... (Enter)`;
      if (info.total) {
        const used = Math.max(0, info.total - info.free);
        $('disk-pill').textContent = `Free: ${fmtBytes(info.free)} / ${fmtBytes(info.total)} (Used ${fmtBytes(used)})`;
      } else {
        $('disk-pill').textContent = info.exists ? 'Ready' : 'Root missing';
      }
    } catch (e) {
      toast('Info error: ' + e.message, true);
    }
  }

  // ── Folder Tree ──
  async function loadTree() {
    const container = $('tree-root');
    container.innerHTML = '';
    const rootNode = createTreeNode({ name: state.root, path: '', is_hidden: false, has_children: true }, true);
    container.appendChild(rootNode);
    await expandTreeNode(rootNode, '');
  }

  function createTreeNode(dir, isRoot) {
    const wrap = document.createElement('div');
    wrap.dataset.path = dir.path;
    const row = document.createElement('div');
    row.className = 'tree-item' + (dir.is_hidden ? ' hidden-entry' : '') + (state.cwd === dir.path ? ' active' : '');
    const chev = document.createElement('span');
    chev.className = 'tree-chev';
    chev.textContent = dir.has_children ? (state.treeExpanded.has(dir.path) ? '▾' : '▸') : '•';
    const ic = document.createElement('span');
    ic.innerHTML = isRoot ? '&#128421;&#65039;' : '&#128193;';
    const nm = document.createElement('span');
    nm.className = 'tree-name';
    nm.textContent = dir.name;
    nm.title = dir.path ? (state.root + '/' + dir.path) : state.root;
    row.append(chev, ic, nm);
    const kids = document.createElement('div');
    kids.className = 'tree-children';
    wrap.append(row, kids);

    chev.addEventListener('click', async e => {
      e.stopPropagation();
      if (!dir.has_children) return;
      if (state.treeExpanded.has(dir.path)) {
        state.treeExpanded.delete(dir.path);
        kids.innerHTML = '';
        chev.textContent = '▸';
      } else {
        state.treeExpanded.add(dir.path);
        chev.textContent = '▾';
        await expandTreeNode(wrap, dir.path);
      }
    });

    row.addEventListener('click', async () => {
      await navigate(dir.path);
      if (dir.has_children && !state.treeExpanded.has(dir.path)) {
        state.treeExpanded.add(dir.path);
        chev.textContent = '▾';
        await expandTreeNode(wrap, dir.path);
      }
    });
    return wrap;
  }

  async function expandTreeNode(wrap, path) {
    const kids = wrap.querySelector('.tree-children');
    const chev = wrap.querySelector('.tree-chev');
    try {
      const data = await apiJson(`${BASE}/api/tree?path=${encodeURIComponent(path)}&show_hidden=${state.showHidden ? '1' : '0'}`);
      kids.innerHTML = '';
      if (!data.dirs.length) {
        chev.textContent = '•';
        return;
      }
      chev.textContent = '▾';
      for (const d of data.dirs) {
        const node = createTreeNode(d, false);
        kids.appendChild(node);
        if (state.treeExpanded.has(d.path)) {
          await expandTreeNode(node, d.path);
        }
      }
    } catch (e) {
      kids.innerHTML = '';
    }
  }

  function highlightTree() {
    document.querySelectorAll('.tree-item').forEach(el => {
      const p = el.parentElement.dataset.path;
      el.classList.toggle('active', p === state.cwd);
    });
  }

  // ── Breadcrumbs & File List ──
  function renderBreadcrumbs() {
    const bc = $('breadcrumbs');
    bc.innerHTML = '';
    const addCrumb = (label, path, isCur) => {
      const sp = document.createElement('span');
      sp.className = 'crumb' + (isCur ? ' current' : '');
      sp.textContent = label;
      if (!isCur) sp.addEventListener('click', () => navigate(path));
      bc.appendChild(sp);
    };
    const parts = state.cwd ? state.cwd.split('/').filter(Boolean) : [];
    addCrumb(state.root, '', parts.length === 0 && !state.searchMode);
    let acc = '';
    parts.forEach((p, idx) => {
      const sep = document.createElement('span');
      sep.className = 'crumb-sep';
      sep.textContent = '/';
      bc.appendChild(sep);
      acc = acc ? (acc + '/' + p) : p;
      const target = acc;
      addCrumb(p, target, idx === parts.length - 1 && !state.searchMode);
    });
    if (state.searchMode) {
      const sep = document.createElement('span');
      sep.className = 'crumb-sep';
      sep.textContent = '›';
      bc.appendChild(sep);
      addCrumb(`Search: "${state.searchQuery}"`, state.cwd, true);
    }
  }

  async function navigate(path) {
    state.searchMode = false;
    state.searchQuery = '';
    $('search-input').value = '';
    $('search-clear').style.display = 'none';
    state.cwd = path || '';
    renderBreadcrumbs();
    highlightTree();
    try {
      const data = await apiJson(`${BASE}/api/list?path=${encodeURIComponent(state.cwd)}&show_hidden=${state.showHidden ? '1' : '0'}`);
      state.items = data.items || [];
      renderFileList(data.parent);
    } catch (e) {
      $('file-list').innerHTML = `<div class="empty-state" style="color:var(--red)">Error: ${escapeHtml(e.message)}</div>`;
      $('list-summary').textContent = 'Error';
    }
  }

  async function runSearch(q) {
    q = (q || '').trim();
    if (!q) return navigate(state.cwd);
    state.searchMode = true;
    state.searchQuery = q;
    $('search-clear').style.display = 'block';
    renderBreadcrumbs();
    $('list-summary').textContent = 'Searching...';
    try {
      const data = await apiJson(`${BASE}/api/search?path=${encodeURIComponent(state.cwd)}&q=${encodeURIComponent(q)}&show_hidden=${state.showHidden ? '1' : '0'}`);
      state.items = data.items || [];
      renderFileList(null);
    } catch (e) {
      toast('Search failed: ' + e.message, true);
    }
  }

  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  }

  function renderFileList(parentPath) {
    const list = $('file-list');
    list.innerHTML = '';
    const dirs = state.items.filter(i => i.is_dir).length;
    const files = state.items.length - dirs;
    const hiddenN = state.items.filter(i => i.is_hidden).length;
    $('list-summary').textContent = `${dirs} folder(s), ${files} file(s)` + (hiddenN ? ` (${hiddenN} hidden)` : '');

    if (!state.searchMode && parentPath !== null && parentPath !== undefined) {
      const up = document.createElement('div');
      up.className = 'file-row';
      up.innerHTML = `<div class="ficon">&#8624;</div><div class="fname-wrap"><span class="fname">.. (Parent folder)</span></div><div class="fsize"></div><div class="fmtime"></div><div class="factions"></div>`;
      up.addEventListener('click', () => navigate(parentPath));
      list.appendChild(up);
    }

    if (!state.items.length) {
      const emp = document.createElement('div');
      emp.className = 'empty-state';
      emp.textContent = state.searchMode ? 'No matching files or folders found.' : 'This folder is empty. Click "+ New File", "+ Folder", or drop files here.';
      list.appendChild(emp);
      return;
    }

    for (const item of state.items) {
      const row = document.createElement('div');
      row.className = 'file-row' + (item.is_hidden ? ' hidden-entry' : '') + (state.selected && state.selected.path === item.path ? ' selected' : '');
      row.dataset.path = item.path;

      const ic = document.createElement('div');
      ic.className = 'ficon';
      ic.innerHTML = iconFor(item);

      const nw = document.createElement('div');
      nw.className = 'fname-wrap';
      const nameBlock = document.createElement('div');
      nameBlock.style.minWidth = '0';
      const fn = document.createElement('div');
      fn.className = 'fname';
      fn.textContent = item.name;
      fn.title = item.path;
      nameBlock.appendChild(fn);
      if (state.searchMode && item.path.includes('/')) {
        const sub = document.createElement('div');
        sub.className = 'fpath-sub';
        sub.textContent = item.path;
        nameBlock.appendChild(sub);
      }
      nw.appendChild(nameBlock);
      if (item.is_hidden) {
        const bh = document.createElement('span');
        bh.className = 'badge-hidden';
        bh.textContent = 'hidden';
        nw.appendChild(bh);
      }
      if (!item.is_dir && item.category !== 'code' && item.category !== 'binary') {
        const bc = document.createElement('span');
        bc.className = 'badge-cat';
        bc.textContent = item.category;
        nw.appendChild(bc);
      }

      const sz = document.createElement('div');
      sz.className = 'fsize';
      sz.textContent = item.is_dir ? 'DIR' : fmtBytes(item.size);

      const mt = document.createElement('div');
      mt.className = 'fmtime';
      mt.textContent = fmtTime(item.mtime).slice(5);
      mt.title = `${fmtTime(item.mtime)} • ${item.perms || ''}`;

      const act = document.createElement('div');
      act.className = 'factions';

      if (!item.is_dir) {
        const btnRep = document.createElement('button');
        btnRep.className = 'icon-btn';
        btnRep.title = 'Replace file';
        btnRep.innerHTML = '&#8644;';
        btnRep.addEventListener('click', e => { e.stopPropagation(); triggerReplace(item); });
        act.appendChild(btnRep);

        const btnDl = document.createElement('button');
        btnDl.className = 'icon-btn';
        btnDl.title = 'Download';
        btnDl.innerHTML = '&#8681;';
        btnDl.addEventListener('click', e => { e.stopPropagation(); downloadFile(item.path); });
        act.appendChild(btnDl);
      }

      const btnRen = document.createElement('button');
      btnRen.className = 'icon-btn';
      btnRen.title = 'Rename';
      btnRen.innerHTML = '&#9998;';
      btnRen.addEventListener('click', e => { e.stopPropagation(); promptRename(item); });
      act.appendChild(btnRen);

      const btnDel = document.createElement('button');
      btnDel.className = 'icon-btn';
      btnDel.title = 'Delete';
      btnDel.innerHTML = '&#128465;';
      btnDel.addEventListener('click', e => { e.stopPropagation(); confirmDelete(item); });
      act.appendChild(btnDel);

      row.append(ic, nw, sz, mt, act);
      row.addEventListener('click', () => {
        if (item.is_dir) {
          navigate(item.path);
        } else {
          openFile(item, false);
        }
      });
      list.appendChild(row);
    }
  }

  // ── Viewer / Real-Time Editor ──
  function setSaveStatus(cls, text) {
    const el = $('save-status');
    if (!text) { el.style.display = 'none'; return; }
    el.style.display = 'inline-flex';
    el.className = 'save-status ' + cls;
    el.textContent = text;
  }

  async function openFile(item, forceText) {
    if (state.dirty && state.selected && state.selected.path !== item.path) {
      await saveCurrentFile();
    }
    clearTimeout(state.saveTimer);
    state.selected = item;
    state.dirty = false;
    document.querySelectorAll('.file-row').forEach(r => r.classList.toggle('selected', r.dataset.path === item.path));
    $('viewer-title').textContent = `${state.root}/${item.path}`;
    $('viewer-title').title = `${state.root}/${item.path}`;
    setSaveStatus('', '');
    const tb = $('viewer-toolbar');
    tb.innerHTML = '';
    const body = $('viewer-body');
    body.innerHTML = '<div class="viewer-placeholder">Loading...</div>';

    const cat = forceText ? 'code' : item.category;
    const rawUrl = `${BASE}/api/raw?path=${encodeURIComponent(item.path)}&t=${Date.now()}`;

    const addCommonBtns = () => {
      const bRep = document.createElement('button');
      bRep.innerHTML = '&#8644; Replace';
      bRep.addEventListener('click', () => triggerReplace(item));
      const bDl = document.createElement('button');
      bDl.innerHTML = '&#8681; Download';
      bDl.addEventListener('click', () => downloadFile(item.path));
      const bDel = document.createElement('button');
      bDel.className = 'danger';
      bDel.innerHTML = '&#128465;';
      bDel.title = 'Delete file';
      bDel.addEventListener('click', () => confirmDelete(item));
      tb.append(bRep, bDl, bDel);
    };

    if (cat === 'image' && !forceText) {
      if (item.name.toLowerCase().endsWith('.svg')) {
        const bEdit = document.createElement('button');
        bEdit.className = 'primary';
        bEdit.textContent = 'Edit SVG Code';
        bEdit.addEventListener('click', () => openFile(item, true));
        tb.appendChild(bEdit);
      }
      addCommonBtns();
      body.innerHTML = `<div class="media-stage">
        <img id="img-preview" class="img-frame" src="${rawUrl}" alt="${escapeHtml(item.name)}">
        <div class="media-meta" id="img-meta">${escapeHtml(item.name)} • ${fmtBytes(item.size)} • ${escapeHtml(item.mime)}</div>
      </div>`;
      const img = $('img-preview');
      img.onload = () => {
        const m = $('img-meta');
        if (m) m.textContent = `${item.name} • ${img.naturalWidth}×${img.naturalHeight}px • ${fmtBytes(item.size)} • ${item.mime}`;
      };
      return;
    }

    if (cat === 'video' && !forceText) {
      addCommonBtns();
      body.innerHTML = `<div class="media-stage">
        <video class="video-player" controls preload="metadata" src="${rawUrl}"></video>
        <div class="media-meta">${escapeHtml(item.name)} • ${fmtBytes(item.size)} • ${escapeHtml(item.mime)}</div>
      </div>`;
      return;
    }

    if (cat === 'audio' && !forceText) {
      addCommonBtns();
      body.innerHTML = `<div class="media-stage">
        <div style="font-size:44px">&#127925;</div>
        <audio class="audio-player" controls preload="metadata" src="${rawUrl}"></audio>
        <div class="media-meta">${escapeHtml(item.name)} • ${fmtBytes(item.size)} • ${escapeHtml(item.mime)}</div>
      </div>`;
      return;
    }

    if (cat === 'pdf' && !forceText) {
      addCommonBtns();
      body.innerHTML = `<iframe class="pdf-frame" src="${rawUrl}"></iframe>`;
      return;
    }

    // Read via /config/api/read (text/code or binary hex inspection)
    try {
      const data = await apiJson(`${BASE}/api/read?path=${encodeURIComponent(item.path)}&force=${forceText ? '1' : '0'}`);
      if (data.is_binary) {
        const bForce = document.createElement('button');
        bForce.textContent = 'Edit as Text';
        bForce.addEventListener('click', () => openFile(item, true));
        tb.appendChild(bForce);
        addCommonBtns();
        body.innerHTML = `<div class="media-stage">
          <div style="font-size:32px">&#128230;</div>
          <div style="font-weight:600">Binary file (${escapeHtml(data.mime)})</div>
          <div class="media-meta">${escapeHtml(data.name)} • ${fmtBytes(data.size)} • ${escapeHtml(data.perms)} (${escapeHtml(data.octal)})</div>
          <div class="hex-box">${escapeHtml(data.hex_preview || '(empty file)')}</div>
        </div>`;
        return;
      }

      // Render Real-Time Code/Text Editor
      state.originalContent = data.content || '';
      const autoLbl = document.createElement('label');
      autoLbl.className = 'toggle-lbl';
      autoLbl.title = 'Automatically save changes in real time while typing';
      const autoChk = document.createElement('input');
      autoChk.type = 'checkbox';
      autoChk.checked = state.autoSave;
      autoChk.addEventListener('change', () => { state.autoSave = autoChk.checked; });
      autoLbl.append(autoChk, document.createTextNode(' Real-time Save'));

      const bWrap = document.createElement('button');
      bWrap.textContent = state.wordWrap ? 'Wrap: ON' : 'Wrap: OFF';
      bWrap.addEventListener('click', () => {
        state.wordWrap = !state.wordWrap;
        bWrap.textContent = state.wordWrap ? 'Wrap: ON' : 'Wrap: OFF';
        const ta = $('code-editor');
        if (ta) ta.classList.toggle('wrap', state.wordWrap);
      });

      const bSave = document.createElement('button');
      bSave.className = 'success';
      bSave.id = 'btn-save-now';
      bSave.innerHTML = '&#128190; Save';
      bSave.addEventListener('click', () => saveCurrentFile());

      tb.append(autoLbl, bWrap, bSave);
      addCommonBtns();

      body.innerHTML = `<div class="editor-wrap">
        <div class="line-nums" id="line-nums">1</div>
        <textarea class="code-area${state.wordWrap ? ' wrap' : ''}" id="code-editor" spellcheck="false"></textarea>
      </div>
      <div class="editor-footer">
        <span id="ed-pos">Ln 1, Col 1</span>
        <span id="ed-meta">${escapeHtml(data.encoding || 'utf-8')} • ${fmtBytes(data.size)} • ${escapeHtml(data.perms)} (${escapeHtml(data.octal)})</span>
      </div>`;

      const ta = $('code-editor');
      const ln = $('line-nums');
      ta.value = state.originalContent;
      setSaveStatus('saved', 'Saved ✓');

      const updateLines = () => {
        const count = ta.value.split('\n').length;
        let out = '';
        for (let i = 1; i <= count; i++) out += i + '\n';
        ln.textContent = out;
      };
      const updatePos = () => {
        const before = ta.value.slice(0, ta.selectionStart);
        const lines = before.split('\n');
        $('ed-pos').textContent = `Ln ${lines.length}, Col ${lines[lines.length - 1].length + 1} • ${ta.value.length} chars`;
      };
      updateLines();
      updatePos();

      ta.addEventListener('scroll', () => { ln.scrollTop = ta.scrollTop; });
      ta.addEventListener('click', updatePos);
      ta.addEventListener('keyup', updatePos);
      ta.addEventListener('keydown', e => {
        if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's') {
          e.preventDefault();
          saveCurrentFile();
          return;
        }
        if (e.key === 'Tab') {
          e.preventDefault();
          const s = ta.selectionStart, en = ta.selectionEnd;
          ta.value = ta.value.slice(0, s) + '  ' + ta.value.slice(en);
          ta.selectionStart = ta.selectionEnd = s + 2;
          ta.dispatchEvent(new Event('input'));
        }
      });
      ta.addEventListener('input', () => {
        updateLines();
        updatePos();
        state.dirty = (ta.value !== state.originalContent);
        if (state.dirty) {
          setSaveStatus('dirty', 'Unsaved •');
          if (state.autoSave) {
            clearTimeout(state.saveTimer);
            state.saveTimer = setTimeout(() => saveCurrentFile(), 700);
          }
        } else {
          setSaveStatus('saved', 'Saved ✓');
        }
      });
    } catch (e) {
      addCommonBtns();
      body.innerHTML = `<div class="viewer-placeholder" style="color:var(--red)">Cannot open file: ${escapeHtml(e.message)}</div>`;
    }
  }

  async function saveCurrentFile() {
    const ta = $('code-editor');
    if (!ta || !state.selected || state.saving) return;
    clearTimeout(state.saveTimer);
    state.saving = true;
    setSaveStatus('saving', 'Saving...');
    try {
      const res = await apiJson(BASE + '/api/save', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ path: state.selected.path, content: ta.value, create: true }),
      });
      state.originalContent = ta.value;
      state.dirty = false;
      const nowStr = new Date().toTimeString().slice(0, 8);
      setSaveStatus('saved', `Saved ✓ ${nowStr}`);
      const meta = $('ed-meta');
      if (meta) {
        meta.textContent = `utf-8 • ${fmtBytes(res.size)} • ${state.selected.perms || ''}`;
      }
      // Update size in middle list without disrupting focus
      const idx = state.items.findIndex(x => x.path === state.selected.path);
      if (idx >= 0) {
        state.items[idx].size = res.size;
        state.items[idx].mtime = res.mtime;
        const row = document.querySelector(`.file-row[data-path="${CSS.escape(state.selected.path)}"] .fsize`);
        if (row) row.textContent = fmtBytes(res.size);
      }
    } catch (e) {
      setSaveStatus('error', 'Save failed');
      toast('Save error: ' + e.message, true);
    } finally {
      state.saving = false;
    }
  }

  // ── Upload & Replace ──
  async function uploadFiles(fileList, targetExactPath) {
    const files = Array.from(fileList || []);
    if (!files.length) return;
    for (const f of files) {
      const dest = targetExactPath || (state.cwd ? `${state.cwd}/${f.name}` : f.name);
      toast(`Uploading ${f.name}...`);
      try {
        const res = await fetch(`${BASE}/api/upload?path=${encodeURIComponent(dest)}&overwrite=1`, {
          method: 'PUT',
          credentials: 'same-origin',
          body: f,
        });
        const data = await res.json().catch(() => ({ ok: false, error: 'HTTP ' + res.status }));
        if (!res.ok || !data.ok) throw new Error(data.error || ('HTTP ' + res.status));
        toast(targetExactPath ? `Replaced ${f.name} (${fmtBytes(data.size)})` : `Uploaded ${f.name} (${fmtBytes(data.size)})`);
      } catch (e) {
        toast(`Upload failed (${f.name}): ${e.message}`, true);
      }
    }
    await navigate(state.cwd);
    if (targetExactPath && state.selected && state.selected.path === targetExactPath) {
      const updated = state.items.find(x => x.path === targetExactPath) || state.selected;
      await openFile(updated, false);
    }
    loadInfo();
  }

  function triggerReplace(item) {
    state.replaceTarget = item;
    $('input-replace').value = '';
    $('input-replace').click();
  }

  function downloadFile(path) {
    const a = document.createElement('a');
    a.href = `${BASE}/api/raw?path=${encodeURIComponent(path)}&dl=1`;
    a.download = path.split('/').pop() || 'file';
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  // ── Modal Helpers ──
  function openModal({ title, label, value, placeholder, showContent, onConfirm }) {
    $('modal-title').textContent = title;
    $('modal-label').textContent = label;
    const inp = $('modal-input');
    inp.value = value || '';
    inp.placeholder = placeholder || '';
    $('modal-extra').style.display = showContent ? 'block' : 'none';
    $('modal-content').value = '';
    const bg = $('modal-bg');
    bg.classList.add('open');
    setTimeout(() => inp.focus(), 30);

    const close = () => {
      bg.classList.remove('open');
      $('modal-ok').onclick = null;
      $('modal-cancel').onclick = null;
      inp.onkeydown = null;
    };
    const submit = async () => {
      const val = inp.value.trim();
      if (!val) return;
      await onConfirm(val, $('modal-content').value);
      close();
    };
    $('modal-cancel').onclick = close;
    $('modal-ok').onclick = submit;
    inp.onkeydown = e => {
      if (e.key === 'Enter') { e.preventDefault(); submit(); }
      if (e.key === 'Escape') close();
    };
  }

  function promptNewFile() {
    openModal({
      title: 'Create New File',
      label: `File name in ${state.root}/${state.cwd ? state.cwd + '/' : ''}`,
      placeholder: 'e.g. .env, script.sh, app.py, notes.md',
      showContent: true,
      onConfirm: async (name, content) => {
        const p = state.cwd ? `${state.cwd}/${name}` : name;
        try {
          await apiJson(BASE + '/api/create', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ path: p, content }),
          });
          toast(`Created ${name}`);
          await navigate(state.cwd);
          const created = state.items.find(x => x.path === p);
          if (created) openFile(created, false);
        } catch (e) {
          toast('Create failed: ' + e.message, true);
        }
      },
    });
  }

  function promptNewFolder() {
    openModal({
      title: 'Create New Folder',
      label: `Folder name in ${state.root}/${state.cwd ? state.cwd + '/' : ''}`,
      placeholder: 'e.g. scripts or .hidden_dir',
      showContent: false,
      onConfirm: async name => {
        const p = state.cwd ? `${state.cwd}/${name}` : name;
        try {
          await apiJson(BASE + '/api/mkdir', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ path: p }),
          });
          toast(`Created folder ${name}`);
          await navigate(state.cwd);
          await loadTree();
        } catch (e) {
          toast('Mkdir failed: ' + e.message, true);
        }
      },
    });
  }

  function promptRename(item) {
    openModal({
      title: 'Rename ' + (item.is_dir ? 'Folder' : 'File'),
      label: `New name for "${item.name}"`,
      value: item.name,
      showContent: false,
      onConfirm: async newName => {
        if (newName === item.name) return;
        try {
          const res = await apiJson(BASE + '/api/rename', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ path: item.path, new_name: newName }),
          });
          toast(`Renamed to ${newName}`);
          if (state.selected && state.selected.path === item.path) {
            state.selected.path = res.new_path;
            state.selected.name = newName;
            $('viewer-title').textContent = `${state.root}/${res.new_path}`;
          }
          await navigate(state.cwd);
          if (item.is_dir) await loadTree();
        } catch (e) {
          toast('Rename failed: ' + e.message, true);
        }
      },
    });
  }

  async function confirmDelete(item) {
    const what = item.is_dir ? `folder "${item.name}" and ALL its contents` : `file "${item.name}"`;
    if (!confirm(`Delete ${what}? This cannot be undone.`)) return;
    try {
      await apiJson(BASE + '/api/delete', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ path: item.path }),
      });
      toast(`Deleted ${item.name}`);
      if (state.selected && (state.selected.path === item.path || state.selected.path.startsWith(item.path + '/'))) {
        state.selected = null;
        state.dirty = false;
        $('viewer-title').textContent = 'No file selected';
        $('viewer-toolbar').innerHTML = '';
        setSaveStatus('', '');
        $('viewer-body').innerHTML = '<div class="viewer-placeholder">File deleted.</div>';
      }
      await navigate(state.cwd);
      if (item.is_dir) await loadTree();
      loadInfo();
    } catch (e) {
      toast('Delete failed: ' + e.message, true);
    }
  }

  // ── Event Wiring ──
  $('btn-new-file').addEventListener('click', promptNewFile);
  $('btn-new-folder').addEventListener('click', promptNewFolder);
  $('btn-upload').addEventListener('click', () => { $('input-upload').value = ''; $('input-upload').click(); });
  $('input-upload').addEventListener('change', e => uploadFiles(e.target.files, null));
  $('input-replace').addEventListener('change', e => {
    if (state.replaceTarget && e.target.files.length) {
      uploadFiles([e.target.files[0]], state.replaceTarget.path);
    }
    state.replaceTarget = null;
  });
  $('btn-refresh').addEventListener('click', async () => { await loadInfo(); await navigate(state.cwd); await loadTree(); toast('Refreshed'); });
  $('btn-tree-refresh').addEventListener('click', loadTree);
  $('chk-hidden').addEventListener('change', async e => {
    state.showHidden = e.target.checked;
    await loadTree();
    if (state.searchMode) await runSearch(state.searchQuery);
    else await navigate(state.cwd);
  });
  $('search-input').addEventListener('keydown', e => {
    if (e.key === 'Enter') runSearch(e.target.value);
    if (e.key === 'Escape') navigate(state.cwd);
  });
  $('search-clear').addEventListener('click', () => navigate(state.cwd));

  // Drag & Drop upload on file list
  const fp = $('filelist-pane');
  ['dragenter', 'dragover'].forEach(ev => fp.addEventListener(ev, e => { e.preventDefault(); fp.classList.add('dragover'); }));
  ['dragleave', 'drop'].forEach(ev => fp.addEventListener(ev, e => { e.preventDefault(); fp.classList.remove('dragover'); }));
  fp.addEventListener('drop', e => {
    if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) {
      uploadFiles(e.dataTransfer.files, null);
    }
  });

  // Init
  (async () => {
    await loadInfo();
    await loadTree();
    await navigate('');
  })();
})();
</script>
</body>
</html>
"""
