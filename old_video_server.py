#!/usr/bin/env python3
"""
LAN向け 最小動画サーバー（標準ライブラリのみ）

機能:
  - フォルダ一覧をサムネイル付きグリッドで表示（フォルダは中の最初の動画/画像をサムネに使用）
  - Range対応（シーク・iOS Safari再生可）
  - 再生ページ（前へ/次へ）
  - サムネイルは ffmpeg で生成し、スクリプト横の .thumbcache にキャッシュ

必要: ffmpeg / ffprobe が PATH にあること（無い場合はサムネなしで動作）

使い方:
  uv run video_server.py "D:\\Videos" --port 8080
  python video_server.py .            （カレントフォルダを公開）
"""
import argparse
import hashlib
import html
import mimetypes
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# ===== 設定 =====
VIDEO_EXTS = {".mp4", ".m4v", ".webm", ".mkv", ".mov", ".avi", ".wmv", ".ts"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
MEDIA_EXTS = VIDEO_EXTS | IMAGE_EXTS
THUMB_WIDTH = 320
CHUNK_SIZE = 1024 * 1024  # 1MB
THUMB_PREFIX = "/__thumb/"

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")

ROOT: Path = Path(".")
CACHE_DIR: Path = Path(".")

_thumb_sem = threading.Semaphore(2)  # サムネ同時生成数（CPU負荷対策）
_key_locks: dict[str, threading.Lock] = {}
_key_locks_guard = threading.Lock()
_failed_keys: set[str] = set()  # 生成失敗したファイルは再試行しない

mimetypes.init()
mimetypes.add_type("video/mp4", ".mp4")
mimetypes.add_type("video/mp4", ".m4v")
mimetypes.add_type("video/webm", ".webm")
mimetypes.add_type("video/x-matroska", ".mkv")
mimetypes.add_type("video/quicktime", ".mov")
mimetypes.add_type("video/mp2t", ".ts")

# ===== Basic認証（必要なら有効化）=====
# 注釈: 同じLANにいる誰でも閲覧できる状態を避けたい場合は、以下と
#       Handler.handle_request 内の check_auth 呼び出しのコメントを外してください。
#       ※HTTPなので平文送信です。家庭内LANでの「うっかり閲覧防止」程度の効果です。
# import base64
# AUTH_USER = "user"
# AUTH_PASS = "pass"
# AUTH_TOKEN = "Basic " + base64.b64encode(f"{AUTH_USER}:{AUTH_PASS}".encode()).decode()


# ===== ユーティリティ =====
def natural_key(name: str):
    """'ep2' < 'ep10' になる自然順ソート用キー"""
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def resolve(url_path: str) -> Path | None:
    """URLパス → 実ファイルパス。ROOT外（パストラバーサル）は拒否"""
    try:
        p = (ROOT / url_path.lstrip("/")).resolve()
        p.relative_to(ROOT)
    except (ValueError, OSError):
        return None
    return p if p.exists() else None


def to_url(p: Path) -> str:
    rel = p.relative_to(ROOT).as_posix()
    return "/" + urllib.parse.quote(rel) if rel != "." else "/"


def dir_url(d: Path) -> str:
    """フォルダURL（末尾スラッシュ付き。ルートは '/'）"""
    u = to_url(d)
    return u if u.endswith("/") else u + "/"


def visible_entries(d: Path):
    try:
        entries = [e for e in os.scandir(d) if not e.name.startswith(".")]
    except OSError:
        return []
    entries.sort(key=lambda e: (not e.is_dir(), natural_key(e.name)))
    return entries


def first_media(d: Path) -> Path | None:
    for e in visible_entries(d):
        if e.is_file() and Path(e.name).suffix.lower() in MEDIA_EXTS:
            return Path(e.path)
    return None


def lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))  # 実際には送信しない
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


# ===== サムネイル =====
def seek_points(src: Path) -> list[float]:
    if src.suffix.lower() in IMAGE_EXTS:
        return [0.0]
    if FFPROBE:
        try:
            r = subprocess.run(
                [FFPROBE, "-v", "error", "-show_entries", "format=duration",
                 "-of", "csv=p=0", str(src)],
                capture_output=True, text=True, timeout=15,
            )
            dur = float(r.stdout.strip())
            return [dur * 0.1, 0.0]  # 冒頭の黒画面を避けて10%地点
        except (ValueError, subprocess.TimeoutExpired, OSError):
            pass
    return [10.0, 0.0]


def get_thumb(src: Path) -> Path | None:
    is_image = src.suffix.lower() in IMAGE_EXTS
    st = src.stat()
    key = hashlib.sha1(f"{src}|{st.st_mtime_ns}|{st.st_size}".encode()).hexdigest()
    out = CACHE_DIR / f"{key}.jpg"
    if out.exists():
        return out
    if not FFMPEG or key in _failed_keys:
        return src if is_image else None

    with _key_locks_guard:
        lock = _key_locks.setdefault(key, threading.Lock())
    with lock:
        if out.exists():
            return out
        with _thumb_sem:
            tmp = CACHE_DIR / f"{key}.tmp.jpg"
            for ss in seek_points(src):
                cmd = [FFMPEG, "-v", "error", "-y", "-ss", f"{ss:.2f}", "-i", str(src),
                       "-frames:v", "1", "-vf", f"scale={THUMB_WIDTH}:-2",
                       "-q:v", "4", "-update", "1", str(tmp)]
                try:
                    subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, timeout=30)
                except (subprocess.TimeoutExpired, OSError):
                    continue
                if tmp.exists() and tmp.stat().st_size > 0:
                    os.replace(tmp, out)
                    return out
        _failed_keys.add(key)
    return src if is_image else None


# ===== HTML =====
CSS = """
:root{color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;font-family:system-ui,sans-serif;background:#111;color:#ddd}
header{position:sticky;top:0;background:#1b1b1b;padding:12px 16px;border-bottom:1px solid #333;z-index:1}
header a{color:#8ab4f8;text-decoration:none}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:14px;padding:16px}
.card{display:block;color:inherit;text-decoration:none;background:#1b1b1b;border-radius:8px;overflow:hidden}
.card:hover{outline:2px solid #8ab4f8}
.thumb{position:relative;aspect-ratio:16/9;background:#222;display:flex;align-items:center;justify-content:center;font-size:40px}
.thumb img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}
.name{padding:8px;font-size:13px;word-break:break-all;line-height:1.35}
.player{max-width:1200px;margin:0 auto;padding:16px}
video{width:100%;max-height:80vh;background:#000;border-radius:8px}
.nav{display:flex;justify-content:space-between;gap:12px;margin-top:12px}
.nav a{color:#8ab4f8;text-decoration:none}
"""


def page(title: str, body: str) -> bytes:
    return f"""<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title><style>{CSS}</style></head>
<body>{body}</body></html>""".encode("utf-8")


def listing_html(d: Path) -> bytes:
    rel = d.relative_to(ROOT).as_posix()
    title = "/" if rel == "." else "/" + rel
    up = f'<a href="{dir_url(d.parent)}">⬆ 上へ</a>　' if d != ROOT else ""
    cards = []
    for e in visible_entries(d):
        p = Path(e.path)
        name = html.escape(e.name)
        ext = p.suffix.lower()
        thumb_src = None
        if e.is_dir():
            href, icon = dir_url(p), "📁"
            fm = first_media(p)
            if fm:
                thumb_src = fm
        elif ext in VIDEO_EXTS:
            href, icon, thumb_src = to_url(p) + "?play", "🎬", p
        elif ext in IMAGE_EXTS:
            href, icon, thumb_src = to_url(p), "🖼", p
        else:
            href, icon = to_url(p), "📄"
        img = ""
        if thumb_src is not None:
            turl = THUMB_PREFIX + urllib.parse.quote(thumb_src.relative_to(ROOT).as_posix())
            img = f'<img src="{turl}" loading="lazy" alt="" onerror="this.remove()">'
        cards.append(f'<a class="card" href="{href}"><div class="thumb">{icon}{img}</div>'
                     f'<div class="name">{name}</div></a>')
    body = f'<header>{up}<b>{html.escape(title)}</b></header><div class="grid">{"".join(cards)}</div>'
    return page(title, body)


def player_html(f: Path) -> bytes:
    siblings = [Path(e.path) for e in visible_entries(f.parent)
                if e.is_file() and Path(e.name).suffix.lower() in VIDEO_EXTS]
    idx = siblings.index(f) if f in siblings else -1
    prev_link = (f'<a href="{to_url(siblings[idx-1])}?play">◀ {html.escape(siblings[idx-1].name)}</a>'
                 if idx > 0 else "<span></span>")
    next_link = (f'<a href="{to_url(siblings[idx+1])}?play">{html.escape(siblings[idx+1].name)} ▶</a>'
                 if 0 <= idx < len(siblings) - 1 else "<span></span>")
    body = f"""<header><a href="{dir_url(f.parent)}">⬆ 一覧へ</a>　<b>{html.escape(f.name)}</b></header>
<div class="player">
  <video src="{to_url(f)}" controls autoplay playsinline preload="metadata"></video>
  <div class="nav">{prev_link}{next_link}</div>
</div>"""
    return page(f.name, body)


# ===== HTTPハンドラ =====
class Handler(BaseHTTPRequestHandler):
    server_version = "MiniVideoServer/1.0"

    def do_GET(self):
        self.handle_request(head=False)

    def do_HEAD(self):
        self.handle_request(head=True)

    # def check_auth(self) -> bool:
    #     if self.headers.get("Authorization") == AUTH_TOKEN:
    #         return True
    #     self.send_response(401)
    #     self.send_header("WWW-Authenticate", 'Basic realm="video"')
    #     self.send_header("Content-Length", "0")
    #     self.end_headers()
    #     return False

    def handle_request(self, head: bool):
        # if not self.check_auth():  # Basic認証を使う場合はコメント解除
        #     return
        parsed = urllib.parse.urlsplit(self.path)
        url_path = urllib.parse.unquote(parsed.path)

        if url_path.startswith(THUMB_PREFIX):
            return self.serve_thumb(url_path[len(THUMB_PREFIX):], head)

        target = resolve(url_path)
        if target is None:
            return self.send_error(404)

        if target.is_dir():
            if not parsed.path.endswith("/"):
                self.send_response(301)
                self.send_header("Location", parsed.path + "/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            return self.send_bytes(listing_html(target), "text/html; charset=utf-8", head)

        if parsed.query == "play" and target.suffix.lower() in VIDEO_EXTS:
            return self.send_bytes(player_html(target), "text/html; charset=utf-8", head)

        return self.serve_file(target, head)

    def send_bytes(self, data: bytes, ctype: str, head: bool, cache: str = "no-cache"):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        if not head:
            self.wfile.write(data)

    def serve_thumb(self, rel: str, head: bool):
        src = resolve(rel)
        if src is None or not src.is_file():
            return self.send_error(404)
        thumb = get_thumb(src)
        if thumb is None:
            return self.send_error(404)
        ctype = mimetypes.guess_type(thumb.name)[0] or "image/jpeg"
        self.send_bytes(thumb.read_bytes(), ctype, head, cache="max-age=86400")

    def serve_file(self, path: Path, head: bool):
        size = path.stat().st_size
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        start, end, status = 0, size - 1, 200

        rng = self.headers.get("Range")
        if rng:
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip())
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else size - 1
                else:  # bytes=-N（末尾Nバイト）
                    start = max(0, size - int(m.group(2)))
                end = min(end, size - 1)
                if start >= size or start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                status = 206

        length = max(0, end - start + 1)
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if head:
            return

        try:
            with open(path, "rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(CHUNK_SIZE, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass  # シーク時にブラウザが接続を切るのは正常動作

    def log_message(self, fmt, *args):
        if THUMB_PREFIX in self.path:
            return  # サムネのログは多すぎるので抑制
        super().log_message(fmt, *args)


def main():
    global ROOT, CACHE_DIR
    ap = argparse.ArgumentParser(description="LAN向け最小動画サーバー")
    ap.add_argument("root", nargs="?", default=".", help="公開するフォルダ（既定: カレント）")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--bind", default="0.0.0.0", help="待ち受けアドレス（既定: 全インターフェース）")
    ap.add_argument("--cache", default=None, help="サムネキャッシュの保存先")
    args = ap.parse_args()

    ROOT = Path(args.root).resolve()
    if not ROOT.is_dir():
        sys.exit(f"フォルダが見つかりません: {ROOT}")
    CACHE_DIR = Path(args.cache).resolve() if args.cache else Path(__file__).resolve().parent / ".thumbcache"
    CACHE_DIR.mkdir(parents=True, exist_ok=True)

    if not FFMPEG:
        print("※ ffmpeg が見つからないため、動画サムネイルは表示されません")

    server = ThreadingHTTPServer((args.bind, args.port), Handler)
    print(f"公開フォルダ: {ROOT}")
    print(f"  Local:   http://localhost:{args.port}/")
    print(f"  Network: http://{lan_ip()}:{args.port}/")
    print("Ctrl+C で停止")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
