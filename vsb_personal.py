#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
VSB personal - generador de picks de valor con The Odds API
============================================================

Qué hace:
  1. Descarga las cuotas de tus ligas (solo las que tienen partidos en las próximas horas).
  2. Usa Pinnacle como referencia: le quita el margen y obtiene la probabilidad "justa".
  3. Compara contra otras casas (William Hill, Unibet, Betfair, Sky Bet...) y detecta valor.
  4. Para CADA línea calcula la cuota mínima que debe pagar bet365 para que haya valor
     (bet365 no está en The Odds API para Europa, así que esa cuota la compruebas tú).
  5. Genera docs/index.html (la página con tu bank, stakes y registro) y docs/picks.json.

Uso:
  python vsb_personal.py                       # ejecución normal (consume créditos)
  python vsb_personal.py --leagues soccer_epl  # prueba barata con una sola liga
  python vsb_personal.py --demo                # datos FICTICIOS, no gasta créditos

La API key va en la variable API_KEY (sección CONFIGURACIÓN, justo debajo) o en la
variable de entorno ODDS_API_KEY (que es lo que usa GitHub Actions).

Esto NO garantiza beneficios: detecta diferencias de precio respecto a Pinnacle.
"""

import argparse
import difflib
import json
import math
import os
import random
import re
import sys
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from zoneinfo import ZoneInfo

# =============================================================================
# CONFIGURACIÓN  (lo único que normalmente tienes que tocar)
# =============================================================================

# >>> PEGA AQUÍ TU API KEY de The Odds API, entre las comillas <<<
API_KEY = "f48e01b4949cc5966b20c2e0d4c6d3d7"

# Ligas a escanear: clave de The Odds API -> nombre que se muestra.
# Las copas UEFA solo devuelven datos cuando hay jornada; el script las salta si no hay partidos.
LEAGUES = {
    "soccer_spain_la_liga": "LaLiga",
    "soccer_epl": "Premier League",
    "soccer_germany_bundesliga": "Bundesliga",
    "soccer_italy_serie_a": "Serie A",
    "soccer_france_ligue_one": "Ligue 1",
    "soccer_uefa_champs_league": "Champions League",
    "soccer_uefa_europa_league": "Europa League",
    "soccer_uefa_europa_conference_league": "Conference League",
}

# Casa de referencia (precio "justo").
SHARP_BOOK = "pinnacle"

# Casas con las que comparar (claves de The Odds API). Con Pinnacle suman 10:
# la documentación indica que hasta 10 casas cuentan como 1 región de coste.
COMPARE_BOOKS = [
    "williamhill",
    "unibet_uk",
    "betfair_sb_uk",
    "skybet",
    "paddypower",
    "ladbrokes_uk",
    "coral",
    "betvictor",
    "betway",
]

MARKETS = "h2h,spreads,totals"   # 1X2, hándicap, totales
HOURS_AHEAD = 30                 # solo partidos que empiecen en las próximas N horas

# Filtros de picks
MIN_EV = 0.03            # EV mínimo (3%) para marcar una línea como pick
MAX_EV = 0.20            # por encima de esto suele ser una cuota errónea o desfasada: se descarta
ODDS_RANGE = (1.50, 2.60)  # rango de cuota justa que se considera
MAX_PICKS_PER_MATCH = 2  # máximo de picks por partido (evita apuestas muy correlacionadas)
MAX_ODDS_AGE_MIN = 240   # ignora precios de casas cuya última actualización sea más antigua (minutos)
FAIR_METHOD = "power"    # "power" (recomendado) o "multiplicative" para quitar el margen

# Protección de créditos: el script se detiene si quedan menos que esto
MIN_CREDITS_LEFT = 25

# Valores iniciales de la página (luego los cambias en la propia página y se guardan en tu navegador)
DEFAULT_BANKROLL = 1000.0      # tu bank inicial
DEFAULT_KELLY_PCT = 25.0       # % de Kelly (25 = cuarto de Kelly, como usa VSB)
DEFAULT_MAX_STAKE_PCT = 2.0    # tope por pick, en % del bank
DEFAULT_MAX_DAY_PCT = 10.0     # tope de riesgo total del día, en % del bank
CURRENCY = "€"
TIMEZONE = "Europe/Madrid"

# --- Cuotas reales de bet365 vía OddsPapi (opcional) -------------------------
# >>> PEGA AQUÍ TU API KEY de OddsPapi, entre las comillas (o usa la variable de entorno ODDSPAPI_KEY) <<<
ODDSPAPI_KEY = "377f709e-f51b-459b-96d8-27047294d9f3"
USE_BET365 = True                 # False = ignora OddsPapi y compara solo con las otras casas
ODDSPAPI_MONTHLY_LIMIT = 240      # tope de peticiones al mes (el plan gratuito da 250)
# Número de torneo de cada liga en OddsPapi (comprobados con probar_oddspapi.py)
ODDSPAPI_TOURNAMENTS = {
    "soccer_spain_la_liga": 8,
    "soccer_epl": 17,
    "soccer_germany_bundesliga": 35,
    "soccer_italy_serie_a": 23,
    "soccer_france_ligue_one": 34,
    "soccer_uefa_champs_league": 7,
    "soccer_uefa_europa_league": 679,
    "soccer_uefa_europa_conference_league": 34480,
}
MATCH_MINUTES = 30                # diferencia máxima de hora de inicio al emparejar partidos entre APIs
NAME_MATCH_MIN = 0.85             # parecido mínimo (0-1) entre nombres de equipo para emparejar

# =============================================================================
# FIN DE LA CONFIGURACIÓN
# =============================================================================

BASE = "https://api.the-odds-api.com/v4"
TZ = ZoneInfo(TIMEZONE)
WEEKDAYS = ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"]


class ApiError(Exception):
    pass


# -----------------------------------------------------------------------------
# API
# -----------------------------------------------------------------------------
def api_get(path, key, params=None, retries=2):
    """GET a la API. La clave va en una cabecera, así nunca aparece en URLs ni en errores."""
    url = BASE + path
    for attempt in range(retries + 1):
        try:
            r = requests.get(url, params=params or {}, headers={"x-api-key": key}, timeout=30)
        except requests.RequestException as e:
            if attempt == retries:
                raise ApiError("Error de red (%s)" % e.__class__.__name__)
            time.sleep(2)
            continue
        if r.status_code == 429 and attempt < retries:
            time.sleep(2 * (attempt + 1))
            continue
        if r.status_code != 200:
            try:
                detail = r.json().get("message", "")
            except Exception:
                detail = r.text[:200]
            raise ApiError("HTTP %s en %s: %s" % (r.status_code, path, detail))
        return r
    raise ApiError("Reintentos agotados")


def to_int(value):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def iso_utc(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch_all(key, leagues):
    """Devuelve ({liga: [eventos]}, info_creditos)."""
    now = datetime.now(timezone.utc)
    t_from, t_to = now, now + timedelta(hours=HOURS_AHEAD)

    r = api_get("/sports/", key)  # gratis
    active = {s["key"] for s in r.json() if s.get("active")}
    remaining = to_int(r.headers.get("x-requests-remaining"))
    print("Créditos disponibles: %s" % (remaining if remaining is not None else "desconocido"))

    books = ",".join([SHARP_BOOK] + COMPARE_BOOKS)
    n_markets = len(MARKETS.split(","))
    est_cost = n_markets * max(1, math.ceil((1 + len(COMPARE_BOOKS)) / 10))

    results, used = {}, 0
    for lk, lname in leagues.items():
        if lk not in active:
            print("  - %-22s fuera de temporada, se salta" % lname)
            continue

        # Comprobación gratuita: ¿hay partidos en la ventana?
        try:
            evs = api_get(
                "/sports/%s/events" % lk, key,
                {"commenceTimeFrom": iso_utc(t_from), "commenceTimeTo": iso_utc(t_to), "dateFormat": "iso"},
            ).json()
            if not evs:
                print("  - %-22s sin partidos en las próximas %dh, se salta" % (lname, HOURS_AHEAD))
                continue
        except ApiError as e:
            print("  ! %s: no pude comprobar partidos (%s); pruebo directamente" % (lname, e))

        if remaining is not None and remaining - est_cost < MIN_CREDITS_LEFT:
            print("  ! Créditos bajos (%s). Me detengo para no agotar el plan." % remaining)
            break

        params = {
            "bookmakers": books,
            "markets": MARKETS,
            "oddsFormat": "decimal",
            "dateFormat": "iso",
            "commenceTimeFrom": iso_utc(t_from),
            "commenceTimeTo": iso_utc(t_to),
        }
        try:
            r = api_get("/sports/%s/odds" % lk, key, params)
        except ApiError as e:
            print("  ! %s: %s" % (lname, e))
            continue

        remaining = to_int(r.headers.get("x-requests-remaining"))
        last = to_int(r.headers.get("x-requests-last")) or 0
        used += last
        data = r.json()
        results[lk] = data
        print("  - %-22s %2d partidos | coste %s créditos | quedan %s" % (lname, len(data), last, remaining))

    return results, {"used_this_run": used, "remaining": remaining}


# -----------------------------------------------------------------------------
# Matemáticas
# -----------------------------------------------------------------------------
def devig(odds, method=FAIR_METHOD):
    """Quita el margen a una lista de cuotas de un mismo mercado. Devuelve probabilidades que suman 1."""
    probs = [1.0 / o for o in odds]
    total = sum(probs)
    if total <= 1.0 or method == "multiplicative":
        return [p / total for p in probs]
    # Método de la potencia: busca k tal que sum(p^k) = 1 (corrige el sesgo favorito/longshot)
    lo, hi = 1.0, 25.0
    for _ in range(100):
        mid = (lo + hi) / 2
        if sum(p ** mid for p in probs) > 1.0:
            lo = mid
        else:
            hi = mid
    k = (lo + hi) / 2
    return [p ** k for p in probs]


def pt_key(point):
    return None if point is None else round(float(point), 2)


def outcome_map(market_key, outcomes):
    """{(nombre, línea): cuota} de un mercado."""
    out = {}
    for o in outcomes:
        price = o.get("price")
        if not price or price <= 1.0:
            continue
        out[(o.get("name"), pt_key(o.get("point")))] = float(price)
    return out


def fair_probs(market_key, outcomes, home, away):
    """{(nombre, línea): (prob_justa, cuota_pinnacle)} agrupando por mercado y línea."""
    om = outcome_map(market_key, outcomes)
    fair = {}
    if market_key == "h2h":
        keys = [(home, None), (away, None), ("Draw", None)]
        if all(k in om for k in keys):
            ps = devig([om[k] for k in keys])
            for k, p in zip(keys, ps):
                fair[k] = (p, om[k])
    elif market_key == "totals":
        for (name, pt), price in om.items():
            if name == "Over" and ("Under", pt) in om:
                ps = devig([price, om[("Under", pt)]])
                fair[("Over", pt)] = (ps[0], price)
                fair[("Under", pt)] = (ps[1], om[("Under", pt)])
    elif market_key == "spreads":
        for (name, pt), price in om.items():
            if name == home and pt is not None:
                opp = (away, round(-pt, 2))
                if opp in om:
                    ps = devig([price, om[opp]])
                    fair[(home, pt)] = (ps[0], price)
                    fair[opp] = (ps[1], om[opp])
    return fair


def parse_dt(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def label_market(mk):
    return {"h2h": "1X2", "totals": "Totales", "spreads": "Hándicap"}.get(mk, mk)


def label_selection(mk, name, pt, home, away):
    if mk == "h2h":
        if name == home:
            return "Gana %s" % home
        if name == away:
            return "Gana %s" % away
        return "Empate"
    if mk == "totals":
        return "%s %g" % (name, pt)
    return "%s %+g" % (name, pt)


def kickoff_label(dt_utc):
    local = dt_utc.astimezone(TZ)
    return "%s %02d/%02d %02d:%02d" % (WEEKDAYS[local.weekday()], local.day, local.month, local.hour, local.minute)


# -----------------------------------------------------------------------------
# Análisis de eventos
# -----------------------------------------------------------------------------
def analyze_event(ev, league_key, league_name, now_utc, stats):
    """Devuelve una lista de líneas (dict) para un partido."""
    home, away = ev["home_team"], ev["away_team"]
    kick = parse_dt(ev["commence_time"])
    stats["events"] += 1

    books = {}
    for b in ev.get("bookmakers", []):
        upd = b.get("last_update")
        age_ok = True
        if upd:
            age = (now_utc - parse_dt(upd)).total_seconds() / 60.0
            age_ok = age <= MAX_ODDS_AGE_MIN
        if age_ok:
            books[b["key"]] = b
        else:
            stats["stale_books"] += 1

    sharp = books.get(SHARP_BOOK)
    if not sharp:
        stats["no_sharp"] += 1
        return []
    stats["with_sharp"] += 1

    # Precio justo por (mercado, nombre, línea)
    fair = {}
    for m in sharp.get("markets", []):
        mk = m.get("key")
        stats["sharp_markets"][mk] = stats["sharp_markets"].get(mk, 0) + 1
        for (name, pt), val in fair_probs(mk, m.get("outcomes", []), home, away).items():
            fair[(mk, name, pt)] = val
            if pt is not None and mk in ("spreads", "totals"):
                frac = abs(pt * 4) % 2
                if abs(frac - 1) < 1e-6:
                    stats["quarter_lines"] += 1

    # Precios del resto de casas
    soft = {}  # (mk, name, pt) -> [(titulo_casa, cuota)]
    for bk, b in books.items():
        if bk == SHARP_BOOK:
            continue
        for m in b.get("markets", []):
            mk = m.get("key")
            for (name, pt), price in outcome_map(mk, m.get("outcomes", [])).items():
                soft.setdefault((mk, name, pt), []).append((b.get("title", bk), price))

    lines = []
    for (mk, name, pt), (p, pin_price) in fair.items():
        fair_odds = 1.0 / p
        if not (ODDS_RANGE[0] <= fair_odds <= ODDS_RANGE[1]):
            continue
        offers = sorted(soft.get((mk, name, pt), []), key=lambda x: -x[1])
        best_book = best_price = best_ev = None
        if offers:
            best_book, best_price = offers[0]
            best_ev = p * best_price - 1.0
        min365 = math.ceil(fair_odds * (1.0 + MIN_EV) * 100.0 - 1e-9) / 100.0
        is_pick = (
            best_ev is not None
            and MIN_EV <= best_ev <= MAX_EV
        )
        lines.append({
            "id": "%s|%s|%s|%s" % (ev["id"], mk, name, pt),
            "event_id": ev["id"],
            "lk": league_key,
            "mk": mk,
            "name": name,
            "pt": pt,
            "league": league_name,
            "home": home,
            "away": away,
            "kick_ts": int(kick.timestamp()),
            "kick": kickoff_label(kick),
            "market": label_market(mk),
            "sel": label_selection(mk, name, pt, home, away),
            "pin": round(pin_price, 3),
            "p": round(p, 5),
            "fair": round(fair_odds, 3),
            "min365": round(min365, 2),
            "best_book": best_book,
            "best_price": round(best_price, 3) if best_price else None,
            "best_ev": round(best_ev, 4) if best_ev is not None else None,
            "others": [[b, round(pr, 2)] for b, pr in offers[:3]],
            "b365": None,
            "b365_ev": None,
            "src": "otras casas",
            "pick": is_pick,
        })
    return lines


def enforce_per_match_limit(lines):
    """Como máximo MAX_PICKS_PER_MATCH picks por partido (los de mayor EV)."""
    by_event = {}
    for l in lines:
        if l["pick"]:
            by_event.setdefault(l["event_id"], []).append(l)
    for group in by_event.values():
        group.sort(key=lambda x: -x["best_ev"])
        for extra in group[MAX_PICKS_PER_MATCH:]:
            extra["pick"] = False
    return lines


# -----------------------------------------------------------------------------
# Cuotas de bet365 vía OddsPapi
# -----------------------------------------------------------------------------
ODDSPAPI_BASE = "https://api.oddspapi.io/v4"
SPORT_ID_FOOTBALL = 10

NAME_ALIASES = {
    "man city": "manchester city", "man utd": "manchester united", "man united": "manchester united",
    "wolves": "wolverhampton wanderers", "spurs": "tottenham hotspur", "psg": "paris saint germain",
    "nottm forest": "nottingham forest", "inter": "inter milan", "internazionale": "inter milan",
    "bayern munchen": "bayern munich", "atletico": "atletico madrid", "athletic club": "athletic bilbao",
    "betis": "real betis", "leverkusen": "bayer leverkusen", "gladbach": "borussia monchengladbach",
    "stade rennais": "rennes", "olympique lyonnais": "lyon", "stade brestois": "brest",
    "borussia m gladbach": "borussia monchengladbach", "rasenballsport leipzig": "rb leipzig",
}
DROP_TOKENS = {"fc", "cf", "afc", "sc", "ac", "ssc", "as", "ss", "us", "ud", "cd", "rc", "fk", "sk", "sv",
               "vfl", "vfb", "fsv", "tsg", "calcio", "club", "the", "de", "1", "the"}


def as_list(data, id_key):
    """Saca una lista de diccionarios de una respuesta que puede ser lista o dict con listas."""
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        if id_key in data:
            return [data]
        for v in data.values():
            if isinstance(v, list) and v and isinstance(v[0], dict) and id_key in v[0]:
                return v
        vals = [v for v in data.values() if isinstance(v, dict) and id_key in v]
        if vals:
            return vals
    return []


def norm_name(s):
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode("ascii").lower()
    s = s.replace("&", " and ")
    s = re.sub(r"[^a-z0-9 ]+", " ", s.replace("-", " "))
    s = re.sub(r"\s+", " ", s).strip()
    s = NAME_ALIASES.get(s, s)
    toks = [t for t in s.split() if t not in DROP_TOKENS and not (t.isdigit())]
    return NAME_ALIASES.get(" ".join(toks), " ".join(toks))


def name_similarity(a, b):
    na, nb = norm_name(a), norm_name(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    ta, tb = set(na.split()), set(nb.split())
    if ta <= tb or tb <= ta:
        return 0.92
    return difflib.SequenceMatcher(None, na, nb).ratio()


def to_ts(value):
    """Convierte la hora de inicio (texto ISO o número) a segundos Unix."""
    if isinstance(value, (int, float)):
        return int(value / 1000.0) if value > 1e11 else int(value)
    try:
        return int(parse_dt(str(value)).timestamp())
    except (ValueError, TypeError):
        return None


class OddsPapi:
    """Cliente mínimo de OddsPapi con contador mensual de peticiones guardado en disco."""

    def __init__(self, key, usage_path):
        self.key = key
        self.usage_path = Path(usage_path)
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        usage = load_json(self.usage_path, {})
        self.usage = usage if usage.get("month") == month else {"month": month, "used": 0}
        self.session_used = 0
        self._last = 0.0

    def remaining(self):
        return ODDSPAPI_MONTHLY_LIMIT - self.usage["used"]

    def get(self, path, **params):
        if self.remaining() <= 0:
            print("  ! OddsPapi: alcanzado el tope mensual de %d peticiones." % ODDSPAPI_MONTHLY_LIMIT)
            return None
        params["apiKey"] = self.key
        for _ in range(3):
            wait = 0.7 - (time.time() - self._last)
            if wait > 0:
                time.sleep(wait)
            try:
                r = requests.get(ODDSPAPI_BASE + "/" + path, params=params, timeout=240)
            except requests.RequestException as e:
                print("  ! OddsPapi /%s: error de red (%s)" % (path, e.__class__.__name__))
                return None
            self._last = time.time()
            self.usage["used"] += 1
            self.session_used += 1
            save_json(self.usage_path, self.usage)
            if r.status_code == 429:
                try:
                    body = r.json()
                    inner = body.get("error", body) if isinstance(body, dict) else {}
                    ms = inner.get("retryMs", 1500) if isinstance(inner, dict) else 1500
                except ValueError:
                    ms = 1500
                time.sleep(ms / 1000.0 + 0.3)
                continue
            if r.status_code != 200:
                print("  ! OddsPapi /%s: HTTP %s %s" % (path, r.status_code, r.text[:200].replace(self.key, "***")))
                return None
            try:
                return r.json()
            except ValueError:
                print("  ! OddsPapi /%s: la respuesta no es JSON" % path)
                return None
        print("  ! OddsPapi /%s: demasiados avisos de velocidad (429)" % path)
        return None


def load_market_catalogue(client, path):
    """Catálogo compacto de mercados de fútbol a tiempo completo (1X2, totales, hándicap). Se descarga una vez."""
    cat = load_json(path, None)
    if isinstance(cat, dict) and cat.get("markets"):
        return cat
    print("  Descargando el catálogo de mercados de OddsPapi (solo la primera vez)...")
    data = client.get("markets")
    markets = {}
    for m in (as_list(data, "marketId") if data is not None else []):
        if m.get("playerProp") or m.get("period") != "fulltime":
            continue
        if m.get("sportId") not in (SPORT_ID_FOOTBALL, None):
            continue
        mtype = m.get("marketType")
        if mtype not in ("1x2", "totals", "spreads"):
            continue
        markets[str(m["marketId"])] = {
            "t": mtype,
            "h": m.get("handicap"),
            "o": [[o.get("outcomeId"), o.get("outcomeName")] for o in (m.get("outcomes") or [])],
        }
    if not markets:
        print("  ! No pude construir el catálogo de mercados.")
        return None
    cat = {"markets": markets}
    save_json(path, cat)
    print("  Catálogo guardado: %d mercados de fútbol." % len(markets))
    return cat


def parse_bet365(fx, catalogue):
    """Devuelve {'h2h': {home,draw,away}, 'totals': {línea: {Over,Under}}, 'spreads': {línea del local: {home,away}}}."""
    book = ((fx.get("bookmakerOdds") or {}).get("bet365")) or {}
    if book.get("bookmakerIsActive") is False or book.get("suspended"):
        return None
    out = {"h2h": {}, "totals": {}, "spreads": {}}
    cat = catalogue["markets"]
    markets = book.get("markets") or {}
    for mid in sorted(markets, key=lambda x: int(x) if str(x).isdigit() else 10 ** 12):
        info = cat.get(str(mid))
        m = markets[mid]
        if not info or m.get("marketActive") is False:
            continue
        prices = {}
        for oid, o in (m.get("outcomes") or {}).items():
            p = ((o.get("players") or {}).get("0")) or {}
            price = p.get("price")
            if price and price > 1.0 and p.get("active", True) is not False:
                try:
                    prices[int(oid)] = float(price)
                except ValueError:
                    pass
        if not prices:
            continue
        ids = sorted(int(o[0]) for o in info["o"] if o[0] is not None) or sorted(prices)
        names = {int(o[0]): str(o[1] or "").strip().lower() for o in info["o"] if o[0] is not None}
        if info["t"] == "1x2" and len(ids) == 3:
            out["h2h"] = {"home": prices.get(ids[0]), "draw": prices.get(ids[1]), "away": prices.get(ids[2])}
        elif info["t"] == "totals" and info.get("h") is not None:
            over = next((i for i in ids if "over" in names.get(i, "")), ids[0])
            under = next((i for i in ids if "under" in names.get(i, "")), ids[-1])
            out["totals"].setdefault(round(float(info["h"]), 2), {"Over": prices.get(over), "Under": prices.get(under)})
        elif info["t"] == "spreads" and info.get("h") is not None and len(ids) == 2:
            out["spreads"].setdefault(round(float(info["h"]), 2), {"home": prices.get(ids[0]), "away": prices.get(ids[1])})
    return out


def lookup_b365(line, b):
    """Cuota de bet365 para una línea de The Odds API (o None si bet365 no la ofrece)."""
    mk, name, pt = line["mk"], line["name"], line["pt"]
    if mk == "h2h":
        key = "home" if name == line["home"] else ("away" if name == line["away"] else "draw")
        return b["h2h"].get(key)
    if mk == "totals" and pt is not None:
        return (b["totals"].get(round(float(pt), 2)) or {}).get(name)
    if mk == "spreads" and pt is not None:
        if name == line["home"]:
            return (b["spreads"].get(round(float(pt), 2)) or {}).get("home")
        return (b["spreads"].get(round(-float(pt), 2)) or {}).get("away")
    return None


def set_b365(line, price):
    line["b365"] = round(float(price), 3)
    line["b365_ev"] = round(line["p"] * float(price) - 1.0, 4)
    line["src"] = "bet365"


def attach_bet365(lines, client, out_dir, now):
    """Añade la cuota de bet365 a cada línea y recalcula qué líneas son picks."""
    info = {"enabled": True, "events": 0, "matched": 0, "unmatched": [], "requests": 0, "error": None,
            "month_used": None}
    events = {}
    for l in lines:
        events.setdefault(l["event_id"], {"lk": l["lk"], "home": l["home"], "away": l["away"], "ts": l["kick_ts"]})
    info["events"] = len(events)

    catalogue = load_market_catalogue(client, out_dir / "market_catalogue.json")
    if not catalogue:
        info["error"] = "sin catálogo de mercados"
        info["requests"], info["month_used"] = client.session_used, client.usage["used"]
        return info

    tids = sorted({ODDSPAPI_TOURNAMENTS[e["lk"]] for e in events.values() if e["lk"] in ODDSPAPI_TOURNAMENTS})
    by_tid = {}
    for i in range(0, len(tids), 5):  # la API admite hasta 5 torneos por petición
        chunk = tids[i:i + 5]
        data = client.get("odds-by-tournaments", tournamentIds=",".join(str(x) for x in chunk), bookmaker="bet365")
        if data is None:
            continue
        for fx in as_list(data, "fixtureId"):
            by_tid.setdefault(fx.get("tournamentId"), []).append(fx)

    # Nombres de equipos: la respuesta de cuotas solo trae números. Se guardan en caché.
    names_path = out_dir / "participants.json"
    names = load_json(names_path, {})
    for tid, fxs in by_tid.items():
        missing = [p for fx in fxs for p in (fx.get("participant1Id"), fx.get("participant2Id"))
                   if p is not None and str(p) not in names]
        if not missing:
            continue
        iso = lambda d: d.strftime("%Y-%m-%dT%H:%M:%SZ")
        data = client.get("fixtures", tournamentId=tid, **{"from": iso(now), "to": iso(now + timedelta(days=30))})
        for f in (as_list(data, "fixtureId") if data is not None else []):
            for k in ("1", "2"):
                pid, nm = f.get("participant%sId" % k), f.get("participant%sName" % k)
                if pid is not None and nm:
                    names[str(pid)] = nm
    save_json(names_path, names)

    index = {}
    for tid, fxs in by_tid.items():
        for fx in fxs:
            h = names.get(str(fx.get("participant1Id")))
            a = names.get(str(fx.get("participant2Id")))
            ts = to_ts(fx.get("startTime"))
            b = parse_bet365(fx, catalogue)
            if h and a and ts and b:
                index.setdefault(tid, []).append({"home": h, "away": a, "ts": ts, "b": b})

    by_event = {}
    for l in lines:
        by_event.setdefault(l["event_id"], []).append(l)
    for eid, ev in events.items():
        tid = ODDSPAPI_TOURNAMENTS.get(ev["lk"])
        best, approx = None, False
        for cand in index.get(tid, []):
            if abs(cand["ts"] - ev["ts"]) > MATCH_MINUTES * 60:
                continue
            s1, s2 = name_similarity(ev["home"], cand["home"]), name_similarity(ev["away"], cand["away"])
            if min(s1, s2) >= NAME_MATCH_MIN and (best is None or s1 + s2 > best[0]):
                best = (s1 + s2, cand)
        if not best:
            # Segunda oportunidad: hora casi idéntica y un equipo prácticamente igual
            for cand in index.get(tid, []):
                if abs(cand["ts"] - ev["ts"]) > 10 * 60:
                    continue
                s1, s2 = name_similarity(ev["home"], cand["home"]), name_similarity(ev["away"], cand["away"])
                if max(s1, s2) >= 0.92 and min(s1, s2) >= 0.5 and (best is None or s1 + s2 > best[0]):
                    best, approx = (s1 + s2, cand), True
        if not best:
            info["unmatched"].append("%s vs %s" % (ev["home"], ev["away"]))
            continue
        if approx:
            info.setdefault("approx", []).append("%s vs %s  =  %s vs %s" % (
                ev["home"], ev["away"], best[1]["home"], best[1]["away"]))
        info["matched"] += 1
        for l in by_event[eid]:
            price = lookup_b365(l, best[1]["b"])
            if price:
                set_b365(l, price)
            l["pick"] = bool(l["b365"] and MIN_EV <= l["b365_ev"] <= MAX_EV)
            l["src"] = "bet365"
    info["requests"], info["month_used"] = client.session_used, client.usage["used"]
    return info


def demo_bet365(lines):
    """Solo modo demo: inventa cuotas de bet365 para ver cómo se muestran."""
    rnd = random.Random(11)
    for l in lines:
        if rnd.random() < 0.9:
            set_b365(l, max(1.05, l["fair"] * (1.0 + rnd.gauss(0.0, 0.03))))
    for l in lines:
        l["pick"] = bool(l["b365"] and MIN_EV <= l["b365_ev"] <= MAX_EV)
        l["src"] = "bet365"


# -----------------------------------------------------------------------------
# Memoria entre ejecuciones y liquidación con marcadores finales
# -----------------------------------------------------------------------------
SEEN_KEEP_DAYS = 10      # cuánto tiempo recuerda los partidos que ha visto
RESULTS_KEEP_DAYS = 45   # cuánto tiempo conserva los marcadores finales


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def save_json(path, data):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def update_seen(lines, seen):
    """Guarda qué partidos ha analizado (para saber luego de qué ligas pedir marcadores)."""
    for l in lines:
        seen[l["event_id"]] = {"lk": l["lk"], "home": l["home"], "away": l["away"], "kick_ts": l["kick_ts"]}


def settle_scores(key, seen, results, now_ts, remaining):
    """
    Descarga marcadores finales (2 créditos por liga) solo de las ligas que tienen
    partidos ya jugados y todavía sin marcador guardado. La API solo da los últimos 3 días.
    """
    pending = {}
    for eid, info in seen.items():
        if eid in results:
            continue
        if info["kick_ts"] + 3 * 3600 > now_ts:      # aún puede no haber terminado
            continue
        if info["kick_ts"] < now_ts - 3 * 86400:     # demasiado antiguo para la API
            continue
        pending.setdefault(info["lk"], set()).add(eid)

    used = 0
    for lk, ids in pending.items():
        if remaining is not None and remaining - 2 < MIN_CREDITS_LEFT:
            print("  ! Créditos bajos: me detengo antes de pedir más marcadores.")
            break
        try:
            r = api_get("/sports/%s/scores" % lk, key, {"daysFrom": 3, "dateFormat": "iso"})
        except ApiError as e:
            print("  ! Marcadores de %s: %s" % (lk, e))
            continue
        remaining = to_int(r.headers.get("x-requests-remaining"))
        used += to_int(r.headers.get("x-requests-last")) or 0
        found = 0
        for ev in r.json():
            if not ev.get("completed") or not ev.get("scores") or ev.get("id") not in seen:
                continue
            sc = {s.get("name"): to_int(s.get("score")) for s in ev["scores"]}
            h, a = sc.get(ev.get("home_team")), sc.get(ev.get("away_team"))
            if h is None or a is None:
                continue
            results[ev["id"]] = [h, a, seen[ev["id"]]["kick_ts"]]
            found += 1
        print("  - Marcadores %-38s %d nuevos | quedan %s créditos" % (lk, found, remaining))
    return used, remaining


def prune(seen, results, now_ts):
    for eid in [e for e, i in seen.items() if i["kick_ts"] < now_ts - SEEN_KEEP_DAYS * 86400]:
        del seen[eid]
    for eid in [e for e, r in results.items() if r[2] < now_ts - RESULTS_KEEP_DAYS * 86400]:
        del results[eid]


# -----------------------------------------------------------------------------
# Datos de demostración (FICTICIOS)
# -----------------------------------------------------------------------------
def demo_events(leagues):
    rnd = random.Random(7)
    now = datetime.now(timezone.utc)
    soft_books = [("williamhill", "William Hill"), ("unibet_uk", "Unibet (UK)"), ("skybet", "Sky Bet"),
                  ("paddypower", "Paddy Power"), ("betfair_sb_uk", "Betfair Sportsbook")]
    out = {}
    n = 0
    for lk in leagues:
        evs = []
        for i in range(3):
            n += 1
            ph = rnd.uniform(0.28, 0.55)
            pd = rnd.uniform(0.22, 0.30)
            pa = 1.0 - ph - pd
            p_over = rnd.uniform(0.42, 0.60)
            ph_ah = rnd.uniform(0.44, 0.56)
            kick = now + timedelta(hours=rnd.randint(3, 28))
            home, away = "Demo Local %d" % n, "Demo Visitante %d" % n

            def book(key, title, margin, noise):
                def price(p):
                    return round(max(1.05, 1.0 / (p * margin) * (1.0 + rnd.gauss(0, noise))), 2)
                return {
                    "key": key, "title": title, "last_update": iso_utc(now),
                    "markets": [
                        {"key": "h2h", "outcomes": [
                            {"name": home, "price": price(ph)}, {"name": away, "price": price(pa)},
                            {"name": "Draw", "price": price(pd)}]},
                        {"key": "totals", "outcomes": [
                            {"name": "Over", "price": price(p_over), "point": 2.5},
                            {"name": "Under", "price": price(1 - p_over), "point": 2.5}]},
                        {"key": "spreads", "outcomes": [
                            {"name": home, "price": price(ph_ah), "point": -0.5},
                            {"name": away, "price": price(1 - ph_ah), "point": 0.5}]},
                    ],
                }

            bookmakers = [book("pinnacle", "Pinnacle", 1.0 / 1.03, 0.0)]
            for key, title in soft_books:
                bookmakers.append(book(key, title, 1.0 / 1.06, 0.035))
            evs.append({"id": "demo%d" % n, "sport_key": lk, "commence_time": iso_utc(kick),
                        "home_team": home, "away_team": away, "bookmakers": bookmakers})
        out[lk] = evs
    return out


# -----------------------------------------------------------------------------
# Página HTML
# -----------------------------------------------------------------------------
HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>VSB personal · picks de valor</title>
<style>
:root{--bg:#f6f7f9;--card:#fff;--tx:#14171c;--mut:#6a7280;--bd:#e2e5ea;--ac:#0f766e;--ok:#15803d;--okbg:#dcfce7;--warn:#a16207;--warnbg:#fef3c7;--bad:#b91c1c;--badbg:#fee2e2;--in:#f1f3f6}
@media (prefers-color-scheme:dark){:root{--bg:#0f1216;--card:#181c22;--tx:#e8ebef;--mut:#98a1ae;--bd:#2a313b;--ac:#2dd4bf;--ok:#4ade80;--okbg:#14301f;--warn:#facc15;--warnbg:#3a2f0b;--bad:#f87171;--badbg:#3b1515;--in:#222831}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--tx);font:15px/1.4 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
.wrap{max-width:980px;margin:0 auto;padding:14px}
h1{font-size:20px;margin:4px 0}
.sub{color:var(--mut);font-size:13px;margin-bottom:10px}
.banner{background:var(--warnbg);color:var(--warn);border-radius:8px;padding:8px 12px;margin:8px 0;font-size:13px}
.card{background:var(--card);border:1px solid var(--bd);border-radius:12px;padding:12px;margin:10px 0}
.settings{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px}
label{display:block;font-size:12px;color:var(--mut);margin-bottom:3px}
input,select{width:100%;padding:8px 9px;border:1px solid var(--bd);background:var(--in);color:var(--tx);border-radius:8px;font:inherit}
.tabs{display:flex;gap:6px;margin:12px 0;flex-wrap:wrap}
.tab{padding:8px 14px;border:1px solid var(--bd);background:var(--card);color:var(--tx);border-radius:999px;cursor:pointer;font:inherit}
.tab.on{background:var(--ac);color:#fff;border-color:var(--ac)}
.tools{display:grid;grid-template-columns:2fr 1fr 1fr;gap:8px;margin-bottom:8px}
@media(max-width:620px){.tools{grid-template-columns:1fr 1fr}.tools .search{grid-column:1/3}}
.chk{display:flex;align-items:center;gap:6px;font-size:13px;color:var(--mut);margin:4px 0 8px}
.chk input{width:auto}
.pick{background:var(--card);border:1px solid var(--bd);border-radius:12px;padding:11px 12px;margin:8px 0}
.top{display:flex;justify-content:space-between;gap:8px;color:var(--mut);font-size:12px}
.match{font-weight:600;margin-top:2px}
.sel{font-size:17px;font-weight:700;margin:2px 0 6px}
.sel small{font-weight:400;color:var(--mut);font-size:12px;margin-left:6px}
.grid{display:grid;grid-template-columns:repeat(4,1fr);gap:6px;margin:6px 0}
@media(max-width:620px){.grid{grid-template-columns:repeat(2,1fr)}}
.k{background:var(--in);border-radius:8px;padding:6px 8px}
.k b{display:block;font-size:16px}
.k span{font-size:11px;color:var(--mut)}
.k.hl{outline:2px solid var(--ac)}
.row{display:flex;gap:8px;align-items:end;flex-wrap:wrap;margin-top:6px}
.row .f{flex:1;min-width:120px}
button{padding:8px 12px;border-radius:8px;border:1px solid var(--bd);background:var(--card);color:var(--tx);cursor:pointer;font:inherit}
button.pri{background:var(--ac);color:#fff;border-color:var(--ac)}
button.dng{color:var(--bad)}
button:disabled{opacity:.45;cursor:not-allowed}
.tag{display:inline-block;padding:2px 8px;border-radius:999px;font-size:12px;font-weight:600}
.tag.ok{background:var(--okbg);color:var(--ok)}.tag.warn{background:var(--warnbg);color:var(--warn)}.tag.bad{background:var(--badbg);color:var(--bad)}
.note{font-size:12px;color:var(--mut);margin-top:4px}
.sum{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:8px}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{padding:6px 4px;border-bottom:1px solid var(--bd);text-align:left;vertical-align:middle}
td select{padding:5px}
.pos{color:var(--ok)}.neg{color:var(--bad)}
.empty{padding:24px;text-align:center;color:var(--mut)}
.foot{font-size:12px;color:var(--mut);margin:18px 0}
</style>
</head>
<body>
<div class="wrap">
  <h1>VSB personal · picks de valor</h1>
  <div class="sub" id="meta"></div>
  <div id="demo" class="banner" style="display:none">MODO DEMO: cuotas y partidos ficticios, solo para ver cómo funciona la página. No apuestes con esto.</div>

  <div class="card" id="bankbox"></div>

  <div class="card">
    <div class="settings">
      <div><label for="bank">Bank inicial (+ ingresos)</label><input id="bank" type="text" inputmode="decimal"></div>
      <div><label for="kelly">% de Kelly</label><input id="kelly" type="text" inputmode="decimal"></div>
      <div><label for="cap">Tope por pick (% bank)</label><input id="cap" type="text" inputmode="decimal"></div>
      <div><label for="day">Tope riesgo diario (% bank)</label><input id="day" type="text" inputmode="decimal"></div>
    </div>
    <div class="note" id="exposure"></div>
  </div>

  <div class="tabs">
    <button class="tab on" data-tab="picks" id="t-picks">Picks</button>
    <button class="tab" data-tab="all" id="t-all">Todas las líneas</button>
    <button class="tab" data-tab="log" id="t-log">Registro</button>
  </div>

  <div id="list-area">
    <div class="tools">
      <div class="search"><input id="q" type="text" placeholder="Buscar equipo..."></div>
      <div><select id="lg"></select></div>
      <div><select id="sort"><option value="time">Orden: hora</option><option value="ev">Orden: EV</option></select></div>
    </div>
    <label class="chk"><input id="sweet" type="checkbox"> Solo cuota mínima bet365 entre 1.90 y 2.10 (zona más consistente en el histórico de VSB; orientativo)</label>
    <div style="display:flex;gap:8px;margin-bottom:6px"><button id="copyall" class="pri">Copiar todos los picks</button></div>
    <div id="cards"></div>
  </div>

  <div id="log-area" style="display:none"></div>

  <div class="foot">
    Cómo se calcula: se quita el margen a Pinnacle para obtener la probabilidad justa; EV = probabilidad × cuota − 1.
    La cuota mínima de bet365 es la cuota justa × (1 + EV mínimo). Las cuotas de bet365 vienen de OddsPapi y pueden ir con retraso respecto a la web: confirma la cuota real en bet365 y, si es distinta, escríbela en la línea para recalcular EV y stake.
    En líneas con devolución (hándicap entero) el cálculo es aproximado. Esto no garantiza beneficios; apuesta solo lo que puedas permitirte perder.
  </div>
</div>

<script id="data" type="application/json">__DATA_JSON__</script>
<script>
(function(){
"use strict";
var DATA = JSON.parse(document.getElementById('data').textContent);
var CUR = DATA.currency;
function $(s){return document.querySelector(s);}
var LS = {
  get:function(k,d){try{var v=localStorage.getItem(k);return v?JSON.parse(v):d;}catch(e){return d;}},
  set:function(k,v){try{localStorage.setItem(k,JSON.stringify(v));}catch(e){}}
};
function esc(s){return String(s).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];});}
function num(v){var n=parseFloat(String(v).replace(',','.'));return isFinite(n)?n:NaN;}
function money(n){return n.toFixed(2)+' '+CUR;}

var S = LS.get('vsbp_settings', null) || {bank:DATA.defaults.bankroll,kelly:DATA.defaults.kelly_pct,cap:DATA.defaults.max_stake_pct,day:DATA.defaults.max_day_pct};
var ODDS = LS.get('vsbp_odds_'+DATA.generated_ts, {});
var LOG = LS.get('vsbp_log', []);
var tab = 'picks';

$('#meta').textContent = 'Generado: '+DATA.generated_label+' · '+DATA.n_picks+' picks de '+DATA.lines.length+' líneas · EV mínimo '+(DATA.min_ev*100).toFixed(2).replace(/\.?0+$/,'')+'%'+(DATA.credits_remaining!=null?' · créditos API restantes: '+DATA.credits_remaining:'')+(DATA.b365&&DATA.b365.enabled?' · bet365 emparejado en '+DATA.b365.matched+' de '+DATA.b365.events+' partidos':' · sin cuotas de bet365 (solo otras casas)');
if(DATA.demo){$('#demo').style.display='block';}
$('#t-picks').textContent='Picks ('+DATA.n_picks+')';
$('#t-all').textContent='Todas las líneas ('+DATA.lines.length+')';

function fillSettings(){
  $('#bank').value=S.bank;$('#kelly').value=S.kelly;$('#cap').value=S.cap;$('#day').value=S.day;
}
fillSettings();
['bank','kelly','cap','day'].forEach(function(id){
  $('#'+id).addEventListener('change',function(){
    var v=num(this.value);
    if(!(v>=0)){fillSettings();return;}
    S[id]=v;LS.set('vsbp_settings',S);render();
  });
});

var leagues=['Todas las ligas'];
DATA.lines.forEach(function(l){if(leagues.indexOf(l.league)<0)leagues.push(l.league);});
$('#lg').innerHTML=leagues.map(function(x,i){return '<option value="'+(i?esc(x):'')+'">'+esc(x)+'</option>';}).join('');

function rawStake(p,o){
  var k=(p*o-1)/(o-1);
  if(!(k>0))return 0;
  var bk=curBank();
  var st=bk*(S.kelly/100)*k;
  return Math.min(st,bk*S.cap/100);
}
function realized(){var t=0;LOG.forEach(function(b){var p=profit(b);if(p!=null)t+=p;});return t;}
function inPlay(){var t=0;LOG.forEach(function(b){if(b.result==='pend')t+=b.stake;});return t;}
function curBank(){return Math.max(0,S.bank+realized());}
function sgn(x){return x>1e-9?1:(x<-1e-9?-1:0);}
function settleRes(mk,name,pt,home,away,hs,aw){
  var diff;
  if(mk==='h2h'){
    var w=hs>aw?home:(hs<aw?away:'Draw');
    return name===w?'win':'loss';
  }
  if(mk==='totals'){var tot=hs+aw;diff=(name==='Over')?tot-pt:pt-tot;}
  else{var g=(name===home)?hs:aw,o=(name===home)?aw:hs;diff=g+pt-o;}
  var quarter=Math.abs(Math.round(pt*4))%2===1;
  var r=quarter?(sgn(diff+0.25)+sgn(diff-0.25))/2:sgn(diff);
  return r===1?'win':(r===0.5?'half_win':(r===0?'push':(r===-0.5?'half_loss':'loss')));
}
function autoSettle(){
  var ch=false;
  LOG.forEach(function(b){
    if(b.result!=='pend'||!b.event_id||!DATA.results)return;
    var r=DATA.results[b.event_id];
    if(!r)return;
    b.result=settleRes(b.mk,b.name,b.pt,b.home,b.away,r[0],r[1]);b.auto=true;ch=true;
  });
  if(ch)LS.set('vsbp_log',LOG);
}
function renderBank(){
  var rz=realized(),cb=curBank();
  $('#bankbox').innerHTML='<div class="sum">'+
    '<div class="k hl"><b>'+money(cb)+'</b><span>Bank actual</span></div>'+
    '<div class="k"><b>'+money(S.bank)+'</b><span>Bank inicial</span></div>'+
    '<div class="k"><b class="'+(rz>=0?'pos':'neg')+'">'+(rz>=0?'+':'')+money(rz)+'</b><span>Beneficio liquidado</span></div>'+
    '<div class="k"><b>'+money(inPlay())+'</b><span>En juego (pendiente)</span></div>'+
  '</div>';
}
function basisOdds(l){return ODDS[l.id]||l.b365||l.min365;}
function scaleFactor(){
  var tot=0;
  DATA.lines.forEach(function(l){if(l.pick||ODDS[l.id])tot+=rawStake(l.p,basisOdds(l));});
  var cap=curBank()*S.day/100;
  return {tot:tot,scale:(tot>cap&&tot>0)?cap/tot:1,cap:cap};
}

function visibleLines(){
  var q=$('#q').value.trim().toLowerCase(),lg=$('#lg').value,sw=$('#sweet').checked,srt=$('#sort').value;
  var arr=DATA.lines.filter(function(l){
    if(tab==='picks'&&!l.pick)return false;
    if(lg&&l.league!==lg)return false;
    if(q&&(l.home+' '+l.away).toLowerCase().indexOf(q)<0)return false;
    if(sw&&!(l.min365>=1.90&&l.min365<=2.10))return false;
    return true;
  });
  arr.sort(function(a,b){
    if(srt==='ev'){return (b.best_ev==null?-9:b.best_ev)-(a.best_ev==null?-9:a.best_ev);}
    return a.kick_ts-b.kick_ts||(b.best_ev||0)-(a.best_ev||0);
  });
  return arr;
}

function copyText(t){
  if(navigator.clipboard&&navigator.clipboard.writeText){navigator.clipboard.writeText(t).catch(function(){fallback(t);});}
  else{fallback(t);}
  function fallback(x){var ta=document.createElement('textarea');ta.value=x;document.body.appendChild(ta);ta.select();try{document.execCommand('copy');}catch(e){}document.body.removeChild(ta);}
}
function pickText(l,scale){
  var o=ODDS[l.id]||l.b365||null,basis=o||l.min365,st=rawStake(l.p,basis)*scale;
  return l.home+' vs '+l.away+' | '+l.market+': '+l.sel+' | cuota '+(o?o.toFixed(2):'>= '+l.min365.toFixed(2))+' | stake '+st.toFixed(2)+' '+CUR;
}

function card(l,scale){
  var o=ODDS[l.id]||l.b365||null,basis=o||l.min365;
  var fromApi=!ODDS[l.id]&&!!l.b365;
  var stake=rawStake(l.p,basis)*scale;
  var status='',evTxt='—';
  if(o){
    var ev=l.p*o-1;evTxt=(ev*100>=0?'+':'')+(ev*100).toFixed(1)+'%';
    if(ev>=DATA.min_ev)status='<span class="tag ok">VALOR en bet365</span>';
    else if(ev>0)status='<span class="tag warn">marginal</span>';
    else status='<span class="tag bad">sin valor</span>';
  }
  var stakeLbl=o?'Stake recomendada':(l.pick?'Stake a cuota mínima':'Stake (pon tu cuota)');
  var stakeVal=(o||l.pick)?money(stake):'—';
  var best=l.b365?('<b>'+l.b365.toFixed(2)+'</b><span>bet365 (API) · EV '+(l.b365_ev>=0?'+':'')+(l.b365_ev*100).toFixed(1)+'%</span>'):
    (l.best_book?('<b>'+l.best_price.toFixed(2)+'</b><span>'+esc(l.best_book)+' · EV '+(l.best_ev>=0?'+':'')+(l.best_ev*100).toFixed(1)+'%</span>'):'<b>—</b><span>sin otras casas</span>');
  var apiNote=fromApi?'<div class="note">Cuota de bet365 según la API (puede ir con retraso). Confírmala en bet365 y, si es otra, escríbela arriba.</div>':'';
  var oth=l.others&&l.others.length?('<div class="note">Otras casas: '+l.others.map(function(x){return esc(x[0])+' '+x[1].toFixed(2);}).join(' · ')+'</div>'):'';
  return '<div class="pick">'+
    '<div class="top"><span>'+esc(l.league)+' · '+esc(l.kick)+'</span><span>'+esc(l.market)+'</span></div>'+
    '<div class="match">'+esc(l.home)+' vs '+esc(l.away)+'</div>'+
    '<div class="sel">'+esc(l.sel)+'<small>'+(l.pick?'pick':'')+'</small></div>'+
    '<div class="grid">'+
      '<div class="k"><b>'+l.pin.toFixed(2)+'</b><span>Pinnacle</span></div>'+
      '<div class="k"><b>'+l.fair.toFixed(2)+'</b><span>Cuota justa</span></div>'+
      '<div class="k">'+best+'</div>'+
      '<div class="k hl"><b>'+l.min365.toFixed(2)+'</b><span>Mín. en bet365</span></div>'+
    '</div>'+
    '<div class="row">'+
      '<div class="f"><label>Tu cuota en bet365</label><input class="odds" data-id="'+esc(l.id)+'" type="text" inputmode="decimal" placeholder="'+(l.b365?'API: '+l.b365.toFixed(2):'ej. '+l.min365.toFixed(2))+'" value="'+(ODDS[l.id]?ODDS[l.id]:'')+'"></div>'+
      '<div class="f"><div class="k"><b>'+stakeVal+'</b><span>'+stakeLbl+(o?' · EV '+evTxt:'')+'</span></div></div>'+
      '<div>'+status+'</div>'+
    '</div>'+
    '<div class="row"><button data-act="copy" data-id="'+esc(l.id)+'">Copiar</button>'+
    '<button class="pri" data-act="bet" data-id="'+esc(l.id)+'"'+(o?'':' disabled')+'>Apostada</button></div>'+
    apiNote+oth+
  '</div>';
}

function renderList(){
  var sf=scaleFactor();
  var arr=visibleLines();
  var h=arr.map(function(l){return card(l,sf.scale);}).join('');
  $('#cards').innerHTML=h||'<div class="empty">'+(tab==='picks'?'No hay picks con valor ahora mismo. Es normal: hay días sin valor. Mira "Todas las líneas" para comprobar bet365 a mano.':'Sin resultados con estos filtros.')+'</div>';
  var msg='Riesgo total previsto de los picks: '+money(Math.min(sf.tot,sf.cap))+' ('+(curBank()>0?(Math.min(sf.tot,sf.cap)/curBank()*100).toFixed(1):'0')+'% del bank)';
  if(sf.scale<1)msg+=' · stakes reducidas al '+(sf.scale*100).toFixed(0)+'% para respetar el tope diario';
  $('#exposure').textContent=msg;
  $('#copyall').style.display=tab==='picks'?'inline-block':'none';
}

function profit(b){
  switch(b.result){
    case 'win':return b.stake*(b.odds-1);
    case 'loss':return -b.stake;
    case 'push':return 0;
    case 'half_win':return b.stake*(b.odds-1)/2;
    case 'half_loss':return -b.stake/2;
    default:return null;
  }
}
function renderLog(){
  var done=LOG.filter(function(b){return b.result!=='pend';});
  var staked=0,prof=0,wins=0,expd=0;
  done.forEach(function(b){staked+=b.stake;prof+=profit(b);if(b.result==='win'||b.result==='half_win')wins++;expd+=b.stake*(b.p*b.odds-1);});
  var roi=staked>0?prof/staked*100:0;
  var pend=LOG.length-done.length;
  var h='<div class="card"><div class="sum">'+
    '<div class="k"><b>'+LOG.length+'</b><span>apuestas ('+pend+' pendientes)</span></div>'+
    '<div class="k"><b>'+money(staked)+'</b><span>apostado (liquidadas)</span></div>'+
    '<div class="k"><b class="'+(prof>=0?'pos':'neg')+'">'+(prof>=0?'+':'')+money(prof)+'</b><span>beneficio real</span></div>'+
    '<div class="k"><b class="'+(roi>=0?'pos':'neg')+'">'+roi.toFixed(1)+'%</b><span>ROI real</span></div>'+
    '<div class="k"><b>'+(expd>=0?'+':'')+money(expd)+'</b><span>beneficio esperado (según Pinnacle)</span></div>'+
    '<div class="k"><b>'+(done.length?(wins/done.length*100).toFixed(0)+'%':'—')+'</b><span>% acierto</span></div>'+
  '</div><div class="note">Con pocas apuestas el ROI real es puro ruido. Compáralo con el esperado y espera a tener cientos.</div></div>';
  if(!LOG.length){h+='<div class="empty">Aún no has registrado apuestas. Escribe tu cuota de bet365 en un pick y pulsa "Apostada".</div>';}
  else{
    h+='<div class="card"><table><thead><tr><th>Partido / selección</th><th>Cuota</th><th>Stake</th><th>Resultado</th><th>Bº</th><th></th></tr></thead><tbody>';
    LOG.slice().reverse().forEach(function(b){
      var i=LOG.indexOf(b),pr=profit(b);
      var opts=[['pend','Pendiente'],['win','Ganada'],['loss','Perdida'],['push','Nula'],['half_win','½ ganada'],['half_loss','½ perdida']].map(function(x){return '<option value="'+x[0]+'"'+(b.result===x[0]?' selected':'')+'>'+x[1]+'</option>';}).join('');
      h+='<tr><td>'+esc(b.match)+'<br><small>'+esc(b.sel)+' · '+esc(b.date)+'</small></td><td>'+b.odds.toFixed(2)+'</td><td>'+b.stake.toFixed(2)+'</td>'+
         '<td><select data-res="'+i+'">'+opts+'</select>'+(b.auto?' <small>auto</small>':'')+'</td><td class="'+(pr==null?'':(pr>=0?'pos':'neg'))+'">'+(pr==null?'—':(pr>=0?'+':'')+pr.toFixed(2))+'</td>'+
         '<td><button class="dng" data-del="'+i+'">✕</button></td></tr>';
    });
    h+='</tbody></table></div><button id="csv">Exportar CSV</button>';
  }
  $('#log-area').innerHTML=h;
}

function render(){
  renderBank();
  document.querySelectorAll('.tab').forEach(function(t){t.classList.toggle('on',t.getAttribute('data-tab')===tab);});
  var isLog=tab==='log';
  $('#list-area').style.display=isLog?'none':'block';
  $('#log-area').style.display=isLog?'block':'none';
  if(isLog)renderLog();else renderList();
}

document.querySelectorAll('.tab').forEach(function(t){t.addEventListener('click',function(){tab=this.getAttribute('data-tab');render();});});
['q','lg','sort','sweet'].forEach(function(id){$('#'+id).addEventListener('input',renderList);$('#'+id).addEventListener('change',renderList);});

$('#cards').addEventListener('change',function(e){
  var el=e.target;
  if(el.classList.contains('odds')){
    var id=el.getAttribute('data-id'),v=num(el.value);
    if(v>1.01){ODDS[id]=v;}else{delete ODDS[id];}
    LS.set('vsbp_odds_'+DATA.generated_ts,ODDS);
    renderList();
  }
});
$('#cards').addEventListener('click',function(e){
  var b=e.target.closest('button');if(!b)return;
  var id=b.getAttribute('data-id'),act=b.getAttribute('data-act');
  var l=DATA.lines.filter(function(x){return x.id===id;})[0];if(!l)return;
  var sf=scaleFactor();
  if(act==='copy'){copyText(pickText(l,sf.scale));b.textContent='Copiado ✓';setTimeout(function(){b.textContent='Copiar';},1200);}
  if(act==='bet'){
    var o=ODDS[id]||l.b365;if(!o)return;
    if(LOG.some(function(x){return x.id===id;})){alert('Esta línea ya está en tu registro.');return;}
    var st=Math.round(rawStake(l.p,o)*sf.scale*100)/100;
    LOG.push({id:id,event_id:l.event_id,mk:l.mk,name:l.name,pt:l.pt,home:l.home,away:l.away,date:DATA.generated_label.split(' ')[0],match:l.home+' vs '+l.away,sel:l.market+': '+l.sel,odds:o,stake:st,p:l.p,result:'pend'});
    LS.set('vsbp_log',LOG);
    b.textContent='Registrada ✓';b.disabled=true;renderBank();
  }
});
$('#copyall').addEventListener('click',function(){
  var sf=scaleFactor();
  var t=visibleLines().map(function(l){return pickText(l,sf.scale);}).join('\n');
  if(!t){return;}
  copyText(t);this.textContent='Copiado ✓';var me=this;setTimeout(function(){me.textContent='Copiar todos los picks';},1200);
});
$('#log-area').addEventListener('change',function(e){
  var r=e.target.getAttribute('data-res');
  if(r!==null){LOG[+r].result=e.target.value;LOG[+r].auto=false;LS.set('vsbp_log',LOG);renderLog();renderBank();}
});
$('#log-area').addEventListener('click',function(e){
  var b=e.target.closest('button');if(!b)return;
  if(b.hasAttribute('data-del')){
    if(confirm('¿Borrar esta apuesta del registro?')){LOG.splice(+b.getAttribute('data-del'),1);LS.set('vsbp_log',LOG);renderLog();renderBank();}
  }
  if(b.id==='csv'){
    var rows=[['fecha','partido','seleccion','cuota','stake','prob_justa','resultado','beneficio']];
    LOG.forEach(function(x){var p=profit(x);rows.push([x.date,x.match,x.sel,x.odds,x.stake,x.p,x.result,p==null?'':p.toFixed(2)]);});
    var csv=rows.map(function(r){return r.map(function(c){return '"'+String(c).replace(/"/g,'""')+'"';}).join(',');}).join('\n');
    var a=document.createElement('a');a.href=URL.createObjectURL(new Blob([csv],{type:'text/csv'}));a.download='registro_apuestas.csv';document.body.appendChild(a);a.click();document.body.removeChild(a);
  }
});

autoSettle();
render();
})();
</script>
</body>
</html>
"""


def render_page(lines, meta, out_dir, results):
    payload = {
        "results": {eid: [r[0], r[1]] for eid, r in results.items()},
        "generated_ts": meta["generated_ts"],
        "generated_label": meta["generated_label"],
        "demo": meta["demo"],
        "credits_remaining": meta["credits_remaining"],
        "b365": meta.get("b365") or {"enabled": False},
        "min_ev": MIN_EV,
        "currency": CURRENCY,
        "defaults": {
            "bankroll": DEFAULT_BANKROLL,
            "kelly_pct": DEFAULT_KELLY_PCT,
            "max_stake_pct": DEFAULT_MAX_STAKE_PCT,
            "max_day_pct": DEFAULT_MAX_DAY_PCT,
        },
        "n_picks": sum(1 for l in lines if l["pick"]),
        "lines": lines,
    }
    blob = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "index.html").write_text(HTML_TEMPLATE.replace("__DATA_JSON__", blob), encoding="utf-8")
    (out_dir / "picks.json").write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    return payload["n_picks"]


# -----------------------------------------------------------------------------
# Principal
# -----------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="Generador de picks de valor (The Odds API)")
    ap.add_argument("--leagues", help="claves de liga separadas por comas (por defecto, las de LEAGUES)")
    ap.add_argument("--demo", action="store_true", help="usa datos ficticios, no gasta créditos")
    ap.add_argument("--out", default=None, help="carpeta de salida (por defecto docs, o docs_demo en modo demo)")
    ap.add_argument("--settle", action="store_true",
                    help="descarga marcadores finales para liquidar tus apuestas solas (2 créditos por liga)")
    args = ap.parse_args()

    leagues = LEAGUES
    if args.leagues:
        wanted = [x.strip() for x in args.leagues.split(",") if x.strip()]
        leagues = {k: LEAGUES.get(k, k) for k in wanted}

    out_dir = Path(args.out or ("docs_demo" if args.demo else "docs"))
    now = datetime.now(timezone.utc)
    stats = {"events": 0, "with_sharp": 0, "no_sharp": 0, "stale_books": 0, "quarter_lines": 0, "sharp_markets": {}}

    if args.demo:
        print("MODO DEMO: datos ficticios")
        events = demo_events(leagues)
        credits = {"used_this_run": 0, "remaining": None}
    else:
        key = os.environ.get("ODDS_API_KEY", "").strip() or API_KEY.strip()
        if not key:
            sys.exit("Falta la API key. Pégala en la variable API_KEY de vsb_personal.py (sección CONFIGURACIÓN) "
                     "o define la variable de entorno ODDS_API_KEY.")
        print("Consultando The Odds API...")
        try:
            events, credits = fetch_all(key, leagues)
        except ApiError as e:
            sys.exit("Error de la API: %s" % e)

    lines = []
    for lk, evs in events.items():
        lname = leagues.get(lk, lk)
        for ev in evs:
            lines.extend(analyze_event(ev, lk, lname, now, stats))

    # Cuotas reales de bet365 (OddsPapi). Si falla, se sigue con las otras casas.
    b365_info = {"enabled": False}
    if args.demo:
        demo_bet365(lines)
        b365_info = {"enabled": True, "demo": True, "events": stats["events"], "matched": stats["events"],
                     "unmatched": [], "requests": 0, "month_used": None, "error": None}
    else:
        op_key = os.environ.get("ODDSPAPI_KEY", "").strip() or ODDSPAPI_KEY.strip()
        if USE_BET365 and op_key and lines:
            print("\nConsultando bet365 en OddsPapi...")
            try:
                b365_info = attach_bet365(lines, OddsPapi(op_key, out_dir / "oddspapi_usage.json"), out_dir, now)
            except Exception as e:  # nunca debe tumbar la página
                print("  ! Error con OddsPapi (%s): sigo solo con las otras casas." % e.__class__.__name__)
                b365_info = {"enabled": False, "error": e.__class__.__name__}
        elif USE_BET365 and not op_key:
            print("\nSin clave de OddsPapi: solo se compara con las otras casas (bet365 no disponible).")
    lines = enforce_per_match_limit(lines)

    # Memoria entre ejecuciones: partidos vistos y marcadores finales
    seen_path, results_path = out_dir / "seen_events.json", out_dir / "results.json"
    seen = {} if args.demo else load_json(seen_path, {})
    results = {} if args.demo else load_json(results_path, {})
    if not args.demo:
        update_seen(lines, seen)
        if args.settle:
            print("\nBuscando marcadores finales...")
            used, rem = settle_scores(key, seen, results, now.timestamp(), credits["remaining"])
            credits["used_this_run"] += used
            credits["remaining"] = rem
        prune(seen, results, now.timestamp())
        save_json(seen_path, seen)
        save_json(results_path, results)

    meta = {
        "generated_ts": int(now.timestamp()),
        "generated_label": now.astimezone(TZ).strftime("%d/%m/%Y %H:%M"),
        "demo": args.demo,
        "credits_remaining": credits["remaining"],
        "b365": b365_info,
    }
    n_picks = render_page(lines, meta, out_dir, results)

    print("\n--- Cobertura (para saber si la API te sirve) ---")
    print("Partidos analizados: %d | con Pinnacle: %d | sin Pinnacle: %d | precios descartados por antiguos: %d"
          % (stats["events"], stats["with_sharp"], stats["no_sharp"], stats["stale_books"]))
    print("Mercados de Pinnacle recibidos (partidos por mercado): %s" % (stats["sharp_markets"] or "ninguno"))
    print("Líneas de cuarto (±0.25, 2.75...) vistas en Pinnacle: %d" % stats["quarter_lines"])
    print("Créditos gastados en esta ejecución: %s | restantes: %s" % (credits["used_this_run"], credits["remaining"]))
    if b365_info.get("enabled"):
        print("bet365 (OddsPapi): %s de %s partidos emparejados | peticiones: %s esta vez, %s este mes de %d"
              % (b365_info.get("matched"), b365_info.get("events"), b365_info.get("requests"),
                 b365_info.get("month_used"), ODDSPAPI_MONTHLY_LIMIT))
        if b365_info.get("approx"):
            print("  Emparejados por nombre aproximado (revísalos): %s" % " | ".join(b365_info["approx"][:8]))
        if b365_info.get("unmatched"):
            print("  Sin emparejar (revisa nombres): %s" % "; ".join(b365_info["unmatched"][:12]))
        priced = sorted((l for l in lines if l.get("b365_ev") is not None), key=lambda l: -l["b365_ev"])
        if priced:
            evs_sorted = sorted(l["b365_ev"] for l in priced)
            median = evs_sorted[len(evs_sorted) // 2]
            print("\n--- Diagnóstico de bet365 frente a Pinnacle ---")
            print("Líneas con cuota de bet365: %d de %d | EV mediano: %+.1f%% | mejor EV: %+.1f%%"
                  % (len(priced), len(lines), median * 100, priced[0]["b365_ev"] * 100))
            print("(Lo normal es un EV mediano negativo, entre -2% y -8%, porque bet365 cobra más margen.)")
            if abs(median) > 0.15:
                print("AVISO: las cuotas de bet365 se alejan mucho de Pinnacle. Puede haber un fallo al "
                      "cruzar mercados: pásame esta salida antes de apostar.")
            print("Las 5 líneas más cercanas al valor:")
            for l in priced[:5]:
                print("  %-26s %-9s | %s vs %s | %s | bet365 %.2f, justa %.2f, EV %+.1f%%"
                      % (l["kick"], l["market"], l["home"], l["away"], l["sel"], l["b365"], l["fair"], l["b365_ev"] * 100))
        if b365_info.get("error"):
            print("  Aviso: %s" % b365_info["error"])
    print("\nResultado: %d picks con EV >= %.0f%% y %d líneas en total." % (n_picks, MIN_EV * 100, len(lines)))
    print("Página generada: %s" % (out_dir / "index.html").resolve())


if __name__ == "__main__":
    main()
