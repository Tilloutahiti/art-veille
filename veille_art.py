#!/usr/bin/env python3
"""
Veille Art → Telegram (0 €).

Deux modes :
  collect : lit les flux RSS et Google News, note chaque article et le garde
            dans state/items.json. N'envoie rien. Tourne tous les jours.
  digest  : envoie le récap de la semaine sur Telegram (et l'œuvre de la
            semaine), puis marque les articles comme envoyés. Tourne le dimanche.
  check   : teste chaque source et affiche combien d'articles elle renvoie.

Variables d'environnement :
  TELEGRAM_BOT_TOKEN   token donné par @BotFather
  TELEGRAM_CHAT_ID     un ou plusieurs chat IDs séparés par des virgules

Options utiles :
  --dry-run            affiche les messages au lieu de les envoyer
  --no-state           n'écrit pas state/items.json
  --from-file F.xml    lit un fichier RSS local au lieu d'Internet (tests)
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import random
import re
import sys
import time
import tomllib
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from urllib.parse import quote_plus

import feedparser
import requests

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / "config.toml"
STATE = ROOT / "state" / "items.json"
UA = {"User-Agent": "Mozilla/5.0 (compatible; art-veille/1.0; +https://github.com)"}
CITY_WORDS = {"london", "londres", "paris"}
NOW = datetime.now(timezone.utc)

SECTIONS = {
    "londres": "🇬🇧 <b>Londres</b>",
    "paris": "🇫🇷 <b>Paris</b>",
    "marche": "🔨 <b>Ventes &amp; marché</b>",
    "ailleurs": "🌍 <b>Ailleurs dans le monde de l'art</b>",
}
MOIS = ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août",
        "sept.", "oct.", "nov.", "déc."]


def log(*a):
    print(*a, file=sys.stderr, flush=True)


# ── Texte ────────────────────────────────────────────────────
def norm(s: str) -> str:
    """minuscules, sans accents, ponctuation → espaces (garde & ' -)."""
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = s.replace("’", "'")
    s = re.sub(r"[^a-z0-9&'\-]+", " ", s)
    return f" {s.strip()} "


def strip_html(s: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", " ", s or "")).strip()


def compile_patterns(words: list[str]) -> list[tuple[str, re.Pattern]]:
    out = []
    for w in words:
        prefix = w.endswith("*")
        core = norm(w.rstrip("*")).strip()
        rx = r"(?<![a-z0-9])" + re.escape(core) + (r"" if prefix else r"(?![a-z0-9])")
        out.append((w.rstrip("*"), re.compile(rx)))
    return out


def hits(text: str, pats) -> list[str]:
    return [label for label, rx in pats if rx.search(text)]


# ── Sources ──────────────────────────────────────────────────
def gnews_url(q: str, langue: str) -> str:
    q = f"{q} when:7d"
    if langue == "fr":
        return f"https://news.google.com/rss/search?q={quote_plus(q)}&hl=fr&gl=FR&ceid=FR:fr"
    return f"https://news.google.com/rss/search?q={quote_plus(q)}&hl=en-GB&gl=GB&ceid=GB:en"


def sources(cfg: dict) -> list[dict]:
    out = [{"nom": f["nom"], "url": f["url"], "rubrique": f.get("rubrique")}
           for f in cfg.get("flux", [])]
    for g in cfg.get("google_news", []):
        out.append({"nom": "Google News", "url": gnews_url(g["q"], g.get("langue", "en")),
                    "rubrique": g.get("rubrique"), "gnews": True, "q": g["q"]})
    return out


def fetch(src: dict) -> list[dict]:
    # Google News est parfois indisponible quelques minutes (429/503) : on patiente.
    for wait in (15, 45, None):
        r = requests.get(src["url"], headers=UA, timeout=25)
        if r.status_code not in (429, 500, 502, 503) or wait is None:
            break
        time.sleep(wait)
    r.raise_for_status()
    return parse_feed(r.content, src)


def entry_image(e) -> str | None:
    for k in ("media_content", "media_thumbnail"):
        for m in e.get(k) or []:
            u = m.get("url", "")
            if u.startswith("http") and not u.lower().endswith((".mp4", ".mp3")):
                return u
    for l in e.get("links", []):
        if l.get("rel") == "enclosure" and l.get("type", "").startswith("image"):
            return l.get("href")
    body = e.get("summary", "") + "".join(c.get("value", "") for c in e.get("content", []))
    m = re.search(r'<img[^>]+src="(https?://[^"]+)"', body)
    return m.group(1) if m else None


def parse_feed(raw: bytes, src: dict) -> list[dict]:
    feed = feedparser.parse(raw)
    items = []
    for e in feed.entries:
        title = strip_html(e.get("title", ""))
        link = e.get("link", "")
        if not title or not link:
            continue
        source = src["nom"]
        if src.get("gnews"):
            # Google News : « Titre - Média »
            st = (e.get("source") or {}).get("title")
            if st:
                source = st
                if title.endswith(f" - {st}"):
                    title = title[: -len(st) - 3]
        t = e.get("published_parsed") or e.get("updated_parsed")
        pub = datetime(*t[:6], tzinfo=timezone.utc) if t else NOW
        summary = "" if src.get("gnews") else strip_html(e.get("summary", ""))[:600]
        items.append({"title": title.strip(), "link": link, "source": source,
                      "summary": summary, "published": pub.isoformat(),
                      "hint": src.get("rubrique"),
                      "image": None if src.get("gnews") else entry_image(e)})
    return items


# ── Notation ─────────────────────────────────────────────────
class Scorer:
    def __init__(self, cfg: dict):
        a, l, m = cfg["artistes"], cfg["lieux"], cfg["mots"]
        self.fav = compile_patterns(a["favoris"])
        self.oth = compile_patterns(a["autres"])
        self.ldn = compile_patterns(l["londres"])
        self.par = compile_patterns(l["paris"])
        self.etr = compile_patterns(l.get("etranger", []))
        self.expo = compile_patterns(m["expo"])
        self.mkt = compile_patterns(m["marche"])
        self.noise = compile_patterns(m["bruit"])
        self.tix = compile_patterns(m.get("billets", []))

    @staticmethod
    def place_score(found: list[str]) -> int:
        if not found:
            return 0
        return 3 if any(norm(f).strip() not in CITY_WORDS for f in found) else 1

    def score(self, it: dict) -> dict:
        title = norm(it["title"])
        text = norm(it["title"] + " " + it.get("summary", "") + " " + it.get("source", ""))
        fav, oth = hits(text, self.fav), hits(text, self.oth)
        ldn, par = hits(text, self.ldn), hits(text, self.par)
        expo, mkt = hits(text, self.expo), hits(text, self.mkt)
        s = 0
        s += 6 if fav else 0
        s += 2 if hits(title, self.fav) else 0          # artiste dans le titre
        s += 3 if oth and not fav else (1 if oth else 0)
        s += 3 if expo else 0
        s += max(self.place_score(ldn), self.place_score(par))
        s += 2 if mkt else 0
        s += 4 if hits(text, self.tix) else 0          # billetterie ouverte !
        s -= 6 if hits(text, self.noise) else 0
        s += 1 if it.get("hint") else 0                  # recherche ciblée

        sl, sp = self.place_score(ldn), self.place_score(par)
        etr = hits(text, self.etr)
        city = any(norm(f).strip() in CITY_WORDS for f in ldn + par)
        if it.get("hint") == "marche" or (mkt and not expo):
            rub = "marche"
        elif etr and not city:
            rub = "ailleurs"
        elif sl == 3 or sp == 3:                      # un musée est cité
            rub = "londres" if sl >= sp else "paris"
        elif etr:
            rub = "ailleurs"
        elif sl or sp:
            rub = "londres" if sl >= sp else "paris"
        else:
            rub = it.get("hint") or "ailleurs"
        tags = list(dict.fromkeys(f.replace("*", "").title() for f in fav + oth))
        tags = [t for t in tags if not t.lower().startswith(("impressionnis", "post", "fauvis", "symbolis", "pre"))][:3]
        return {"score": s, "rubrique": rub, "tags": tags}


# ── Doublons ─────────────────────────────────────────────────
def item_id(it: dict) -> str:
    return hashlib.sha1(it["link"].encode()).hexdigest()[:16]


STOP = {"exhibition", "exposition", "museum", "musee", "gallery", "with", "from",
        "dans", "pour", "avec", "this", "that", "their", "about", "show", "new"}


def tokens(title: str) -> set[str]:
    words = (re.sub(r"^(\d+)(m|bn|k|md|mds|millions?)$", r"\1", re.sub(r"'s$", "", w))
             for w in norm(title).split())
    words = (w[:-1] if len(w) > 4 and w.endswith("s") else w for w in words)
    return {w for w in words if (len(w) > 3 or w.isdigit()) and w not in STOP}


def same_story(a: str, b: str) -> bool:
    ta, tb = tokens(a), tokens(b)
    common = ta & tb
    if len(common) >= 4:
        return True
    return len(common) >= 3 and len(common) / min(len(ta), len(tb)) >= 0.5


# ── État ─────────────────────────────────────────────────────
def load_state() -> dict:
    if STATE.exists():
        d = json.loads(STATE.read_text() or "{}")
        d.setdefault("items", {})
        d.setdefault("oeuvres", [])
        return d
    return {"items": {}, "oeuvres": []}


def save_state(st: dict) -> None:
    cut = (NOW - timedelta(days=45)).isoformat()
    st["items"] = {k: v for k, v in st["items"].items() if v["first_seen"] >= cut}
    st["oeuvres"] = st["oeuvres"][-200:]
    STATE.parent.mkdir(exist_ok=True)
    STATE.write_text(json.dumps(st, ensure_ascii=False, indent=1, sort_keys=True))


# ── Collecte ─────────────────────────────────────────────────
def collect(cfg: dict, st: dict, from_file: str | None) -> None:
    scorer = Scorer(cfg)
    raw: list[dict] = []
    if from_file:
        raw = parse_feed(Path(from_file).read_bytes(), {"nom": "Fichier test"})
    else:
        for src in sources(cfg):
            try:
                got = fetch(src)
                raw += got
                log(f"  ok  {len(got):3d}  {src['nom']}  {src.get('q', '')}")
            except Exception as ex:
                log(f"  KO       {src['nom']}  {src.get('q', '')}  → {ex}")
            time.sleep(2)
    new = 0
    for it in raw:
        iid = item_id(it)
        if iid in st["items"]:
            continue
        it.update(scorer.score(it))
        it["first_seen"] = NOW.isoformat()
        it["sent"] = False
        st["items"][iid] = it
        new += 1
    log(f"{len(raw)} articles lus, {new} nouveaux.")


# ── Récap ────────────────────────────────────────────────────
def pick(cfg: dict, st: dict) -> tuple[list[dict], dict[str, list[dict]], list[dict]]:
    s = cfg["settings"]
    since = (NOW - timedelta(days=s["fenetre_jours"])).isoformat()
    bad = [b.lower() for b in s.get("sources_bloquees", [])]
    st["items"] = {k: v for k, v in st["items"].items()
                   if not any(b in v["source"].lower() for b in bad)}
    scorer = Scorer(cfg)  # on re-note avec les règles actuelles de config.toml
    pool = [dict(v, **scorer.score(v), id=k) for k, v in st["items"].items()
            if not v["sent"] and v["published"] >= since]
    pool.sort(key=lambda v: (v["score"], v["published"]), reverse=True)

    # regroupe les articles qui parlent de la même chose
    stories: list[dict] = []
    for it in pool:
        for s_ in stories:
            if any(same_story(t, it["title"]) for t in [s_["title"]] + [a["title"] for a in s_["also"]]):
                s_["also"].append(it)
                break
        else:
            stories.append(dict(it, also=[]))
    for s_ in stories:
        n = len({a["source"] for a in s_["also"]} - {s_["source"]})
        s_["n_sources"] = n
        s_["score"] += min(n, 3)  # sujet couvert par plusieurs médias = important
    stories = [x for x in stories if x["score"] >= s["min_score"]]
    stories.sort(key=lambda v: (v["score"], v["published"]), reverse=True)

    une = stories[: s["max_a_la_une"]]
    rest = stories[s["max_a_la_une"]:]
    by: dict[str, list[dict]] = {k: [] for k in SECTIONS}
    for x in rest:
        same_tag = sum(1 for y in by[x["rubrique"]] if x["tags"] and y["tags"][:1] == x["tags"][:1])
        if len(by[x["rubrique"]]) < s["max_par_rubrique"] and same_tag < 2:
            by[x["rubrique"]].append(x)
    return une, by, stories


def line(x: dict) -> str:
    """Version sans IA : un titre, sa source, pas de lien."""
    tags = f" · 🖌 {html.escape(', '.join(x['tags']))}" if x.get("tags") else ""
    return f"• {html.escape(x['title'])} <i>({html.escape(x['source'])}{tags})</i>"


def header() -> str:
    d = NOW.astimezone()
    return f"🎨 <b>Ta veille art · {d.day} {MOIS[d.month - 1]}</b>"


FEEDBACK_LINE = "<i>💬 Une remarque ? Réponds simplement à ce message.</i>"


def build_simple(une: list[dict], by: dict[str, list[dict]]) -> tuple[str, list[dict]]:
    """Récap sans IA (si Gemini n'est pas configuré ou ne répond pas)."""
    parts, shown = [header()], list(une)
    if une:
        parts.append("⭐ <b>À ne pas manquer</b>\n" + "\n".join(line(x) for x in une))
    for k, label in SECTIONS.items():
        if by[k]:
            parts.append(label + "\n" + "\n".join(line(x) for x in by[k][:3]))
            shown += by[k][:3]
    if not shown:
        parts.append("Semaine calme : rien de marquant sur tes artistes et tes musées. 🌿")
    parts.append(FEEDBACK_LINE)
    return fit("\n\n".join(parts)), shown


def fit(msg: str, limit: int = 4000) -> str:
    """Garantit un seul message Telegram : on retire des lignes par la fin des rubriques."""
    while len(msg) > limit:
        blocks = msg.split("\n\n")
        # bloc le plus long hors en-tête et pied de page
        i = max(range(1, len(blocks) - 1), key=lambda j: len(blocks[j]))
        lines = blocks[i].split("\n")
        blocks[i] = "\n".join(lines[:-1]) if len(lines) > 2 else ""
        msg = "\n\n".join(b for b in blocks if b)
    return msg


# ── Gemini (gratuit, optionnel) : résumés + vérification par recherche Google ──
# Google retire régulièrement d'anciens modèles : on essaie dans l'ordre.
# Le modèle complet écrit mieux mais est parfois lent ou surchargé : « lite » en secours.
GEMINI_MODELS = [m for m in (os.environ.get("GEMINI_MODEL"), "gemini-3.8-flash",
                             "gemini-flash-lite-latest", "gemini-flash-latest") if m]


SEARCH_OK = True  # passe à False si le quota gratuit refuse la recherche Google


def gemini(prompt: str, search: bool = True, budget: int = 600) -> str | None:
    """Appelle Gemini en s'arrêtant au bout de `budget` secondes au total."""
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        return None
    global SEARCH_OK
    deadline = time.monotonic() + budget
    for model in dict.fromkeys(GEMINI_MODELS):
        for use_search in ([True, False] if search and SEARCH_OK else [False]):
            gen = {"temperature": 0.3}
            if "gemini-3" in model:
                gen["thinkingConfig"] = {"thinkingLevel": "low"}  # réponse plus rapide
            body = {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": gen}
            if use_search:
                body["tools"] = [{"google_search": {}}]
            r = None
            for attempt in range(2):
                left = deadline - time.monotonic()
                if left < 20:
                    log("Gemini : temps écoulé, on passe à la version simple.")
                    return None
                t0 = time.monotonic()
                try:
                    r = requests.post(
                        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                        params={"key": key}, json=body, timeout=min(170, left))
                except requests.RequestException as ex:
                    log(f"Gemini {model} : {ex}")
                    break
                log(f"Gemini {model} (recherche={use_search}) : {r.status_code} en {time.monotonic() - t0:.0f} s")
                if r.status_code == 400 and "thinking" in r.text.lower():
                    body["generationConfig"].pop("thinkingConfig", None)
                    continue
                if r.status_code == 429 and use_search:
                    SEARCH_OK = False  # pas de recherche dans le quota gratuit : on s'en passe
                    break
                if r.status_code in (429, 500, 503) and attempt == 0:
                    time.sleep(20)
                    continue
                break
            if r is None:
                continue
            if r.status_code == 404:
                log(f"Gemini : modèle {model} indisponible, on essaie le suivant.")
                break
            if r.status_code in (401, 402, 403):
                log(f"Gemini : clé refusée ({r.status_code}) {r.text[:200]}")
                return None
            if r.ok:
                try:
                    parts = r.json()["candidates"][0]["content"]["parts"]
                    return "".join(p.get("text", "") for p in parts).strip()
                except (KeyError, IndexError) as ex:
                    log(f"Gemini {model} : réponse vide ({ex})")
            else:
                log(f"Gemini {model} (recherche={use_search}) : {r.status_code} {r.text[:200]}")
    return None


def parse_json(txt: str | None) -> dict | None:
    if not txt:
        return None
    a, b = txt.find("{"), txt.rfind("}")
    if a < 0 or b < a:
        return None
    try:
        return json.loads(txt[a:b + 1])
    except json.JSONDecodeError as ex:
        log(f"JSON Gemini illisible : {ex}")
        return None


DIGEST_PROMPT = """Nous sommes le {today}. Tu écris une lettre hebdomadaire d'actualité artistique pour une lectrice
passionnée d'impressionnisme et de post-impressionnisme (Monet, Van Gogh,
Manet, Gauguin, Degas, Cézanne…), vit à Londres et sa famille vit à Paris.
Elle lit ça sur son téléphone le dimanche matin : ça doit être fluide, concret, agréable.
Elle ne cliquera sur aucun lien : c'est ton résumé qui doit lui apprendre l'essentiel.

Voici les articles de la semaine (numéro, rubrique, titre, média, extrait,
et titres d'autres médias sur le même sujet) :

{articles}

Ta mission :
1. Choisis les sujets les plus intéressants pour elle. Un sujet n'apparaît qu'une fois.
   Écarte les critiques d'opinion sans information, le hors-sujet, la promo.
2. Si tu as accès à la recherche Google, utilise-la pour comprendre et vérifier chaque sujet :
   de quelle exposition il s'agit, où, jusqu'à quand, quelle œuvre, quel collectionneur
   ou propriétaire, quel prix. N'écris QUE des faits que tu as vérifiés. Si un détail
   est incertain, ne le mentionne pas.
3. Rédige en français, phrases courtes et vivantes, sans jargon, sans liens, sans markdown.

N'indique une année que si elle figure dans l'article ; sinon, donne seulement le jour et le mois.

Réponds UNIQUEMENT avec ce JSON :
{{
  "une": [{{"id": 0, "titre": "6 à 9 mots", "points": ["fait concret (≤ 22 mots)", "…"]}}],
  "ventes": [{{"id": 0, "prix": "ex. 180 M$", "artiste": "…", "oeuvre": "titre (année)",
              "maison": "ex. Sotheby's New York", "provenance": "à qui elle appartenait (collection, musée, famille…)",
              "contexte": "ce qui rend la vente notable (≤ 25 mots)"}}],
  "londres": [{{"id": 0, "titre": "…", "resume": "une phrase (≤ 30 mots)"}}],
  "paris": [{{"id": 0, "titre": "…", "resume": "…"}}],
  "ailleurs": [{{"id": 0, "titre": "…", "resume": "…"}}],
  "agenda": ["date ou échéance utile : billetterie qui ouvre, vernissage, dernière semaine d'une expo (≤ 18 mots)"]
}}
Chaque objet DOIT contenir "id" : le numéro de l'article entre crochets.
"ventes" est OBLIGATOIRE dès qu'un article (marche) cite un prix ou une vente aux enchères :
c'est une rubrique qu'elle adore. Idem pour "londres" s'il y a
une exposition à Londres.
Quantités : "une" 1 à 2 sujets avec 2 à 3 points chacun ; "londres" et "paris" 0 à 3 ;
"ailleurs" 0 à 2 ; "ventes" 0 à 3 (uniquement des adjudications ou estimations chiffrées,
du plus gros au plus petit) ; "agenda" 0 à 3. Une liste peut être vide.
"""


VENTES_PROMPT = """Nous sommes le {today}. Voici des articles sur le marché de l'art
(numéro, titre, média, extrait, autres titres sur le même sujet) :

{articles}

Liste les ventes aux enchères (adjudications, ou estimations si la vente n'a pas encore eu lieu)
dont un prix est cité, de la plus chère à la moins chère, 3 au maximum, une seule fois chacune.
Écris en français, sans liens ni markdown. N'invente aucun fait : laisse vide ("") tout champ
inconnu, n'écris jamais de formule vague comme « montant record » ou « toile majeure ».
Réponds UNIQUEMENT avec ce JSON :
{{"ventes": [{{"id": 0, "prix": "ex. 190 M$", "artiste": "…", "oeuvre": "titre (année)",
  "maison": "ex. Sotheby's New York", "provenance": "à qui elle appartenait, si connu",
  "contexte": "ce qui rend la vente notable (≤ 25 mots)"}}]}}
"""


def today_fr() -> str:
    d = NOW.astimezone()
    return f"{d.day} {MOIS[d.month - 1]} {d.year}"


def candidates_text(stories: list[dict]) -> str:
    out = []
    for i, x in enumerate(stories):
        others = " | ".join(dict.fromkeys(a["title"] for a in x["also"]))[:300]
        out.append(f"[{i}] ({x['rubrique']}) {x['title']} — {x['source']}"
                   + (f"\n    extrait : {x['summary'][:280]}" if x.get("summary") else "")
                   + (f"\n    autres titres : {others}" if others else ""))
    return "\n".join(out)


def esc(s) -> str:
    return html.escape(str(s or "").strip())


def render_ai(d: dict, stories: list[dict]) -> tuple[str, list[dict], str | None]:
    """Transforme la réponse de Gemini en un message Telegram. Renvoie aussi l'image
    de la plus grosse vente, si un média en fournit une."""
    used: list[dict] = []

    def idx(e) -> int:
        m = re.search(r"\d+", str((e or {}).get("id", "")) if isinstance(e, dict) else "")
        return int(m.group()) if m else -1

    def guess(e) -> int:
        """Si Gemini oublie le numéro, on retrouve l'article le plus proche par les mots."""
        words = tokens(" ".join(str(v) for v in (e or {}).values() if isinstance(v, str)))
        best = max(range(len(stories)), key=lambda j: len(words & (tokens(stories[j]["title"])
                   | {w for a in stories[j]["also"] for w in tokens(a["title"])})), default=-1)
        return best

    def pos(e) -> int:
        i = idx(e)
        return i if 0 <= i < len(stories) else guess(e)

    def take(e):
        try:
            x = stories[pos(e)] if pos(e) >= 0 else None
            if x is None:
                return
            if x not in used:
                used.append(x)
        except (TypeError, ValueError, IndexError):
            pass

    parts = [header()]
    une = d.get("une") or []
    if une:
        blk = ["⭐ <b>À ne pas manquer</b>"]
        for e in une[:2]:
            take(e)
            blk.append(f"\n<b>{esc(e.get('titre'))}</b>")
            blk += [f"• {esc(p)}" for p in (e.get("points") or [])[:3]]
        parts.append("\n".join(blk).replace("</b>\n\n<b>", "</b>\n<b>"))
    for k in ("londres", "paris", "ailleurs"):
        items = (d.get(k) or [])[: 2 if k == "ailleurs" else 3]
        if items:
            for e in items:
                take(e)
            parts.append(SECTIONS[k] + "\n" + "\n".join(
                (f"• <b>{esc(e.get('titre'))}</b> — {esc(e.get('resume'))}" if e.get("titre")
                 else f"• {esc(e.get('resume'))}") for e in items if e.get("titre") or e.get("resume")))
    agenda = [a for a in (d.get("agenda") or [])[:3] if str(a).strip()]
    if agenda:
        parts.append("📅 <b>À noter</b>\n" + "\n".join(f"• {esc(a)}" for a in agenda))
    ventes = [e for e in (d.get("ventes") or []) if isinstance(e, dict)
              and re.search(r"\d", str(e.get("prix", "")))][:3]  # pas de prix chiffré : on écarte
    vague = ("majeur", "record", "vente aux encheres", "marche de l'art", "inconnu",
             "non precise", "historique", "chef-d'oeuvre", "toile")
    for e in ventes:  # on efface les formules creuses plutôt que de les afficher
        for f in ("oeuvre", "maison", "provenance"):
            if any(w in norm(str(e.get(f, ""))) for w in vague) and len(norm(str(e.get(f, ""))).split()) <= 4:
                e[f] = ""
    image = None
    if ventes:
        blk = ["🔨 <b>Les ventes de la semaine</b>"]
        for e in ventes:
            take(e)
            l1 = f"<b>{esc(e.get('prix'))}</b> · {esc(e.get('artiste'))}" + (
                f", <i>{esc(e.get('oeuvre'))}</i>" if e.get("oeuvre") else "")
            l2 = " · ".join(x for x in (esc(e.get("maison")),
                                        f"provenance : {esc(e.get('provenance'))}" if e.get("provenance") else "") if x)
            blk.append("\n".join(x for x in (l1, l2, esc(e.get("contexte"))) if x))
        parts.append("\n\n".join(blk).replace("</b>\n\n<b>", "</b>\n<b>", 1))
        try:
            top = stories[pos(ventes[0])]
            image = next((y.get("image") for y in [top] + top["also"] if y.get("image")), None)
        except (TypeError, ValueError, IndexError):
            pass
    if len(parts) == 1:
        parts.append("Semaine calme : rien de marquant sur tes artistes et tes musées. 🌿")
    parts.append(FEEDBACK_LINE)
    # Gemini a vu tous les candidats : on les marque comme traités pour ne pas les resservir.
    if len(parts) > 2:
        used = list(stories)
    return fit("\n\n".join(parts)), used, image


def build_digest(cfg: dict, st: dict) -> tuple[str, list[dict], str | None]:
    une, by, stories = pick(cfg, st)
    # Chaque rubrique a ses candidats (sinon les ventes, moins bien notées, n'arrivent jamais)
    n = cfg["settings"].get("max_candidats", 25)
    pool: list[dict] = []
    for x in une + [y for k in SECTIONS for y in by[k]] + stories:
        if x not in pool and len(pool) < n:
            pool.append(x)
    if pool and os.environ.get("GEMINI_API_KEY"):
        raw = gemini(DIGEST_PROMPT.format(today=today_fr(), articles=candidates_text(pool)))
        d = parse_json(raw)
        marche = [x for x in pool if x["rubrique"] == "marche"]
        if d is not None and not d.get("ventes") and marche:
            # 2e appel, court, dédié aux ventes (la rubrique préférée)
            v = parse_json(gemini(VENTES_PROMPT.format(today=today_fr(),
                                                       articles=candidates_text(marche)), budget=180))
            if v and v.get("ventes"):
                for e in v["ventes"]:  # renuméroter vers la liste complète
                    m = re.search(r"\d+", str(e.get("id", "")))
                    if m and int(m.group()) < len(marche):
                        e["id"] = pool.index(marche[int(m.group())])
                    else:
                        e.pop("id", None)
                d["ventes"] = v["ventes"]
        if not d:
            log(f"Réponse Gemini inexploitable : {(raw or '')[:600]!r}")
        if d:
            msg, used, image = render_ai(d, pool)
            if used:
                return msg, used, image
            log(f"Aucun article reconnu dans la réponse Gemini : {json.dumps(d, ensure_ascii=False)[:600]}")
        log("Gemini indisponible : récap simple.")
    msg, shown = build_simple(une, by)
    return msg, shown, None


# ── Œuvre de la semaine (Art Institute of Chicago, API ouverte, sans clé) ──
AIC = "https://api.artic.edu/api/v1"
OEUVRE_ARTISTES = ["Claude Monet", "Vincent van Gogh", "Edouard Manet", "Paul Gauguin",
                   "Edgar Degas", "Paul Cezanne", "Pierre-Auguste Renoir", "Camille Pissarro",
                   "Berthe Morisot", "Mary Cassatt", "Gustave Caillebotte", "Georges Seurat",
                   "Henri de Toulouse-Lautrec", "Alfred Sisley"]


def oeuvre(st: dict) -> dict | None:
    for artist in random.sample(OEUVRE_ARTISTES, 4):
        r = requests.get(f"{AIC}/artworks/search", headers=UA, timeout=25, params={
            "q": artist, "limit": 60,
            "query[term][is_public_domain]": "true",
            "fields": "id,title,artist_title,artist_display,date_display,medium_display,image_id,"
                      "artwork_type_title,description,short_description,place_of_origin"})
        r.raise_for_status()
        last = norm(artist.split()[-1]).strip()
        ok = [o for o in r.json().get("data", [])
              if o.get("image_id") and o["id"] not in st["oeuvres"]
              and last in norm(o.get("artist_title") or "")
              and o.get("artwork_type_title") in ("Painting", "Drawing and Watercolor")]
        documented = [o for o in ok if o.get("description") or o.get("short_description")]
        if documented or ok:
            o = random.choice(documented or ok)
            st["oeuvres"].append(o["id"])
            o["image"] = f"https://www.artic.edu/iiif/2/{o['image_id']}/full/843,/0/default.jpg"
            o["url"] = f"https://www.artic.edu/artworks/{o['id']}"
            return o
        log(f"Œuvre : rien de convenable pour {artist}")
    return None


OEUVRE_PROMPT = """Présente en français cette œuvre à une passionnée d'impressionnisme, comme le ferait
un bon guide de musée, en 3 ou 4 phrases (85 mots maximum). Ton naturel et précis :
pas de formule d'accueil, ne t'adresse pas à la lectrice, commence directement par l'œuvre.
Dis :
ce qu'elle représente, ce qu'il faut y regarder, et une anecdote ou un élément de contexte
sur l'artiste à ce moment-là. Base-toi sur la notice du musée et vérifie avec la recherche
Google ; n'invente rien. Texte brut, sans titre, sans markdown, sans lien.

Œuvre : {title} ({date}), {artist}. Technique : {medium}.
Notice du musée : {notice}
"""


def oeuvre_caption(o: dict) -> str:
    notice = strip_html(o.get("description") or o.get("short_description") or "")
    comment = gemini(OEUVRE_PROMPT.format(
        title=o.get("title"), date=o.get("date_display"), medium=o.get("medium_display"),
        artist=(o.get("artist_display") or "").split("\n")[0], notice=notice[:2500] or "(aucune)"),
        budget=120)
    if not comment:  # sans IA : la notice du musée, en anglais, raccourcie
        comment = notice[:420].rsplit(" ", 1)[0] + "…" if len(notice) > 420 else notice
    head = (f"🖼 <b>L'œuvre de la semaine</b>\n<b>{esc(o.get('title'))}</b> ({esc(o.get('date_display'))})\n"
            f"{esc((o.get('artist_display') or '').splitlines()[0] if o.get('artist_display') else '')}")
    foot = f"<i>Art Institute of Chicago</i> · <a href=\"{esc(o['url'])}\">voir en grand</a>"
    room = 1024 - len(head) - len(foot) - 8
    comment = comment if len(comment) <= room else comment[:room].rsplit(" ", 1)[0] + "…"
    body = f"\n\n{esc(comment)}" if comment else ""
    return f"{head}{body}\n\n{foot}"


# ── Telegram ─────────────────────────────────────────────────
class Telegram:
    def __init__(self, dry: bool):
        self.dry = dry
        self.token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
        self.chats = [c.strip() for c in os.environ.get("TELEGRAM_CHAT_ID", "").split(",") if c.strip()]
        if not dry and (not self.token or not self.chats):
            sys.exit("TELEGRAM_BOT_TOKEN et TELEGRAM_CHAT_ID sont requis (ou --dry-run).")

    def _call(self, method: str, files=None, **data):
        for chat in self.chats:
            r = requests.post(f"https://api.telegram.org/bot{self.token}/{method}",
                              data=dict(data, chat_id=chat), files=files, timeout=60)
            if not r.ok:
                raise RuntimeError(f"Telegram {method}: {r.status_code} {r.text[:300]}")

    def text(self, msg: str, image: str | None = None):
        if self.dry:
            print((f"[aperçu image] {image}\n" if image else "") + msg + "\n" + "─" * 40)
            return
        if image:
            try:
                self._call("sendMessage", text=msg, parse_mode="HTML", link_preview_options=json.dumps(
                    {"url": image, "prefer_large_media": True, "show_above_text": False}))
                return
            except Exception as ex:
                log(f"Aperçu image refusé ({ex}), envoi sans image.")
        self._call("sendMessage", text=msg, parse_mode="HTML",
                   link_preview_options=json.dumps({"is_disabled": True}))

    def feedback(self, st: dict) -> None:
        """Récupère les messages envoyés au bot (vos retours) dans state/feedback.json."""
        if self.dry or not self.token:
            return
        try:
            r = requests.get(f"https://api.telegram.org/bot{self.token}/getUpdates",
                             params={"offset": st.get("update_offset", 0), "timeout": 0}, timeout=30)
            r.raise_for_status()
        except Exception as ex:
            log(f"Retours indisponibles : {ex}")
            return
        path = ROOT / "state" / "feedback.json"
        fb = json.loads(path.read_text()) if path.exists() else []
        thanks = set()
        for u in r.json().get("result", []):
            st["update_offset"] = u["update_id"] + 1
            m = u.get("message") or {}
            chat = str((m.get("chat") or {}).get("id", ""))
            txt = (m.get("text") or "").strip()
            if chat in self.chats and txt and not txt.startswith("/start"):
                fb.append({"date": datetime.fromtimestamp(m["date"], timezone.utc).isoformat(),
                           "de": (m.get("from") or {}).get("first_name", ""), "texte": txt})
                thanks.add(chat)
        path.write_text(json.dumps(fb, ensure_ascii=False, indent=1))
        for chat in thanks:
            requests.post(f"https://api.telegram.org/bot{self.token}/sendMessage", timeout=30,
                          data={"chat_id": chat, "text": "Merci, c'est noté ! 🙏 J'en tiens compte pour les prochaines lettres."})

    def photo(self, url: str, caption: str):
        if self.dry:
            print(f"[photo] {url}\n{caption}\n" + "─" * 40)
            return
        # L'image ne peut pas toujours être récupérée : dans ce cas on envoie
        # le texte avec le lien vers l'œuvre.
        try:
            self._call("sendPhoto", photo=url, caption=caption[:1024], parse_mode="HTML")
        except Exception as ex:
            log(f"Image indisponible ({ex}), envoi du texte seul.")
            self._call("sendMessage", text=caption, parse_mode="HTML")


# ── Main ─────────────────────────────────────────────────────
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["collect", "digest", "check"])
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-state", action="store_true")
    ap.add_argument("--from-file")
    ap.add_argument("--send-at", help="HH:MM heure de Londres : prépare la lettre puis attend cette heure")
    ap.add_argument("--skip-if-sent", action="store_true",
                    help="n'envoie rien si la lettre de la semaine est déjà partie (filet de sécurité)")
    args = ap.parse_args()

    cfg = tomllib.loads(CONFIG.read_text())
    st = load_state()

    if args.mode == "check":
        ok = 0
        for src in sources(cfg):
            try:
                n = len(fetch(src))
                ok += n > 0
                print(f"{'ok' if n else 'VIDE':4s} {n:3d}  {src['nom']}  {src.get('q', '')}")
            except Exception as ex:
                print(f"KO        {src['nom']}  {src.get('q', '')}  → {ex}")
        print(f"\n{ok}/{len(sources(cfg))} sources fonctionnent.")
        return 0

    if args.mode == "collect":
        collect(cfg, st, args.from_file)
        Telegram(dry=not os.environ.get("TELEGRAM_BOT_TOKEN")).feedback(st)

    if args.mode == "digest":
        last = st.get("last_digest")
        if args.skip_if_sent and last and NOW - datetime.fromisoformat(last) < timedelta(days=5):
            log(f"Lettre déjà envoyée le {last} : rien à faire.")
            return 0
        tg = Telegram(args.dry_run)
        tg.feedback(st)
        collect(cfg, st, args.from_file)  # dernière collecte juste avant l'envoi
        # On prépare tout (lettre + œuvre) avant l'heure d'envoi…
        msg, shown, image = build_digest(cfg, st)
        art = None
        if cfg["settings"].get("oeuvre_de_la_semaine") and not args.from_file:
            try:
                o = oeuvre(st)
                if o:
                    art = (o["image"], oeuvre_caption(o))
            except Exception as ex:
                log(f"Œuvre de la semaine indisponible : {ex}")
        # … puis on attend l'heure pile (au plus 40 min ; en retard, on envoie tout de suite).
        if args.send_at and not args.dry_run:
            london = datetime.now(ZoneInfo("Europe/London"))
            hh, mm = map(int, args.send_at.split(":"))
            wait = (london.replace(hour=hh, minute=mm, second=0, microsecond=0) - london).total_seconds()
            if 0 < wait <= 40 * 60:
                log(f"Lettre prête, envoi à {args.send_at} (dans {wait / 60:.0f} min).")
                time.sleep(wait)
        tg.text(msg, image)
        if art:
            try:
                tg.photo(*art)
            except Exception as ex:
                log(f"Œuvre de la semaine non envoyée : {ex}")
        for x in shown:
            st["items"][x["id"]]["sent"] = True
            for a in x["also"]:
                st["items"][a["id"]]["sent"] = True
        if not args.dry_run and args.send_at:  # les tests manuels ne comptent pas
            st["last_digest"] = datetime.now(timezone.utc).isoformat()

    if not args.no_state:
        save_state(st)
    return 0


if __name__ == "__main__":
    sys.exit(main())
