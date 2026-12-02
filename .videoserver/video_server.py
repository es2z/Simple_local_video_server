#!/usr/bin/env python3
"""
LAN向け 最小動画サーバー（標準ライブラリのみ）

機能:
  - フォルダ一覧をサムネイル付きグリッドで表示（フォルダは中の最初の動画/画像をサムネに使用）
  - Range対応（シーク・iOS Safari再生可）
  - 再生ページ（前へ/次へ）
  - シームレスな1動画ループ / A-Bループ（player.js: <video>2枚のダブルバッファで切れ目なく繋ぐ）
  - サムネイルは ffmpeg で生成し、スクリプト横の .thumbcache にキャッシュ
  - インクリメンタル検索: 入力に合わせてサブフォルダまで再帰検索し、結果をその場で差し替え
          全角半角・大小文字・ひらがなカタカナの違いを無視、スペース区切りでAND検索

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
import unicodedata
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
SEARCH_MAX_RESULTS = 500  # 再帰検索の最大件数（多すぎるとページが重くなるため）

# ===== 検索の時間制限（必要なら有効化）=====
# 注釈: NAS や大量ファイルのHDDを公開している場合、再帰検索の走査に時間がかかり
#       ブラウザが固まったように見えることがあります。以下と search() 内の
#       時間チェックのコメントを外すと、指定秒数で打ち切って途中結果を返します。
# import time
# SEARCH_TIME_LIMIT = 5.0  # 秒

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")

ROOT: Path = Path(".")
CACHE_DIR: Path = Path(".")
STATIC_DIR: Path = Path(__file__).resolve().parent  # player.js / player.css の置き場所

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


def folder_title(d: Path) -> str:
    rel = d.relative_to(ROOT).as_posix()
    return "/" if rel == "." else "/" + rel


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


# ===== 検索 =====
_KATA_TO_HIRA = {c: c - 0x60 for c in range(0x30A1, 0x30F7)}  # ァ..ヶ → ぁ..ゖ


def norm(s: str) -> str:
    """検索用の正規化: 全角半角統一(NFKC) → 大小文字無視 → カタカナをひらがなに"""
    return unicodedata.normalize("NFKC", s).casefold().translate(_KATA_TO_HIRA)


def search(base: Path, query: str) -> tuple[list[tuple[Path, bool]], bool]:
    """base 以下を再帰的に名前検索。戻り値: ([(パス, フォルダか)], 打ち切ったか)"""
    terms = norm(query).split()
    if not terms:
        return [], False

    def hit(name: str) -> bool:
        n = norm(name)
        return all(t in n for t in terms)

    results: list[tuple[Path, bool]] = []
    # t0 = time.monotonic()  # 検索の時間制限を使う場合はコメント解除
    for dirpath, dirnames, filenames in os.walk(base):
        # 隠しフォルダは潜らない & 自然順で走査
        dirnames[:] = sorted((d for d in dirnames if not d.startswith(".")), key=natural_key)
        dp = Path(dirpath)
        for name in dirnames:
            if hit(name):
                results.append((dp / name, True))
        for name in sorted(filenames, key=natural_key):
            if not name.startswith(".") and hit(name):
                results.append((dp / name, False))
        if len(results) >= SEARCH_MAX_RESULTS:
            return results[:SEARCH_MAX_RESULTS], True
        # if time.monotonic() - t0 > SEARCH_TIME_LIMIT:  # 検索の時間制限を使う場合はコメント解除
        #     return results, True
    return results, False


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
header{position:sticky;top:0;background:#1b1b1b;padding:10px 16px;border-bottom:1px solid #333;z-index:1;
  display:flex;flex-wrap:wrap;align-items:center;gap:8px 16px}
header a{color:#8ab4f8;text-decoration:none;white-space:nowrap}
.title{flex:1 1 auto;min-width:0;word-break:break-all}
.search{display:flex;gap:6px;flex:1 1 320px;max-width:560px}
.search input{flex:1;min-width:0;padding:6px 10px;border-radius:6px;border:1px solid #444;
  background:#111;color:#ddd;font-size:16px}
.search input:focus{outline:2px solid #8ab4f8;border-color:transparent}
#results{transition:opacity .15s}
#results.loading{opacity:.5}
.info{padding:12px 16px 0;color:#aaa;font-size:14px}
.empty{padding:24px 16px;color:#999}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:14px;padding:16px}
.card{display:block;color:inherit;text-decoration:none;background:#1b1b1b;border-radius:8px;overflow:hidden}
.card:hover{outline:2px solid #8ab4f8}
.thumb{position:relative;aspect-ratio:16/9;background:#222;display:flex;align-items:center;justify-content:center;font-size:40px}
.thumb img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}
.name{padding:8px;font-size:13px;word-break:break-all;line-height:1.35}
.sub{padding:0 8px 8px;margin-top:-4px;font-size:11px;color:#888;word-break:break-all}
.player{max-width:1200px;margin:0 auto;padding:16px}
video{width:100%;max-height:80vh;background:#000;border-radius:8px}
.nav{display:flex;justify-content:space-between;gap:12px;margin-top:12px}
.nav a{color:#8ab4f8;text-decoration:none}
"""

# インクリメンタル検索: 入力が止まったらサーバーに再帰検索を問い合わせ、#results を差し替える
#   - IME変換中も検索する（Android の Gboard は英字入力でも変換中扱いになるため、変換中を除外すると動かない）
#   - 古いリクエストは中断し、最後の入力の結果だけを表示する
#   - URL を ?q= に書き換えるので、再読み込みや動画からの「戻る」でも検索結果が残る
SEARCH_JS = r"""
(() => {
  const input = document.getElementById('q');
  if (!input) return;
  const results = document.getElementById('results');
  const base = input.form.getAttribute('action');  // このフォルダのURL
  const baseTitle = document.body.dataset.title;
  const DELAY = 250;  // 入力が止まってから検索するまでの待ち時間(ms)
  let timer = 0;
  let ctrl = null;
  let lastQ = input.value.trim();

  async function run() {
    clearTimeout(timer);
    const q = input.value.trim();
    if (q === lastQ) return;
    lastQ = q;
    if (ctrl) ctrl.abort();
    ctrl = new AbortController();
    results.classList.add('loading');
    try {
      const res = await fetch(base + '?partial=1&q=' + encodeURIComponent(q), { signal: ctrl.signal });
      if (!res.ok) throw new Error('HTTP ' + res.status);
      results.innerHTML = await res.text();
      results.classList.remove('loading');
      history.replaceState(null, '', q ? base + '?q=' + encodeURIComponent(q) : base);
      document.title = q ? `検索: ${q} - ${baseTitle}` : baseTitle;
    } catch (e) {
      if (e.name === 'AbortError') return;  // 次の入力で中断された（正常）
      results.classList.remove('loading');
      lastQ = null;  // 失敗時は次の入力で再試行させる
      console.error(e);
    }
  }
  const schedule = () => { clearTimeout(timer); timer = setTimeout(run, DELAY); };

  input.addEventListener('input', schedule);
  input.addEventListener('compositionupdate', schedule);  // 変換中に input が来ない環境向けの保険
  input.addEventListener('compositionend', schedule);
  input.addEventListener('keydown', e => {
    if (e.isComposing || e.keyCode === 229) return;  // 変換中のキー操作はIMEに任せる
    if (e.key === 'Escape') { input.value = ''; run(); }
  });
  // Enter はページ遷移せず即時検索（スマホではキーボードを閉じて結果を見やすくする）
  input.form.addEventListener('submit', e => {
    e.preventDefault();
    run();
    if (matchMedia('(pointer: coarse)').matches) input.blur();
  });
  // 「/」キーで検索欄へフォーカス（入力中の欄がある場合は除く）
  document.addEventListener('keydown', e => {
    const tag = (document.activeElement && document.activeElement.tagName) || '';
    if (e.key === '/' && tag !== 'INPUT' && tag !== 'TEXTAREA') { e.preventDefault(); input.focus(); }
  });
})();
"""


def page(title: str, body: str, body_attrs: str = "", extra_css: str = "") -> bytes:
    return f"""<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title><style>{CSS}{extra_css}</style></head>
<body{body_attrs}>{body}</body></html>""".encode("utf-8")


def header_html(d: Path, q: str = "") -> str:
    """一覧/検索結果ページ共通ヘッダ（戻るリンク・タイトル・検索欄）"""
    back = f'<a href="{dir_url(d.parent)}">⬆ 上へ</a>' if d != ROOT else ""
    return (
        f'<header>{back}<b class="title">{html.escape(folder_title(d))}</b>'
        f'<form class="search" action="{dir_url(d)}" method="get" role="search">'
        f'<input id="q" type="search" name="q" value="{html.escape(q)}" '
        f'placeholder="検索（サブフォルダも含む）" autocomplete="off" enterkeyhint="search">'
        f'</form></header>'
    )


def card_html(p: Path, is_dir: bool, sub: str = "") -> str:
    """グリッドの1枚分。sub は名前の下に出す補足（検索結果の所在フォルダなど）"""
    name = html.escape(p.name)
    ext = p.suffix.lower()
    thumb_src = None
    if is_dir:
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
    sub_html = f'<div class="sub">{html.escape(sub)}</div>' if sub else ""
    return (f'<a class="card" href="{href}" data-name="{name}"><div class="thumb">{icon}{img}</div>'
            f'<div class="name">{name}</div>{sub_html}</a>')


def listing_fragment(d: Path) -> str:
    """フォルダ一覧のグリッド部分（インクリメンタル検索で差し替える範囲）"""
    cards = [card_html(Path(e.path), e.is_dir()) for e in visible_entries(d)]
    return f'<div class="grid">{"".join(cards)}</div>' if cards else '<div class="empty">空のフォルダです</div>'


def search_fragment(d: Path, q: str) -> str:
    """検索結果の件数表示＋グリッド部分（インクリメンタル検索で差し替える範囲）"""
    results, truncated = search(d, q)
    cards = []
    for p, is_dir in results:
        rel_parent = p.parent.relative_to(d).as_posix()
        where = "📂 " + ("（このフォルダ直下）" if rel_parent == "." else rel_parent)
        cards.append(card_html(p, is_dir, sub=where))
    msg = f'「{html.escape(q)}」の検索結果: {len(results)} 件'
    if truncated:
        msg += "（上限に達したため打ち切り。キーワードを増やして絞り込んでください）"
    grid = (f'<div class="grid">{"".join(cards)}</div>' if cards
            else '<div class="empty">見つかりませんでした</div>')
    return f'<div class="info">{msg}</div>{grid}'


def folder_html(d: Path, q: str = "") -> bytes:
    """フォルダページ全体。q があれば検索結果を初期表示（再読み込み・戻る用）"""
    frag = search_fragment(d, q) if q else listing_fragment(d)
    body = f'{header_html(d, q)}<main id="results">{frag}</main><script>{SEARCH_JS}</script>'
    title = folder_title(d)
    full_title = f"検索: {q} - {title}" if q else title
    return page(full_title, body, f' data-title="{html.escape(title)}"')


def static_text(name: str) -> str:
    """プレーヤー用の JS/CSS（毎回読み込むので、編集後はブラウザ再読み込みだけで反映される）"""
    try:
        return (STATIC_DIR / name).read_text(encoding="utf-8")
    except OSError:
        return ""


def player_html(f: Path) -> bytes:
    siblings = [Path(e.path) for e in visible_entries(f.parent)
                if e.is_file() and Path(e.name).suffix.lower() in VIDEO_EXTS]
    idx = siblings.index(f) if f in siblings else -1
    prev_link = (f'<a href="{to_url(siblings[idx-1])}?play">◀ {html.escape(siblings[idx-1].name)}</a>'
                 if idx > 0 else "<span></span>")
    next_link = (f'<a href="{to_url(siblings[idx+1])}?play">{html.escape(siblings[idx+1].name)} ▶</a>'
                 if 0 <= idx < len(siblings) - 1 else "<span></span>")
    back_link = ""
    # ===== 一覧へ戻るリンク（必要なら有効化）=====
    # 注釈: 上部のヘッダ（一覧へ・タイトル）を削除したため、ページ内に一覧へ戻る導線がありません
    #       （ブラウザの「戻る」で代用）。下部ナビの中央に「一覧へ」を出したい場合は以下のコメントを外してください。
    # back_link = f'<a href="{dir_url(f.parent)}">⬆ 一覧へ</a>'

    # シームレスループ用に <video> を2枚重ねる（片方を裏でループ開始点に待機させて入れ替える）。
    # 操作バーは player.js が制御する独自UI。
    body = f"""<div class="player">
  <div class="pwrap" id="pwrap">
    <div class="stage" id="stage">
      <video class="active" playsinline preload="auto" data-src="{to_url(f)}"></video>
      <video playsinline preload="auto" muted></video>
      <div class="bigplay" id="bigplay" hidden>▶</div>
      <div class="toast" id="toast"></div>
      <div class="tapfx" id="tapfx"></div>
      <div class="swipefx" id="swipefx"><div class="d"></div><div class="t"></div></div>
    </div>
    <div class="ctrl" id="ctrl">
      <div class="seek" id="seek">
        <div class="seek-track"><div class="seek-buf" id="seekBuf"></div><div class="seek-fill" id="seekFill"></div><div class="seek-ab" id="seekAB"></div></div>
        <div class="seek-mark" id="markA">A</div><div class="seek-mark" id="markB">B</div>
        <div class="seek-knob" id="seekKnob"></div>
      </div>
      <div class="row">
        <button id="btnPlay" title="再生/一時停止 (Space / K)">▶</button>
        <button id="btnPrevF" title="1コマ戻る (,)">◀|</button>
        <button id="btnNextF" title="1コマ進む (.)">|▶</button>
        <span class="time" id="time">0:00 / 0:00</span>
        <button id="btnMute" title="ミュート (M)">🔊</button>
        <input id="vol" type="range" min="0" max="1" step="0.05" value="1" title="音量 (↑/↓)">
        <span class="spacer"></span>
        <button id="btnLoop" class="toggle" title="1動画ループ ON/OFF (L)">🔁 ループOFF</button>
        <button id="btnABLoop" class="toggle" title="A-Bループ ON/OFF (X)">🔂 A-B OFF</button>
        <button id="btnA" title="A点を現在位置に設定 (A)">A</button>
        <button id="btnB" title="B点を現在位置に設定 (B)">B</button>
        <button id="btnAB" title="A-B点を編集（数値入力・片方だけ解除）">✎</button>
        <select id="rate" title="再生速度">
          <option value="0.25">0.25x</option><option value="0.5">0.5x</option><option value="0.75">0.75x</option>
          <option value="1" selected>1x</option><option value="1.25">1.25x</option><option value="1.5">1.5x</option><option value="2">2x</option>
        </select>
        <button id="btnFs" title="全画面 (F)">⛶</button>
      </div>
      <div class="abpanel" id="abPanel" hidden>
        <div class="abrow" data-p="a">
          <span class="ablabel">A</span>
          <input class="abm" type="text" inputmode="numeric" placeholder="分" autocomplete="off" aria-label="A点 分">
          <span>:</span>
          <input class="abs" type="text" inputmode="decimal" placeholder="秒" autocomplete="off" aria-label="A点 秒">
          <button data-act="now" title="A点を現在位置で上書き">現在位置</button>
          <button data-act="go" title="A点へ移動">移動</button>
          <button data-act="clr" title="A点だけ解除">✕</button>
        </div>
        <div class="abrow" data-p="b">
          <span class="ablabel">B</span>
          <input class="abm" type="text" inputmode="numeric" placeholder="分" autocomplete="off" aria-label="B点 分">
          <span>:</span>
          <input class="abs" type="text" inputmode="decimal" placeholder="秒" autocomplete="off" aria-label="B点 秒">
          <button data-act="now" title="B点を現在位置で上書き">現在位置</button>
          <button data-act="go" title="B点へ移動">移動</button>
          <button data-act="clr" title="B点だけ解除">✕</button>
        </div>
        <div class="abrow abfoot">
          <span class="abnote">A のみ → A〜末尾 ／ B のみ → 先頭〜B をループ</span>
          <button id="abClearAll">A-B 全解除</button>
        </div>
      </div>
    </div>
  </div>
  <div class="nav">{prev_link}{back_link}{next_link}</div>
  <div class="help help-touch">映像をダブルタップ: 左=10秒戻る ／ 中央=全画面 ／ 右=10秒進む（左右は続けてタップでさらにスキップ） ／ 横スワイプ: 早送り・巻き戻し（端から端で2分）</div>
  <div class="help help-key">Space/K: 再生・停止 ／ ←→: 5秒 ／ , .: コマ送り ／ L: ループ ／ X: A-Bループ ／ A・B: A-B点設定 ／ C: A-B点全解除 ／ M: ミュート ／ F: 全画面 ／ 映像ダブルクリック: 左=10秒戻る・中央=全画面・右=10秒進む ／ 映像を横ドラッグ: 早送り・巻き戻し（端から端で2分）</div>
</div>
<script>{static_text("player.js")}</script>"""
    return page(f.name, body, extra_css=static_text("player.css"))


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
                loc = parsed.path + "/" + (f"?{parsed.query}" if parsed.query else "")
                self.send_response(301)
                self.send_header("Location", loc)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            qs = urllib.parse.parse_qs(parsed.query)
            q = qs.get("q", [""])[0].strip()
            if "partial" in qs:  # インクリメンタル検索（JS）からの部分HTML要求
                frag = search_fragment(target, q) if q else listing_fragment(target)
                return self.send_bytes(frag.encode("utf-8"), "text/html; charset=utf-8", head)
            return self.send_bytes(folder_html(target, q), "text/html; charset=utf-8", head)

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
