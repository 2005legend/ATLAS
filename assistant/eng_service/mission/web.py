"""Read-only research tools: key-free search providers and a guarded page fetch."""
from __future__ import annotations

import html
import ipaddress
import re
import socket
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import httpx

from . import config

UA = {"User-Agent": "atlas-mission/1.0 (personal research assistant)"}
MAX_BYTES, MAX_TEXT = 2_000_000, 24_000
INJECTION = re.compile(r"(ignore|disregard|forget) (all |any |the |your )*(previous|prior|above|earlier) (instructions|prompts?)"
                       r"|you are now (a|an|in) |system prompt|reveal your (instructions|prompt)", re.I)


class ToolError(Exception):
    """This call failed; the agent can carry on without it."""


@dataclass
class Hit:
    provider: str
    title: str
    url: str
    snippet: str = ""
    published: str = ""
    text: str = ""          # full text when the search API already returns it (abstracts)


@dataclass
class Page:
    url: str
    title: str
    text: str
    flagged: bool


class _Text(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "nav", "footer", "header", "form", "aside", "template"}
    BLOCK = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "tr", "section", "article", "blockquote", "pre"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.title, self._skip, self._in_title = [], "", 0, False

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip += 1
        elif tag == "title":
            self._in_title = True
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip:
            self._skip -= 1
        elif tag == "title":
            self._in_title = False
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif not self._skip:
            self.out.append(data)


def html_text(body: str) -> tuple[str, str]:
    p = _Text()
    p.feed(body)
    text = re.sub(r"[ \t\r\f\xa0]+", " ", "".join(p.out))
    return " ".join(p.title.split()), re.sub(r"\s*\n\s*", "\n", text).strip()


def _clean(s: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", s or "")).split())


def check_public(url: str, resolve=socket.getaddrinfo) -> tuple[str, str]:
    """(host, ip) for a public http(s) URL; ToolError for anything internal. Every address must be public."""
    u = urlsplit(url)
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password:
        raise ToolError("only plain http(s) URLs are allowed")
    if u.port not in (None, 80, 443):
        raise ToolError("non-standard ports are not allowed")
    try:
        infos = resolve(u.hostname, u.port or (443 if u.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise ToolError(f"cannot resolve {u.hostname}") from None
    ips = [ipaddress.ip_address(i[4][0].split("%")[0]) for i in infos]
    ips = [getattr(i, "ipv4_mapped", None) or i for i in ips]
    if not ips or any(not i.is_global or i.is_multicast for i in ips):
        raise ToolError(f"{u.hostname} is not a public address")
    v4 = [i for i in ips if i.version == 4]
    return u.hostname, str((v4 or ips)[0])


class Web:
    def __init__(self, transport: httpx.BaseTransport | None = None, resolve=socket.getaddrinfo, timeout: float = 20.0):
        self.http = httpx.Client(timeout=timeout, transport=transport, headers=UA, follow_redirects=False)
        self.resolve = resolve
        self._last: dict[str, float] = {}

    def close(self) -> None:
        self.http.close()

    # -- search
    def providers(self) -> list[str]:
        base = ["wikipedia", "arxiv", "openalex", "hackernews", "github"]
        return base + (["web"] if config.env("MISSION_SEARXNG_URL") else [])

    def search(self, provider: str, query: str, limit: int = 5) -> list[Hit]:
        query = " ".join(query.split())[:200]
        if provider not in self.providers():
            raise ToolError(f"unknown or disabled provider {provider!r}")
        if len(query) < 2:
            raise ToolError("empty query")
        gap = {"arxiv": 3.0}.get(provider, 0.3) - (time.monotonic() - self._last.get(provider, -99))
        if gap > 0:
            time.sleep(gap)              # arXiv asks for at most one request every three seconds
        self._last[provider] = time.monotonic()
        return getattr(self, f"_{provider}")(query, limit)

    def _api(self, url: str, params: dict) -> httpx.Response:
        for attempt in (0, 1):
            try:
                r = self.http.get(url, params=params)
            except httpx.HTTPError as e:
                if attempt:
                    raise ToolError(f"{urlsplit(url).hostname}: {type(e).__name__}") from None
                continue
            if r.status_code == 200:
                return r
            if r.status_code not in (429, 500, 502, 503) or attempt:
                raise ToolError(f"{urlsplit(url).hostname}: HTTP {r.status_code}")
            time.sleep(2)
        raise ToolError("search failed")

    def _wikipedia(self, q, n):
        d = self._api("https://en.wikipedia.org/w/api.php", {
            "action": "query", "format": "json", "generator": "search", "gsrsearch": q, "gsrlimit": n,
            "prop": "extracts|info", "exintro": 1, "explaintext": 1, "exlimit": n, "inprop": "url"}).json()
        pages = sorted((d.get("query") or {}).get("pages", {}).values(), key=lambda p: p.get("index", 99))
        return [Hit("wikipedia", p["title"], p["fullurl"], p.get("extract", "")[:400], p.get("touched", "")[:10])
                for p in pages]

    def _arxiv(self, q, n):
        words = re.findall(r"[A-Za-z0-9-]{2,}", q)[:8]
        r = self._api("https://export.arxiv.org/api/query", {
            "search_query": " AND ".join(f"all:{w}" for w in words), "max_results": n, "sortBy": "relevance"})
        ns = {"a": "http://www.w3.org/2005/Atom"}
        out = []
        for e in ET.fromstring(r.text).findall("a:entry", ns):
            get = lambda t: " ".join((e.findtext(f"a:{t}", "", ns)).split())  # noqa: E731
            out.append(Hit("arxiv", get("title"), get("id").replace("http://", "https://"), get("summary")[:400],
                           get("published")[:10], get("summary")))
        return out

    def _openalex(self, q, n):
        d = self._api("https://api.openalex.org/works", {
            "search": q, "per-page": n,
            "select": "title,doi,id,publication_date,abstract_inverted_index"}).json()
        out = []
        for w in d.get("results", []):
            inv = w.get("abstract_inverted_index") or {}
            text = " ".join(t for _, t in sorted((i, t) for t, at in inv.items() for i in at))
            if w.get("title") and text:
                out.append(Hit("openalex", _clean(w["title"]), w.get("doi") or w["id"], text[:400],
                               w.get("publication_date") or "", text))
        return out

    def _hackernews(self, q, n):
        d = self._api("https://hn.algolia.com/api/v1/search", {"query": q, "tags": "story", "hitsPerPage": n}).json()
        return [Hit("hackernews", h["title"], h["url"], f"{h.get('points') or 0} points on Hacker News",
                    (h.get("created_at") or "")[:10]) for h in d.get("hits", []) if h.get("url") and h.get("title")]

    def _github(self, q, n):
        d = self._api("https://api.github.com/search/repositories", {"q": q, "per_page": n}).json()
        return [Hit("github", r["full_name"], r["html_url"], f"{r.get('description') or ''} ({r['stargazers_count']} stars)",
                    (r.get("pushed_at") or "")[:10]) for r in d.get("items", [])]

    def _web(self, q, n):
        d = self._api(config.env("MISSION_SEARXNG_URL").rstrip("/") + "/search", {"q": q, "format": "json"}).json()
        return [Hit("web", _clean(r.get("title", "")), r["url"], _clean(r.get("content", ""))[:400],
                    (r.get("publishedDate") or "")[:10]) for r in d.get("results", [])[:n] if r.get("url")]

    # -- fetch
    def fetch(self, url: str) -> Page:
        proxied = any(config.env(k) for k in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"))
        for _ in range(5):
            host, ip = check_public(url, self.resolve)
            u = urlsplit(url)
            target, extra = url, {}
            if not proxied:      # connect to the address we checked, so DNS cannot change in between
                netloc = f"[{ip}]" if ":" in ip else ip
                target = u._replace(netloc=netloc + (f":{u.port}" if u.port else ""), fragment="").geturl()
                extra = {"sni_hostname": host}
            try:
                with self.http.stream("GET", target, headers={"Host": u.netloc, "Accept": "text/html,text/plain"},
                                      extensions=extra) as r:
                    if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
                        url = urljoin(url, r.headers["location"])
                        continue
                    if r.status_code != 200:
                        raise ToolError(f"HTTP {r.status_code}")
                    kind = r.headers.get("content-type", "").split(";")[0].strip().lower()
                    if kind not in ("text/html", "application/xhtml+xml", "text/plain", "text/markdown"):
                        raise ToolError(f"unsupported content type {kind or 'unknown'}")
                    data = b""
                    for chunk in r.iter_bytes():
                        data += chunk
                        if len(data) > MAX_BYTES:
                            break
                    body = data[:MAX_BYTES].decode(r.charset_encoding or "utf-8", errors="replace")
            except httpx.HTTPError as e:
                raise ToolError(f"{host}: {type(e).__name__}") from None
            title, text = html_text(body) if "html" in kind else ("", body.strip())
            if len(text) < 200:
                raise ToolError("page has no readable text")
            return Page(url, title or host, text[:MAX_TEXT], bool(INJECTION.search(text)))
        raise ToolError("too many redirects")


def norm(s: str) -> str:
    s = s.lower().replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
    return " ".join(re.sub(r"[^\w%.$]+", " ", s.replace("\u2013", "-").replace("\u2014", "-")).split())


def quote_in(quote_text: str, text: str) -> bool:
    """True when the quote really is in the text (case, spacing and punctuation aside)."""
    q = norm(quote_text).strip(" .")
    return len(q) >= 12 and q in norm(text)
