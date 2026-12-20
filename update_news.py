"""
Bot de noticias de los equipos de LALIGA EA SPORTS y LALIGA HYPERMOTION.

Uso:  python update_news.py <carpeta_salida>     (por defecto: noticias/)

La carpeta de salida es el contenido de la rama 'noticias' del repo (se sobrescribe en cada
ejecución, sin historial, para que el repo no crezca cada 15 minutos):

  teams.json        equipos activos esta temporada (los lee la app para el selector)
  news/<id>.json    noticias de cada equipo (la app descarga solo los que sigue el usuario)
  all.json          todas las historias (memoria del bot para agrupar y no repetir)
  state.json        cuándo se buscó cada equipo por última vez, etc.

Cómo trabaja:
- Equipos de la temporada: una vez al día pregunta a ESPN quién juega en Primera (esp.1) y
  Segunda (esp.2) y los empareja con teams_catalog.json. Si sube un club nuevo que no está en el
  catálogo, se crea solo (color neutro). Si ESPN falla, se mantiene la lista anterior.
- Celta y Celta Fortuna se buscan en cada ejecución (varias búsquedas + Moi Celeste).
  El resto de equipos va por turnos: TEAMS_PER_RUN por ejecución (~1 vez por hora cada uno).
- Cada noticia se etiqueta con los equipos que aparecen en el titular.
- Las noticias que cuentan lo mismo en varios medios se agrupan en una "historia".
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
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse, parse_qs, urlunparse, urlencode, quote_plus

import requests

OUT_DIR = sys.argv[1] if len(sys.argv) > 1 else "noticias"
CATALOG_FILE = "teams_catalog.json"

MAX_AGE_DAYS = 10          # se guardan las noticias de los últimos 10 días
MAX_STORIES = 6000         # tope total de historias (todos los equipos)
MAX_PER_TEAM = 150         # tope por fichero de equipo
GROUP_WINDOW_H = 48        # dos noticias solo se agrupan si están a menos de 48 h
TEAMS_PER_RUN = 10         # equipos (aparte de Celta/Fortuna) que se buscan en cada ejecución
TEAMS_REFRESH_H = 24       # cada cuánto se consulta a ESPN la lista de equipos
SKIP_DOMAINS = ("msn.com",)  # copias sindicadas de otros medios
# Webs bloqueadas (poca calidad, caídas o noticias generadas en serie). Para bloquear otra, añádela aquí.
BLOCKED_DOMAINS = (
    "nuevaradio.org",
    # Apuestas y comerciales
    "betbrothers.es", "selectra.es",
    # Copias y webs de relleno
    "headtopics.com", "razonysaber.com", "atlas-news.com", "elnuevoobservador.com", "diarioversionfinal.com",
    "espaciodiario.com", "agentelibredigital.com", "elperiodico.digital",
    # Latinoamérica (suelen hablar de su liga)
    "lanacion.com.ar", "r24n.com", "uruguayaldia.com.uy", "extra.ec", "cronica.com.mx", "sdpnoticias.com",
    "ovacion.pe", "elcomercio.pe", "abc.com.py", "tycsports.com",
)
DEFAULT_COLOR = "#90A4AE"

HEADERS = {"User-Agent": "Mozilla/5.0 (FutbolTV news bot; +https://github.com/ivirasp/FutbolDatos)"}

STOPWORDS = set("""
a al ante con contra de del desde el en entre es este esta esto ha han hasta la las le les lo los
mas mi no o para pero por que se sin sobre su sus un una uno y ya vs como hoy asi
""".split())


def bing(q):
    return f"https://www.bing.com/news/search?q={quote_plus(q)}&format=rss&setlang=es&cc=ES&mkt=es-ES"


# Fuentes fijas del Celta y del Fortuna: (nombre, url, equipo_buscado, web_solo_de_ese_equipo)
CELTA_FEEDS = [
    ("Bing", bing('"Celta de Vigo"'), "celta", False),
    ("Bing", bing('"RC Celta"'), "celta", False),
    ("Bing", bing('Celta fútbol'), "celta", False),
    ("Bing", bing('Celta Giráldez'), "celta", False),
    ("Bing", bing('Celta Balaídos'), "celta", False),
    ("Bing", bing('Celta fichaje'), "celta", False),
    ("Bing", bing('"Celta Fortuna"'), "fortuna", False),
    ("Bing", bing('"Celta B"'), "fortuna", False),
    # Web oficial del club (sección Actualidad)
    ("RC Celta", "https://rccelta.es/club/actualidad/feed/", "celta", True),
    # Moi Celeste está en Blogger: feed propio y, de respaldo, lo que Bing tenga de esa web
    ("Moi Celeste", "https://www.moiceleste.com/feeds/posts/default?alt=rss", "celta", True),
    ("Moi Celeste", bing('site:moiceleste.com'), "celta", True),
]


# ------------------------------------------------------------------ utilidades
def norm(s):
    s = "".join(c for c in unicodedata.normalize("NFD", s.lower()) if unicodedata.category(c) != "Mn")
    s = re.sub(r"[^a-z0-9ñ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def tokens(title):
    return [w for w in norm(title).split() if w not in STOPWORDS and len(w) > 1]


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


def item_image(it):
    """Miniatura de la noticia si el feed la trae: News:Image (Bing), media:thumbnail/content, enclosure."""
    for c in it.iter():
        tag = local(c.tag)
        if tag in ("image", "thumbnail", "content", "enclosure"):
            url = c.get("url") or (c.text or "").strip()
            if url.startswith("http") and (tag != "enclosure" or c.get("type", "image").startswith("image")):
                if "bing.com/th" in url and "&w=" not in url:
                    url += "&w=300&h=200&c=7"   # Bing sirve la miniatura al tamaño pedido
                url = re.sub(r"/s72-c/", "/w400-h260-c/", url)  # Blogger: miniatura de 72 px -> 400 px
                return url
    # WordPress (p. ej. rccelta.es): la foto va como <img> dentro del contenido de la noticia
    for c in it:
        if local(c.tag) in ("encoded", "description", "summary", "content"):
            m = re.search(r'<img[^>]+src=["\']([^"\']+)', c.text or "")
            if m and m.group(1).startswith("http"):
                return m.group(1)
    return ""


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", norm(s)).strip("-")


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, data, indent=None):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=indent, separators=None if indent else (",", ":"))


# ------------------------------------------------------------------ equipos
def longest_match(team, text):
    """Longitud del alias más largo del equipo que aparece en el texto (0 si ninguno)."""
    best = 0
    for pat in team.get("aliases", []) + team.get("weak", []):
        m = re.search(pat, text)
        if m:
            best = max(best, len(m.group(0)))
    return best


def refresh_active_teams(catalog):
    """Pregunta a ESPN qué equipos juegan esta temporada en Primera y Segunda."""
    active = []
    for league, slug_ in (("EA", "esp.1"), ("HM", "esp.2")):
        r = requests.get(f"https://site.api.espn.com/apis/v2/sports/soccer/{slug_}/standings", headers=HEADERS, timeout=15)
        r.raise_for_status()
        entries = r.json()["children"][0]["standings"]["entries"]
        if len(entries) < 18:
            raise ValueError(f"{slug_}: solo {len(entries)} equipos")
        for e in entries:
            name = e["team"]["displayName"]
            n = norm(name)
            scored = sorted(((longest_match(t, n), t) for t in catalog), key=lambda x: -x[0])
            if scored and scored[0][0] > 0 and all(a["id"] != scored[0][1]["id"] for a in active):
                t = dict(scored[0][1])
            else:
                # Club nuevo que no está en el catálogo: se crea con lo básico
                print(f"  Equipo nuevo fuera del catálogo: {name}")
                t = {"id": slug(name), "name": name, "short": e["team"].get("shortDisplayName") or name,
                     "query": name, "aliases": [r"\b" + re.escape(n) + r"\b"], "weak": [], "color": DEFAULT_COLOR}
            t["league"] = league
            active.append(t)
    return active


def detect_teams(title, desc, teams, query_team):
    """Equipos de una noticia: los que salen en el titular.
    Los alias 'débiles' (p. ej. 'Valencia', que también es una ciudad) solo cuentan si el titular ya es
    claramente de fútbol (tiene un alias fuerte) o si es el equipo que se estaba buscando."""
    t = norm(title)
    strong = {tm["id"] for tm in teams if any(re.search(p, t) for p in tm.get("aliases", []))}
    weak = {tm["id"] for tm in teams if any(re.search(p, t) for p in tm.get("weak", []))}
    # Si el titular ya es de fútbol (alias fuerte o el equipo buscado), cuentan también los débiles
    football = bool(strong) or query_team in weak
    found = strong | (weak if football else set())
    if not found and query_team:
        qt = next((tm for tm in teams if tm["id"] == query_team), None)
        if qt and longest_match(qt, norm(title + " " + desc)) > 0:
            found = {query_team}
    return found


# ------------------------------------------------------------------ descarga
def fetch_feed(name, url, query_team, team_only_site, teams):
    r = requests.get(url, headers=HEADERS, timeout=20)
    r.raise_for_status()
    root = ET.fromstring(r.content)
    out = []
    for it in (e for e in root.iter() if local(e.tag) in ("item", "entry")):
        title = clean_html(child_text(it, "title"))
        link = item_link(it)
        if not title or not link:
            continue
        desc = clean_html(child_text(it, "description", "summary"))
        url_ = normalize_url(real_url(link))
        if domain(url_).endswith(SKIP_DOMAINS + BLOCKED_DOMAINS):
            continue
        found = detect_teams(title, desc, teams, query_team)
        if not found and team_only_site:
            found = {query_team}
        if not found:
            continue
        source = name if team_only_site else (child_text(it, "source") or domain(url_))
        ts = parse_date(child_text(it, "pubdate", "published", "updated", "date")) or time.time()
        out.append({"title": title, "url": url_, "source": source, "ts": int(ts), "teams": sorted(found),
                    "img": item_image(it)})
    return out


# ------------------------------------------------------------------ agrupado
def similar(ta, tb):
    if not ta or not tb:
        return False
    if len(ta & tb) / len(ta | tb) >= 0.5:
        return True
    return difflib.SequenceMatcher(None, " ".join(sorted(ta)), " ".join(sorted(tb))).ratio() >= 0.75


def story_id(url):
    return hashlib.sha1(url.encode()).hexdigest()[:12]


def merge(stories, articles):
    """Mete cada artículo en una historia parecida (mismo equipo, < 48 h) o crea una nueva."""
    known = set()
    for s in stories:
        known.add(s["url"])
        known.update(r["url"] for r in s.get("related", []))
    tok_cache = {}

    def story_tokens(s):
        if s["id"] not in tok_cache:
            tok_cache[s["id"]] = [set(tokens(s["title"]))] + [set(tokens(r["title"])) for r in s["related"]]
        return tok_cache[s["id"]]

    added = 0
    for a in sorted(articles, key=lambda x: x["ts"]):
        if a["url"] in known:
            continue
        ta = set(tokens(a["title"]))
        target = None
        for s in stories:
            if abs(s["ts"] - a["ts"]) > GROUP_WINDOW_H * 3600 or not set(s["teams"]) & set(a["teams"]):
                continue
            if any(similar(ta, t) for t in story_tokens(s)):
                target = s
                break
        if target:
            if a["source"] != target["source"] and all(a["source"] != r["source"] for r in target["related"]):
                target["related"].append({k: a[k] for k in ("title", "url", "source", "ts")})
                tok_cache.pop(target["id"], None)
            target["teams"] = sorted(set(target["teams"]) | set(a["teams"]))
            if not target.get("img") and a.get("img"):
                target["img"] = a["img"]
        else:
            stories.append({"id": story_id(a["url"]), "title": a["title"], "url": a["url"],
                            "source": a["source"], "ts": a["ts"], "teams": a["teams"], "img": a.get("img", ""),
                            "related": []})
        known.add(a["url"])
        added += 1
    return added


def purge_blocked(stories):
    """Quita de lo ya guardado las noticias de webs bloqueadas. Si la principal estaba bloqueada
    pero la historia tiene otros medios, el primero de ellos pasa a ser la principal."""
    out = []
    for s in stories:
        s["related"] = [r for r in s.get("related", []) if not domain(r["url"]).endswith(BLOCKED_DOMAINS)]
        if domain(s["url"]).endswith(BLOCKED_DOMAINS):
            if not s["related"]:
                continue
            first = s["related"].pop(0)
            s.update({k: first[k] for k in ("title", "url", "source", "ts")})
        out.append(s)
    return out


# ------------------------------------------------------------------ main
def main():
    now = time.time()
    catalog = load_json(CATALOG_FILE, {}).get("teams", [])
    state = load_json(os.path.join(OUT_DIR, "state.json"), {})
    last_fetch = state.get("last_fetch", {})

    # --- Equipos de la temporada (ESPN, una vez al día) ---
    active = load_json(os.path.join(OUT_DIR, "teams.json"), {}).get("teams_full")
    if not active or now - state.get("teams_checked", 0) > TEAMS_REFRESH_H * 3600:
        try:
            active = refresh_active_teams(catalog)
            state["teams_checked"] = int(now)
            print(f"Equipos actualizados desde ESPN: {sum(t['league'] == 'EA' for t in active)} EA, "
                  f"{sum(t['league'] == 'HM' for t in active)} HM")
        except Exception as e:
            print(f"ESPN no disponible ({type(e).__name__}: {e}); se usa la lista anterior")
            if not active:
                active = [t for t in catalog if t.get("league") in ("EA", "HM")]

    # Los cambios del catálogo (alias, colores, nombres) se aplican ya, sin esperar a la consulta diaria a ESPN
    by_id = {t["id"]: t for t in catalog}
    active = [{**t, **{k: by_id[t["id"]][k] for k in ("name", "short", "query", "aliases", "weak", "color")
                       if t["id"] in by_id and k in by_id[t["id"]]}} for t in active]

    # --- Fuentes de esta ejecución: Celta/Fortuna siempre + los equipos que más tiempo llevan sin buscarse ---
    others = sorted((t for t in active if t["id"] not in ("celta", "fortuna")),
                    key=lambda t: last_fetch.get(t["id"], 0))[:TEAMS_PER_RUN]
    feeds = [f for f in CELTA_FEEDS if any(t["id"] == f[2] for t in active)]
    feeds += [("Bing", bing(f'{t["query"]} fútbol'), t["id"], False) for t in others]

    articles, ok = [], 0
    for name, url, team, only_site in feeds:
        try:
            got = fetch_feed(name, url, team, only_site, active)
            articles += got
            ok += 1
            last_fetch[team] = int(now)
            print(f"OK   {team:14} {name:12} {len(got):3}")
        except Exception as e:
            print(f"FAIL {team:14} {name:12} {type(e).__name__}: {str(e)[:120]}")

    # --- Memoria de historias ---
    stories = load_json(os.path.join(OUT_DIR, "all.json"), {}).get("stories")
    if stories is None:
        # Primera vez: se aprovecha el news.json antiguo (solo Celta/Fortuna) si existe
        stories = load_json("news.json", {}).get("stories", [])
        for s in stories:
            s["teams"] = s.get("teams") or [s.get("team", "celta")]
            s.pop("team", None)
    stories = [s for s in stories if s.get("url", "").startswith("http")]
    stories = purge_blocked(stories)

    articles = [a for a in articles if a["ts"] <= now + 3600]
    added = merge(stories, articles)

    stories = [s for s in stories if s["ts"] >= now - MAX_AGE_DAYS * 86400]
    stories.sort(key=lambda s: s["ts"], reverse=True)
    stories = stories[:MAX_STORIES]

    # --- Salida ---
    updated = datetime.now(timezone.utc).isoformat(timespec="seconds")
    order = {"EA": 0, "HM": 1}
    active_sorted = sorted(active, key=lambda t: (order.get(t["league"], 2), norm(t["short"])))
    save_json(os.path.join(OUT_DIR, "teams.json"), {
        "updated": updated,
        "leagues": {"EA": "LALIGA EA SPORTS", "HM": "LALIGA HYPERMOTION"},
        "teams": [{k: t[k] for k in ("id", "name", "short", "league", "color")} for t in active_sorted],
        "teams_full": active_sorted,  # con alias, para el propio bot
    }, indent=1)
    for t in active_sorted:
        mine = [s for s in stories if t["id"] in s["teams"]][:MAX_PER_TEAM]
        save_json(os.path.join(OUT_DIR, "news", f"{t['id']}.json"),
                  {"updated": updated, "team": t["id"], "stories": mine})
    save_json(os.path.join(OUT_DIR, "all.json"), {"updated": updated, "stories": stories})
    state["last_fetch"] = last_fetch
    save_json(os.path.join(OUT_DIR, "state.json"), state, indent=1)
    print(f"{len(stories)} historias en total ({added} artículos nuevos, {ok}/{len(feeds)} fuentes OK)")


if __name__ == "__main__":
    main()
