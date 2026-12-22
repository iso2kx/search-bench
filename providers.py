"""Search providers for the benchmark. Each returns a list of {url, title, snippet}.

All calls go straight to each vendor's endpoint, not through any agent framework,
so latency and failures are the vendor's own.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import uuid
from datetime import datetime

import requests

TIMEOUT = 30
UA = {"User-Agent": "search-bench/0.1 (+https://github.com/iso2kx)"}
_SESSION = uuid.uuid4().hex
PAID = {"searchapi"}  # every call spends a credit: no warm-up, no automatic retry
_META = threading.local()


def _load_env(path: str = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")) -> None:
    """Read KEY=value lines from the project's .env (gitignored). Real environment variables win."""
    if not os.path.exists(path):
        return
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_env()


def last_meta() -> dict:
    """Extra facts about this thread's last provider call (set by providers that need it)."""
    return getattr(_META, "d", {})


def _set_meta(**kw) -> None:
    _META.d = kw


class ProviderError(RuntimeError):
    pass


class RateLimited(ProviderError):
    """HTTP 429 or a 'rate limit' message: the provider is refusing us, not failing a query."""


def _raise_http(r) -> None:
    if r.status_code == 429 or "rate limit" in r.text[:500].lower():
        raise RateLimited(f"HTTP {r.status_code}: {r.text[:200]}")
    raise ProviderError(f"HTTP {r.status_code}: {r.text[:200]}")


def _mcp(url: str, tool: str, args: dict) -> str:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}}
    r = requests.post(url, json=body, timeout=TIMEOUT,
                      headers={**UA, "Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
    if r.status_code >= 400:
        _raise_http(r)
    text = r.content.decode("utf-8", errors="replace")
    frames = [text.strip()] if text.strip().startswith("{") else []
    frames += [ln[6:] for ln in re.split(r"\r\n|\r|\n", text) if ln.startswith("data: ")]
    for f in frames:
        try:
            d = json.loads(f)
        except json.JSONDecodeError:
            continue
        if d.get("error"):
            msg = str(d["error"].get("message") or d["error"])
            raise (RateLimited if "rate limit" in msg.lower() else ProviderError)(msg)
        res = d.get("result") or {}
        texts = [c.get("text", "") for c in res.get("content") or [] if isinstance(c, dict)]
        if res.get("isError"):
            msg = " ".join(texts) or "tool error"
            raise (RateLimited if "rate limit" in msg.lower() else ProviderError)(msg)
        if any(texts):
            return next(t for t in texts if t)
    raise ProviderError("no text in MCP response")


def parallel(q: str, k: int = 10) -> list[dict]:
    t = _mcp("https://search.parallel.ai/mcp", "web_search", {"objective": q, "search_queries": [q], "session_id": _SESSION})
    rows = json.loads(t).get("results") or []
    return [{"url": r.get("url", ""), "title": r.get("title", ""), "snippet": " ".join(r.get("excerpts") or [])} for r in rows[:k]]


def exa(q: str, k: int = 10) -> list[dict]:
    t = _mcp("https://mcp.exa.ai/mcp", "web_search_exa", {"query": q, "numResults": k})
    out = []
    for block in t.split("\n---\n"):
        title = url = ""
        hl, on = [], False
        for s in map(str.strip, block.splitlines()):
            if s.startswith("Title:"):
                title = s[6:].strip()
            elif s.startswith("URL:"):
                url = s[4:].strip()
            elif on and s and not s.startswith(("Title:", "URL:", "Highlights:", "Published:", "Author:")):
                hl.append(s)
            if s.startswith(("Title:", "URL:", "Highlights:", "Published:", "Author:")):
                on = s.startswith("Highlights:")
        if url:
            out.append({"url": url, "title": title, "snippet": " ".join(hl)})
    return out[:k]


def keenable(q: str, k: int = 10) -> list[dict]:
    r = requests.post("https://api.keenable.ai/v1/search/public", json={"query": q, "max_results": k}, timeout=TIMEOUT,
                      headers={**UA, "X-Keenable-Title": "search-bench", "Content-Type": "application/json"})
    if r.status_code >= 400:
        _raise_http(r)
    return [{"url": x.get("url", ""), "title": x.get("title", ""), "snippet": x.get("snippet") or x.get("description") or ""}
            for x in r.json().get("results") or []][:k]


def firecrawl(q: str, k: int = 10) -> list[dict]:
    # Free account key if set (1,000 credits; search = 2 credits per 10 results), else the keyless tier.
    key = os.environ.get("FIRECRAWL_API_KEY")
    auth = {"Authorization": f"Bearer {key}"} if key else {}
    r = requests.post("https://api.firecrawl.dev/v2/search", json={"query": q, "limit": k}, timeout=60,
                      headers={**UA, "Content-Type": "application/json", **auth})
    if r.status_code >= 400:
        _raise_http(r)
    d = r.json().get("data") or {}
    rows = d.get("web") if isinstance(d, dict) else d
    return [{"url": x.get("url", ""), "title": x.get("title", ""), "snippet": x.get("description") or x.get("markdown", "")[:300]}
            for x in rows or []][:k]


def brave(q: str, k: int = 10) -> list[dict]:
    key = os.environ.get("BRAVE_API_KEY")
    if not key:
        raise ProviderError("BRAVE_API_KEY not set")
    r = requests.get("https://api.search.brave.com/res/v1/web/search", params={"q": q, "count": k, "country": "SG", "search_lang": "en"}, timeout=TIMEOUT,
                     headers={**UA, "X-Subscription-Token": key, "Accept": "application/json"})
    if r.status_code >= 400:
        _raise_http(r)
    return [{"url": x.get("url", ""), "title": x.get("title", ""), "snippet": x.get("description", "")}
            for x in (r.json().get("web") or {}).get("results") or []][:k]


def tinyfish(q: str, k: int = 10) -> list[dict]:
    """TinySearch (TinyFish). Needs TINYFISH_API_KEY; at most 10 results per call."""
    key = os.environ.get("TINYFISH_API_KEY")
    if not key:
        raise ProviderError("TINYFISH_API_KEY not set")
    r = requests.get("https://api.search.tinyfish.ai", params={"query": q, "location": "SG", "language": "en"}, timeout=TIMEOUT,
                     headers={**UA, "X-API-Key": key, "X-TF-Client-Name": "search-bench", "Accept": "application/json"})
    if r.status_code >= 400:
        _raise_http(r)
    return [{"url": x.get("url") or "", "title": x.get("title") or "", "snippet": x.get("snippet") or ""}
            for x in r.json().get("results") or []][:k]


CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cache", "searchapi")


def _resolve_tokens(key: str, rows: list[dict]) -> None:
    """Google serves some links as encrypted redirects; SearchApi returns a link_token beside them.
    The Resolve API turns them into destination URLs and uses no credits (docs/google-resolve-api,
    checked 20 Dec 2026). Unresolved rows keep the redirect link and are flagged."""
    pending = [r for r in rows if r.get("link_token")]
    for _ in range(4):
        if not pending:
            return
        body = {"engine": "google_resolve", "results": [{"link_token": r["link_token"], "i": id(r)} for r in pending[:25]]}
        resp = requests.post("https://www.searchapi.io/api/v1/search", json=body, timeout=90,
                             headers={**UA, "Authorization": f"Bearer {key}"})
        if resp.status_code >= 400:
            return
        by_id = {id(r): r for r in pending}
        wait = 0
        for row in resp.json().get("results") or []:
            r = by_id.get(row.get("i"))
            if r is None:
                continue
            if not row.get("link_token"):
                r["link"], r["resolved"] = row.get("link", r.get("link")), True
                r.pop("link_token", None)
            elif row.get("error"):
                r["resolve_error"] = row["error"]
                r.pop("link_token", None)
            else:
                wait = max(wait, int(row.get("retry_after") or 0))
        pending = [r for r in pending if r.get("link_token")]
        if pending:
            time.sleep(min(wait, 5))


def searchapi(q: str, k: int = 10) -> list[dict]:
    """Google results via SearchApi. Every raw response is cached by query, so a re-run or a re-score
    never spends a second credit (the free tier is 100 searches)."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    path = os.path.join(CACHE_DIR, hashlib.sha1(q.encode()).hexdigest()[:16] + ".json")
    if os.path.exists(path):
        data = json.load(open(path, encoding="utf-8"))
        _set_meta(cached=True, latency_s=(data.get("_bench") or {}).get("latency_s"))
    else:
        key = os.environ.get("SEARCHAPI_API_KEY") or os.environ.get("SEARCHAPI_KEY")
        if not key:
            raise ProviderError("SEARCHAPI_API_KEY not set")
        t0 = time.perf_counter()
        r = requests.get("https://www.searchapi.io/api/v1/search", params={"engine": "google", "q": q, "gl": "sg", "hl": "en"},
                         timeout=TIMEOUT, headers={**UA, "Authorization": f"Bearer {key}"})
        lat = round(time.perf_counter() - t0, 3)  # the search call only, not the free link resolving
        if r.status_code >= 400:
            _set_meta(cached=False, latency_s=lat)
            _raise_http(r)
        data = r.json()
        data["_bench"] = {"q": q, "cached_at": datetime.now().isoformat(timespec="seconds"), "latency_s": lat}
        # Save the paid response BEFORE the free link resolving: a resolve timeout once lost a paid search.
        _save_json(path, data)
        _set_meta(cached=False, latency_s=lat)
    if any(x.get("link_token") for x in data.get("organic_results") or []) and os.environ.get("SEARCHAPI_DEFER_RESOLVE") != "1":
        # Free (no credits). Retried on every read until resolved; a failure never loses the cached search.
        try:
            key = os.environ.get("SEARCHAPI_API_KEY") or os.environ.get("SEARCHAPI_KEY")
            if not key:
                raise ProviderError("SEARCHAPI_API_KEY not set (link resolving skipped)")
            _resolve_tokens(key, data.get("organic_results") or [])
            _save_json(path, data)
        except Exception as e:  # noqa: BLE001
            data.setdefault("_bench", {})["resolve_error"] = f"{type(e).__name__}: {str(e)[:120]}"
    return [{"url": x.get("link", ""), "title": x.get("title", ""), "snippet": x.get("snippet", "")}
            for x in data.get("organic_results") or []][:k]


def _save_json(path: str, data: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


PROVIDERS = {"parallel": parallel, "exa": exa, "keenable": keenable, "firecrawl": firecrawl,
             "brave": brave, "searchapi": searchapi, "tinyfish": tinyfish}
