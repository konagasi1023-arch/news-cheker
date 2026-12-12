"""
main.py - News Cheker サーバー（FastAPI）

エンドポイント:
  POST /webhook  - ブックマークレットから URL を受信して Notion に保存
  GET  /save     - PWA シェアターゲット（Chrome 共有から URL を受信）
  GET  /health   - Render.com ヘルスチェック + UptimeRobot ping 用
  GET  /         - PWA ホームページ
  GET  /manifest.json - PWA マニフェスト
  GET  /sw.js    - サービスワーカー
  GET  /icon.svg - アプリアイコン

環境変数（.env または Render.com のダッシュボードで設定）:
  NOTION_TOKEN       - Notion インテグレーションのシークレットキー
  NOTION_DATABASE_ID - News Cheker DB の ID
"""

import os
import io
import json
import re
import struct
import zlib
from urllib.parse import urlparse
import threading
import time
from fastapi import FastAPI, Request, HTTPException, BackgroundTasks
from fastapi.responses import JSONResponse, HTMLResponse, Response, PlainTextResponse
from fastapi.middleware.cors import CORSMiddleware


def _make_png(width: int, height: int, r: int, g: int, b: int) -> bytes:
    """標準ライブラリのみで単色 PNG を生成する"""
    def chunk(name: bytes, data: bytes) -> bytes:
        c = name + data
        return struct.pack('>I', len(data)) + c + struct.pack('>I', zlib.crc32(c) & 0xffffffff)
    raw = b''.join(b'\x00' + bytes([r, g, b] * width) for _ in range(height))
    return (b'\x89PNG\r\n\x1a\n'
            + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(raw))
            + chunk(b'IEND', b''))

import html as html_module
import urllib.request
import urllib.parse
from html.parser import HTMLParser
import notion_writer
import gemini_client

X_STATUS_RE = re.compile(
    r"https?://(?:x|twitter|mobile\.twitter)\.com/[^/]+/status(?:es)?/\d+"
)


def _get_json(url: str, timeout: int = 12) -> dict:
    """JSON を取得する。失敗したら None"""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def _x_from_oembed(url: str) -> dict:
    """X 公式 oEmbed から投稿を取得する（認証不要・公開ポストのみ）"""
    api = ("https://publish.twitter.com/oembed?omit_script=1&lang=ja&url="
           + urllib.parse.quote(url, safe=""))
    data = _get_json(api, timeout=10)
    if not data:
        return None

    text = ""
    m = re.search(r"<p[^>]*>(.*?)</p>", data.get("html", ""), re.DOTALL)
    if m:
        text = re.sub(r"<br\s*/?>", "\n", m.group(1))
        text = html_module.unescape(re.sub(r"<[^>]+>", "", text)).strip()

    author = data.get("author_name", "")
    if not (author or text):
        return None
    return {"author": author, "text": text, "links": []}


def _x_from_fxtwitter(status_id: str) -> dict:
    """
    fxtwitter から投稿を取得する。
    公式 oEmbed は長文投稿を 174 字ほどで打ち切るため、全文が要るときに使う。
    有志運営の無料サービスなので、落ちていても公式の結果で動くようにしておく。
    """
    data = _get_json(f"https://api.fxtwitter.com/status/{status_id}", timeout=15)
    if not data:
        return None
    tweet = data.get("tweet") or {}
    text = (tweet.get("text") or "").strip()
    if not text:
        return None

    links = []
    for key in ("url", "expanded_url"):
        for item in (tweet.get("media", {}) or {}).get("external", []) or []:
            if item.get(key):
                links.append(item[key])
    return {
        "author": (tweet.get("author") or {}).get("name", ""),
        "text": text,
        "links": links,
    }


def _expand_x_links(text: str) -> list:
    """投稿本文に含まれる t.co 以外の URL を拾う（記事リンクをたどるため）"""
    urls = []
    for u in re.findall(r"https?://[^\s　]+", text):
        u = u.rstrip("）)、。,")
        if "//t.co/" in u or "twitter.com" in u or "x.com" in u:
            continue
        if u not in urls:
            urls.append(u)
    return urls


def fetch_x_post(url: str) -> dict:
    """
    X（Twitter）のポストを取得する。

    公式 oEmbed を先に試し、長文投稿で打ち切られている場合だけ fxtwitter で全文を取る。
    投稿が記事へのリンクを含む場合は、その記事の本文も続けて読み込む。

    Returns:
        {"title": "投稿者: 本文冒頭", "description": 投稿本文（＋リンク先本文）}
    """
    m = X_STATUS_RE.match(url)
    if not m:
        return None
    status_id = url.rstrip("/").split("/")[-1].split("?")[0]

    post = _x_from_oembed(url)
    # 長文投稿は末尾が省略記号か「続きを読む」の t.co リンクになる。
    # どちらかに当てはまれば全文を取り直す。
    tail = (post or {}).get("text", "").rstrip()[-60:]
    truncated = not post or "…" in tail or "..." in tail or "//t.co/" in tail
    if truncated:
        full = _x_from_fxtwitter(status_id)
        if full and len(full["text"]) > len((post or {}).get("text", "")):
            post = full
    if not post:
        return None

    text = post["text"]
    first_line = next((l for l in text.split("\n") if l.strip()), "")
    author = post["author"]
    title = f"{author}: {first_line[:60]}" if author else first_line[:80]

    # 投稿が紹介している記事があれば、その本文も材料にする
    body = text
    for link in (_expand_x_links(text) + post["links"])[:2]:
        try:
            article = extract_article_body(_download_html(link))
        except Exception:
            article = ""
        if article:
            body += f"\n\n【リンク先記事: {link}】\n{article[:3000]}"

    return {"title": title.strip(" :"), "description": body}


def _extract_meta(html: str, prop_patterns: list) -> str:
    """
    メタタグの content を取得する。
    属性の順序が逆のパターンと、引用符の無い属性値（Forbes など）にも対応する。
    """
    # 引用符あり / 無し（次の属性の直前まで）の両方を拾う
    value = r'(?:"([^"]*)"|\'([^\']*)\'|([^\s>]+))'
    for attr, name in prop_patterns:
        for pattern in (
            rf'<meta[^>]+{attr}=["\']?{re.escape(name)}["\']?[^>]*?content={value}',
            rf'<meta[^>]+content={value}[^>]*?{attr}=["\']?{re.escape(name)}["\']?',
        ):
            m = re.search(pattern, html, re.IGNORECASE)
            if m:
                found = next((g for g in m.groups() if g), "")
                if found:
                    return found
    return ""


# ログインを要求された先のURL。ここに飛ばされたページの中身は記事ではない
LOGIN_WALL_RE = re.compile(r"/(login|signin|sign_in|accounts/login)\b", re.IGNORECASE)

# LinkedIn の「これはLinkedIn上のリンクではありません」外部リンク警告ページで、
# 本当の行き先を指すボタン。lnkd.in の短縮リンクも linkedin.com/safety/go も
# 最終的にこの警告ページに着地することがある（実測：クリック先は本文が読める）。
LINKEDIN_EXTERNAL_LINK_RE = re.compile(
    r'data-tracking-control-name="external_url_click"[^>]*href="([^"]+)"')


def _extract_linkedin_redirect_target(html: str) -> str:
    """LinkedInの外部リンク警告ページから、埋め込まれた本当の行き先URLを取り出す"""
    m = LINKEDIN_EXTERNAL_LINK_RE.search(html)
    return html_module.unescape(m.group(1)) if m else ""


def _unwrap_linkedin_safety_url(url: str) -> str:
    """
    `linkedin.com/safety/go/?url=...` は直接取得すると0バイトで拒否される
    （警告ページの中身を見る以前にブロックされる）。
    行き先はこの時点でクエリパラメータに入っているので、先に取り出しておく。
    """
    if "linkedin.com/safety/go" in url:
        m = re.search(r"[?&]url=([^&]+)", url)
        return urllib.parse.unquote(m.group(1)) if m else url
    # Facebook の外部リンク転送（l.facebook.com / lm.facebook.com の l.php?u=…）も同じ形。
    # 転送ページを取りに行くとログイン画面に落ちるので、行き先を先に取り出す（2026-09-25）
    if re.match(r"https?://(l|lm)\.facebook\.com/l\.php", url):
        m = re.search(r"[?&]u=([^&]+)", url)
        return urllib.parse.unquote(m.group(1)) if m else url
    return url


# 記事ページの読み込み上限。400KB だと、本文の手前に広告やスクリプトを大量に積む
# ページで本文に届かない。BRIDGE（thebridge.jp）は 440KB あり、本文の <article> が
# 424KB の位置から始まっていて、題名だけ取れて本文は0字になっていた（2026-09-25）。
# 2MB あれば十分で、Render のメモリにも響かない。
HTML_MAX_BYTES = 2_000_000


# PDF はページを丸ごと読み込むので、大きすぎるものは諦める。
# Render の無料プランはメモリ512MBはプロセス全体の上限。上限は実測で3回引き上げた：
#   8MB  → 11.9MB の Google の資料が開けなかった（2026-09-08）
#   20MB → 21.2MB の Google の資料が開けなかった（2026-09-14）
#   50MB → 51.1MB の Google の資料（Gemini Enterprise ガイド）が開けなかった（2026-09-22）
# Google の配布資料は画像が多く、回を追うごとに大きくなっている。
# 15MB を超えると Gemini には埋め込めないが、gemini_client が Files API
# （2GBまで）に切り替えるので図表の説明も付く。
PDF_MAX_BYTES = 100_000_000
PDF_MAX_PAGES = 40
# 大きい PDF の取り直しは 12 秒では終わらないことがある
PDF_DOWNLOAD_TIMEOUT = 120


def looks_like_pdf(raw: bytes, content_type: str = "", url: str = "") -> bool:
    """
    中身が PDF かどうかを見る。

    拡張子だけで判定しない。PDF は `/download?id=…` のような
    拡張子の無いURLで配られることが多い。先頭のバイト列がいちばん確実。
    """
    if raw[:5] == b"%PDF-":
        return True
    if "application/pdf" in (content_type or "").lower():
        return True
    return (url or "").lower().split("?")[0].endswith(".pdf")


GOOGLEBOT_UA = "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"
# Googlebot を騙る間口を最初に試す（検索エンジンにだけ本文を見せるサイトが多いため）。
# ただし Unity のように既知ボットのUAを名指しで403にするサイトもある
# （実測：Googlebot/Bingbotは403、通常ブラウザのUAは200）。
# そのときだけブラウザ風UAで1回だけ取り直す。
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")


def _download_raw(url: str, max_bytes: int = HTML_MAX_BYTES, timeout: int = 12) -> tuple:
    """
    URL の中身をバイト列のまま取得する。

    Returns:
        (バイト列, Content-Type, 最終URL)。失敗時は (b"", "", "")
    """
    for ua in (GOOGLEBOT_UA, BROWSER_UA):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": ua})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return (resp.read(max_bytes),
                        resp.headers.get("Content-Type", ""),
                        resp.geturl())
        except urllib.error.HTTPError as e:
            if e.code != 403 or ua != GOOGLEBOT_UA:
                return b"", "", ""
            # 403 だけブラウザ風UAで1回だけ取り直す。続けてループへ
        except Exception:
            return b"", "", ""
    return b"", "", ""


def _decode_html(raw: bytes, content_type: str) -> str:
    """バイト列を charset を考慮して文字列にする"""
    charset_match = re.search(r"charset=([\w-]+)", content_type or "")
    charset = charset_match.group(1) if charset_match else None
    if not charset:
        meta_match = re.search(
            rb'<meta[^>]+charset=["\']?([\w-]+)', raw, re.IGNORECASE)
        charset = meta_match.group(1).decode("ascii", errors="ignore") if meta_match else "utf-8"
    try:
        return raw.decode(charset, errors="ignore")
    except LookupError:
        # 知らない charset 名が書かれていることがある。utf-8 で読み直す
        return raw.decode("utf-8", errors="ignore")


def _html_from(raw: bytes, content_type: str, final_url: str) -> str:
    """
    取得した中身を HTML の文字列にする。記事として使えないものは空にする。

    ログイン画面に飛ばされた場合も空文字を返す。ログイン画面にも
    og:title などは付いているので、そのまま使うと
    「このページを見るには、ログインまたは登録してください」が
    記事の題名として保存されてしまう。

    PDF もここでは空にする。文字として復号しても圧縮データが
    文字化けして残るだけで、本文は1字も取れない（実測で0字）。
    PDF は read_pdf_document が扱う。
    """
    if not raw:
        return ""
    if looks_like_pdf(raw, content_type, final_url):
        return ""
    if final_url and LOGIN_WALL_RE.search(final_url):
        return ""
    html = _decode_html(raw, content_type)
    # リダイレクトせずにログイン画面を返してくる場合もある。
    # ただしパスワード欄の有無で判定すると、記事の読めるサイトでも
    # ヘッダーのログイン欄に反応してしまう（GIGAZINE で確認）。
    # ログイン画面そのものを指す目印だけを見る。
    if html and re.search(r'id="login_form"', html[:200000], re.IGNORECASE):
        return ""
    return html


def _download_html(url: str, max_bytes: int = HTML_MAX_BYTES, timeout: int = 12) -> str:
    """記事ページの HTML を取得する。失敗時は空文字。"""
    return _html_from(*_download_raw(url, max_bytes, timeout))


def extract_pdf_text(raw: bytes) -> dict:
    """
    PDF のバイト列から文字を取り出す。

    「開けなかった」と「文字が入っていない」を区別して返す。
    紙をスキャンして作られた PDF は文字を持たないので、ここでは0字になる。
    そのときは図表の読み取り（gemini_client.describe_pdf）が本文の代わりになる。
    """
    try:
        from pypdf import PdfReader
    except ImportError:
        return {"ok": False, "text": "", "title": "", "pages": 0,
                "reason": "pypdf が入っていない"}

    try:
        reader = PdfReader(io.BytesIO(raw))
        total = len(reader.pages)
        chunks = [(page.extract_text() or "") for page in reader.pages[:PDF_MAX_PAGES]]
        try:
            meta = reader.metadata
            title = (meta.title or "").strip() if meta else ""
        except Exception:
            title = ""  # メタデータが壊れていても本文は使える
    except Exception as e:
        return {"ok": False, "text": "", "title": "", "pages": 0,
                "reason": f"PDFを開けない: {type(e).__name__}: {str(e)[:80]}"}

    text = re.sub(r"\n{3,}", "\n\n", "\n".join(chunks)).strip()
    if len(text) < 100:
        return {"ok": False, "text": "", "title": title, "pages": total,
                "reason": f"文字が入っていない（{total}ページ・画像として作られたPDFの可能性）"}
    return {"ok": True, "text": text, "title": title, "pages": total, "reason": ""}


def read_pdf_document(url: str, raw: bytes, truncated: bool) -> dict:
    """
    PDF から本文と図表の説明を作る。

    pypdf が取り出せるのは文字だけで、グラフや図は画像なので読めない。
    そこで PDF そのものを Gemini にも渡し、図表の中身を文章にしてもらう。

    **役割を分ける。** 本文は pypdf の原文、図表の説明はモデルが書いたもの。
    同じ資料なので、放っておくと説明側が本文の要約まで書いて二重になる。
    本文が取れたかどうかを渡して、取れているなら図表だけを書かせる。

    Returns:
        {"title", "note"（図表の説明）, "body"（原文）, "pages", "reason"}
    """
    if truncated:
        # 途中で切れた PDF は壊れていて開けない。上限を上げて取り直す
        raw, content_type, final_url = _download_raw(
            url, max_bytes=PDF_MAX_BYTES, timeout=PDF_DOWNLOAD_TIMEOUT)
        if not raw or not looks_like_pdf(raw, content_type, final_url or url):
            return {"title": "", "note": "", "body": "", "pages": 0,
                    "reason": "大きいPDFの取り直しに失敗した"}
        if len(raw) >= PDF_MAX_BYTES:
            # 上限で切れている。pypdf は「Root が無い」と言うだけで
            # 大きさが原因だとは分からないので、ここで名指しにする
            return {"title": "", "note": "", "body": "", "pages": 0,
                    "reason": f"PDFが上限 {PDF_MAX_BYTES // 1_000_000}MB より大きい"}

    text = extract_pdf_text(raw)
    figures = gemini_client.describe_pdf(raw, has_text=text["ok"])

    reasons = []
    if not figures["ok"]:
        reasons.append(f"図表: {figures['reason']}")
    if not text["ok"]:
        reasons.append(f"本文: {text['reason']}")

    note = ""
    if figures["ok"]:
        # スキャンPDFでは、この説明が本文の代わりになる
        label = "【図表・グラフの説明】" if text["ok"] else "【PDFの読み取り】"
        note = f"{label}\n{figures['text']}"

    return {"title": text["title"], "note": note, "body": text["text"],
            "pages": text["pages"], "reason": " / ".join(reasons)}


SMARTNEWS_HOST_RE = re.compile(r"https?://(?:www\.|l\.)?smartnews\.com/")


def resolve_smartnews(url: str) -> dict:
    """
    SmartNews の記事ページから元記事の情報を取り出す。

    SmartNews のページは JS 描画で本文を持たないが、SSR された HTML に
    linkData（元記事URL・媒体名・著者）が JS オブジェクトとして埋まっている。

    Returns:
        {"url": 元記事URL, "site": 媒体名, "author": 著者名} / 見つからなければ None
    """
    if not SMARTNEWS_HOST_RE.match(url):
        return None
    html = _download_html(url, max_bytes=200000)
    if not html:
        return None

    # SmartNews は素の JS オブジェクト（url:"..."）と、
    # エスケープされた JSON（\"url\":\"...\"）のどちらの形でも埋め込んでくる。
    # キーの前後に付きうる引用符とバックスラッシュを吸収する。
    def field(name: str, value: str = r'[^"\\]+') -> str:
        # キーと値それぞれの前に、エスケープ由来のバックスラッシュが入りうる
        return rf'\\?"?{name}\\?"?\s*:\s*\\?"({value})'

    m = re.search(
        rf'linkData\\?"?\s*:\s*\{{.{{0,400}}?{field("url", r"https?://[^\"\\]+")}',
        html, re.DOTALL)
    if not m:
        return None
    site = re.search(rf'\\?"?site\\?"?\s*:\s*\{{{field("name")}', html)
    author = re.search(rf'\\?"?author\\?"?\s*:\s*\{{{field("name")}', html)
    return {
        "url": m.group(1),
        "site": site.group(1) if site else "",
        "author": author.group(1) if author else "",
    }


class _ArticleParser(HTMLParser):
    """
    段落テキストを、それが属するブロック要素ごとに集めるパーサー。

    ページ全体の <p> をまとめて拾うと、関連記事リンクやサイドバーが
    本文に混ざってしまう。本文は特定のコンテナに固まっているので、
    「配下の段落テキストが最も多いコンテナ」を本文とみなす。
    """

    # 本文が入りうるコンテナ
    CONTAINERS = {"div", "section", "article", "main", "td"}
    # 中身を捨てる要素
    SKIP = {"script", "style", "nav", "header", "footer", "aside", "form",
            "figure", "figcaption", "noscript", "select", "button"}
    # 段落として扱う要素
    BLOCKS = {"p", "h2", "h3", "h4", "li", "blockquote", "dd"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []          # 開いているコンテナの id
        self.blocks = {}         # コンテナ id -> [直下の段落テキスト]
        self.scores = {}         # コンテナ id -> 本文らしさのスコア
        self.children = {}       # コンテナ id -> [子コンテナ id]
        self.parent = {}         # コンテナ id -> 親コンテナ id
        self.counter = 0
        self.skip_depth = 0
        self.skip_stack = []     # 開いている読み飛ばし要素（閉じ忘れに耐えるため種類を覚える）
        self.current = None      # 収集中の段落テキスト
        self.link_chars = {}     # コンテナ id -> リンク内の文字数
        self.in_link = False

    def _flush(self):
        """収集中の段落を確定させる（</p> が省略された HTML にも対応するため）"""
        if self.current is None:
            return
        text = re.sub(r"\s+", " ", "".join(self.current)).strip()
        self.current = None
        # 短い行は見出しナビやクレジットのことが多い
        if len(text) < 25 or not self.stack:
            return
        # 段落は直近のコンテナに入れる。ただし本文が段落ごとに div で
        # 包まれている場合に備え、祖先にもスコアを配分する
        # （近いほど高く。readability と同じ考え方）
        self.blocks[self.stack[-1]].append(text)
        for depth, cid in enumerate(reversed(self.stack)):
            self.scores[cid] = self.scores.get(cid, 0) + len(text) / (depth + 1)
            if depth >= 4:
                break

    def handle_starttag(self, tag, attrs):
        # スキップ対象の入れ子だけを数える（他のタグでは増やさない）
        if tag in self.SKIP:
            self._flush()
            self.skip_stack.append(tag)
            self.skip_depth = len(self.skip_stack)
            return
        if self.skip_depth:
            return
        if tag in self.CONTAINERS:
            self._flush()
            self.counter += 1
            if self.stack:
                self.children.setdefault(self.stack[-1], []).append(self.counter)
                self.parent[self.counter] = self.stack[-1]
            self.stack.append(self.counter)
            self.blocks[self.counter] = []
            self.link_chars[self.counter] = 0
        elif tag in self.BLOCKS:
            self._flush()
            self.current = []
        elif tag == "a":
            self.in_link = True

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            # 閉じタグに対応する開きタグまで一緒に閉じる。東洋経済は
            # <button>ログイン</a> のように閉じ方を間違えており、数だけで数えると
            # 読み飛ばしが永久に終わらず、本文の段落が1つも拾われなかった（2026-12-11）。
            # 対応する開きタグが無い閉じタグは無視する
            if tag in self.skip_stack:
                while self.skip_stack and self.skip_stack.pop() != tag:
                    pass
            self.skip_depth = len(self.skip_stack)
            return
        if self.skip_depth:
            return
        if tag in self.CONTAINERS:
            self._flush()
            if self.stack:
                self.stack.pop()
        elif tag in self.BLOCKS:
            self._flush()
        elif tag == "a":
            self.in_link = False

    def handle_data(self, data):
        if self.skip_depth:
            return
        if self.current is None:
            # 段落タグを使わず div に直接本文を置くサイトがある。
            # そういう地の文も1つの段落として拾う（拾いすぎは _flush の
            # 文字数下限とリンク比率の減点で落ちる）
            if not self.stack or not data.strip():
                return
            self.current = []
        self.current.append(data)
        if self.in_link and self.stack:
            self.link_chars[self.stack[-1]] += len(data.strip())

    def _collect(self, cid: int) -> list:
        """コンテナ配下の段落を出現順に集める"""
        texts = list(self.blocks.get(cid, []))
        for child in self.children.get(cid, []):
            texts.extend(self._collect(child))
        return texts

    def _link_chars_deep(self, cid: int) -> int:
        """コンテナ配下のリンク文字数を合計する"""
        total = self.link_chars.get(cid, 0)
        for child in self.children.get(cid, []):
            total += self._link_chars_deep(child)
        return total

    # 地の文なら句点がこれくらいの密度で現れる。
    # 見出しの一覧はほとんど句点を含まないので、これで見分けられる
    # （実測: 本文は千字あたり9〜21個、見出し一覧は2個未満）
    MIN_PERIODS_PER_1000 = 5

    # 本文が見出しごとに別々の枠に分かれているページがある（WPP Media の予測ページは
    # 前半2,103字と後半2,229字が兄弟の枠で、共通の親には点数が付かず、後半だけが採られて
    # 前半の予測数字が落ちた。2026-12-11）。点数が最良の MERGE_RATIO 以上で、共通の親が
    # MERGE_LEVELS 階層以内にある別の枠は、同じ本文の続きとして出現順につなぐ。
    MERGE_RATIO = 0.6
    MERGE_LEVELS = 6
    MERGE_MAX = 4

    def _ancestors(self, cid: int) -> list:
        chain = []
        while cid in self.parent:
            cid = self.parent[cid]
            chain.append(cid)
        return chain

    def _mergeable(self, a: int, b: int) -> bool:
        """a と b が入れ子でなく、共通の親が MERGE_LEVELS 階層以内にあるか"""
        chain_a, chain_b = self._ancestors(a), self._ancestors(b)
        if b in chain_a or a in chain_b:
            return False                 # 入れ子（片方がもう片方の中身）
        for i, anc in enumerate(chain_a[:self.MERGE_LEVELS]):
            if anc in chain_b[:self.MERGE_LEVELS]:
                return True
        return False

    def best_text(self) -> str:
        """本文らしさが最も高いコンテナ（と、その続きの兄弟の枠）のテキストを返す"""
        cands = self._candidates()
        if not cands:
            return ""
        cands.sort(key=lambda c: -c[0])
        chosen = [cands[0]]
        for score, cid, joined in cands[1:]:
            if len(chosen) >= self.MERGE_MAX or score < cands[0][0] * self.MERGE_RATIO:
                break
            if all(self._mergeable(cid, c[1]) for c in chosen):
                chosen.append((score, cid, joined))
        chosen.sort(key=lambda c: c[1])          # 出現順（id は文書順に増える）
        return "\n".join(c[2] for c in chosen)

    def _candidates(self) -> list:
        """本文として採れる枠を [(調整後の点数, id, テキスト), ...] で返す"""
        out = []
        for cid, score in self.scores.items():
            texts = self._collect(cid)
            total = sum(len(t) for t in texts)
            if total < 200:
                continue
            joined = "\n".join(texts)
            # 句点が少ないものは記事一覧やナビゲーションなので採らない。
            # 英語の文末は「. 」だけでなく、段落の最後（「.」の直後が改行か末尾）も数える。
            # 以前は「. 」しか数えず、1〜2文の短い段落が続く英語記事（Entrepreneur.com）が
            # 千字あたり3.4個と判定されて本文ごと捨てられていた（2026-09-24）。
            periods = joined.count("。") + len(re.findall(r"[.!?](?=\s|$)", joined))
            if periods / total * 1000 < self.MIN_PERIODS_PER_1000:
                continue
            # リンクだらけのコンテナは関連記事一覧なので減点する
            link_ratio = self._link_chars_deep(cid) / max(total, 1)
            adjusted = score * (1 - min(link_ratio, 1.0))
            if adjusted > 0:
                out.append((adjusted, cid, joined))
        return out


def extract_article_body(html: str) -> str:
    """
    記事ページの HTML から本文テキストを抽出する。
    JSON-LD の articleBody があればそれを使い、無ければ本文密度で判定する。
    """
    # 1. JSON-LD の articleBody（最も正確）
    for m in re.finditer(
            r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>',
            html, re.DOTALL | re.IGNORECASE):
        try:
            data = json.loads(m.group(1).strip())
        except Exception:
            continue
        for item in (data if isinstance(data, list) else [data]):
            if isinstance(item, dict):
                body = item.get("articleBody")
                if isinstance(body, str) and len(body) > 200:
                    return re.sub(r"\s+", " ", html_module.unescape(body)).strip()

    # 2. 本文密度で判定する
    try:
        parser = _ArticleParser()
        parser.feed(html)
        return parser.best_text()
    except Exception:
        return ""


def _strip_smartnews_chrome(text: str) -> str:
    """SmartNews のページ本体に混ざるフッターや導線の文言を落とす"""
    noise = ("特定商取引法", "電気通信事業法", "ヘルプセンター", "運営会社",
             "アプリをダウンロード", "続きを読もう", "媒体運営者", "開発者ブログ",
             "利用規約", "プライバシーポリシー")
    lines = [l for l in text.split("\n")
             if l.strip() and not any(w in l for w in noise)]
    return "\n".join(lines)


_BLOCK_NOTICES = ("コンテンツブロックが有効であることを検知",)

# ページに埋め込まれた PDF の在り処（2026-10-01 ユーザー依頼）。
# IAB Tech Lab の標準文書のページは、本文が数行の紹介だけで、中身は WordPress の
# ファイルブロック（<object data="….pdf" type="application/pdf">）に埋め込まれた PDF にある。
_EMBED_PDF_RES = [
    re.compile(r'<object[^>]+data=["\']([^"\']+)["\'][^>]*type=["\']application/pdf', re.I),
    re.compile(r'<object[^>]+type=["\']application/pdf["\'][^>]*data=["\']([^"\']+)', re.I),
    re.compile(r'<embed[^>]+src=["\']([^"\']+\.pdf(?:\?[^"\']*)?)["\']', re.I),
    # PDF.js や Google のビューアに渡しているもの（…viewer?file=…pdf / ?url=…pdf）。
    # 下の「iframe に直接 .pdf」より先に見る（先に見るとビューア自体の URL を拾う）
    re.compile(r'<iframe[^>]+src=["\'][^"\']*[?&](?:file|url)=([^"\'&]+\.pdf)', re.I),
    re.compile(r'<iframe[^>]+src=["\']([^"\']+\.pdf(?:\?[^"\']*)?)["\']', re.I),
    re.compile(r'<a[^>]+class=["\'][^"\']*wp-block-file__button[^"\']*["\'][^>]*href=["\']([^"\']+\.pdf)', re.I),
    # JavaScript の PDF ビューアに data 属性で渡しているもの（The Trade Desk の
    # `<section class="pdf-embed" data-pdf-url="….pdf">`、2026-10-01）
    re.compile(r'data-[\w-]*(?:pdf|file|src|url|document)[\w-]*=["\']([^"\']+\.pdf(?:\?[^"\']*)?)["\']', re.I),
    # 「Download」「ダウンロード」と書かれたボタンのリンク（ホワイトペーパーの送信後のお礼ページ）
    re.compile(r'<a[^>]+href=["\']([^"\']+\.pdf(?:\?[^"\']*)?)["\'][^>]*>\s*(?:<[^>]+>\s*)*[^<]{0,20}?'
               r'(?:Download|ダウンロード|資料を見る|Read the (?:full )?report|View (?:the )?(?:report|PDF))', re.I),
]
# ページ自身の本文がこれより短いときだけ、埋め込み PDF を本文にする
# （記事に参考資料の PDF が付いているだけのページでは、記事の本文を優先する）
EMBED_PDF_MAX_PAGE_BODY = 1500


def _find_embedded_pdf(html: str, base_url: str) -> str:
    for pattern in _EMBED_PDF_RES:
        m = pattern.search(html)
        if m:
            return urllib.parse.urljoin(base_url, html_module.unescape(urllib.parse.unquote(m.group(1))))
    return ""


def _read_embedded_pdf(pdf_url: str) -> dict:
    """埋め込み PDF を取って読む。読めなければ空の dict"""
    raw, content_type, final_url = _download_raw(pdf_url, timeout=30)
    if not raw or not looks_like_pdf(raw, content_type, final_url or pdf_url):
        print(f"[pdf] 埋め込みPDFを取れなかった: {pdf_url}")
        return {}
    pdf = read_pdf_document(pdf_url, raw, truncated=len(raw) >= HTML_MAX_BYTES)
    print(f"[pdf] 埋め込み {pdf['pages']}ページ / 本文{len(pdf['body'])}字 / 図表{len(pdf['note'])}字 - {pdf_url}")
    return pdf if (pdf["body"] or pdf["note"]) else {}


def _full_page_url(url: str) -> str:
    """
    複数ページに分かれた記事を、1枚で全文が出る形のURLにする。
    東洋経済オンラインは記事が5ページ前後に分かれ、ふつうのURLだと1ページ目の
    途中までしかHTMLに入らない。?display=b を付けると全ページが1枚に並ぶ（2026-12-11）。
    """
    p = urlparse(url)
    if p.netloc.endswith("toyokeizai.net") and p.path.startswith("/articles/") \
            and "display=" not in p.query and "page=" not in p.query:
        return url + ("&" if p.query else "?") + "display=b"
    return url


TOYOKEIZAI_MAX_PAGES = 8


def _toyokeizai_rest_pages(url: str, first_html: str) -> str:
    """
    東洋経済オンラインの2ページ目以降の本文をつないで返す。
    ?display=b でも HTML に入るのは1ページ目だけで、2ページ目以降は ?page=N で別に取る
    （ページ数は目次のリンク ?page=N の最大値。2026-12-11 に実測）。
    取れなかったページは飛ばす（1ページ目だけでも保存できるように）。
    """
    pages = [int(n) for n in re.findall(r"\?page=(\d+)", first_html)]
    last = min(max(pages or [1]), TOYOKEIZAI_MAX_PAGES)
    base = url.split("?")[0]
    parts = []
    for n in range(2, last + 1):
        try:
            html = _download_html(f"{base}?page={n}")
        except Exception as e:
            print(f"[warn] 東洋経済 {n}ページ目を取れませんでした: {type(e).__name__}")
            continue
        text = extract_article_body(html) if html else ""
        if text and not any(b in text for b in _BLOCK_NOTICES):
            parts.append(text)
    return "\n".join(parts)


def fetch_meta(url: str) -> dict:
    """
    URL からタイトル・本文抜粋・本文を取得する。
    X のポストは oEmbed、SmartNews は元記事を解決してから本文を取る。
    元記事が取れないときは SmartNews に載っている書き出しで代替する。

    Returns:
        {"title", "description", "body", "original_url", "site"}
        （取れなかった項目は空文字）
    """
    empty = {"title": "", "description": "", "body": "", "note": "",
             "original_url": "", "site": ""}

    url = _unwrap_linkedin_safety_url(url)

    x_post = fetch_x_post(url)
    if x_post:
        return {**empty, **x_post, "body": x_post["description"]}

    # SmartNews は元記事に差し替えて取得する
    original_url, site = "", ""
    target = url
    sn = resolve_smartnews(url)
    if sn:
        target = original_url = sn["url"]
        site = sn["site"]

    raw, content_type, final_url = _download_raw(_full_page_url(target))

    if raw and looks_like_pdf(raw, content_type, final_url or target):
        # 読み込み上限で切れていたら、取り直しが要る（途中までの PDF は開けない）
        pdf = read_pdf_document(target, raw, truncated=len(raw) >= HTML_MAX_BYTES)
        if pdf["body"] or pdf["note"]:
            why = f" / {pdf['reason']}" if pdf["reason"] else ""
            print(f"[pdf] {pdf['pages']}ページ / 本文{len(pdf['body'])}字"
                  f" / 図表{len(pdf['note'])}字{why}")
            return {**empty, "title": pdf["title"], "body": pdf["body"],
                    "note": pdf["note"], "original_url": original_url, "site": site}
        # 本文も図表も取れなかった。なぜ空なのかを残す（黙って0字にしない）
        print(f"[pdf] 読み取れず: {pdf['reason']}")
        return {**empty, "title": pdf["title"],
                "original_url": original_url, "site": site}

    html = _html_from(raw, content_type, final_url)
    from_smartnews_preview = False
    if not html and original_url:
        # 元記事がボットを拒否している場合でも、SmartNews のページには
        # 記事の書き出しが載っている。全文には及ばないが要約の材料にはなる。
        html = _download_html(url)
        from_smartnews_preview = bool(html)
    if not html:
        return {**empty, "original_url": original_url, "site": site}

    # lnkd.in・linkedin.com/safety/go は本文を持たず、「LinkedInの外部です」という
    # 警告ページに行き先へのリンクだけが埋め込まれている。見つかれば追いかける。
    real_link = _extract_linkedin_redirect_target(html)
    if real_link:
        real_html = _download_html(real_link)
        if real_html:
            html = real_html

    # OGタグ → twitter:title → titleタグの順で取得
    raw_title = _extract_meta(html, [
        ("property", "og:title"), ("name", "twitter:title")])
    if not raw_title:
        title_match = re.search(
            r"<title[^>]*>(.*?)</title>", html, re.IGNORECASE | re.DOTALL)
        raw_title = title_match.group(1) if title_match else ""

    description = _extract_meta(html, [
        ("property", "og:description"), ("name", "description")])

    title = re.sub(r"\s+", " ", html_module.unescape(raw_title.strip())).strip()
    description = html_module.unescape(description.strip())
    body = extract_article_body(html)
    if from_smartnews_preview:
        body = _strip_smartnews_chrome(body)
    elif body and urlparse(final_url or target).netloc.endswith("toyokeizai.net"):
        rest = _toyokeizai_rest_pages(final_url or target, html)
        if rest:
            body = f"{body}\n{rest}"
        # 各ページ末尾の「次ページが続きます：【…】」は本文ではない
        body = re.sub(r"[ \t]*次ページが続きます[：:][^\n]*\n?", "", body).strip()
    # 東洋経済は機械からの取得に本文の代わりに「コンテンツブロックを無効に」という通知を返す
    # （2026-09-20・09-27 の2回、レポートに「確認できませんでした」の項目が出た）。
    # 通知は本文ではない。SmartNews 経由なら、SmartNews のページにある書き出しで代える
    if any(n in body for n in _BLOCK_NOTICES):
        body = ""
        if original_url and not from_smartnews_preview:
            preview = _download_html(url)
            if preview:
                body = _strip_smartnews_chrome(extract_article_body(preview))
    # Facebook の投稿ページは、投稿の文章が og:description に入り、ページ本体で
    # 一番文章が多いのはコメント欄になる。本体を取ると他人のコメントが本文になる
    # （2026-09-26「Send this Jev prompt…」の投稿がコメント277字で保存された）
    if urlparse(final_url or target).netloc.endswith("facebook.com") and description:
        body = description
    # Facebook のリールは og:title の頭に反応数とシェア数が付く（サーバーの所在地で言語も変わる）。
    # 「72 cảm xúc · 14 lượt chia sẻ | 本文…」がそのまま題名になり、レポートで
    # 「七十二の感情・十四のシェア」と読み上げられた（2026-10-03）。最初の「|」までを外す
    if urlparse(final_url or target).netloc.endswith("facebook.com"):
        title = re.sub(r"^[^|]*\d[^|]*·[^|]*\|\s*", "", title).strip() or title
    # ページの本文が短く、PDF が埋め込まれていれば、その PDF を本文にする
    # （ページの紹介文は頭に残す）
    note = ""
    if len(body) < EMBED_PDF_MAX_PAGE_BODY:
        pdf_url = _find_embedded_pdf(html, final_url or target)
        pdf = _read_embedded_pdf(pdf_url) if pdf_url else {}
        if pdf:
            intro = (body or description).strip()
            body = f"{intro}\n\n【埋め込みPDF】\n{pdf['body']}".strip() if pdf["body"] else intro
            note = pdf["note"]
    if not body and len(description) >= 60:
        # 本文が取れないページでも、og:description には記事の書き出しが入る。
        # 全文には及ばないが、要約やレポートの材料としては使える。
        body = description

    return {"title": title, "description": description[:1000],
            "body": body, "note": note,
            "original_url": original_url, "site": site}


def fetch_title(url: str) -> str:
    """URLにアクセスしてタイトルを取得する（backfill.py 等との互換用）"""
    return fetch_meta(url)["title"]


# URL からトラッキング用パラメータを除去する（重複検知の精度向上のため）
TRACKING_KEYS = {"fbclid", "gclid", "yclid", "igshid", "igsh", "mc_cid", "mc_eid"}


def clean_url(url: str) -> str:
    """utm_* などのトラッキングパラメータを取り除いた URL を返す"""
    try:
        parts = urllib.parse.urlsplit(url)
        if not parts.query:
            return url
        is_x = parts.netloc.endswith(("x.com", "twitter.com"))
        kept = [
            (k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
            if not k.startswith("utm_")
            and k not in TRACKING_KEYS
            and not (is_x and k in ("s", "t"))
        ]
        return urllib.parse.urlunsplit(
            (parts.scheme, parts.netloc, parts.path,
             urllib.parse.urlencode(kept), parts.fragment))
    except Exception:
        return url

# .env ファイルがある場合は自動読み込み
def _load_dotenv():
    env_path = os.path.join(os.path.dirname(__file__), ".env")
    if os.path.exists(env_path):
        with open(env_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, _, value = line.partition("=")
                    os.environ.setdefault(key.strip(), value.strip())

_load_dotenv()

app = FastAPI(title="News Cheker", version="2.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# PWA ファイル
# ---------------------------------------------------------------------------

@app.get("/manifest.json")
async def manifest():
    data = {
        "name": "News Cheker",
        "short_name": "News Cheker",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#1a1a2e",
        "theme_color": "#4285f4",
        "icons": [
            {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
            {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"},
            {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any maskable"}
        ],
        # POST にして画像も受け取る（2026-12-11 LinkedIn は本文をコピーできないので、
        # スクショを共有して文字を読み取る）。入れ替わるまでの古い PWA 用に GET /save も残す
        "share_target": {
            "action": "/save",
            "method": "POST",
            "enctype": "multipart/form-data",
            "params": {
                "title": "title",
                "text": "text",
                "url": "url",
                "files": [{"name": "images", "accept": ["image/*"]}]
            }
        }
    }
    return Response(content=json.dumps(data), media_type="application/manifest+json")


@app.get("/sw.js")
async def service_worker():
    js = "self.addEventListener('fetch', e => e.respondWith(fetch(e.request)));"
    return Response(content=js, media_type="application/javascript")


@app.get("/icon-192.png")
async def icon_192():
    return Response(content=_make_png(192, 192, 66, 133, 244), media_type="image/png")


@app.get("/icon-512.png")
async def icon_512():
    return Response(content=_make_png(512, 512, 66, 133, 244), media_type="image/png")


@app.get("/icon.svg")
async def icon():
    svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"><rect width="100" height="100" rx="20" fill="#4285f4"/><text x="50" y="72" font-size="64" font-family="sans-serif" font-weight="bold" text-anchor="middle" fill="white">N</text></svg>'
    return Response(content=svg, media_type="image/svg+xml")


# PC のブラウザから保存するブックマークレット（2026-10-01 ユーザー選択「B」）。
# PC では Obsidian に直接クリップしてしまい、ページに埋め込まれた PDF の中身や
# 日次レポートへの取り込みが抜けていた。押すと /save（PWA と同じ受け口）を小窓で開く。
# - fetch で送らないのは、Facebook などの厳しい CSP（connect-src）で止められるため。
#   小窓を開く（ページ遷移）は CSP に止められない
# - 選択中の文章があれば text として送る（ログイン中の PC なら Facebook の投稿本文も渡せる）。
#   GET なので URL が長くなりすぎないよう、エンコード後7,000字に収まるまで削る
BOOKMARKLET = (
    "javascript:(function(){var s=String(getSelection()).trim();"
    "while(encodeURIComponent(s).length>7000){s=s.slice(0,Math.floor(s.length*0.8));}"
    "var u='https://news-cheker.onrender.com/save?url='+encodeURIComponent(location.href)"
    "+'&title='+encodeURIComponent(document.title)+(s?'&text='+encodeURIComponent(s):'');"
    "window.open(u,'newscheker','width=460,height=280');})();"
)


@app.get("/")
async def index():
    bookmarklet = html_module.escape(BOOKMARKLET, quote=True)
    html = """<!DOCTYPE html>
<html lang="ja">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>News Cheker</title>
  <link rel="manifest" href="/manifest.json">
  <meta name="theme-color" content="#4285f4">
  <style>
    body { font-family: sans-serif; text-align: center; padding: 60px 20px; background: #1a1a2e; color: #fff; }
    h1 { font-size: 2rem; margin-bottom: 8px; }
    p { color: #aaa; }
    .pc { max-width: 560px; margin: 40px auto 0; padding: 20px; border: 1px solid #444; border-radius: 10px; text-align: left; }
    .pc h2 { font-size: 1.1rem; margin-top: 0; }
    .pc li { color: #ccc; margin: 6px 0; line-height: 1.6; }
    .bm { display: inline-block; margin: 8px 0 14px; padding: 10px 18px; background: #4285f4; color: #fff;
          border-radius: 8px; text-decoration: none; font-weight: bold; }
  </style>
</head>
<body>
  <h1>📰 News Cheker</h1>
  <p>Chromeで記事を共有すると Notion に保存されます。</p>
  <div class="pc">
    <h2>PC のブラウザから保存する</h2>
    <a class="bm" href="__BOOKMARKLET__">📰 News Checkerに送る</a>
    <ol>
      <li>上の青いボタンを、ブラウザの<b>ブックマークバーへドラッグ</b>して登録する（最初の1回だけ）</li>
      <li>保存したいページで、そのブックマークを押す。小窓に「受け付けました」と出て、すぐ閉じる</li>
      <li>Facebook・LinkedIn など本文が取れないページは、<b>投稿の文章を選択してから</b>押すと本文も送れる</li>
    </ol>
    <p>ページに埋め込まれた PDF も読みます。保存した記事は15分以内に Obsidian の News Checker フォルダに入り、日次レポートにも載ります。</p>
  </div>
  <script>
    if ('serviceWorker' in navigator) {
      navigator.serviceWorker.register('/sw.js');
    }
  </script>
</body>
</html>""".replace("__BOOKMARKLET__", bookmarklet)
    return HTMLResponse(content=html)


# ---------------------------------------------------------------------------
# 保存エンドポイント
# ---------------------------------------------------------------------------

# 本文から作った題名であることを示す印。Notion で絞り込めるようタグに残す
COMPOSED_TITLE_TAG = "題名は自動生成"

NAV_LINE_PATTERN = re.compile(
    r"^(skip to |back to |browse |subscribe|share$|menu$|search$)", re.I)


def _title_from_text(text: str) -> str:
    """本文からナビゲーション行を除いて題名らしい行を選ぶ（モデルが出せなかったとき用）"""
    for line in text.split("\n"):
        line = line.strip()
        if not line or NAV_LINE_PATTERN.match(line):
            continue
        return line[:80]
    return ""


def _fallback_title(url: str) -> str:
    """タイトルが空のときURLのドメインで代替する"""
    try:
        return urlparse(url).netloc or url
    except Exception:
        return url


def save_article(url: str, title_hint: str = "", context_hint: str = "",
                 paste: bool = False) -> dict:
    """
    記事を取得・分類して Notion に保存する（/webhook と /save の共通処理）。

    重複 URL は保存せず既存ページを返す。分類・要約は失敗しても保存を止めない。

    Args:
        url:          保存するURL（呼び出し側で clean_url 済みであること）
        title_hint:   共有側から渡されたタイトル（あれば優先）
        context_hint: 共有側から渡された本文テキスト（SNSポスト本文など）

    Returns:
        {"duplicate": bool, "notion_url": str, "title": str,
         "category": str, "tags": list, "summary": list}
    """
    token, database_id = notion_writer.get_credentials()

    # 重複チェック。リンクを持たない投稿は題名で照合する
    try:
        if url:
            existing = notion_writer.find_by_url(url, token, database_id)
        else:
            existing = notion_writer.find_by_title(
                title_hint or (context_hint or "").split("\n")[0][:80],
                token, database_id)
    except Exception:
        existing = ""  # 照会に失敗しても保存は続行する
    if existing:
        # 本文が取れずに保存された投稿（LinkedIn・Facebook のリンクだけの共有など）に、
        # 「本文つき」で共有し直した本文が届いたら、既存のページに書き足す。
        # 以前は同じ URL なので「保存済み」で弾かれ、入れ直す手段が無かった（2026-09-26）
        try:
            filled = _fill_existing(existing, url, title_hint, context_hint, token, paste=paste)
        except Exception as e:
            print(f"[WARN] 既存ページへの書き足しに失敗: {type(e).__name__}: {e}")
            filled = None
        if filled:
            return filled
        return {"duplicate": True, "notion_url": existing, "title": title_hint,
                "category": "", "tags": [], "summary": [], "needs_text": False,
                "body_chars": 0}

    # タイトルと本文を取得（X は oEmbed、SmartNews は元記事を解決して本文まで取る）
    # リンクが無い投稿は取りに行く先が無いので、共有された本文だけで組み立てる
    meta = fetch_meta(url) if url else {
        "title": "", "description": "", "body": "", "note": "",
        "original_url": "", "site": ""}
    # 要約の材料は 本文 > 共有テキスト > description の順に良い
    context = meta["body"] or context_hint or meta["description"]
    # PDFの図表の説明。原文とは別に保存するが、分類と要約には両方使う
    note = meta.get("note", "")
    material = "\n\n".join(p for p in (note, context) if p).strip()

    # ページが読めない SNS 投稿でも、共有された本文の書き出しを題名にすれば
    # ドメイン名だけの「www.facebook.com」よりは中身が分かる
    title = title_hint or meta["title"]

    # 分類できなかった場合はカテゴリを空のままにしておく。
    # 「その他」と書いてしまうと、後から未分類のページを見分けられなくなるため。
    category, tags, summary = "", [], []
    try:
        notion_writer.ensure_properties(token, database_id)
        result = gemini_client.classify(title, url, material)
        if result["ok"]:
            category, tags, summary = result["category"], result["tags"], result["summary"]
            # 本文をコピーした共有では、題名が何行目に来るかが媒体ごとに違う
            # （1行目がナビゲーションや媒体名のことがある）。行の位置では当てられない
            # ので、本文を読んでいるモデルに題名そのものを選ばせる。
            if not title and result["article_title"]:
                title = result["article_title"]
                # 本文から作った題名は実際の見出しと字面が違う。あとから
                # 見分けられるよう印を残す（本物の見出しと混ぜない）。
                if result["title_composed"]:
                    tags = tags + [COMPOSED_TITLE_TAG]
        else:
            print(f"[WARN] 分類できませんでした（未分類で保存します）: {(title or material)[:40]}")
    except Exception as e:
        print(f"[WARN] 分類をスキップしました: {type(e).__name__}: {e}")

    # モデルが題名を出せなかったときだけ、本文の先頭行に落とす
    if not title and material:
        title = _title_from_text(material)
    title = title or _fallback_title(url)

    # 抜粋として残すのは分類に使ったものと同じ材料にする。
    # Facebook のようにログインなしでは読めない投稿でも、共有時に本文が
    # 一緒に送られてくることがあり、それを捨てるとレポートの材料が消える。
    notion_url = notion_writer.save_to_notion(
        url, title, token, database_id,
        category=category, tags=tags, summary=summary,
        excerpt=context, note=note, original_url=meta["original_url"],
    )
    # 本文が取れたかどうか。取れていなければ、共有した人にその場で知らせる
    needs_text = bool(url) and not note and (
        not context.strip() or gemini_client.is_title_only({"title": title, "excerpt": context}))
    return {"duplicate": False, "notion_url": notion_url, "title": title,
            "category": category, "tags": tags, "summary": summary,
            "needs_text": needs_text, "body_chars": 0 if needs_text else len(context)}


# 題名として意味をなさないもの（取得に失敗したときに入る）
_BAD_TITLE = re.compile(r"^(www\.)?[\w.-]+\.(com|jp|in|net|org|io)$|^Facebook$|^LinkedIn$", re.I)


def _fill_existing(notion_url: str, url: str, title_hint: str, text: str, token: str,
                   paste: bool = False):
    """
    既存ページに本文が無く、今回の共有に本文があれば、書き足して結果を返す。
    書き足す必要が無ければ None（＝ふつうの「保存済み」）。

    paste=True は、画面の「本文を貼り付けて追加」から来た場合（2026-12-11）。
    本人が貼ったものなので、短い投稿（Instagram のキャプションなど）でも受け付け、
    既存の本文が途中で切れていれば（Facebook の説明文は約150〜200字で「...」になる）、
    貼られた本文のほうが長いときに限って置き換える。
    """
    text = (text or "").strip()
    if paste:
        if len(text) < 20:
            return None
    elif len(text) < 100 or gemini_client.is_title_only({"title": title_hint, "excerpt": text}):
        return None                      # 今回も本文が無い
    page_id = notion_writer.page_id_of(notion_url)
    cur = notion_writer.read_page(token, page_id)
    have = cur["excerpt"].strip()
    if have and not gemini_client.is_title_only(cur):
        # 既に本文がある。ふつうの重複。貼り付けのときだけ、貼った本文が明らかに長ければ置き換える
        if not (paste and len(text) > len(have) * 1.3):
            return None
    old_title = cur["title"]
    res = gemini_client.classify(title_hint or ("" if _BAD_TITLE.match(old_title) else old_title),
                                 url, text)
    title = title_hint or (old_title if old_title and not _BAD_TITLE.match(old_title) else "")
    if not title and res.get("ok") and res.get("article_title"):
        title = res["article_title"]
    title = title or _title_from_text(text) or old_title
    notion_writer.fill_page_body(
        token, page_id, title,
        res["category"] if res.get("ok") else "", res["tags"] if res.get("ok") else [],
        res["summary"] if res.get("ok") else [], text, cur["blocks"])
    print(f"[FILL] 本文を書き足した: {title[:40]} - {url}")
    return {"duplicate": False, "filled": True, "notion_url": notion_url, "title": title,
            "category": res.get("category", ""), "tags": res.get("tags", []),
            "summary": res.get("summary", []), "needs_text": False, "body_chars": len(text)}


def share_message(result: dict, url: str) -> str:
    """共有した人に返す一言（HTTP Shortcuts の通知・PWA の画面に出す）"""
    host = urlparse(url).netloc.replace("www.", "") if url else "リンクなし"
    t = (result.get("title") or "")[:40]
    if result.get("filled"):
        return f"✅ 本文を追加しました（{result['body_chars']:,}字）：{t}"
    if result.get("duplicate"):
        return f"📌 既に保存済みです：{t or url}"
    if result.get("needs_text"):
        return (f"⚠️ 保存しましたが本文が取れませんでした（{host}）。"
                f"投稿の本文をコピーして「News Cheker（本文つき）」で共有し直してください。")
    return f"✅ 保存しました（本文{result.get('body_chars', 0):,}字）：{t}"


# 同じ URL を続けて共有したとき、裏の処理が並行して走ると2ページできる。処理中の URL を覚えておく
_in_flight = set()
_in_flight_lock = threading.Lock()


def save_in_background(url: str, title: str, text: str) -> None:
    """
    共有を受け付けたあとに、取得・分類・保存を裏で行う（2026-09-26 ユーザー「とにかく速く」）。
    以前は保存まで終わってから返事をしていたので、1件2〜15秒、続けて共有すると順番待ちで
    120秒を超え、スマホ側がエラーになっていた。失敗は1回だけ取り直し、だめならログに残す。
    本文が取れなかった記事は vault の「本文が取れなかった記事.md」に出る（15分おきに作り直す）。
    """
    key = url or (title or text)[:120]
    with _in_flight_lock:
        if key in _in_flight:
            print(f"[SKIP] 処理中の共有と同じ: {key[:80]}")
            return
        _in_flight.add(key)
    try:
        for attempt in range(2):
            try:
                result = save_article(url, title, text)
                print(f"[BG] {share_message(result, url)} - {url or '（リンクなし）'}")
                return
            except Exception as e:
                print(f"[BG-NG] {attempt + 1}回目 {type(e).__name__}: {str(e)[:200]} - {url}")
                if attempt == 0:
                    time.sleep(20)
    finally:
        with _in_flight_lock:
            _in_flight.discard(key)


def accepted_message(url: str) -> str:
    host = urlparse(url).netloc.replace("www.", "") if url else "リンクなし"
    return f"📥 受け付けました（{host}）"


# 共有直後の画面。「本文を貼り付けて追加」を付けた（2026-12-11 ユーザー「Facebook や LinkedIn の
# 本文つきで保存したい。X やインスタなども」）。ログイン必須の SNS は、サーバーからは読めない。
# 本文が入る道は、共有時にアプリが渡してくるか、本人がコピーして貼るかの2つだけ。
# PWA はクリップボードを勝手に読めないので、本人が貼る操作を1回する形にした。
# 保存は今まで通り「すぐ返事・裏で保存」。ボタンを押さなければ3秒で閉じる。
_ACCEPTED_PAGE = """<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8"><title>News Cheker</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
body{font-family:sans-serif;text-align:center;padding:32px 16px;background:#1a1a2e;color:#fff;}
button{font-size:1em;padding:12px 18px;margin:6px;border:0;border-radius:8px;background:#4285f4;color:#fff;}
button.sub{background:#444;}
textarea{width:100%;box-sizing:border-box;height:30vh;margin-top:10px;font-size:1em;padding:8px;
 border-radius:8px;border:0;background:#fff;color:#000;}
#box{display:none;} #res{margin-top:14px;word-break:break-all;}
</style></head><body>
<h2>__MESSAGE__</h2>
<div id="open"><button id="openbtn">本文を貼り付けて追加</button></div>
<div id="box">
  <p style="opacity:.8;font-size:.9em">投稿の本文をコピーしてから、貼り付けてください。</p>
  <button class="sub" id="pastebtn">クリップボードから貼り付け</button>
  <textarea id="t" placeholder="ここに本文を貼り付け"></textarea>
  <button id="send">追加</button>
</div>
<div id="res"></div>
<script>
var URL_ = __URL__;
var timer = setTimeout(function(){window.close();}, 3000);
document.getElementById('openbtn').onclick = function(){
  clearTimeout(timer);
  document.getElementById('open').style.display='none';
  document.getElementById('box').style.display='block';
};
document.getElementById('pastebtn').onclick = function(){
  if(!navigator.clipboard||!navigator.clipboard.readText){
    document.getElementById('res').textContent='この端末では自動で貼れません。欄を長押しして貼り付けてください。';return;}
  navigator.clipboard.readText().then(function(s){document.getElementById('t').value=s;})
   .catch(function(){document.getElementById('res').textContent='貼り付けが許可されませんでした。欄を長押しして貼り付けてください。';});
};
document.getElementById('send').onclick = function(){
  var t=document.getElementById('t').value.trim(), r=document.getElementById('res');
  if(t.length<20){r.textContent='本文が短すぎます（20字以上）。';return;}
  r.textContent='追加しています…（保存の完了を待つため、最大1分ほどかかります）';
  document.getElementById('send').disabled=true;
  fetch('/paste',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({url:URL_,text:t})})
   .then(function(x){return x.json();})
   .then(function(j){r.textContent=j.message||'完了';document.getElementById('send').disabled=false;
     if(j.ok){setTimeout(function(){window.close();},3000);}})
   .catch(function(){r.textContent='❌ 送れませんでした。もう一度押してください。';
     document.getElementById('send').disabled=false;});
};
</script></body></html>"""


def accepted_page(message: str, url: str) -> str:
    """共有直後の画面。url が無い（Facebook の本文だけの共有）ときは貼り付け欄を出さない"""
    page = _ACCEPTED_PAGE.replace("__MESSAGE__", html_module.escape(message))
    if not url:
        # 本文はもう共有で届いている。ボタンを消して、すぐ閉じる
        page = page.replace('<div id="open">', '<div id="open" style="display:none">')
        page = page.replace("}, 3000);", "}, 1000);", 1)
    return page.replace("__URL__", json.dumps(url).replace("</", "<\\/"))


@app.post("/paste")
async def paste_body(request: Request):
    """
    共有画面の「本文を貼り付けて追加」。記事の保存（裏で処理中）が終わるのを待ってから、
    既存のページに本文を書き足す（_fill_existing）。保存より先に貼られても2ページにならない。
    """
    import asyncio
    from starlette.concurrency import run_in_threadpool
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "message": "❌ 受け取れませんでした"}, status_code=400)
    url = clean_url((body.get("url") or "").strip())
    text = (body.get("text") or "").strip()
    if len(text) < 20:
        return JSONResponse({"ok": False, "message": "本文が短すぎます（20字以上）"})
    if not url:
        return JSONResponse({"ok": False, "message": "リンクが無いので書き足せません"})

    # 同じ URL の保存が裏で動いていれば、終わるまで待つ（最大90秒）
    for _ in range(90):
        with _in_flight_lock:
            busy = url in _in_flight
        if not busy:
            break
        await asyncio.sleep(1)
    try:
        result = await run_in_threadpool(save_article, url, "", text, True)
    except Exception as e:
        print(f"[PASTE-NG] {type(e).__name__}: {str(e)[:200]} - {url}")
        return JSONResponse({"ok": False, "message": f"❌ 追加に失敗しました：{type(e).__name__}"})
    if result.get("filled"):
        return JSONResponse({"ok": True, "message": share_message(result, url)})
    if result.get("duplicate"):
        return JSONResponse({"ok": False, "message":
            "📌 既に同じ本文（か、より長い本文）が入っています。変更はしていません"})
    return JSONResponse({"ok": True, "message": share_message(result, url)})


@app.get("/save")
async def save_from_share(background_tasks: BackgroundTasks, url: str = "", title: str = "",
                          text: str = "", wait: int = 0):
    """PWA シェアターゲット（GET の旧版）。共有の中身の扱いは _receive_share と同じ"""
    return await _receive_share(background_tasks, url, title, text, wait)


# スクショ共有（2026-12-11 ユーザー「LinkedIn は本文コピーがそもそもできない」→ 案B）。
# 画面に見えている文字を Gemini に書き起こさせて、本文として保存する。
SHOT_MAX_IMAGES = 6
SHOT_MAX_BYTES = 14_000_000      # inlineData はリクエスト全体で 20MB まで（base64 で 4/3 に膨らむ）

SHOT_PROMPT = """これは SNS（LinkedIn・Instagram・Facebook・X など）の投稿か、記事のスクリーンショットです。
複数枚あるときは、上から下へ続いている1つの投稿として扱ってください。

投稿（記事）の本文を、書かれているとおり一字一句そのまま書き起こしてください。
- 要約・翻訳・言い換え・補足はしないこと。読めない字は推測で埋めず「□」にする。
- 画像どうしで重なって写っている部分は1回だけ書く。
- 含めないもの：ステータスバー、アプリのボタンやメニュー、「いいね」やコメント数、
  コメント欄、広告、「もっと見る」などの操作の文言、ハッシュタグ以外の飾り。
- 投稿にリンクのカード（記事の見出しとサイト名）があれば、本文の最後に
  「リンク先：見出し（サイト名）」と1行で書く。

JSON だけを返すこと（前後に文章やコードブロックを付けない）:
{"author": "投稿者名（分からなければ空）", "text": "本文"}"""


def read_screenshots(images: list) -> dict:
    """
    スクショから投稿の本文を書き起こす。images は [(bytes, mime), ...]。
    検索は付けない（書かれている文字だけが欲しい。補われると本文が変わる）。
    """
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY が設定されていません")
    import base64
    parts = [{"text": SHOT_PROMPT}]
    for data, mime in images:
        parts.append({"inlineData": {"mimeType": mime, "data": base64.b64encode(data).decode()}})
    payload = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {"temperature": 0, "maxOutputTokens": 8000,
                             "responseMimeType": "application/json"},
    }
    # 無料枠は flash が1日20回しかない（レポート生成と取り合う）。分類と同じ lite 系
    # （1日500回）を先に使い、枠切れ・404・5xx なら次のモデルへ回す
    res, errors = None, []
    for model in gemini_client.CLASSIFY_MODELS + [gemini_client.GEMINI_MODEL]:
        req = urllib.request.Request(
            f"{gemini_client.GEMINI_API_BASE}/{model}:generateContent?key={api_key}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                res = json.loads(resp.read().decode("utf-8"))
            print(f"[SHOT] 読み取りモデル: {model}" + (f"（飛ばした: {', '.join(errors)}）" if errors else ""))
            break
        except urllib.error.HTTPError as e:
            errors.append(f"{model}:{e.code}")
            if e.code in (429, 404) or e.code >= 500:
                continue
            raise
    if res is None:
        raise RuntimeError(f"どのモデルでも読み取れませんでした: {', '.join(errors)}")
    cand = (res.get("candidates") or [{}])[0]
    raw = "".join(p.get("text", "") for p in cand.get("content", {}).get("parts", []))
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip())
    try:
        out = json.loads(raw)
    except Exception:
        raise RuntimeError(f"書き起こしを読めませんでした（{cand.get('finishReason')}）: {raw[:120]}")
    return {"author": str(out.get("author") or "").strip(),
            "text": str(out.get("text") or "").strip()}


def save_screenshots_in_background(images: list, url: str, title: str, text: str) -> None:
    """スクショを書き起こして保存する。リンクも一緒に来たら、そのページに本文として足す"""
    try:
        shot = read_screenshots(images)
    except Exception as e:
        print(f"[SHOT-NG] 書き起こし失敗 {type(e).__name__}: {str(e)[:200]}")
        return
    body = shot["text"]
    if len(body) < 20:
        print(f"[SHOT-NG] 本文が読み取れませんでした（{len(body)}字）")
        return
    if shot["author"]:
        body = f"投稿者：{shot['author']}\n\n{body}"
    # 共有テキストに本文以外（コメント等）が来ていれば、書き起こしの後ろに残す
    extra = (text or "").strip()
    if extra and extra not in body:
        body = f"{body}\n\n{extra}"
    key = url or body[:120]
    with _in_flight_lock:
        if key in _in_flight:
            print(f"[SKIP] 処理中の共有と同じ: {key[:80]}")
            return
        _in_flight.add(key)
    try:
        # paste=True：本人が送った本文として扱う（既存ページの短い本文は置き換える）
        result = save_article(clean_url(url) if url else "", title, body, True)
        print(f"[SHOT] {len(images)}枚 {share_message(result, url)} - {url or '（リンクなし）'}")
    except Exception as e:
        print(f"[SHOT-NG] 保存失敗 {type(e).__name__}: {str(e)[:200]}")
    finally:
        with _in_flight_lock:
            _in_flight.discard(key)


@app.post("/save")
async def save_from_share_post(request: Request, background_tasks: BackgroundTasks):
    """
    PWA シェアターゲット（POST）。リンク・本文の共有は GET と同じ扱い。
    画像が付いていたら（スクショの共有）、文字を書き起こして保存する。
    """
    form = await request.form()
    url = str(form.get("url") or "")
    title = str(form.get("title") or "")
    text = str(form.get("text") or "")
    images, total = [], 0
    for f in form.getlist("images"):
        if not hasattr(f, "read"):
            continue
        mime = (getattr(f, "content_type", "") or "").lower()
        data = await f.read()
        if not data or not mime.startswith("image/"):
            continue
        if len(images) >= SHOT_MAX_IMAGES or total + len(data) > SHOT_MAX_BYTES:
            print(f"[SHOT] 枚数・容量の上限で {f.filename} を読み飛ばしました")
            continue
        images.append((data, mime))
        total += len(data)
    if images:
        if not url:
            m = re.search(r'https?://\S+', f"{text}\n{title}")
            url = m.group() if m else ""
        shared = re.sub(r'https?://\S+', '', text).strip(" -\n")
        background_tasks.add_task(save_screenshots_in_background, images, url, "", shared)
        return HTMLResponse(content=accepted_page(
            f"📥 スクショを受け付けました（{len(images)}枚）", ""))
    return await _receive_share(background_tasks, url, title, text, 0)


async def _receive_share(background_tasks: BackgroundTasks, url: str = "", title: str = "",
                         text: str = "", wait: int = 0):
    """PWA シェアターゲット：Chrome の共有から URL を受信して Notion に保存"""
    # URL がどの欄に入ってくるかは共有元によって違うので、全部から探す
    if not url:
        match = re.search(r'https?://\S+', f"{text}\n{title}")
        if match:
            url = match.group()
    # 共有テキストのURL以外の部分は本文（SNSポスト等）として要約の材料に使う
    shared_text = re.sub(r'https?://\S+', '', text).strip(" -\n") if text else ""
    # 件名と本文が同じ内容で来ることがある（Facebook はこの形）
    if title and shared_text and title.strip() == shared_text.strip():
        title = ""
    if not shared_text and title:
        shared_text = title
    # 共有元が件名に本文をそのまま入れてくることがある。題名に改行は入らない
    # ので、改行があれば本文の切れ端と判断して本文側へ回す（/webhook と同じ）。
    # ここで本文の先頭100字を題名にしていたため、アプリからコピーした共有が
    # 「Skip to main content...」という題名で保存されていた。
    # 題名の決定は save_article に任せる（本文を読んでいるモデルが選ぶ）。
    if "\n" in title or len(title) > 120:
        shared_text = f"{title}\n{shared_text}".strip()
        title = ""

    # Facebook はリンクを渡さず投稿本文だけを寄こす。中身があるなら
    # リンクが無くても保存する（読みたいのは投稿の中身であってURLではない）
    if not url and not shared_text:
        got = " / ".join(f"{k}={v[:60] or '（空）'}"
                         for k, v in (("url", url), ("text", text), ("title", title)))
        return HTMLResponse(content=(
            "<html><body style='font-family:sans-serif;padding:24px'>"
            "<h3>保存できる内容がありませんでした</h3>"
            f"<p>受け取った内容：<br><code>{got}</code></p>"
            "<p>リンクも本文も渡されていません。"
            "投稿本文を選択してコピーしてから共有し直してください。</p>"
            "</body></html>"))

    if not wait:
        background_tasks.add_task(save_in_background, clean_url(url) if url else "", title, shared_text)
        return HTMLResponse(content=accepted_page(
            accepted_message(url), clean_url(url) if url else ""))

    try:
        result = save_article(clean_url(url) if url else "", title, shared_text)
        category, tags = result["category"], result["tags"]
        title = result["title"]
        if result["duplicate"]:
            return HTMLResponse(content=f"""<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8"><title>News Cheker</title></head>
<body style="font-family:sans-serif;text-align:center;padding:40px 20px;background:#1a1a2e;color:#fff;">
<h2>📌 既に保存済みです</h2><p style="word-break:break-all;opacity:0.8;">{url}</p>
<script>setTimeout(()=>window.close(),3000);</script>
</body></html>""")
    except RuntimeError as e:
        return HTMLResponse(content=f"""<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8"><title>エラー</title></head>
<body style="font-family:sans-serif;text-align:center;padding:60px;background:#1a1a2e;color:#fff;">
<h2>❌ 保存に失敗しました</h2><p>{e}</p>
</body></html>""")

    meta = f"{category}｜{' · '.join(tags)}" if category else ""
    message = html_module.escape(share_message(result, url))
    # 本文が取れなかったときは画面を自動で閉じない（読んで共有し直してもらうため）
    close = "" if result.get("needs_text") else "<script>setTimeout(()=>window.close(),3000);</script>"
    return HTMLResponse(content=f"""<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8"><title>News Cheker</title>
<meta name="theme-color" content="#4285f4">
<style>body{{font-family:sans-serif;text-align:center;padding:40px 20px;background:#1a1a2e;color:#fff;}}
p{{word-break:break-all;font-size:0.9em;opacity:0.8;}}
.meta{{color:#4285f4;font-size:0.85em;margin-top:12px;}}</style>
</head><body>
<h2>{message}</h2>
<p>{title}</p>
<p class="meta">{meta}</p>
{close}
</body></html>""")


@app.post("/webhook")
async def webhook(request: Request, background_tasks: BackgroundTasks,
                  plain: int = 0, wait: int = 0):
    """
    ブックマークレット・HTTP Shortcuts から URL を受信して Notion に保存。
    既定では受け付けた時点で返事をし、保存は裏で行う（save_in_background）。
    wait=1 なら従来どおり保存まで待って結果を返す（動作確認用）。
    plain=1 のときは、通知にそのまま出せる一言だけを文字で返す。
    """
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="リクエストボディが JSON ではありません")

    raw_url = (body.get("url") or "").strip()
    raw_text = (body.get("text") or "").strip()
    title = (body.get("title") or "").strip()

    # 共有元が件名に投稿本文をそのまま入れてくることがある。
    # 題名に改行は入らないので、改行があれば本文の切れ端だと判断する。
    # 字数だけで見ていたときは、先頭100字で切られて送られてきた塊がすり抜け、
    # 「Skip to main content...」がそのまま題名になった。
    if "\n" in title or len(title) > 120:
        raw_text = f"{title}\n{raw_text}".strip()
        title = ""

    # 共有アプリによっては url 欄に「ポスト本文＋URL」が丸ごと入るため、
    # URLを正規表現で抽出し、残りは本文（要約の材料）として扱う。
    # どの欄にリンクが入るかは共有元次第なので、件名も含めて探す。
    combined = f"{raw_url}\n{raw_text}".strip()
    match = re.search(r'https?://\S+', combined) or re.search(r'https?://\S+', title)
    url = clean_url(match.group()) if match else ""
    shared_text = re.sub(r'https?://\S+', '', combined).strip(" -\n")

    # 件名と本文が同じ内容で来ることがある（Facebook はこの形）
    if title and shared_text and title.strip() == shared_text.strip():
        title = ""
    if not shared_text and title:
        shared_text = title

    # 件名がリンクだけだった場合、それを題名にしても意味がない。
    # URL を取り出したあとで判定すること（先に消すとリンクごと失われる）
    if title and not re.sub(r'https?://\S+', '', title).strip():
        title = ""

    # Facebook はリンクを渡さず投稿本文だけを寄こす。
    # 中身があるならリンクが無くても保存する
    if not url and not shared_text:
        got = " / ".join(f"{k}={(v or '（空）')[:60]}" for k, v in
                         (("url", raw_url), ("text", raw_text), ("title", title)))
        raise HTTPException(
            status_code=400,
            detail=f"リンクも本文もありません。受け取った内容: {got}")

    if not wait:
        background_tasks.add_task(save_in_background, url, title, shared_text)
        message = accepted_message(url)
        if plain:
            return PlainTextResponse(content=message)
        return JSONResponse(content={"status": "accepted", "url": url, "message": message})

    try:
        result = save_article(url, title, shared_text)
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=f"Notion API エラー: {e}")

    message = share_message(result, url)
    if plain:
        return PlainTextResponse(content=message)

    if result["duplicate"]:
        print(f"[SKIP] 重複のため保存せず: {url}")
        return JSONResponse(content={
            "status": "duplicate", "notion_url": result["notion_url"], "url": url,
            "message": message})

    print(f"[OK] 保存完了: [{result['category']}] {result['title']} - {url}"
          + (" （本文なし）" if result.get("needs_text") else ""))
    return JSONResponse(content={
        "status": "filled" if result.get("filled") else "ok",
        "title": result["title"],
        "category": result["category"],
        "tags": result["tags"],
        "summary": result["summary"],
        "notion_url": result["notion_url"],
        "needs_text": result.get("needs_text", False),
        "message": message,
    })


# ---------------------------------------------------------------------------
# 日次・週次レポート
# ---------------------------------------------------------------------------

REPORT_PERIODS = {
    "daily": (1, "今日", "日次"),
    "weekly": (7, "今週", "週次"),
}


@app.get("/report/{period}")
async def generate_report(period: str, token: str = "", days: int = 0):
    """
    保存記事のふりかえりレポートを生成して Notion に保存する。
    GitHub Actions 等の定期実行から叩く想定。REPORT_TOKEN で保護する。

    days を指定すると期間を上書きできる（レポートし損ねた日をまとめて拾うとき用）。
    """
    expected = os.environ.get("REPORT_TOKEN", "").strip()
    if not expected:
        raise HTTPException(status_code=503, detail="REPORT_TOKEN が設定されていません")
    if token != expected:
        raise HTTPException(status_code=403, detail="token が一致しません")
    if period not in REPORT_PERIODS:
        raise HTTPException(status_code=404, detail=f"不明な期間です: {period}")

    default_days, label, kind = REPORT_PERIODS[period]
    if days:
        if not 1 <= days <= 31:
            raise HTTPException(status_code=400, detail="days は 1〜31 で指定してください")
        label = f"この{days}日間に"
    days = days or default_days
    notion_token, database_id = notion_writer.get_credentials()

    articles = notion_writer.fetch_recent_articles(notion_token, database_id, days)

    # 本文も要約も無い記事は解説できない。件名に出す件数とずれないよう、
    # 生成に渡す前に落とす（65件で作ったのに解説は62件、を防ぐ）。
    articles, dropped = gemini_client.usable_articles(articles)
    if dropped:
        print(f"[report] 中身が無いため除外: {dropped}件")
    if not articles:
        return JSONResponse(content={"status": "empty", "message": f"{label}の保存記事はありません"})

    try:
        report_text = gemini_client.generate_report(articles, label)
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=f"レポート生成エラー: {e}")

    date_str = notion_writer.datetime.now(notion_writer.JST).strftime("%Y-%m-%d")
    title = f"📊 {kind}レポート {date_str}（{len(articles)}件）"
    notion_url = notion_writer.save_report(title, report_text, notion_token, database_id)

    print(f"[OK] レポート作成: {title}")
    return JSONResponse(content={
        "status": "ok", "title": title,
        "articles": len(articles), "notion_url": notion_url,
    })


@app.get("/health")
async def health():
    return {"status": "ok"}


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=False)
