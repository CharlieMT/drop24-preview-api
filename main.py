import html
import ipaddress
import json
import re
import socket
from urllib.parse import quote, urlparse

from bs4 import BeautifulSoup
from curl_cffi import requests as cureq
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware

app = FastAPI(title="Drop24 Preview API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://drop24pl.web.app",
        "https://drop24pl.firebaseapp.com",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:4173",
    ],
    allow_methods=["GET"],
    allow_headers=["*"],
)

PEPPER_DEAL_PATH = {
    "pepper.pl": "promocje",
    "hotukdeals.com": "deals",
    "mydealz.de": "deals",
    "dealabs.com": "bons-plans",
    "chollometro.com": "ofertas",
    "pepper.it": "offerte",
}

PEPPER_HOSTS = tuple(PEPPER_DEAL_PATH.keys())

BAD_IMG_MARKERS = (
    "logo", "christmas", "holiday", "banner", "avatar", "icon",
    "favicon", "assets/", "/default/", "placeholder", "1x1",
)


def is_safe_public_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        infos = socket.getaddrinfo(parsed.hostname, None)
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return False
        return True
    except Exception:
        return False


def get_pepper_base_host(url: str) -> str | None:
    host = (urlparse(url).hostname or "").lower()
    for base in PEPPER_HOSTS:
        if host == base or host.endswith("." + base):
            return base
    return None


def rewrite_pepper_share_url(url: str) -> str:
    """Zamienia mobilne deeplinki /share-deal/<id> na bezpośredni webowy URL oferty."""
    base = get_pepper_base_host(url)
    if not base:
        return url
    match = re.search(r"/(?:share-deal|share-deal-from-app)/(\d+)", url, flags=re.IGNORECASE)
    if not match:
        return url
    deal_id = match.group(1)
    section = PEPPER_DEAL_PATH[base]
    return f"https://www.{base}/{section}/d-{deal_id}"


def is_valid_pepper_image(img_url: str) -> bool:
    if not img_url or not img_url.startswith(("http://", "https://")):
        return False
    low = img_url.lower()
    if "/threads/raw/" not in low:
        return False
    return not any(bad in low for bad in BAD_IMG_MARKERS)


def format_pepper_image(img_url: str) -> str:
    url = re.sub(r"/re/\d+x\d+/qt/\d+/", "/re/768x768/qt/75/", img_url, flags=re.IGNORECASE)
    url = re.sub(r"_(?:150x150|200x200|300x300)(\.(?:jpg|jpeg|png|webp))", r"_768x768\1", url, flags=re.IGNORECASE)
    if "wsrv.nl" not in url.lower():
        url = f"https://wsrv.nl/?url={quote(url, safe='')}&w=800&q=85&withoutEnlargement"
    return url


def extract_pepper_image(soup: BeautifulSoup, raw_html: str) -> str | None:
    for attr, key in (("property", "og:image"), ("name", "twitter:image")):
        tag = soup.find("meta", attrs={attr: key})
        if tag and tag.get("content"):
            cand = html.unescape(tag["content"].strip())
            if is_valid_pepper_image(cand):
                return format_pepper_image(cand)

    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        try:
            data = json.loads(script.string or "")
            items = data if isinstance(data, list) else [data]
            for item in items:
                img = item.get("image") if isinstance(item, dict) else None
                if isinstance(img, list) and img:
                    img = img[0]
                if isinstance(img, dict):
                    img = img.get("url")
                if isinstance(img, str) and is_valid_pepper_image(img):
                    return format_pepper_image(img)
        except Exception:
            continue

    for tag in soup.find_all(["img", "source"]):
        for attr in ("src", "data-src", "srcset"):
            val = tag.get(attr)
            if not val:
                continue
            for part in str(val).split(","):
                cand = html.unescape(part.strip().split(" ")[0])
                if is_valid_pepper_image(cand):
                    return format_pepper_image(cand)

    # Awaryjne wyszukanie URL zdjęcia osadzonego w JSON/atrybutach strony
    unescaped = raw_html.replace("\\/", "/")
    for cand in re.findall(r"https://[^\"'\\s<>]+/threads/raw/[^\"'\\s<>]+", unescaped):
        cand = html.unescape(cand.rstrip(",);"))
        if is_valid_pepper_image(cand):
            return format_pepper_image(cand)

    return None


@app.get("/")
def health():
    return {"status": "ok", "usage": "/preview?url=https://..."}


@app.get("/preview")
def get_preview(url: str = Query(..., min_length=8, max_length=2048)):
    target = url.strip()
    if not target.startswith(("http://", "https://")):
        target = "https://" + target

    if not is_safe_public_url(target):
        raise HTTPException(status_code=400, detail="Invalid or disallowed URL")

    fetch_target = rewrite_pepper_share_url(target)

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "pl-PL,pl;q=0.9,en;q=0.8",
        "Sec-CH-UA-Mobile": "?0",
        "Sec-CH-UA-Platform": '"Windows"',
    }

    try:
        resp = cureq.get(
            fetch_target,
            impersonate="chrome124",
            headers=headers,
            allow_redirects=True,
            timeout=12,
        )
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Fetch error: {e}")

    final_url = str(resp.url)
    raw_html = resp.text[:400_000]
    soup = BeautifulSoup(raw_html, "html.parser")

    def meta(prop_or_name: str) -> str:
        tag = soup.find("meta", attrs={"property": prop_or_name}) or soup.find("meta", attrs={"name": prop_or_name})
        return html.unescape(tag["content"].strip()) if tag and tag.get("content") else ""

    title = meta("og:title") or meta("twitter:title")
    if not title and soup.title and soup.title.string:
        title = html.unescape(soup.title.string.strip())
    if title.lower().startswith(("just a moment", "attention required", "access denied")):
        title = ""

    description = meta("og:description") or meta("description")

    if get_pepper_base_host(final_url) or get_pepper_base_host(target):
        image_url = extract_pepper_image(soup, raw_html)
    else:
        raw_img = meta("og:image") or meta("twitter:image")
        if raw_img.startswith("//"):
            raw_img = "https:" + raw_img
        if "/cdn-cgi/image/" in raw_img:
            m = re.search(r"/cdn-cgi/image/[^/]+/(https?://.+)$", raw_img)
            if m:
                raw_img = m.group(1)
        image_url = raw_img if raw_img.startswith(("http://", "https://")) else None

    return {
        "resolvedUrl": final_url,
        "title": title[:290],
        "description": description[:260],
        "imageUrl": image_url,
        "httpStatus": resp.status_code,
    }
