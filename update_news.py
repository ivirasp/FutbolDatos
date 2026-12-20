"""
Bot de noticias del Celta y del Celta Fortuna -> news.json

- Busca en varias fuentes RSS (Bing News reúne decenas de medios + webs celestes directas).
- Saca la URL real del artículo (para que iNews la abra directamente).
- Agrupa las noticias que cuentan lo mismo en distintos medios ("historias").
- Mezcla con lo que ya había en news.json, así no se pierde nada entre ejecuciones.
- Solo reescribe news.json si hay algo nuevo (evita commits vacíos).

Para añadir una fuente: añade una línea en FEEDS.
"""
import difflib
import hashlib
import json
import os
import re
import sys
import time
import unicodedata
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone
from urllib.parse import urlparse, parse_qs, urlunparse, urlencode, quote_plus

import requests

OUT = "news.json"

def bing(q):
    return f"https://www.bing.com/news/search?q={quote_plus(q)}&format=rss&setlang=es&cc=ES&mkt=es-ES"

# (nombre, url, solo_celta)
#   solo_celta=True  -> web dedicada al Celta: se acepta todo lo que publique
#   solo_celta=False -> fuente general: solo noticias que mencionen al Celta
FEEDS = [
    ("Bing", bing('"Celta de Vigo"'), False),
    ("Bing", bing('"RC Celta"'), False),
    ("Bing", bing('Celta fútbol'), False),
    ("Bing", bing('"Celta Fortuna"'), False),
    ("Bing", bing('"Celta B"'), False),
    ("Bing", bing('Celta Giráldez'), False),
    ("Bing", bing('Celta Balaídos'), False),
    ("Bing", bing('Celta fichaje'), False),
    # Moi Celeste está en Blogger: feed propio y, de respaldo, lo que Bing tenga de esa web
    ("Moi Celeste", "https://www.moiceleste.com/feeds/posts/default?alt=rss", True),
    ("Moi Celeste", bing('site:moiceleste.com'), True),
]

MAX_AGE_DAYS = 10       # se guardan las noticias de los últimos 10 días
MAX_STORIES = 400       # tope de historias en el fichero
GROUP_WINDOW_H = 48     # dos noticias solo se agrupan si están a menos de 48 h
SKIP_DOMAINS = {"msn.com"}  # copias sindicadas de otros medios (ya salen con su medio original)

HEADERS = {"User-Agent": "Mozilla/5.0 (FutbolTV news bot; +https://github.com/ivirasp/FutbolDatos)"}

STOPWORDS = set("""
a al ante con contra de del desde el en entre es este esta esto ha han hasta la las le les lo los
mas más mi no o para pero por que qué se sin sobre su sus un una uno y ya
celta vigo rc vs como cómo hoy así
""".split())


# ------------------------------------------------------------------ utilidades
def strip_accents(s):
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")


def tokens(title):
    t = strip_accents(title.lower())
    t = re.sub(r"[^a-z0-9ñ ]+", " ", t)
    return [w for w in t.split() if w not in STOPWORDS and len(w) > 1]


def clean_html(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", s).strip()


def normalize_url(url):
    """Quita parámetros de seguimiento (utm_...) y el #fragmento."""
    p = urlparse(url.strip())
    q = [(k, v) for k, vs in parse_qs(p.query).items() for v in vs
         if not k.lower().startswith(("utm_", "fbclid", "gclid", "ocid"))]
    return urlunparse((p.scheme, p.netloc.lower(), p.path, "", urlencode(q), ""))


def real_url(link):
    """Bing envuelve el enlace en apiclick.aspx?...&url=<real>; sacamos el real."""
    p = urlparse(link)
    if "bing.com" in p.netloc:
        real = parse_qs(p.query).get("url")
        if real:
            return real[0]
    return link


def domain(url):
    d = urlparse(url).netloc.lower()
    return d[4:] if d.startswith("www.") else d


def parse_date(s):
    if not s:
        return None
    try:
        return parsedate_to_datetime(s).timestamp()
    except Exception:
        pass
    try:  # Atom / ISO 8601
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def local(tag):
    return tag.rsplit("}", 1)[-1].lower()


def child_text(el, *names):
    for c in el:
        if local(c.tag) in names:
            if local(c.tag) == "link" and c.get("href"):
                return c.get("href")
            return (c.text or "").strip()
    return ""


def item_link(it):
    """Enlace a la noticia: <link> (RSS) o <link rel="alternate" href> (Atom); el <guid> solo si es una URL."""
    for c in it:
        if local(c.tag) == "link":
            if c.get("href") and c.get("rel", "alternate") == "alternate":
                return c.get("href")
            if (c.text or "").strip().startswith("http"):
                return c.text.strip()
    guid = child_text(it, "guid", "id")
    return guid if guid.startswith("http") else ""


def team_of(text):
    t = strip_accents(text.lower())
    if "fortuna" in t or re.search(r"\bcelta b\b", t) or "filial celeste" in t or "filial del celta" in t:
        return "fortuna"
    return "celta"


# ------------------------------------------------------------------ descarga
def fetch_feed(name, url, celta_only):
    r = requests.get(url, headers=HEADERS, timeout=20)
    r.raise_for_status()
    root = ET.fromstring(r.content)
    items = [e for e in root.iter() if local(e.tag) in ("item", "entry")]
    out = []
    for it in items:
        title = clean_html(child_text(it, "title"))
        link = item_link(it)
        if not title or not link:
            continue
        desc = clean_html(child_text(it, "description", "summary"))
        url = normalize_url(real_url(link))
        if domain(url).endswith(tuple(SKIP_DOMAINS)):
            continue
        if not celta_only and "celta" not in strip_accents((title + " " + desc).lower()):
            continue
        source = name if celta_only else (child_text(it, "source") or domain(url))
        ts = parse_date(child_text(it, "pubdate", "published", "updated", "date")) or time.time()
        out.append({"title": title, "url": url, "source": source, "ts": ts,
                    "team": team_of(title + " " + desc)})
    return out


# ------------------------------------------------------------------ agrupado
def similar(a_title, b_title):
    ta, tb = set(tokens(a_title)), set(tokens(b_title))
    if not ta or not tb:
        return False
    jacc = len(ta & tb) / len(ta | tb)
    if jacc >= 0.5:
        return True
    ratio = difflib.SequenceMatcher(None, " ".join(sorted(ta)), " ".join(sorted(tb))).ratio()
    return ratio >= 0.75


def story_id(url):
    return hashlib.sha1(url.encode()).hexdigest()[:12]


def all_urls(story):
    return {story["url"]} | {r["url"] for r in story.get("related", [])}


def merge(stories, articles):
    """Mete cada artículo nuevo en una historia existente parecida, o crea una nueva."""
    known = set()
    for s in stories:
        known |= all_urls(s)
    added = 0
    for a in sorted(articles, key=lambda x: x["ts"]):
        if a["url"] in known:
            continue
        target = None
        for s in stories:
            if abs(s["ts"] - a["ts"]) > GROUP_WINDOW_H * 3600:
                continue
            titles = [s["title"]] + [r["title"] for r in s.get("related", [])]
            if any(similar(a["title"], t) for t in titles):
                target = s
                break
        if target:
            # No repetir el mismo medio dentro de una historia
            if a["source"] != target["source"] and all(a["source"] != r["source"] for r in target["related"]):
                target["related"].append({k: a[k] for k in ("title", "url", "source", "ts")})
            if a["team"] == "fortuna":
                target["team"] = "fortuna"
        else:
            stories.append({"id": story_id(a["url"]), "title": a["title"], "url": a["url"],
                            "source": a["source"], "ts": a["ts"], "team": a["team"], "related": []})
        known.add(a["url"])
        added += 1
    return added


# ------------------------------------------------------------------ main
def main():
    try:
        with open(OUT, encoding="utf-8") as f:
            prev = json.load(f)
        # Fuera entradas sin enlace web válido (p. ej. identificadores internos de Blogger)
        stories = [s for s in prev.get("stories", []) if s.get("url", "").startswith("http")]
        for s in stories:
            s["related"] = [r for r in s.get("related", []) if r.get("url", "").startswith("http")]
    except Exception:
        prev, stories = {}, []

    articles, ok, failed = [], 0, []
    for name, url, celta_only in FEEDS:
        try:
            got = fetch_feed(name, url, celta_only)
            articles += got
            ok += 1
            print(f"OK   {name:12} {len(got):3} noticias  {url[:90]}")
        except Exception as e:
            failed.append(name)
            print(f"FAIL {name:12} {type(e).__name__}: {e}  {url[:90]}")

    if ok == 0:
        print("Ninguna fuente respondió; no se toca news.json")
        sys.exit(0)

    now = time.time()
    articles = [a for a in articles if a["ts"] <= now + 3600]  # fechas futuras raras fuera
    added = merge(stories, articles)

    limit = now - MAX_AGE_DAYS * 86400
    stories = [s for s in stories if s["ts"] >= limit]
    stories.sort(key=lambda s: s["ts"], reverse=True)
    stories = stories[:MAX_STORIES]

    if added == 0 and stories == sorted(prev.get("stories", []), key=lambda s: s["ts"], reverse=True)[:MAX_STORIES]:
        print("Sin noticias nuevas")
        return

    data = {
        "updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "updated_ts": int(now),
        "stories": stories,
    }
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    print(f"news.json: {len(stories)} historias ({added} artículos nuevos)")


if __name__ == "__main__":
    main()
