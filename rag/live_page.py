"""Tier-3 Live Official URL Reader with strict SSRF protection.

Allows the agent to inspect ANY German university / DAAD / uni-assist official
admission webpage or PDF pasted by the user in real time, even if not pre-crawled.
"""
from __future__ import annotations

import io
import ipaddress
import socket
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

import httpx
import trafilatura
from bs4 import BeautifulSoup

from data_pipeline.chunk import pack, split_sections
from rag.resilience import LIVE_PAGE_CACHE, ROBOTS_CACHE
from rag.retriever import tokenize
from rank_bm25 import BM25Okapi
from settings import USER_AGENT

MAX_BYTES = 2 * 1024 * 1024  # 2 MB cap
TIMEOUT_SECONDS = 12.0


def validate_public_url(url: str) -> str:
    """Validate HTTP(S) URL and ensure all resolved DNS IPs are public (anti-SSRF)."""
    parsed = urlparse((url or "").strip())
    if parsed.scheme not in ("http", "https"):
        raise ValueError("仅支持 http:// 或 https:// 开头的公开网页链接")
    host = parsed.hostname
    if not host:
        raise ValueError("URL 缺少有效域名")
    if host.lower() in ("localhost", "ip6-localhost"):
        raise ValueError("禁止访问本地环回地址")

    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror as exc:
        raise ValueError(f"域名解析失败: {host}") from exc

    for info in infos:
        ip_str = info[4][0]
        ip = ipaddress.ip_address(ip_str)
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            raise ValueError(f"安全限制：拒绝访问内网或保留地址 ({host})")
    return parsed.geturl()


def _check_robots(client: httpx.Client, url: str) -> bool:
    p = urlparse(url)
    robots_url = f"{p.scheme}://{p.netloc}/robots.txt"
    hit, rp = ROBOTS_CACHE.get(robots_url)
    if hit and rp is not None:
        return rp.can_fetch(USER_AGENT, url)

    rp = RobotFileParser()
    try:
        r = client.get(robots_url, timeout=4.0)
        if r.status_code == 200:
            rp.parse(r.text.splitlines())
            ROBOTS_CACHE.set(robots_url, rp)
            return rp.can_fetch(USER_AGENT, url)
    except Exception:
        pass
    return True


def _extract_pdf_bytes(data: bytes) -> str:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    return "\n\n".join((page.extract_text() or "") for page in reader.pages[:25])


def fetch_official_page(url: str, focus: str | None = None, max_chars: int = 8000) -> dict:
    """Safely fetch & parse an official admission page/PDF and surface top relevant sections."""
    safe_url = validate_public_url(url)
    cache_key = (safe_url, (focus or "").strip().lower(), int(max_chars))
    hit, cached_res = LIVE_PAGE_CACHE.get(cache_key)
    if hit and isinstance(cached_res, dict):
        return dict(cached_res)
    headers = {"User-Agent": USER_AGENT, "Accept-Language": "en,de;q=0.9,zh;q=0.6"}

    with httpx.Client(headers=headers, timeout=TIMEOUT_SECONDS, max_redirects=4) as client:
        current_url = safe_url
        for _ in range(5):
            validate_public_url(current_url)
            if not _check_robots(client, current_url):
                return {"ok": False, "url": current_url, "error": "目标网站的 robots.txt 不允许自动抓取，请复制正文内容直接发给我分析。"}
            with client.stream("GET", current_url, follow_redirects=False) as resp:
                if resp.is_redirect and resp.headers.get("location"):
                    from urllib.parse import urljoin

                    current_url = urljoin(current_url, resp.headers["location"])
                    continue
                if resp.status_code >= 400:
                    return {"ok": False, "url": current_url, "error": f"页面请求返回 HTTP {resp.status_code}"}
                ctype = (resp.headers.get("content-type") or "").lower()
                buf = bytearray()
                for chunk in resp.iter_bytes():
                    buf.extend(chunk)
                    if len(buf) > MAX_BYTES:
                        break
                raw_bytes = bytes(buf)
                break
        else:
            return {"ok": False, "url": current_url, "error": "重定向次数过多"}

    title = current_url.rsplit("/", 1)[-1] or current_url
    if "pdf" in ctype or current_url.lower().endswith(".pdf"):
        text = _extract_pdf_bytes(raw_bytes)
    else:
        html = raw_bytes.decode("utf-8", errors="replace")
        soup = BeautifulSoup(html, "html.parser")
        if soup.title and soup.title.string:
            title = soup.title.string.strip()
        text = trafilatura.extract(
            html,
            url=current_url,
            output_format="markdown",
            include_tables=True,
            include_links=False,
            favor_recall=True,
        ) or soup.get_text("\n", strip=True)

    text = (text or "").strip()
    if len(text) < 60:
        return {
            "ok": False,
            "url": current_url,
            "title": title,
            "error": "该页面可能依赖纯前端动态渲染或内容为空，未能提取到足够正文，请直接复制页面关键段落发给我。",
        }

    # If short enough, return full extracted markdown directly
    if len(text) <= max_chars or not focus:
        res = {
            "ok": True,
            "url": current_url,
            "title": title,
            "char_count": len(text),
            "content": text[:max_chars],
        }
        LIVE_PAGE_CACHE.set(cache_key, res)
        return res

    # Rank sections by focus query + always keep opening overview section
    pieces: list[dict] = []
    for path, body in split_sections(text):
        sec_name = " > ".join(path) if path else "Overview"
        for part in pack(body):
            pieces.append({"section": sec_name, "text": f"### {sec_name}\n{part}" if path else part})

    if len(pieces) <= 2:
        res = {"ok": True, "url": current_url, "title": title, "char_count": len(text), "content": text[:max_chars]}
        LIVE_PAGE_CACHE.set(cache_key, res)
        return res

    bm25 = BM25Okapi([tokenize(p["text"]) for p in pieces])
    scores = bm25.get_scores(tokenize(focus))
    ranked_idx = [0] + [int(i) for i in scores.argsort()[::-1] if int(i) != 0]

    selected: list[str] = []
    used = 0
    for idx in ranked_idx:
        block = pieces[idx]["text"]
        if used + len(block) + 8 > max_chars:
            continue
        selected.append(block)
        used += len(block) + 8
        if used >= max_chars * 0.92:
            break

    res = {
        "ok": True,
        "url": current_url,
        "title": title,
        "char_count": len(text),
        "content": "\n\n---\n\n".join(selected),
    }
    LIVE_PAGE_CACHE.set(cache_key, res)
    return res
