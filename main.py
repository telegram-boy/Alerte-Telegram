import os
import re
import base64
import json
import time
import html
import threading
import unicodedata
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

import requests

# ---------- Configuration ----------
BOT_TOKEN = os.environ.get("BOT_TOKEN")
ODDS_KEY = os.environ.get("ODDS_API_KEY")
ODDSPAPI_KEY = os.environ.get("ODDSPAPI_API_KEY")
ODDFEEDS_KEY = os.environ.get("ODDFEEDS_KEY")
OWNER_ID = int(os.environ["OWNER_ID"]) if os.environ.get("OWNER_ID") else None
if not BOT_TOKEN or not (ODDS_KEY or ODDSPAPI_KEY):
    raise SystemExit("ERREUR : BOT_TOKEN et au moins une clé (ODDS_API_KEY ou ODDSPAPI_API_KEY) sont requis")
HAS_ODDS = bool(ODDS_KEY)
HAS_ODDSPAPI = bool(ODDSPAPI_KEY)
HAS_ODDFEEDS = bool(ODDFEEDS_KEY)

TG = f"https://api.telegram.org/bot{BOT_TOKEN}"
ODDS = "https://api.the-odds-api.com/v4"
ODDSPAPI = "https://api.oddspapi.io/v4"
ODDFEEDS = os.environ.get("ODDFEEDS_URL", "https://oddfeeds.com/api/v1/feeds")
REGIONS = os.environ.get("REGIONS", "eu,uk")
STATE_FILE = "state.json"
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN")
GITHUB_REPOSITORY = os.environ.get("GITHUB_REPOSITORY", "telegram-boy/Alerte-Telegram")
GITHUB_BRANCH = os.environ.get("GITHUB_BRANCH", "main")
GITHUB_STATE_PATH = os.environ.get("GITHUB_STATE_PATH", "data/bet_alert_state.json")
GITHUB_API = "https://api.github.com"
_github_save_event = threading.Event()
_github_last_push = 0.0
_github_push_lock = threading.Lock()
PAPI_TOURNAMENT_CACHE_FILE = "oddspapi_tournaments.json"
PAPI_MARKET_CACHE_FILE = "oddspapi_markets.json"

lock = threading.RLock()
state = {"matches": [], "credits": None, "day": "", "used_today": 0,
         "warned_day": "", "warned_papi_month": "", "pre": 10, "sig": 15, "next_mid": 1,
         "papi_rem": None, "papi_lim": None, "papi_count": None, "papi_history_upcoming": None,
         "favs": [], "bm_default": "", "last": None, "alerts": []}
class PapiLargeResponse(RuntimeError):
    pass


pending = {}
_cache = {"t": 0.0, "events": []}
_fx = {}
_raw = {}
_papi_tournaments = {"t": 0.0, "data": []}
_papi_markets = {"t": 0.0, "data": []}
_papi_odds_cache = {}
_papi_hist_last = 0.0
_papi_last_calls = {}
_papi_rate_lock = threading.Lock()
_oddf_cache = {"countries_t": 0.0, "countries": [], "leagues": {}, "matches": {}}
_oddf_last_call = 0.0
_oddf_lock = threading.Lock()

M_PROG = "➕ Programmer un match"
M_DAY = "📅 Matchs du jour"
M_FAV = "⭐ Mes championnats"
M_LIST = "📋 Mes matchs"
M_ALERT = "🔔 Alertes"
M_CRED = "💳 Crédits"
M_SET = "⚙️ Réglages"
MENU = {
    "keyboard": [[{"text": M_PROG}, {"text": M_DAY}],
                 [{"text": M_FAV}, {"text": M_LIST}],
                 [{"text": M_ALERT}, {"text": M_CRED}],
                 [{"text": M_SET}]],
    "resize_keyboard": True,
    "is_persistent": True,
}

# Contrat interne commun : event={src,id,lg,comp,home,away,kickoff};
# bookmaker={src,event,key,title,lines,updated_at}. Les identifiants restent propres à chaque API.
PROVIDER_ORDER = ("odds", "papi", "oddf")
SRC_NAME = {"odds": "The Odds API", "papi": "OddsPapi", "oddf": "OddFeeds"}
SRC_ICON = {"odds": "🔹", "papi": "🔸", "oddf": "📡"}
ODDS_MK = {"win": "h2h", "ou": "totals", "ah": "spreads"}
MK_SHORT = {"win": "Victoire", "ou": "Over/Under", "ah": "Handicap"}


# ---------- Outils ----------
def now_utc():
    return datetime.now(timezone.utc)


def parse_t(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def hhmm(dt):
    return dt.strftime("%H:%M")


def norm(s):
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    return re.sub(r"[^a-z0-9 ]+", " ", s)


def squash(s):
    return norm(s).replace(" ", "")


def esc(s):
    return html.escape(str(s))


def sgn(x):
    return "0" if x == 0 else f"{x:+g}"


def normalize_event(src, event_id, league_id, competition, home, away, kickoff, **extra):
    """Convertit chaque fournisseur vers le même contrat d'événement interne."""
    event = {
        "src": src, "id": str(event_id), "lg": str(league_id or ""),
        "comp": str(competition or "Football"), "home": str(home or "Équipe 1"),
        "away": str(away or "Équipe 2"), "kickoff": str(kickoff or ""),
    }
    event.update(extra)
    return event


def normalize_book(src, event, key, title, lines, updated_at=None):
    """Convertit chaque bookmaker vers le même contrat de cotes."""
    clean = {}
    for line, sides in (lines or {}).items():
        try:
            point = float(line)
        except (TypeError, ValueError):
            continue
        values = {}
        for side, price in (sides or {}).items():
            try:
                value = float(price)
            except (TypeError, ValueError):
                continue
            if value > 1:
                values[side] = value
        if values:
            clean[point] = values
    return {"src": src, "event": event, "key": str(key), "title": str(title),
            "lines": clean, "updated_at": updated_at}


def _event_matches(a, b, max_hours=4):
    if not a or not b:
        return False
    if not (_oddf_team_match(a.get("home", ""), b.get("home", "")) and
            _oddf_team_match(a.get("away", ""), b.get("away", ""))):
        return False
    try:
        return abs((parse_t(a["kickoff"]) - parse_t(b["kickoff"])).total_seconds()) <= max_hours * 3600
    except Exception:
        return False


def _github_headers():
    return {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _github_state_url():
    path = "/".join(part for part in GITHUB_STATE_PATH.strip("/").split("/") if part)
    return f"{GITHUB_API}/repos/{GITHUB_REPOSITORY}/contents/{path}"


def _github_load_state():
    if not (GITHUB_TOKEN and GITHUB_REPOSITORY):
        return None
    try:
        r = requests.get(_github_state_url(), headers=_github_headers(),
                         params={"ref": GITHUB_BRANCH}, timeout=20)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        payload = r.json()
        content = base64.b64decode(payload.get("content", "")).decode("utf-8")
        data = json.loads(content)
        return data if isinstance(data, dict) else None
    except Exception as e:
        print("Lecture état GitHub impossible :", type(e).__name__, str(e)[:180])
        return None


def _github_push_state(snapshot):
    global _github_last_push
    if not (GITHUB_TOKEN and GITHUB_REPOSITORY):
        return
    with _github_push_lock:
        try:
            url = _github_state_url()
            r = requests.get(url, headers=_github_headers(),
                             params={"ref": GITHUB_BRANCH}, timeout=20)
            sha = None
            if r.status_code == 200:
                sha = r.json().get("sha")
            elif r.status_code != 404:
                r.raise_for_status()
            raw = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))
            body = {
                "message": "Sauvegarde automatique BET ALERT",
                "content": base64.b64encode(raw.encode("utf-8")).decode("ascii"),
                "branch": GITHUB_BRANCH,
            }
            if sha:
                body["sha"] = sha
            put = requests.put(url, headers=_github_headers(), json=body, timeout=25)
            put.raise_for_status()
            _github_last_push = time.time()
            print("État BET ALERT sauvegardé sur GitHub.")
        except Exception as e:
            print("Sauvegarde GitHub impossible :", type(e).__name__, str(e)[:180])


def github_save_worker():
    while True:
        _github_save_event.wait()
        _github_save_event.clear()
        # Regroupe les modifications rapprochées pour limiter les commits.
        time.sleep(2)
        with lock:
            snapshot = json.loads(json.dumps(state))
        _github_push_state(snapshot)


def save_state():
    with lock:
        state["_saved_at"] = now_utc().isoformat()
        try:
            with open(STATE_FILE, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False)
        except OSError as e:
            print("Sauvegarde locale impossible :", e)
    if GITHUB_TOKEN and GITHUB_REPOSITORY:
        _github_save_event.set()


def load_state():
    local = None
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            local = json.load(f)
    except (OSError, ValueError):
        pass
    remote = _github_load_state()
    candidates = [x for x in (local, remote) if isinstance(x, dict)]
    if candidates:
        def stamp(item):
            try:
                return parse_t(item.get("_saved_at", "1970-01-01T00:00:00+00:00")).timestamp()
            except Exception:
                return 0
        chosen = max(candidates, key=stamp)
        state.update(chosen)
        source = "GitHub" if chosen is remote else "le cache local"
        print(f"État BET ALERT restauré depuis {source}.")
        if chosen is local and GITHUB_TOKEN and GITHUB_REPOSITORY:
            _github_save_event.set()
    elif GITHUB_TOKEN and GITHUB_REPOSITORY:
        print("Aucun état GitHub ou local lisible : initialisation d'un nouvel état.")
    state["matches"] = [m for m in state.get("matches", [])
                         if "market" in m and m.get("src") in ("odds", "papi", "oddf")]


def btn(text, data):
    return {"text": text, "callback_data": data}


def kb(rows):
    return {"inline_keyboard": rows}


def match_markup(m):
    pz = (btn("▶️ Reprendre", f"pz:{m['mid']}") if m.get("paused")
          else btn("⏸️ Pause", f"pz:{m['mid']}"))
    return kb([[btn("🔄 Vérifier maintenant", f"chk:{m['mid']}"), pz],
               [btn("⏹️ Arrêter", f"stp:{m['mid']}")]])


# ---------- Libellés des marchés ----------
def side_name(market, side):
    if market == "win":
        return {"Home": "V1", "Draw": "Nul", "Away": "V2"}[side]
    if market == "ah":
        return {"Home": "Dom", "Away": "Ext"}[side]
    return side


def sel_label(market, line, side):
    if market == "win":
        return side_name(market, side)
    if market == "ou":
        return f"{side} {line:g}"
    return f"Dom {sgn(line)}" if side == "Home" else f"Ext {sgn(-line)}"


def side_options(market):
    if market == "win":
        return [("Home", "V1"), ("Away", "V2"), ("Both", "V1 et V2")]
    if market == "ou":
        return [("Over", "📈 Over"), ("Under", "📉 Under"), ("Both", "↕️ Les deux")]
    return [("Home", "Domicile"), ("Away", "Extérieur"), ("Both", "Les deux")]


def expand_sides(market, side):
    if side != "Both":
        return [side]
    return ["Over", "Under"] if market == "ou" else ["Home", "Away"]


def cols_for(market):
    return {"win": ["Home", "Draw", "Away"], "ou": ["Over", "Under"], "ah": ["Home", "Away"]}[market]


def odds_txt(market, d):
    parts = [f"{side_name(market, s)} {d[s]:.2f}" for s in cols_for(market) if s in d]
    return " | ".join(parts)


def fmt_event(e):
    dt = parse_t(e["kickoff"])
    return (f"{esc(e['home'])} vs {esc(e['away'])} "
            f"({esc(e['comp'])}, {dt.strftime('%d/%m')} à {hhmm(dt)} GMT)")


# ---------- Serveur web (pour Render) ----------
class PingHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Bot OK")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


def run_web_server():
    port = int(os.environ.get("PORT", 10000))
    HTTPServer(("0.0.0.0", port), PingHandler).serve_forever()


# ---------- Telegram ----------
def send(chat_id, text, markup=None):
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
               "disable_web_page_preview": True}
    if markup:
        payload["reply_markup"] = markup
    try:
        r = requests.post(f"{TG}/sendMessage", json=payload, timeout=15)
        if r.status_code != 200:
            print("Telegram :", r.text[:200])
    except requests.RequestException as e:
        print("Erreur envoi :", type(e).__name__)


def answer_cb(cid):
    try:
        requests.post(f"{TG}/answerCallbackQuery",
                      json={"callback_query_id": cid}, timeout=10)
    except requests.RequestException:
        pass


def edit_markup(chat_id, message_id, markup):
    if not message_id:
        return
    try:
        requests.post(f"{TG}/editMessageReplyMarkup",
                      json={"chat_id": chat_id, "message_id": message_id,
                            "reply_markup": markup}, timeout=10)
    except requests.RequestException:
        pass


def clear_buttons(chat_id, message_id):
    edit_markup(chat_id, message_id, {"inline_keyboard": []})


# ---------- The Odds API ----------
def roll_day():
    today = now_utc().strftime("%Y-%m-%d")
    if state["day"] != today:
        state["day"] = today
        state["used_today"] = 0


def api_get(path, **params):
    params["apiKey"] = ODDS_KEY
    try:
        r = requests.get(ODDS + path, params=params, timeout=30)
    except requests.RequestException:
        raise RuntimeError("Erreur réseau vers The Odds API") from None
    with lock:
        roll_day()
        try:
            rem = r.headers.get("x-requests-remaining")
            cost = r.headers.get("x-requests-last")
            if rem is not None:
                state["credits"] = int(float(rem))
            if cost is not None:
                state["used_today"] += int(float(cost))
        except ValueError:
            pass
    if r.status_code != 200:
        raise RuntimeError(f"Erreur The Odds API ({r.status_code}) : {r.text[:150]}")
    return r.json()


def daily_cap():
    rem = state["credits"]
    if rem is None:
        return 16
    today = now_utc()
    first_next = (today.replace(day=28) + timedelta(days=4)).replace(day=1)
    days_left = max(1, (first_next.date() - today.date()).days)
    return max(1, (rem + state["used_today"]) // days_left)


def odds_events():
    if time.time() - _cache["t"] < 600 and _cache["events"]:
        return _cache["events"]
    sports = api_get("/sports")  # gratuit
    events = []
    for s in sports:
        if s.get("group") != "Soccer" or not s.get("active") or s.get("has_outrights"):
            continue
        try:
            evs = api_get(f"/sports/{s['key']}/events")  # gratuit
        except Exception as e:
            print("Ignoré :", s["key"], e)
            continue
        for e in evs:
            events.append(normalize_event("odds", e["id"], s["key"], s.get("title", s["key"]),
                                          e["home_team"], e["away_team"], e["commence_time"]))
    _cache.update(t=time.time(), events=events)
    return events


def complete(lines, market):
    need = ("Over", "Under") if market == "ou" else ("Home", "Away")
    return {k: v for k, v in lines.items() if all(s in v for s in need)}


def odds_lines(bm, market, home):
    """The Odds API : bookmaker -> {ligne: {côté: cote}}."""
    key = ODDS_MK[market]
    lines = {}
    for mk in bm.get("markets", []):
        if mk.get("key") != key:
            continue
        for o in mk.get("outcomes", []):
            nm, pr, pt = o.get("name"), o.get("price"), o.get("point")
            if pr is None:
                continue
            if market == "win":
                side = "Draw" if nm == "Draw" else ("Home" if nm == home else "Away")
                lines.setdefault(0.0, {})[side] = pr
            elif market == "ou":
                if pt is None or nm not in ("Over", "Under"):
                    continue
                lines.setdefault(float(pt), {})[nm] = pr
            else:
                if pt is None:
                    continue
                if nm == home:
                    lines.setdefault(float(pt), {})["Home"] = pr
                else:
                    lines.setdefault(-float(pt), {})["Away"] = pr
    return complete(lines, market)


# ---------- OddsPapi v4 ----------
def papi_account():
    """Lecture du compte : cet endpoint ne consomme pas le quota mensuel."""
    with _papi_rate_lock:
        wait = 0.5 - (time.time() - _papi_last_calls.get("/account", 0.0))
        if wait > 0:
            time.sleep(wait)
        _papi_last_calls["/account"] = time.time()
        try:
            r = requests.get(ODDSPAPI + "/account", params={"apiKey": ODDSPAPI_KEY}, timeout=25)
        except requests.RequestException:
            raise RuntimeError("Erreur réseau vers OddsPapi") from None
    if r.status_code != 200:
        raise RuntimeError(f"Erreur OddsPapi /account ({r.status_code}) : {r.text[:180]}")
    data = r.json()
    subs = data.get("subscriptions") or []
    sub = next((x for x in subs if x.get("is_active")), subs[0] if subs else {})
    lim, count = sub.get("request_limit"), sub.get("request_count")
    with lock:
        if lim is not None and count is not None:
            state["papi_lim"] = int(lim)
            state["papi_count"] = int(count)
            state["papi_rem"] = max(0, int(lim) - int(count))
    return data, sub


def papi_get(path, billable=True, **params):
    """Appel REST OddsPapi v4. Un endpoint facturable consomme une requête."""
    if billable and state.get("papi_rem") is None:
        papi_account()
    if billable and state.get("papi_rem") is not None and state["papi_rem"] <= 0:
        raise RuntimeError("Quota mensuel OddsPapi épuisé (250 requêtes sur l'offre gratuite).")
    params["apiKey"] = ODDSPAPI_KEY
    cooldown = {"/account": 0.5, "/tournaments": 1.0, "/fixtures": 0.5,
                "/markets": 0.5, "/odds": 0.25, "/historical-odds": 3.0}.get(path, 0.5)
    with _papi_rate_lock:
        wait = cooldown - (time.time() - _papi_last_calls.get(path, 0.0))
        if wait > 0:
            time.sleep(wait)
        _papi_last_calls[path] = time.time()
        try:
            r = requests.get(ODDSPAPI + path, params=params, timeout=30)
        except requests.RequestException:
            raise RuntimeError("Erreur réseau vers OddsPapi") from None
    try:
        data = r.json()
    except ValueError:
        data = {}
    if billable and r.status_code not in (401, 429):
        with lock:
            if state.get("papi_count") is not None:
                state["papi_count"] += 1
                if state.get("papi_lim") is not None:
                    state["papi_rem"] = max(0, state["papi_lim"] - state["papi_count"])
    if r.status_code == 200 and path == "/odds" and len(r.content) > 1_500_000:
        raise PapiLargeResponse("La réponse OddsPapi est trop volumineuse pour le serveur gratuit.")
    if r.status_code != 200:
        msg = data.get("details") or data.get("message") or r.text[:180]
        code = data.get("code", "")
        if code == "REQUEST_LIMIT_EXCEEDED":
            with lock:
                state["papi_rem"] = 0
        raise RuntimeError(f"OddsPapi ({r.status_code}) {code}: {msg}")
    return data


def _load_papi_cache(path, ttl):
    try:
        with open(path, "r", encoding="utf-8") as f:
            cached = json.load(f)
        if time.time() - float(cached.get("t", 0)) < ttl and isinstance(cached.get("data"), list):
            return cached["data"], float(cached["t"])
    except (OSError, ValueError, TypeError):
        pass
    return None, 0.0


def _save_papi_cache(path, data):
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"t": time.time(), "data": data}, f)
    except OSError as e:
        print("Cache OddsPapi non sauvegardé :", e)


def papi_tournaments(force=False):
    if not force and _papi_tournaments["data"] and time.time() - _papi_tournaments["t"] < 21600:
        return _papi_tournaments["data"]
    if not force:
        cached, stamp = _load_papi_cache(PAPI_TOURNAMENT_CACHE_FILE, 21600)
        if cached is not None:
            _papi_tournaments.update(t=stamp, data=cached)
            return cached
    data = papi_get("/tournaments", sportId=10, language="en")
    if not isinstance(data, list):
        raise RuntimeError("Réponse OddsPapi /tournaments inattendue")
    _papi_tournaments.update(t=time.time(), data=data)
    _save_papi_cache(PAPI_TOURNAMENT_CACHE_FILE, data)
    return data


def papi_markets(force=False):
    if not force and _papi_markets["data"] and time.time() - _papi_markets["t"] < 86400:
        return _papi_markets["data"]
    if not force:
        cached, stamp = _load_papi_cache(PAPI_MARKET_CACHE_FILE, 86400)
        if cached is not None:
            _papi_markets.update(t=stamp, data=cached)
            return cached
    data = papi_get("/markets", language="en")
    if not isinstance(data, list):
        raise RuntimeError("Réponse OddsPapi /markets inattendue")
    _papi_markets.update(t=time.time(), data=data)
    _save_papi_cache(PAPI_MARKET_CACHE_FILE, data)
    return data


def find_tournaments(query):
    tokens = [t for t in norm(query).split() if t not in ("league", "ligue", "championship", "championnat", "country", "pays")]
    if not tokens:
        return []
    all_items = papi_tournaments()
    found = []
    for t in all_items:
        hay = norm((t.get("categoryName") or "") + " " + (t.get("tournamentName") or ""))
        if all(x in hay for x in tokens):
            found.append(t)
    found.sort(key=lambda x: ((x.get("categoryName") or "").lower(), (x.get("tournamentName") or "").lower()))
    return found[:30]


def papi_fixtures(tournament):
    start = now_utc()
    end = start + timedelta(days=14)
    data = papi_get("/fixtures", **{"tournamentId": tournament["tournamentId"],
                    "from": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "to": end.strftime("%Y-%m-%dT%H:%M:%SZ"), "statusId": 0, "language": "en"})
    if not isinstance(data, list):
        raise RuntimeError("Réponse OddsPapi /fixtures inattendue")
    evs = []
    for f in data:
        kick = f.get("startTime")
        if not kick:
            continue
        try:
            if parse_t(kick) <= now_utc():
                continue
        except Exception:
            continue
        evs.append(normalize_event(
            "papi", f.get("fixtureId"), f.get("tournamentId") or tournament["tournamentId"],
            " - ".join(x for x in (f.get("categoryName") or tournament.get("categoryName"),
                                   f.get("tournamentName") or tournament.get("tournamentName")) if x),
            f.get("participant1Name"), f.get("participant2Name"), kick,
            has_odds=bool(f.get("hasOdds"))))
    evs.sort(key=lambda x: x["kickoff"])
    return evs[:30]


def papi_odds(fixture_id, bookmaker=None, force=False):
    key = (str(fixture_id), bookmaker or "")
    c = _papi_odds_cache.get(key)
    if not force and c and time.time() - c[0] < 45:
        return c[1]
    params = {"fixtureId": fixture_id, "oddsFormat": "decimal", "language": "en", "verbosity": 3}
    if bookmaker:
        params["bookmakers"] = bookmaker
    data = papi_get("/odds", **params)
    _papi_odds_cache[key] = (time.time(), data)
    return data


def _papi_market_kind(meta):
    name = norm(meta.get("marketName", ""))
    typ = norm(meta.get("marketType", ""))
    outs = {norm(x.get("outcomeName", "")) for x in meta.get("outcomes", [])}
    if typ == "1x2" or "full time result" in name or "match winner" in name:
        return "win"
    if ("over" in outs and "under" in outs) and ("total" in typ or "over under" in name or "total" in name):
        return "ou"
    if ("home" in outs and "away" in outs) and ("handicap" in typ or "handicap" in name):
        return "ah"
    return None


def papi_parse_bookmakers(data, market, historical=False):
    catalog = {str(x.get("marketId")): x for x in papi_markets() if int(x.get("sportId", 10) or 10) == 10}
    books = []
    source_books = data.get("bookmakers") if historical else data.get("bookmakerOdds")
    for slug, bookmaker in (source_books or {}).items():
        lines, updates = {}, []
        for market_id, market_data in (bookmaker.get("markets") or {}).items():
            meta = catalog.get(str(market_id))
            if not meta or _papi_market_kind(meta) != market or meta.get("period") not in (None, "fulltime"):
                continue
            try:
                line = float(meta.get("handicap") or 0)
            except (TypeError, ValueError):
                line = 0.0
            out_names = {str(x.get("outcomeId")): x.get("outcomeName", "") for x in meta.get("outcomes", [])}
            for outcome_id, outcome in (market_data.get("outcomes") or {}).items():
                name = norm(out_names.get(str(outcome_id), ""))
                if market == "win":
                    side = {"1": "Home", "home": "Home", "x": "Draw", "draw": "Draw", "2": "Away", "away": "Away"}.get(name)
                elif market == "ou":
                    side = "Over" if name == "over" else ("Under" if name == "under" else None)
                else:
                    side = "Home" if name in ("home", "1") else ("Away" if name in ("away", "2") else None)
                if not side:
                    continue
                players = outcome.get("players") or {}
                player = players.get("0")
                if isinstance(player, list):
                    player = max(player, key=lambda x: x.get("createdAt", "")) if player else None
                if not isinstance(player, dict) or not player.get("active", True):
                    continue
                try:
                    price = float(player.get("price"))
                except (TypeError, ValueError):
                    continue
                lines.setdefault(line, {})[side] = price
                stamp = (player.get("createdAt") if historical else
                         (player.get("bookmakerChangedAt") or player.get("changedAt")))
                if stamp:
                    updates.append(stamp)
        lines = complete(lines, market)
        if lines:
            books.append({"key": slug, "title": slug, "lines": lines,
                          "updated_at": max(updates) if updates else data.get("updatedAt")})
    books.sort(key=lambda b: b["title"].lower())
    return books


def papi_historical_odds(fixture_id, bookmaker):
    global _papi_hist_last
    wait = 3.0 - (time.time() - _papi_hist_last)
    if wait > 0:
        time.sleep(wait)
    data = papi_get("/historical-odds", billable=False, fixtureId=fixture_id, bookmakers=bookmaker)
    _papi_hist_last = time.time()
    return data


def papi_lines_for_match(m, force=False):
    papi_markets()
    historical = bool(state.get("papi_history_upcoming"))
    if historical:
        data = papi_historical_odds(m["id"], m["bm_key"])
    else:
        data = papi_odds(m["id"], bookmaker=m["bm_key"], force=force)
    books = papi_parse_bookmakers(data, m["market"], historical=historical)
    book = next((b for b in books if b["key"] == m["bm_key"]), None)
    m["bookmaker_updated_at"] = book.get("updated_at") if book else data.get("updatedAt")
    return book["lines"] if book else {}

# ---------- Événements The Odds API ----------
def gather(days):
    evs, warns = [], []
    if HAS_ODDS:
        try:
            evs = odds_events()
        except Exception as e:
            warns.append(f"The Odds API : {e}")
    now = now_utc()
    evs = [e for e in evs if parse_t(e["kickoff"]) > now]
    return evs, warns


def find_events(query):
    tokens = [t for t in norm(query).split()
              if t not in ("vs", "v", "contre", "et", "fc", "cf", "sc", "ac", "afc", "club")]
    if not tokens:
        return [], []
    evs, warns = gather(3)
    res = []
    for e in evs:
        hay = norm(e["home"] + " " + e["away"] + " " + e["comp"])
        if all(t in hay for t in tokens):
            res.append(e)
    res.sort(key=lambda e: e["kickoff"])
    return res[:10], warns


def papi_event_for(ev):
    """Retrouve le même match dans OddsPapi sans réutiliser l'identifiant d'une autre API."""
    if ev.get("src") == "papi":
        return ev
    if not HAS_ODDSPAPI:
        return None
    query = ev.get("comp", "")
    tournaments = find_tournaments(query) if query else []
    for tournament in tournaments[:5]:
        try:
            fixtures = papi_fixtures(tournament)
        except Exception as exc:
            print("Correspondance OddsPapi ignorée :", str(exc)[:160])
            continue
        found = next((item for item in fixtures if _event_matches(ev, item)), None)
        if found:
            return found
    return None


def fallback_events(ev):
    """Générateur paresseux : ne consulte le fournisseur suivant que si nécessaire."""
    yield ev
    mapping_event = ev
    if ev.get("src") == "odds" and HAS_ODDSPAPI:
        try:
            item = papi_event_for(ev)
            if item:
                mapping_event = item
                yield item
        except Exception as exc:
            yield {"_fallback_error": ("OddsPapi", str(exc))}
    if ev.get("src") in ("odds", "papi") and HAS_ODDFEEDS:
        try:
            item = oddfeeds_event_for(mapping_event)
            if item:
                yield item
        except Exception as exc:
            yield {"_fallback_error": ("OddFeeds", str(exc))}


def _fetch_books_from_source(ev, market, bookmaker_filter=None):
    if ev["src"] == "odds":
        data = api_get(f"/sports/{ev['lg']}/events/{ev['id']}/odds", regions=REGIONS,
                       markets=ODDS_MK[market], oddsFormat="decimal")
        books = []
        for b in data.get("bookmakers", []):
            if bookmaker_filter and not (squash(bookmaker_filter) in squash(b.get("title", "")) or
                                         squash(bookmaker_filter) in squash(b.get("key", ""))):
                continue
            lines = odds_lines(b, market, ev["home"])
            if lines:
                books.append(normalize_book("odds", ev, b["key"], b["title"], lines))
        return sorted(books, key=lambda b: b["title"].lower())
    if ev["src"] == "papi":
        papi_markets()
        data = papi_odds(ev["id"], bookmaker=bookmaker_filter)
        parsed = papi_parse_bookmakers(data, market)
        return [normalize_book("papi", ev, b["key"], b["title"], b["lines"], b.get("updated_at"))
                for b in parsed]
    if ev["src"] == "oddf":
        return oddfeeds_prematch_books(ev, market, bookmaker_filter)
    return []


def fetch_books(ev, market, bookmaker_filter=None):
    """Essaie les fournisseurs dans l'ordre, sans mélanger leurs identifiants."""
    errors = []
    large_papi_response = False
    for candidate in fallback_events(ev):
        if candidate.get("_fallback_error"):
            provider, message = candidate["_fallback_error"]
            errors.append(f"{provider} : {message}")
            continue
        try:
            books = _fetch_books_from_source(candidate, market, bookmaker_filter)
            if books:
                return books
        except PapiLargeResponse:
            large_papi_response = True
            continue
        except Exception as exc:
            errors.append(f"{SRC_NAME[candidate['src']]} : {exc}")
    if large_papi_response:
        raise PapiLargeResponse("La réponse OddsPapi est trop volumineuse; limite les bookmakers à 1–3 codes.")
    if errors:
        raise RuntimeError("Impossible de vérifier les cotes auprès des sources consultées : " +
                           " | ".join(errors[-3:]))
    return []


def fetch_specific_book(ev, market, bookmaker_name):
    """Recherche le même bookmaker chez les fournisseurs de repli, sans substitution."""
    first = True
    for candidate in fallback_events(ev):
        if first:
            first = False
            continue
        if candidate.get("_fallback_error"):
            provider, message = candidate["_fallback_error"]
            print(f"Recherche bookmaker {provider} :", message[:160])
            continue
        try:
            books = _fetch_books_from_source(candidate, market, bookmaker_name)
            book = find_book(books, bookmaker_name)
            if book:
                return book
        except Exception as exc:
            print(f"Recherche bookmaker {candidate['src']} :", str(exc)[:160])
    return None


def find_book(books, name):
    n = squash(name)
    if not n:
        return None
    return next((b for b in books if n in squash(b["title"]) or n in squash(b["key"])), None)

# ---------- OddFeeds : suivi en direct optionnel ----------
def oddfeeds_post(payload):
    global _oddf_last_call
    if not HAS_ODDFEEDS:
        raise RuntimeError("ODDFEEDS_KEY n'est pas configurée dans Render.")
    with _oddf_lock:
        wait = 6.1 - (time.time() - _oddf_last_call)  # maximum 10 requêtes/minute
        if wait > 0:
            time.sleep(wait)
        try:
            r = requests.post(ODDFEEDS,
                              headers={"Authorization": f"Bearer {ODDFEEDS_KEY}",
                                       "Content-Type": "application/json"},
                              json=payload, timeout=25)
        except requests.RequestException:
            raise RuntimeError("Erreur réseau vers OddFeeds") from None
        _oddf_last_call = time.time()
    try:
        body = r.json()
    except ValueError:
        body = {}
    if r.status_code != 200 or body.get("status") != "ok":
        msg = body.get("error") or body.get("message") or r.text[:160]
        raise RuntimeError(f"OddFeeds ({r.status_code}) : {msg}")
    return body.get("data")


def oddfeeds_countries(force=False):
    now = time.time()
    if not force and _oddf_cache["countries"] and now - _oddf_cache["countries_t"] < 21600:
        return _oddf_cache["countries"]
    data = oddfeeds_post({"prematch": True, "inplay": False})
    _oddf_cache.update(countries_t=now, countries=data or [])
    return _oddf_cache["countries"]


def oddfeeds_country_events(country_query, league_hint=None, max_leagues=6):
    """Découverte pré-match ciblée par pays; limite les appels pour protéger le quota."""
    if not HAS_ODDFEEDS:
        return []
    tokens = [x for x in norm(country_query).split() if x]
    if not tokens:
        return []
    countries = oddfeeds_countries()
    country = next((c for c in countries
                    if all(x in norm(c.get("name", "")) for x in tokens)), None)
    if not country:
        return []
    cid = str(country["id"])
    if cid not in _oddf_cache["leagues"]:
        _oddf_cache["leagues"][cid] = oddfeeds_post({"scope": "leagues", "tournament_ids": [country["id"]]}) or []
    leagues = [x for x in _oddf_cache["leagues"][cid]
               if int(x.get("prematch_matches_cnt", 0) or 0) > 0]
    if league_hint:
        wanted = set(norm(league_hint).split())
        leagues.sort(key=lambda x: len(wanted & set(norm(x.get("name", "")).split())), reverse=True)
        best = leagues[:1] if leagues and (wanted & set(norm(leagues[0].get("name", "")).split())) else []
        leagues = best
    else:
        leagues.sort(key=lambda x: int(x.get("prematch_matches_cnt", 0) or 0), reverse=True)
        leagues = leagues[:max_leagues]
    events = []
    end = now_utc() + timedelta(days=14)
    for league in leagues:
        lid = str(league["id"])
        cached = _oddf_cache["matches"].get(lid)
        if not cached or time.time() - cached[0] > 300:
            items = oddfeeds_post({"scope": "matches", "league_ids": [league["id"]]}) or []
            _oddf_cache["matches"][lid] = (time.time(), items)
        else:
            items = cached[1]
        for item in items:
            if not (item.get("active") or {}).get("prematch", 0):
                continue
            teams = item.get("teams") or {}
            try:
                kick = _oddf_dt(item.get("start")).isoformat()
                dt = parse_t(kick)
            except Exception:
                continue
            if not now_utc() < dt <= end:
                continue
            events.append(normalize_event(
                "oddf", item.get("id"), league.get("id"),
                f"{country.get('name', '')} - {league.get('name', '')}",
                teams.get("home"), teams.get("away"), kick,
                oddfeeds_match_id=int(item["id"]), country=country.get("name", "")))
    events.sort(key=lambda x: x["kickoff"])
    return events[:30]


def oddfeeds_search_events(query):
    """Accepte un pays seul ou une requête du type « India I-League » sans balayage mondial."""
    countries = oddfeeds_countries()
    q = norm(query)
    country = next((c for c in sorted(countries, key=lambda x: len(norm(x.get("name", ""))), reverse=True)
                    if norm(c.get("name", "")) and norm(c.get("name", "")) in q), None)
    if not country:
        return []
    remainder = q.replace(norm(country.get("name", "")), " ").strip()
    return oddfeeds_country_events(country.get("name", ""), league_hint=remainder or None)


def oddfeeds_event_for(ev):
    if ev.get("src") == "oddf":
        return ev
    item = oddfeeds_find_match(ev)
    teams = item.get("teams") or {}
    return normalize_event("oddf", item.get("id"), item.get("league_id"), ev.get("comp"),
                           teams.get("home") or ev.get("home"), teams.get("away") or ev.get("away"),
                           _oddf_dt(item.get("start")).isoformat(),
                           oddfeeds_match_id=int(item["id"]))


def oddfeeds_prematch_books(ev, market, bookmaker_filter=None):
    match_id = int(ev.get("oddfeeds_match_id") or ev["id"])
    data = oddfeeds_post({"scope": "odds", "match_ids": [match_id],
                          "odd_type_ids": [0, 1, 2, 3, 4, 8, 9], "odd_period_ids": [1]}) or {}
    rows = [r for r in (data.get("prematch") or []) if str(r.get("match_id")) == str(match_id)]
    grouped = {}
    for row in rows:
        bm = row.get("bookmaker") or {}
        if bm.get("id") is None or not bm.get("name"):
            continue
        grouped.setdefault(str(bm["id"]), {"id": str(bm["id"]), "name": bm["name"], "rows": []})["rows"].append(row)
    books = []
    for bm_id, bm in grouped.items():
        if bookmaker_filter and not (squash(bookmaker_filter) in squash(bm["name"]) or
                                     squash(bookmaker_filter) == bm_id):
            continue
        temp = {"src": "oddf", "bm_key": bm_id, "market": market,
                "bm_title": bm["name"], "home": ev["home"]}
        lines = complete(oddfeeds_lines(bm["rows"], temp), market)
        if lines:
            books.append(normalize_book("oddf", ev, bm_id, bm["name"], lines,
                                        max((r.get("datetime", "") for r in bm["rows"]), default=None)))
    books.sort(key=lambda x: x["title"].lower())
    return books


def _oddf_dt(value):
    dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _oddf_team_match(candidate, expected):
    a, b = squash(candidate), squash(expected)
    return bool(a and b and (a == b or a in b or b in a))


def oddfeeds_find_match(ev):
    """Relie l'événement existant à l'identifiant OddFeeds via pays/ligue/équipes/date."""
    if not HAS_ODDFEEDS:
        raise RuntimeError("La clé OddFeeds n'est pas configurée dans Render.")
    now = time.time()
    if not _oddf_cache["countries"] or now - _oddf_cache["countries_t"] > 21600:
        data = oddfeeds_post({"prematch": True, "inplay": True})
        _oddf_cache.update(countries_t=now, countries=data or [])
    countries = _oddf_cache["countries"]
    comp = norm(ev.get("comp", "") + " " + ev.get("lg", ""))
    country = None
    # La catégorie d'OddsPapi / le nom de compétition sert à cibler un seul pays.
    if ev.get("src") == "papi" and HAS_ODDSPAPI:
        try:
            t = next((x for x in papi_tournaments()
                      if str(x.get("tournamentId")) == str(ev.get("lg"))), None)
            if t:
                country_name = norm(t.get("categoryName", ""))
                country = next((c for c in countries if norm(c.get("name", "")) == country_name), None)
        except Exception:
            country = None
    if country is None:
        matches = [c for c in countries if norm(c.get("name", "")) and norm(c.get("name", "")) in comp]
        if matches:
            country = max(matches, key=lambda c: len(norm(c.get("name", ""))))
    if country is None:
        slug = norm(ev.get("lg", "")).replace(" ", "_")
        country_aliases = {
            "soccer_epl": "england", "soccer_england_league1": "england",
            "soccer_spain_la_liga": "spain", "soccer_italy_serie_a": "italy",
            "soccer_germany_bundesliga": "germany", "soccer_france_ligue_one": "france",
            "soccer_usa_mls": "usa", "soccer_india_super_league": "india",
            "soccer_japan_j_league": "japan", "soccer_australia_aleague": "australia",
            "soccer_brazil_campeonato": "brazil", "soccer_mexico_ligamx": "mexico",
            "soccer_netherlands_eredivisie": "netherlands", "soccer_portugal_primeira_liga": "portugal",
        }
        alias = country_aliases.get(slug)
        if alias:
            country = next((c for c in countries if alias in norm(c.get("name", ""))), None)
    if country is None:
        raise RuntimeError("Pays correspondant introuvable dans le catalogue OddFeeds; aucun balayage global coûteux n'a été lancé.")

    country_id = str(country["id"])
    if country_id not in _oddf_cache["leagues"]:
        _oddf_cache["leagues"][country_id] = oddfeeds_post({"scope": "leagues", "tournament_ids": [country["id"]]}) or []
    leagues = _oddf_cache["leagues"][country_id]
    target_names = []
    if ev.get("src") == "papi" and HAS_ODDSPAPI:
        t = next((x for x in papi_tournaments()
                  if str(x.get("tournamentId")) == str(ev.get("lg"))), None)
        if t:
            target_names.append(t.get("tournamentName", ""))
    target_names.append(ev.get("comp", ""))
    target_tokens = set(norm(" ".join(target_names)).split())
    target_tokens -= {"league", "liga", "division", "football", "soccer", "men", "women"}
    def score(league):
        name = set(norm(league.get("name", "")).split())
        return len(target_tokens & name) / max(1, len(target_tokens | name))
    ranked = sorted(leagues, key=score, reverse=True)
    candidates = [x for x in ranked if score(x) >= 0.25][:2]
    if not candidates:
        raise RuntimeError("Ligue correspondante introuvable dans le catalogue OddFeeds.")

    target_kick = _oddf_dt(ev["kickoff"])
    for league in candidates:
        lid = str(league["id"])
        cached = _oddf_cache["matches"].get(lid)
        if not cached or time.time() - cached[0] > 300:
            items = oddfeeds_post({"scope": "matches", "league_ids": [league["id"]]}) or []
            _oddf_cache["matches"][lid] = (time.time(), items)
        else:
            items = cached[1]
        for item in items:
            teams = item.get("teams") or {}
            if not (_oddf_team_match(teams.get("home", ""), ev["home"]) and
                    _oddf_team_match(teams.get("away", ""), ev["away"])):
                continue
            try:
                diff = abs((_oddf_dt(item.get("start")) - target_kick).total_seconds())
            except Exception:
                continue
            if diff <= 4 * 3600:
                return item
    raise RuntimeError("Match non retrouvé dans OddFeeds (équipes, ligue ou horaire différents).")


def oddfeeds_lines(rows, m):
    lines = {}
    target_bm = squash(m.get("bm_title", ""))
    for row in rows:
        bookmaker = row.get("bookmaker") or {}
        book = squash(bookmaker.get("name", ""))
        if m.get("src") == "oddf" and m.get("bm_key") is not None:
            if str(bookmaker.get("id", "")) != str(m["bm_key"]):
                continue
        if not book or not (book == target_bm or book in target_bm or target_bm in book):
            continue
        if not row.get("active", 1):
            continue
        try:
            if int(row.get("period_id", -1)) != 1 or int(row.get("back_lay_id", 0)) != 0 or int(row.get("order", 1)) != 1:
                continue
        except (TypeError, ValueError):
            continue
        try:
            typ = int(row.get("type_id"))
            price = float(row.get("price"))
            hc = float(row.get("hc") or 0)
        except (TypeError, ValueError):
            continue
        if price <= 1:
            continue
        if m["market"] == "win" and typ in (2, 3, 4) and abs(hc) < 1e-9:
            side = {2: "Home", 3: "Draw", 4: "Away"}[typ]
            lines.setdefault(0.0, {})[side] = price
        elif m["market"] == "ou" and typ in (8, 9):
            side = "Over" if typ == 8 else "Under"
            lines.setdefault(hc, {})[side] = price
        elif m["market"] == "ah" and typ in (0, 1):
            # Convertit les lignes comptées depuis le score en ligne équivalente au coup d'envoi.
            line = hc if typ == 0 else -hc
            if row.get("hc_as_draw"):
                points = (row.get("runtime") or {}).get("points") or {}
                try:
                    goal_diff = float(points.get("home", 0)) - float(points.get("away", 0))
                    line -= goal_diff
                except (TypeError, ValueError):
                    pass
            side = "Home" if typ == 0 else "Away"
            lines.setdefault(line, {})[side] = price
    return lines


def enable_live_monitoring(chat, mid):
    m = find_match(mid)
    if not m or m.get("chat") != chat:
        return send(chat, "Ce match n'est plus dans ta liste.")
    if not HAS_ODDFEEDS:
        m["live_enabled"] = False
        save_state()
        return send(chat, "⚠️ Suivi en direct non activé : la variable ODDFEEDS_KEY n'est pas configurée dans Render. La surveillance habituelle reste active.")
    try:
        found = ({"id": m["id"]} if m.get("src") == "oddf" else oddfeeds_find_match(m))
        m["oddfeeds_match_id"] = int(found["id"])
        m["live_enabled"] = True
        m["live_next_check"] = m["kickoff"]
        m["live_missing_warned"] = False
        save_state()
        send(chat, f"✅ Suivi OddFeeds programmé pour <b>{esc(m['home'])} vs {esc(m['away'])}</b>.\n"
                    "Il commencera au coup d'envoi, avec une vérification environ toutes les 5 minutes pour préserver le quota gratuit.")
    except Exception as e:
        m["live_enabled"] = False
        save_state()
        send(chat, f"⚠️ Suivi en direct indisponible pour ce match : {esc(e)}\nLa surveillance habituelle reste active.")


def run_live_checks():
    now = now_utc()
    with lock:
        due = [m for m in state["matches"] if m.get("live_enabled") and not m.get("paused")
               and m.get("oddfeeds_match_id") and _oddf_dt(m["kickoff"]) <= now
               and (not m.get("live_next_check") or parse_t(m["live_next_check"]) <= now)]
    if not due:
        return
    # Une requête peut contenir jusqu'à 25 identifiants sur l'offre gratuite.
    for start in range(0, len(due), 25):
        batch = due[start:start + 25]
        ids = [m["oddfeeds_match_id"] for m in batch]
        try:
            data = oddfeeds_post({"scope": "odds", "match_ids": ids,
                                  "odd_type_ids": [0, 1, 2, 3, 4, 8, 9],
                                  "odd_period_ids": [1]})
            prematch = data.get("prematch") or []
            inplay = data.get("inplay") or []
        except Exception as e:
            print("Erreur vérification OddFeeds :", str(e)[:180])
            for m in batch:
                m["live_next_check"] = (now + timedelta(minutes=5)).isoformat()
            continue
        for m in batch:
            started = _oddf_dt(m["kickoff"]) <= now
            source_rows = [r for r in (inplay if started else prematch)
                           if str(r.get("match_id")) == str(m["oddfeeds_match_id"])]
            lines = oddfeeds_lines(source_rows, m)
            m["live_next_check"] = (now + timedelta(minutes=5)).isoformat()
            if lines:
                m["alert_source"] = "OddFeeds"
                apply_snapshot(m, lines)
            elif started and not m.get("live_missing_warned"):
                m["live_missing_warned"] = True
                send(m["chat"], f"ℹ️ OddFeeds ne retourne pas actuellement le bookmaker/marché suivi pour "
                                f"<b>{esc(m['home'])} vs {esc(m['away'])}</b>. Le bot continue à vérifier, sans remplacer le bookmaker.")
    save_state()


# ---------- Alertes et surveillance ----------
def log_alert(m, side, ref, cur, drop):
    with lock:
        state["alerts"].append({
            "d": now_utc().strftime("%Y-%m-%d"), "t": hhmm(now_utc()),
            "txt": f"{m['home']} vs {m['away']} — {sel_label(m['market'], m['line'], side)} : "
                   f"{ref:.2f} → {cur:.2f} (-{drop:.0f}%)"})
        state["alerts"] = state["alerts"][-30:]


def build_alert(m, side, cur, drop, signal):
    ref = m["ref"][side]
    lab = sel_label(m["market"], m["line"], side)
    head = ("🚨 <b>SIGNAL — BAISSE DE COTE</b>" if signal
            else "⚠️ <b>PRÉ-ALERTE — COTE EN BAISSE</b>")
    table = f"Heure  Cote ({lab})\n"
    for row in m["history"]:
        odd = row[1].get(side)
        if odd is not None:
            table += f"{row[0]:<6} {odd:.2f}\n"
    return (
        f"{head}\n\n"
        f"🏆 {esc(m['comp'])}\n"
        f"⚽ <b>{esc(m['home'])} vs {esc(m['away'])}</b>\n"
        f"🏦 {esc(m['bm_title'])} ({esc(m.get('alert_source') or SRC_NAME[m['src']])})\n"
        f"📊 Marché : {MK_SHORT[m['market']]} — {esc(lab)}\n"
        f"📉 Cote : {ref:.2f} → {cur:.2f} (-{drop:.0f}%)\n"
        f"🕐 {m['ref_hhmm']} : {ref:.2f}  |  {hhmm(now_utc())} : {cur:.2f}\n"
        f"⏰ Coup d'envoi : {hhmm(parse_t(m['kickoff']))} GMT\n\n"
        f"<pre>{esc(table)}</pre>"
    )


def interval_for(minutes_to_kickoff, src):
    if src == "oddf":
        # OddFeeds Free est limité à 1 000 requêtes/mois : intervalle espacé avant le direct.
        if minutes_to_kickoff > 240:
            return 120
        if minutes_to_kickoff > 60:
            return 60
        return 15
    if src == "papi":
        steps = (30, 15, 10) if state.get("papi_history_upcoming") else (240, 90, 30)
        if minutes_to_kickoff > 240:
            return steps[0]
        if minutes_to_kickoff > 90:
            return steps[1]
        return steps[2]
    steps = (120, 60, 20)
    if minutes_to_kickoff > 240:
        return steps[0]
    if minutes_to_kickoff > 60:
        return steps[1]
    return steps[2]

def ask_continue_monitoring(m, reset=False):
    """Demande si la surveillance doit continuer; état et échéance persistés par match."""
    now = now_utc()
    conf = m.get("confirmation")
    if conf and conf.get("deadline"):
        # Une nouvelle alerte sur le même match remet le délai à 5 minutes.
        conf["minutes"] = 5
        conf["deadline"] = (now + timedelta(minutes=5)).isoformat()
    else:
        conf = {"id": int(time.time() * 1000), "minutes": 10,
                "deadline": (now + timedelta(minutes=10)).isoformat()}
        m["confirmation"] = conf
    mid, cid = m["mid"], conf["id"]
    send(m["chat"],
         f"❓ <b>Continuer la surveillance ?</b>\n⚽ {esc(m['home'])} vs {esc(m['away'])}\n"
         "La surveillance continue pendant l'attente. Sans réponse, elle sera arrêtée automatiquement.",
         kb([[btn("✅ Oui, continuer", f"cmy:{mid}:{cid}"),
              btn("⛔ Non, arrêter", f"cmn:{mid}:{cid}")]]))


def process_expired_confirmations():
    now = now_utc()
    expired_items = []
    with lock:
        for m in list(state["matches"]):
            conf = m.get("confirmation")
            if conf and conf.get("deadline"):
                try:
                    if parse_t(conf["deadline"]) <= now:
                        state["matches"].remove(m)
                        expired_items.append(m)
                except (ValueError, TypeError):
                    m.pop("confirmation", None)
    for m in expired_items:
        minutes = (m.get("confirmation") or {}).get("minutes", 10)
        send(m["chat"], f"⏱️ Aucun retour après {minutes} minutes. Surveillance arrêtée pour "
                        f"<b>{esc(m['home'])} vs {esc(m['away'])}</b>.")
    if expired_items:
        save_state()


def resolve_monitoring_confirmation(chat, mid, conf_id, keep):
    m = find_match(mid)
    if not m or m.get("chat") != chat:
        return send(chat, "Cette surveillance n'est plus active.")
    conf = m.get("confirmation")
    if not conf or str(conf.get("id")) != str(conf_id):
        return send(chat, "Cette demande de confirmation n'est plus valide.")
    m.pop("confirmation", None)
    if keep:
        send(chat, f"✅ Surveillance maintenue : <b>{esc(m['home'])} vs {esc(m['away'])}</b>.")
    else:
        with lock:
            if m in state["matches"]:
                state["matches"].remove(m)
        send(chat, f"⛔ Surveillance arrêtée : <b>{esc(m['home'])} vs {esc(m['away'])}</b>.")
    save_state()


def apply_snapshot(m, lines):
    """lines : {ligne: {côté: cote}} du bookmaker suivi. Retourne {côté: cote} ou None."""
    if m["line"] not in lines:
        if not m.get("line_warned"):
            m["line_warned"] = True
            dispo = ", ".join(f"{p:g}" for p in sorted(lines)) or "aucune"
            send(m["chat"], f"ℹ️ {esc(m['bm_title'])} ne propose plus la ligne suivie pour "
                            f"{esc(m['home'])} vs {esc(m['away'])} ({MK_SHORT[m['market']]}). "
                            f"Lignes actuelles : {dispo}.")
        return None
    m["line_warned"] = False
    cur = lines[m["line"]]
    m["history"].append([hhmm(now_utc()), {s: cur.get(s) for s in m["sides"]}])
    m["history"] = m["history"][-6:]
    pre, sig = state["pre"], state["sig"]
    for side in m["sides"]:
        c, ref = cur.get(side), m["ref"][side]
        if c is None:
            continue
        drop = (ref - c) / ref * 100
        lvl = int(drop // 5 * 5) if drop >= pre else 0
        if lvl > m["level"][side]:
            m["level"][side] = lvl
            log_alert(m, side, ref, c, drop)
            send(m["chat"], build_alert(m, side, c, drop, lvl >= sig), match_markup(m))
            ask_continue_monitoring(m)
    return cur


def odds_event_lines(m, ev):
    if not ev:
        return {}
    bm = next((b for b in ev.get("bookmakers", []) if b["key"] == m["bm_key"]), None)
    return odds_lines(bm, m["market"], m["home"]) if bm else {}


def run_oddf_prematch_checks(matches, now):
    """Surveille les matchs OddFeeds en lots, sans mélanger leurs IDs avec ceux des autres APIs."""
    for start in range(0, len(matches), 25):
        batch = matches[start:start + 25]
        ids = []
        for m in batch:
            try:
                ids.append(int(m["id"]))
            except (TypeError, ValueError):
                m["next_check"] = (now + timedelta(minutes=60)).isoformat()
        if not ids:
            continue
        try:
            data = oddfeeds_post({"scope": "odds", "match_ids": ids,
                                  "odd_type_ids": [0, 1, 2, 3, 4, 8, 9], "odd_period_ids": [1]}) or {}
            rows = data.get("prematch") or []
            for m in batch:
                if str(m["id"]) not in {str(x) for x in ids}:
                    continue
                own_rows = [r for r in rows if str(r.get("match_id")) == str(m["id"])]
                lines = oddfeeds_lines(own_rows, m)
                mins = (parse_t(m["kickoff"]) - now).total_seconds() / 60
                m["next_check"] = min(now + timedelta(minutes=interval_for(mins, "oddf")),
                                      parse_t(m["kickoff"])).isoformat()
                if lines:
                    apply_snapshot(m, complete(lines, m["market"]))
        except Exception as exc:
            print("Erreur surveillance pré-match OddFeeds :", str(exc)[:180])
            for m in batch:
                m["next_check"] = (now + timedelta(minutes=60)).isoformat()


def run_checks():
    process_expired_confirmations()
    now = now_utc()
    with lock:
        gone = [m for m in state["matches"]
                if parse_t(m["kickoff"]) <= now and
                (not m.get("live_enabled") or now >= parse_t(m["kickoff"]) + timedelta(hours=3))]
        for m in gone:
            state["matches"].remove(m)
        due = [m for m in state["matches"]
               if not m.get("paused") and parse_t(m["kickoff"]) > now
               and parse_t(m["next_check"]) <= now]
    for m in gone:
        send(m["chat"], f"⏹️ Surveillance terminée : <b>{esc(m['home'])} vs {esc(m['away'])}</b>")
    oddf_due = [m for m in due if m.get("src") == "oddf"]
    if oddf_due:
        run_oddf_prematch_checks(oddf_due, now)
    groups = {}
    for m in due:
        if m.get("src") == "oddf":
            continue
        key = (("odds", m["lg"], m["bm_key"]) if m["src"] == "odds"
               else ("papi", m["id"], m["bm_key"]))
        groups.setdefault(key, []).append(m)
    for key, ms in groups.items():
        src = key[0]
        with lock:
            roll_day()
            if src == "odds":
                rem = state["credits"]
                over = state["used_today"] >= daily_cap() or (rem is not None and rem <= 3)
                warned = state["warned_day"] == state["day"]
            else:
                rem = state.get("papi_rem")
                over = rem is not None and rem <= 1
                month = now.strftime("%Y-%m")
                warned = state.get("warned_papi_month") == month
        if over:
            for m in ms:
                m["next_check"] = (now + timedelta(minutes=60)).isoformat()
            if not warned:
                with lock:
                    if src == "odds":
                        state["warned_day"] = state["day"]
                    else:
                        state["warned_papi_month"] = now.strftime("%Y-%m")
                send(ms[0]["chat"], f"⚠️ Budget de {SRC_NAME[src]} atteint : les vérifications reprendront plus tard (voir 💳 Crédits).")
            continue
        try:
            if src == "odds":
                data = api_get(f"/sports/{key[1]}/odds", bookmakers=key[2],
                               markets=",".join(sorted({ODDS_MK[m["market"]] for m in ms})), oddsFormat="decimal")
                by_id = {e["id"]: e for e in data}
                snaps = {m["mid"]: odds_event_lines(m, by_id.get(m["id"])) for m in ms}
            else:
                papi_markets()
                historical = bool(state.get("papi_history_upcoming"))
                if historical:
                    data = papi_historical_odds(key[1], key[2])
                else:
                    data = papi_odds(key[1], bookmaker=key[2], force=True)
                snaps = {}
                for m in ms:
                    books = papi_parse_bookmakers(data, m["market"], historical=historical)
                    book = next((b for b in books if b["key"] == m["bm_key"]), None)
                    m["bookmaker_updated_at"] = book.get("updated_at") if book else data.get("updatedAt")
                    snaps[m["mid"]] = book["lines"] if book else {}
        except Exception as e:
            print("Erreur vérification :", e)
            for m in ms:
                m["next_check"] = (now + timedelta(minutes=10)).isoformat()
            continue
        for m in ms:
            mins = (parse_t(m["kickoff"]) - now).total_seconds() / 60
            m["next_check"] = min(now + timedelta(minutes=interval_for(mins, m["src"])),
                                  parse_t(m["kickoff"])).isoformat()
            apply_snapshot(m, snaps[m["mid"]])
    if due or gone:
        save_state()

def scheduler():
    while True:
        try:
            run_checks()
            run_live_checks()
        except Exception as e:
            print("Erreur scheduler :", e)
        time.sleep(30)


# ---------- Programmation d'un match ----------
def expired(chat):
    send(chat, "⌛ Action expirée. Recommence avec « ➕ Programmer un match ».")


def legend():
    labels = [f"{SRC_ICON[src]} {SRC_NAME[src]}" for src, enabled in
              (("odds", HAS_ODDS), ("papi", HAS_ODDSPAPI), ("oddf", HAS_ODDFEEDS)) if enabled]
    return "\n" + " • ".join(labels) if labels else ""


def start_program(chat):
    pending[chat] = {"step": "search"}
    send(chat, "✍️ Écris le nom d'un pays ou d'une ligue pour rechercher les matchs.\n"
               "Pour cibler une ligue OddFeeds, indique le pays et la ligue (ex. <code>India I-League</code>).\n"
               "Exemples : <code>Malta</code>, <code>India</code>, <code>Bhutan</code>, <code>Premier League</code>.")


def show_tournaments(chat, tournaments, query):
    if not tournaments:
        send(chat, f"Aucune ligue OddsPapi trouvée pour <b>{esc(query)}</b>. Essaie un pays ou un autre nom de ligue.")
        return
    pending[chat] = {"step": "tournaments", "tournaments": tournaments}
    rows = []
    for i, t in enumerate(tournaments):
        label = f"{t.get('categoryName', '')} — {t.get('tournamentName', '')}".strip(" —")[:60]
        rows.append([btn(label, f"tp:{i}")])
    rows.append([btn("❌ Annuler", "cancel")])
    send(chat, "🌍 <b>Ligues trouvées</b> — touche une compétition pour voir ses matchs :", kb(rows))


def do_search(chat, query):
    send(chat, "🔎 Recherche dans les fournisseurs de données (The Odds API → OddsPapi → OddFeeds)...")
    reports = []
    if HAS_ODDS:
        try:
            events, warns = find_events(query)
            if events:
                return show_events(chat, events, "🔹 The Odds API — touche le match :")
            reports.extend(warns)
        except Exception as exc:
            reports.append(f"The Odds API : {exc}")
    if HAS_ODDSPAPI:
        try:
            tournaments = find_tournaments(query)
            if tournaments:
                return show_tournaments(chat, tournaments, query)
        except Exception as exc:
            reports.append(f"OddsPapi : {exc}")
    if HAS_ODDFEEDS:
        try:
            events = oddfeeds_search_events(query)
            if events:
                return show_events(chat, events, "📡 OddFeeds — touche le match :")
        except Exception as exc:
            reports.append(f"OddFeeds : {exc}")
    detail = "\n".join(f"• {esc(x)}" for x in reports[-3:])
    send(chat, f"Aucun match ou championnat correspondant trouvé pour <b>{esc(query)}</b>." +
         (f"\n\nSources consultées :\n{detail}" if detail else ""))


def pick_tournament(chat, idx):
    p = pending.get(chat)
    if not p or p.get("step") != "tournaments" or not 0 <= idx < len(p["tournaments"]):
        return expired(chat)
    tournament = p["tournaments"][idx]
    send(chat, f"🔎 Recherche des matchs de {esc(tournament.get('tournamentName', 'cette ligue'))}...")
    source_error = None
    try:
        evs = papi_fixtures(tournament)
    except Exception as e:
        source_error = str(e)
        evs = []
    if not evs and HAS_ODDFEEDS:
        try:
            evs = oddfeeds_country_events(tournament.get("categoryName", ""),
                                          league_hint=tournament.get("tournamentName", ""))
        except Exception as exc:
            print("Fallback OddFeeds après OddsPapi :", str(exc)[:160])
    if not evs:
        message = "Aucun match à venir trouvé dans cette compétition chez les fournisseurs consultés."
        if source_error:
            message += f"\nOddsPapi : {esc(source_error)}"
        return send(chat, message)
    show_events(chat, evs, "🔸/📡 Fournisseurs disponibles — touche le match :")

def show_events(chat, evs, title):
    pending[chat] = {"step": "events", "choices": evs}
    rows = []
    for i, e in enumerate(evs):
        dt = parse_t(e["kickoff"])
        label = f"{SRC_ICON[e['src']]} {dt.strftime('%d/%m %H:%M')} {e['home']} - {e['away']}"[:60]
        rows.append([btn(label, f"ev:{i}")])
    rows.append([btn("❌ Annuler", "cancel")])
    send(chat, title + legend(), kb(rows))




def comps_markup(p):
    rows = []
    for i, (name, evs) in enumerate(p["comps"]):
        star = "✔⭐" if name in state["favs"] else "⭐"
        rows.append([btn(f"{name} ({len(evs)})"[:40], f"cp:{i}"), btn(star, f"fv:{i}")])
    if p["view"] == "favs":
        rows.append([btn("🌍 Toutes les compétitions", "allc")])
    rows.append([btn("❌ Fermer", "cancel")])
    return kb(rows)


def show_comps(chat, allcomps, view):
    comps = [c for c in allcomps if c[0] in state["favs"]] if view == "favs" else allcomps[:30]
    p = {"step": "comps", "all": allcomps, "view": view, "comps": comps}
    pending[chat] = p
    title = ("⭐ <b>Tes championnats</b> (24 h)" if view == "favs"
             else "🌍 <b>Toutes les compétitions</b> (24 h)\nTouche ⭐ pour ajouter un championnat à tes favoris.")
    send(chat, title + legend(), comps_markup(p))


def cmd_day(chat):
    send(chat, "🔎 Recherche des matchs des prochaines 24 h...")
    evs, warns = gather(2)
    for w in warns:
        send(chat, f"⚠️ {esc(w)}")
    lim = now_utc() + timedelta(hours=24)
    comps = {}
    for e in evs:
        if parse_t(e["kickoff"]) <= lim:
            comps.setdefault(e["comp"], []).append(e)
    if not comps:
        send(chat, "Aucun match dans les prochaines 24 h.")
        return
    allcomps = [(n, sorted(v, key=lambda e: e["kickoff"]))
                for n, v in sorted(comps.items(), key=lambda kv: (-len(kv[1]), kv[0]))]
    if state["favs"]:
        if any(n in state["favs"] for n, _ in allcomps):
            return show_comps(chat, allcomps, "favs")
        send(chat, "Aucun match de tes championnats dans les 24 h. Voici toutes les compétitions :")
    show_comps(chat, allcomps, "all")


def show_market_buttons(chat):
    p = pending[chat]
    ev = p["event"]
    cost = (f"{len(REGIONS.split(','))} crédit(s) The Odds API par marché" if ev["src"] == "odds"
            else ("1 requête OddsPapi (catalogue des marchés : 1 requête unique si non chargé)"
                  if ev["src"] == "papi" else "1 requête OddFeeds par lot de matchs"))
    rows = []
    L = state.get("last")
    if L:
        rows.append([btn(f"🔁 Même choix : {MK_SHORT[L['market']]} • {L['bm_title']}"[:60], "same")])
    rows += [[btn("🏆 Victoire (V1/Nul/V2)", "mk:win")],
             [btn("⚽ Over/Under", "mk:ou")],
             [btn("⚖️ Handicap", "mk:ah")],
             [btn("❌ Annuler", "cancel")]]
    send(chat, f"✅ {fmt_event(ev)}\nSource : {SRC_NAME[ev['src']]}\n\n"
               f"Quel marché surveiller ? (coût : {cost})", kb(rows))


def pick_event(chat, idx):
    p = pending.get(chat)
    if not p or p.get("step") != "events" or not 0 <= idx < len(p["choices"]):
        return expired(chat)
    pending[chat] = {"step": "mk", "event": p["choices"][idx]}
    show_market_buttons(chat)


def pick_market(chat, market, same=False):
    p = pending.get(chat)
    if not p or p.get("step") != "mk":
        return expired(chat)
    ev = p["event"]
    send(chat, "🔎 Vérification des bookmakers...")
    try:
        books = fetch_books(ev, market)
    except PapiLargeResponse:
        if HAS_ODDSPAPI:
            pending[chat] = {"step": "papi_bm_filter", "event": ev, "market": market}
            return send(chat, "⚠️ La réponse OddsPapi est trop volumineuse. Pour limiter les données, écris 1 à 3 codes de bookmakers séparés par des virgules (ex. <code>pinnacle,bet365,1xbet</code>).")
        return send(chat, "⚠️ Réponse trop volumineuse.")
    except Exception as e:
        send(chat, f"⚠️ {esc(e)}")
        return show_market_buttons(chat)
    if not books:
        send(chat, "Aucun bookmaker ne propose ce marché pour ce match. Essaie un autre marché.")
        return show_market_buttons(chat)
    books_event = books[0].get("event", ev) if books else ev
    pending[chat] = {"step": "bm", "event": books_event, "market": market, "bms": books}
    if same:
        last_book = (state.get("last") or {}).get("bm_title", "")
        b = find_book(books, last_book)
        if not b and last_book:
            b = fetch_specific_book(books_event, market, last_book)
        if b:
            return pick_bm(chat, b, same=True)
    d = state.get("bm_default")
    if d:
        b = find_book(books, d)
        if not b:
            b = fetch_specific_book(books_event, market, d)
        if b:
            return pick_bm(chat, b)
        send(chat, f"ℹ️ Ton bookmaker par défaut ({esc(d)}) ne propose pas ce marché pour ce match.")
    show_bm_buttons(chat)


def show_bm_buttons(chat):
    p = pending[chat]
    rows, row = [], []
    for i, b in enumerate(p["bms"]):
        row.append(btn(b["title"], f"bk:{i}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([btn("📊 Comparer les bookmakers", "cmp")])
    rows.append([btn("❌ Annuler", "cancel")])
    send(chat, f"🏦 <b>{MK_SHORT[p['market']]}</b> — quel bookmaker surveiller ?\n"
               "Touche un bouton, ou écris son nom.", kb(rows))


def cmd_compare(chat):
    p = pending.get(chat)
    if not p or p.get("step") != "bm":
        return expired(chat)
    market, bms = p["market"], p["bms"]
    count = {}
    for b in bms:
        for pt in b["lines"]:
            count[pt] = count.get(pt, 0) + 1
    ref = max(count, key=lambda x: (count[x], -abs(x)))
    cols = cols_for(market)
    table = "Bookmaker       " + " ".join(f"{side_name(market, s):<5}" for s in cols) + "\n"
    rows = [(b["title"], b["lines"][ref]) for b in bms if ref in b["lines"]]
    rows.sort(key=lambda r: -r[1].get(cols[0], 0))
    for name, d in rows:
        table += f"{name[:14]:<14} " + " ".join(f"{d.get(s, 0):<5.2f}" for s in cols) + "\n"
    ligne = "" if market == "win" else f" — ligne {sel_label(market, ref, cols[0])}"
    send(chat, f"📊 <b>Comparaison{ligne}</b> (déjà payée, rien en plus)\n<pre>{esc(table)}</pre>")


def pick_bm(chat, b, same=False):
    p = pending[chat]
    if b.get("event"):
        p["event"] = b["event"]
    p["bm"] = b
    market, lines = p["market"], sorted(b["lines"])
    L = state.get("last") or {}
    if market == "win":
        p["line"] = lines[0]
    elif same:
        target = L.get("line", lines[0])
        p["line"] = min(lines, key=lambda x: abs(x - target))
    elif len(lines) == 1:
        p["line"] = lines[0]
    else:
        p["line_list"] = lines
        p["step"] = "line"
        rows = []
        for i, pt in enumerate(lines):
            lab = f"{pt:g}" if market == "ou" else f"Dom {sgn(pt)} / Ext {sgn(-pt)}"
            rows.append([btn(f"{lab} ({odds_txt(market, b['lines'][pt])})"[:60], f"ln:{i}")])
        rows.append([btn("❌ Annuler", "cancel")])
        send(chat, f"🏦 <b>{esc(b['title'])}</b> propose plusieurs lignes. Laquelle suivre ?", kb(rows))
        return
    if same and L.get("side"):
        return ask_confirm(chat, L["side"])
    ask_side(chat)


def ask_side(chat):
    p = pending[chat]
    p["step"] = "side"
    d = p["bm"]["lines"][p["line"]]
    rows, row = [], []
    for code, lab in side_options(p["market"]):
        row.append(btn(lab, f"sd:{code}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([btn("❌ Annuler", "cancel")])
    ligne = "" if p["market"] == "win" else f" — ligne {sel_label(p['market'], p['line'], cols_for(p['market'])[0])}"
    send(chat, f"🏦 <b>{esc(p['bm']['title'])}</b>{ligne}\n{odds_txt(p['market'], d)}\n\n"
               "Quel côté surveiller ?", kb(rows))


def ask_confirm(chat, side):
    p = pending[chat]
    p["side"] = side
    p["step"] = "confirm"
    ev, b, market = p["event"], p["bm"], p["market"]
    d = b["lines"][p["line"]]
    sides = expand_sides(market, side)
    suivi = " | ".join(f"{sel_label(market, p['line'], s)} {d[s]:.2f}" for s in sides)
    send(chat, f"📝 <b>Récapitulatif</b>\n⚽ {fmt_event(ev)}\n🏦 {esc(b['title'])} ({SRC_NAME[ev['src']]})\n"
               f"📊 {MK_SHORT[market]}\n🎯 Suivi : {suivi}\n\n"
               f"Pré-alerte à {state['pre']} %, signal à {state['sig']} %.",
         kb([[btn("✅ Confirmer", "ok"), btn("❌ Annuler", "cancel")]]))


def confirm_match(chat):
    p = pending.get(chat)
    if not p or p.get("step") != "confirm":
        return expired(chat)
    ev, b, market, line = p["event"], p["bm"], p["market"], p["line"]
    d = b["lines"][line]
    sides = expand_sides(market, p["side"])
    now = now_utc()
    mins = (parse_t(ev["kickoff"]) - now).total_seconds() / 60
    with lock:
        mid = state["next_mid"]
        state["next_mid"] += 1
        m = {
            "mid": mid, "src": ev["src"], "id": ev["id"], "lg": ev["lg"], "comp": ev["comp"],
            "home": ev["home"], "away": ev["away"], "kickoff": ev["kickoff"],
            "market": market, "bm_key": b["key"], "bm_title": b["title"], "chat": chat,
            "line": line, "sides": sides, "ref": {s: d[s] for s in sides}, "ref_hhmm": hhmm(now),
            "bookmaker_updated_at": b.get("updated_at"),
            "history": [[hhmm(now), {s: d[s] for s in sides}]], "level": {s: 0 for s in sides},
            "paused": False, "live_enabled": False,
            "next_check": min(now + timedelta(minutes=interval_for(mins, ev["src"])),
                              parse_t(ev["kickoff"])).isoformat(),
        }
        state["matches"].append(m)
        state["last"] = {"market": market, "bm_title": b["title"], "side": p["side"], "line": line}
    save_state()
    pending.pop(chat, None)
    suivi = " | ".join(f"{sel_label(market, line, s)} {m['ref'][s]:.2f}" for s in sides)
    send(chat, f"👀 <b>Surveillance programmée</b>\n⚽ {esc(m['home'])} vs {esc(m['away'])}\n"
               f"🏦 {esc(m['bm_title'])} — {MK_SHORT[market]}\n🕐 Cotes de départ à {m['ref_hhmm']} : {suivi}",
         match_markup(m))
    send(chat, "📡 <b>Souhaites-tu aussi activer le suivi des cotes en direct avec OddFeeds pour ce match ?</b>\n"
               "Cela n'active pas automatiquement les autres matchs.",
         kb([[btn("✅ Oui, activer", f"livey:{mid}"), btn("❌ Non, laisser désactivé", f"liven:{mid}")]]))


# ---------- Autres actions ----------
def find_match(mid):
    with lock:
        return next((m for m in state["matches"] if m["mid"] == mid), None)


def cmd_list(chat):
    with lock:
        ms = list(state["matches"])
    if not ms:
        send(chat, "Aucun match surveillé.")
        return
    send(chat, f"📋 <b>{len(ms)} match(s) surveillé(s)</b>",
         kb([[btn("⏸️ Tout mettre en pause", "pzall"), btn("▶️ Tout reprendre", "rsall")]]))
    for m in ms:
        last = m["history"][-1][1]
        lignes = "\n".join(
            f"{sel_label(m['market'], m['line'], s)} : {m['ref'][s]:.2f} → "
            f"{(last.get(s) or m['ref'][s]):.2f}" for s in m["sides"])
        etat = " ⏸️ en pause" if m.get("paused") else ""
        send(chat, f"⚽ <b>{esc(m['home'])} vs {esc(m['away'])}</b>{etat}\n"
                   f"🏦 {esc(m['bm_title'])} — {MK_SHORT[m['market']]} "
                   f"({SRC_NAME[m['src']]})\n⏰ {hhmm(parse_t(m['kickoff']))} GMT\n{lignes}",
             match_markup(m))


def src_cost_txt(m):
    if m["src"] == "odds":
        rem = state["credits"]
        return f"Coût : 1 crédit. Crédits restants : <b>{'inconnu' if rem is None else rem}</b>."
    if m["src"] == "oddf":
        return "Coût : 1 requête OddFeeds (partagée par lots de 25 matchs au maximum)."
    rem = state.get("papi_rem")
    return f"Coût : 1 requête OddsPapi. Quota mensuel restant : <b>{'inconnu' if rem is None else rem}</b>."


def ask_check(chat, mid):
    m = find_match(mid)
    if not m:
        send(chat, "Ce match n'est plus surveillé.")
        return
    send(chat, f"🔄 Vérifier <b>{esc(m['home'])} vs {esc(m['away'])}</b> maintenant ?\n{src_cost_txt(m)}",
         kb([[btn("✅ Oui, vérifier", f"chkok:{mid}"), btn("❌ Non", "no")]]))


def do_check(chat, mid):
    m = find_match(mid)
    if not m:
        send(chat, "Ce match n'est plus surveillé.")
        return
    try:
        if m["src"] == "odds":
            rem = state["credits"]
            if rem is not None and rem <= 1:
                return send(chat, "⚠️ Plus assez de crédits pour vérifier.")
            data = api_get(f"/sports/{m['lg']}/odds", bookmakers=m["bm_key"],
                           markets=ODDS_MK[m["market"]], oddsFormat="decimal")
            ev = next((e for e in data if e["id"] == m["id"]), None)
            lines = odds_event_lines(m, ev)
        elif m["src"] == "papi":
            if state.get("papi_rem") is not None and state["papi_rem"] <= 1:
                return send(chat, "⚠️ Plus assez de requêtes mensuelles OddsPapi.")
            lines = papi_lines_for_match(m, force=True)
        else:
            data = oddfeeds_post({"scope": "odds", "match_ids": [int(m["id"])],
                                  "odd_type_ids": [0, 1, 2, 3, 4, 8, 9], "odd_period_ids": [1]}) or {}
            rows = [r for r in (data.get("prematch") or []) if str(r.get("match_id")) == str(m["id"])]
            lines = complete(oddfeeds_lines(rows, m), m["market"])
    except Exception as e:
        return send(chat, f"⚠️ {esc(e)}")
    cur = apply_snapshot(m, lines)
    save_state()
    if not cur:
        return send(chat, "Cotes indisponibles pour le moment.")
    txt = "\n".join(
        f"{sel_label(m['market'], m['line'], s)} : {m['ref'][s]:.2f} → {cur[s]:.2f} "
        f"({(cur[s] - m['ref'][s]) / m['ref'][s] * 100:+.0f}%)" for s in m["sides"] if cur.get(s))
    update_txt = ""
    if m["src"] == "papi" and m.get("bookmaker_updated_at"):
        try:
            stamp = parse_t(m["bookmaker_updated_at"])
            update_txt = f"\n🕒 Dernière mise à jour bookmaker : {stamp.strftime('%d/%m %H:%M:%S')} GMT"
        except Exception:
            update_txt = f"\n🕒 Mise à jour bookmaker : {esc(m['bookmaker_updated_at'])}"
    send(chat, f"🔄 <b>{esc(m['home'])} vs {esc(m['away'])}</b> à {hhmm(now_utc())} GMT\n{txt}{update_txt}")

def stop_match(chat, mid):
    with lock:
        m = next((x for x in state["matches"] if x["mid"] == mid), None)
        if m:
            state["matches"].remove(m)
    save_state()
    if m:
        send(chat, f"⏹️ Surveillance arrêtée : {esc(m['home'])} vs {esc(m['away'])}")
    else:
        send(chat, "Ce match n'est plus surveillé.")


def toggle_pause(chat, msg_id, mid):
    m = find_match(mid)
    if not m:
        return send(chat, "Ce match n'est plus surveillé.")
    m["paused"] = not m.get("paused")
    save_state()
    edit_markup(chat, msg_id, match_markup(m))
    send(chat, ("⏸️ En pause : " if m["paused"] else "▶️ Reprise : ") + f"{esc(m['home'])} vs {esc(m['away'])}")


def set_all_paused(chat, value):
    with lock:
        for m in state["matches"]:
            m["paused"] = value
    save_state()
    send(chat, "⏸️ Tous les matchs sont en pause." if value else "▶️ Tous les matchs sont repris.")


def cmd_credits(chat):
    lignes = []
    with lock:
        roll_day()
        if HAS_ODDS:
            rem = state["credits"]
            lignes.append(f"🔹 <b>The Odds API</b> : {'inconnu (aucun appel payant encore)' if rem is None else rem} "
                          f"crédits restants ce mois — utilisés aujourd'hui : {state['used_today']} "
                          f"(limite du jour : {daily_cap()})")
        else:
            lignes.append("🔹 The Odds API : non configurée")
    if HAS_ODDSPAPI:
        try:
            _, sub = papi_account()
            rem, lim, used = state.get("papi_rem"), state.get("papi_lim"), state.get("papi_count")
            lignes.append(f"🔸 <b>OddsPapi</b> : {rem if rem is not None else 'inconnu'} requêtes restantes ce mois "
                          f"sur {lim if lim is not None else '?'} (utilisées : {used if used is not None else '?'})")
        except Exception as e:
            lignes.append(f"🔸 <b>OddsPapi</b> : lecture du quota impossible — {esc(e)}")
    else:
        lignes.append("🔸 OddsPapi : non configurée")
    lignes.append("📡 <b>OddFeeds</b> : configurée (quota consultable sur ton compte OddFeeds)" if HAS_ODDFEEDS else "📡 OddFeeds : non configurée")
    send(chat, "💳 <b>Crédits</b>\n" + "\n".join(lignes))

def cmd_alerts(chat):
    today = now_utc().strftime("%Y-%m-%d")
    items = [a for a in state["alerts"] if a.get("d") == today][-10:]
    if not items:
        send(chat, "🔔 Aucune alerte aujourd'hui.")
        return
    send(chat, "🔔 <b>Alertes du jour</b>\n" + "\n".join(f"{a['t']} — {esc(a['txt'])}" for a in reversed(items)))


def cmd_favs(chat):
    favs = state["favs"]
    if not favs:
        send(chat, "⭐ Aucun championnat enregistré.\nOuvre « 📅 Matchs du jour » et touche ⭐ "
                   "à côté d'une compétition pour l'ajouter. « 📅 Matchs du jour » n'affichera "
                   "ensuite que tes championnats.")
        return
    rows = [[btn(f"🔎 {n}"[:48], f"fvc:{i}"), btn("❌ Retirer", f"rf:{i}")] for i, n in enumerate(favs)]
    send(chat, "⭐ <b>Tes championnats</b>\n🔎 vérifie les matchs disponibles; ❌ retire un favori.", kb(rows))


def cmd_settings(chat):
    def lab(a, b):
        ok = "✔ " if (state["pre"], state["sig"]) == (a, b) else ""
        return btn(f"{ok}{a} % / {b} %", f"th:{a}:{b}")
    d = state["bm_default"] or "aucun"
    rows = [[lab(5, 10)], [lab(10, 15)], [lab(15, 20)],
            [btn(f"⭐ Bookmaker par défaut : {d}"[:60], "bmdef")]]
    if HAS_ODDSPAPI:
        rows.append([btn("🧪 Diagnostic OddsPapi", "dg")])
    send(chat, f"⚙️ <b>Réglages</b>\nSeuils (pré-alerte / signal) : {state['pre']} % / {state['sig']} %",
         kb(rows))


def run_diag(chat):
    send(chat, "🧪 Diagnostic OddsPapi en cours (jusqu'à 5 requêtes facturables, plus le test historique gratuit)...")
    if not HAS_ODDSPAPI:
        return send(chat, "⚠️ La variable ODDSPAPI_API_KEY n'est pas configurée dans Render.")
    try:
        account, sub = papi_account()  # endpoint gratuit
        tournaments = papi_tournaments(force=True)  # 1 requête
    except Exception as e:
        return send(chat, f"⚠️ Diagnostic OddsPapi : {esc(e)}")
    rem, lim, used = state.get("papi_rem"), state.get("papi_lim"), state.get("papi_count")
    countries = ["malta", "india", "bhutan", "u19"]
    out = []
    samples = []
    calls = 1
    for q in countries:
        matches = [t for t in tournaments if q in norm((t.get("categoryName") or "") + " " + (t.get("tournamentName") or ""))]
        if not matches:
            out.append(f"• {q.title()} : aucune ligue correspondante dans le catalogue")
            continue
        t = matches[0]
        if calls >= 4:
            out.append(f"• {q.title()} : ligue trouvée ({t.get('tournamentName')}) — test des matchs non exécuté (budget diagnostic)")
            continue
        try:
            calls += 1  # compte aussi les réponses d'erreur : elles peuvent être facturées
            fixtures = papi_fixtures(t)  # 1 requête par ligue testée
            with_odds = [f for f in fixtures if f.get("has_odds")]
            out.append(f"• {q.title()} / {esc(t.get('tournamentName', ''))} : {len(fixtures)} match(s), {len(with_odds)} avec cotes")
            if with_odds and not samples:
                samples.append(with_odds[0])
        except Exception as e:
            out.append(f"• {q.title()} : ⚠️ {esc(e)}")
    if samples and calls < 5:
        try:
            sample = samples[0]
            calls += 1  # une requête
            data = papi_odds(sample["id"], force=True)
            books = data.get("bookmakerOdds") or {}
            out.append(f"• Test des cotes : {len(books)} bookmaker(s) retourné(s) pour {esc(sample['home'])} vs {esc(sample['away'])}")
            try:
                hist = papi_get("/historical-odds", billable=False, fixtureId=sample["id"],
                                bookmakers=next(iter(books.keys()), "pinnacle"))
                supported = bool(hist.get("bookmakers")) if isinstance(hist, dict) else False
                state["papi_history_upcoming"] = supported
                out.append("• Historique gratuit sur match à venir : disponible" if supported else "• Historique gratuit sur match à venir : aucune donnée")
            except Exception as he:
                state["papi_history_upcoming"] = False
                out.append(f"• Historique gratuit sur match à venir : non disponible ({esc(he)})")
        except Exception as e:
            out.append(f"• Test des cotes : ⚠️ {esc(e)}")
    else:
        out.append("• Test des cotes : aucun match de test avec cotes trouvé")
    try:
        papi_account()
    except Exception:
        pass
    rem, lim, used = state.get("papi_rem"), state.get("papi_lim"), state.get("papi_count")
    save_state()
    head = (f"✅ <b>OddsPapi</b> — quota : {rem if rem is not None else '?'} restant(s) / "
            f"{lim if lim is not None else '?'} par mois (utilisées : {used if used is not None else '?'})\n"
            f"📚 {len(tournaments)} ligues/compétitions dans le catalogue.\n")
    send(chat, head + "\n".join(out) + "\n\nℹ️ Le plan gratuit OddsPapi documente l'historique uniquement pour les matchs terminés. Si le test échoue sur un match à venir, la surveillance reste facturée et espacée.")

def welcome(chat):
    send(chat, "🤖 <b>BET ALERT</b>\n\n"
               f"{M_PROG} : écris un pays ou une ligue; recherche The Odds API, OddsPapi puis OddFeeds.\n"
               f"{M_DAY} : matchs des prochaines 24 h (⭐ pour garder tes ligues).\n"
               f"{M_FAV} : tes championnats favoris.\n"
               f"{M_LIST} : matchs surveillés (vérifier, pause, arrêt).\n"
               f"{M_ALERT} : alertes du jour.\n"
               f"{M_CRED} : crédits des sources.\n"
               f"{M_SET} : seuils, bookmaker par défaut, diagnostic.\n\n"
               "Heures en GMT (heure de la Côte d'Ivoire).", MENU)


# ---------- Réception des messages ----------
def handle_text(msg):
    chat = msg["chat"]["id"]
    uid = msg.get("from", {}).get("id")
    text = (msg.get("text") or "").strip()
    if not text:
        return
    if OWNER_ID is None:
        send(chat, f"👋 Ton identifiant Telegram : <code>{uid}</code>\n"
                   "Ajoute-le dans Render (variable OWNER_ID) puis redémarre le bot.")
        return
    if uid != OWNER_ID:
        return
    try:
        low = text.lower().split("@")[0]
        if low in ("/start", "/aide"):
            pending.pop(chat, None)
            welcome(chat)
        elif low == "/credits" or text == M_CRED:
            cmd_credits(chat)
        elif text == M_PROG:
            start_program(chat)
        elif text == M_DAY:
            cmd_day(chat)
        elif text == M_FAV:
            cmd_favs(chat)
        elif text == M_LIST:
            cmd_list(chat)
        elif text == M_ALERT:
            cmd_alerts(chat)
        elif text == M_SET:
            cmd_settings(chat)
        else:
            p = pending.get(chat, {})
            step = p.get("step")
            if step == "search":
                do_search(chat, text)
            elif step == "defbm":
                state["bm_default"] = text.strip()
                save_state()
                pending.pop(chat, None)
                send(chat, f"✅ Bookmaker par défaut : {esc(text.strip())}")
            elif step == "papi_bm_filter":
                codes = [x.strip().lower() for x in re.split(r"[,;\s]+", text) if x.strip()]
                if not 1 <= len(codes) <= 3:
                    send(chat, "Écris entre 1 et 3 codes de bookmakers, séparés par des virgules.")
                else:
                    try:
                        books = fetch_books(p["event"], p["market"], ",".join(codes))
                        if not books:
                            send(chat, "Aucun de ces bookmakers ne propose ce marché. Réessaie avec d'autres codes.")
                        else:
                            books_event = books[0].get("event", p["event"])
                            pending[chat] = {"step": "bm", "event": books_event, "market": p["market"], "bms": books}
                            show_bm_buttons(chat)
                    except Exception as e:
                        send(chat, f"⚠️ {esc(e)}")
            elif step == "bm":
                b = find_book(p["bms"], text)
                if not b:
                    b = fetch_specific_book(p["event"], p["market"], text)
                    if b:
                        p["bms"].append(b)
                if b:
                    pick_bm(chat, b)
                else:
                    names = "\n".join("• " + esc(x["title"]) for x in p["bms"])
                    send(chat, f"❌ <b>{esc(text)}</b> n'a pas été trouvé chez les fournisseurs de repli pour ce match et ce marché.\n\n"
                               f"Bookmakers disponibles :\n{names}\n\nTouche un bouton ou réécris un nom.")
            else:
                send(chat, "Utilise le menu en bas, ou tape /start.")
    except Exception as e:
        print("Erreur message :", e)
        send(chat, f"⚠️ {esc(e)}")


def handle_callback(cq):
    cid = cq["id"]
    answer_cb(cid)
    uid = cq["from"]["id"]
    msg = cq.get("message") or {}
    chat = msg.get("chat", {}).get("id")
    msg_id = msg.get("message_id")
    if OWNER_ID is None or uid != OWNER_ID or chat is None:
        return
    kind, _, arg = cq.get("data", "").partition(":")
    p = pending.get(chat, {})
    try:
        if kind == "cancel":
            clear_buttons(chat, msg_id)
            pending.pop(chat, None)
            send(chat, "Annulé.")
        elif kind == "cp":
            comps = p.get("comps") if p.get("step") == "comps" else None
            if not comps or not arg.isdigit() or int(arg) >= len(comps):
                return expired(chat)
            clear_buttons(chat, msg_id)
            name, evs = comps[int(arg)]
            show_events(chat, evs[:15], f"🏆 {esc(name)} — touche le match :")
        elif kind == "fv":
            comps = p.get("comps") if p.get("step") == "comps" else None
            if not comps or not arg.isdigit() or int(arg) >= len(comps):
                return expired(chat)
            name = comps[int(arg)][0]
            with lock:
                if name in state["favs"]:
                    state["favs"].remove(name)
                else:
                    state["favs"].append(name)
            save_state()
            edit_markup(chat, msg_id, comps_markup(p))
        elif kind == "allc":
            if p.get("step") != "comps":
                return expired(chat)
            clear_buttons(chat, msg_id)
            show_comps(chat, p["all"], "all")
        elif kind == "fvc":
            if not arg.isdigit() or int(arg) >= len(state["favs"]):
                return expired(chat)
            name = state["favs"][int(arg)]
            send(chat, f"🔎 Recherche des matchs disponibles pour <b>{esc(name)}</b>...")
            reports = []
            # The Odds API: les compétitions favorites proviennent généralement de ce catalogue.
            if HAS_ODDS:
                try:
                    fav_norm = norm(name)
                    events = odds_events()
                    odds_matches = [e for e in events
                                    if norm(e.get("comp", "")) == fav_norm
                                    and now_utc() < parse_t(e["kickoff"]) <= now_utc() + timedelta(days=14)]
                    odds_matches.sort(key=lambda e: e["kickoff"])
                    if odds_matches:
                        lines = [f"• {esc(x['home'])} vs {esc(x['away'])} — {hhmm(parse_t(x['kickoff']))} GMT" for x in odds_matches[:5]]
                        reports.append(f"🔹 <b>The Odds API</b> : {len(odds_matches)} match(s) dans les 14 prochains jours.\n" + "\n".join(lines))
                    else:
                        reports.append("🔹 <b>The Odds API</b> : aucun match trouvé dans les 14 prochains jours.")
                except Exception as e:
                    reports.append(f"🔹 <b>The Odds API</b> : vérification impossible — {esc(e)}")
            # OddsPapi permet de retrouver certaines ligues mineures absentes de The Odds API.
            if HAS_ODDSPAPI:
                try:
                    tournaments = find_tournaments(name)
                    if not tournaments:
                        reports.append("🔸 <b>OddsPapi</b> : aucune ligue correspondante dans le catalogue.")
                    else:
                        wanted = set(norm(name).split())
                        tournaments.sort(key=lambda t: len(wanted & set(norm((t.get("categoryName") or "") + " " + (t.get("tournamentName") or "")).split())), reverse=True)
                        for tournament in tournaments[:3]:
                            fixtures = papi_fixtures(tournament)
                            label = " - ".join(x for x in (tournament.get("categoryName"), tournament.get("tournamentName")) if x)
                            if not fixtures:
                                reports.append(f"🔸 <b>{esc(label or name)}</b> : aucun match dans les 14 prochains jours.")
                            else:
                                lines = [f"• {esc(x['home'])} vs {esc(x['away'])} — {hhmm(parse_t(x['kickoff']))} GMT" for x in fixtures[:5]]
                                reports.append(f"🔸 <b>{esc(label or name)}</b> : {len(fixtures)} match(s) disponible(s).\n" + "\n".join(lines))
                except Exception as e:
                    reports.append(f"🔸 <b>OddsPapi</b> : vérification impossible — {esc(e)}")
            if not reports:
                reports.append("Aucune source de données configurée pour vérifier ce championnat.")
            send(chat, "🔎 <b>Disponibilité des championnats favoris</b>\n" + "\n\n".join(reports) +
                 "\n\n<i>Fenêtre de recherche : 14 jours. Jusqu'à trois correspondances OddsPapi sont vérifiées.</i>")
        elif kind == "livey":
            if not arg.isdigit():
                return expired(chat)
            clear_buttons(chat, msg_id)
            enable_live_monitoring(chat, int(arg))
        elif kind == "liven":
            if not arg.isdigit():
                return expired(chat)
            clear_buttons(chat, msg_id)
            m = find_match(int(arg))
            if m and m.get("chat") == chat:
                m["live_enabled"] = False
                m.pop("oddfeeds_match_id", None)
                save_state()
            send(chat, "✅ D'accord. Seule la surveillance habituelle du match reste active.")
        elif kind == "rf":
            if not arg.isdigit() or int(arg) >= len(state["favs"]):
                return expired(chat)
            with lock:
                name = state["favs"].pop(int(arg))
            save_state()
            clear_buttons(chat, msg_id)
            send(chat, f"❌ Retiré de tes championnats : {esc(name)}")
        elif kind == "tp":
            if not arg.isdigit():
                return expired(chat)
            clear_buttons(chat, msg_id)
            pick_tournament(chat, int(arg))
        elif kind == "ev":
            clear_buttons(chat, msg_id)
            pick_event(chat, int(arg))
        elif kind == "mk":
            if arg not in ("win", "ou", "ah"):
                return expired(chat)
            clear_buttons(chat, msg_id)
            pick_market(chat, arg)
        elif kind == "same":
            L = state.get("last")
            if not L:
                return expired(chat)
            clear_buttons(chat, msg_id)
            pick_market(chat, L["market"], same=True)
        elif kind == "cmp":
            cmd_compare(chat)
        elif kind == "bk":
            if p.get("step") != "bm" or not arg.isdigit() or int(arg) >= len(p["bms"]):
                return expired(chat)
            clear_buttons(chat, msg_id)
            pick_bm(chat, p["bms"][int(arg)])
        elif kind == "ln":
            if p.get("step") != "line" or not arg.isdigit() or int(arg) >= len(p["line_list"]):
                return expired(chat)
            clear_buttons(chat, msg_id)
            p["line"] = p["line_list"][int(arg)]
            ask_side(chat)
        elif kind == "sd":
            if p.get("step") != "side" or arg not in ("Home", "Away", "Over", "Under", "Both"):
                return expired(chat)
            clear_buttons(chat, msg_id)
            ask_confirm(chat, arg)
        elif kind == "ok":
            clear_buttons(chat, msg_id)
            confirm_match(chat)
        elif kind in ("cmy", "cmn"):
            parts = arg.split(":")
            if len(parts) != 2 or not all(x.isdigit() for x in parts):
                return expired(chat)
            clear_buttons(chat, msg_id)
            resolve_monitoring_confirmation(chat, int(parts[0]), parts[1], kind == "cmy")
        elif kind == "chk":
            ask_check(chat, int(arg))
        elif kind == "chkok":
            clear_buttons(chat, msg_id)
            do_check(chat, int(arg))
        elif kind == "no":
            clear_buttons(chat, msg_id)
        elif kind == "stp":
            stop_match(chat, int(arg))
        elif kind == "pz":
            toggle_pause(chat, msg_id, int(arg))
        elif kind == "pzall":
            set_all_paused(chat, True)
        elif kind == "rsall":
            set_all_paused(chat, False)
        elif kind == "th":
            a, b = arg.split(":")
            state["pre"], state["sig"] = int(a), int(b)
            save_state()
            clear_buttons(chat, msg_id)
            send(chat, f"✅ Seuils : pré-alerte à {a} %, signal à {b} %.")
        elif kind == "bmdef":
            clear_buttons(chat, msg_id)
            pending[chat] = {"step": "defbm"}
            send(chat, "⭐ Écris le nom de ton bookmaker par défaut (ex. <code>bet365</code>).",
                 kb([[btn("🚫 Aucun (retirer)", "bmnone")], [btn("❌ Annuler", "cancel")]]))
        elif kind == "bmnone":
            clear_buttons(chat, msg_id)
            state["bm_default"] = ""
            save_state()
            pending.pop(chat, None)
            send(chat, "✅ Plus de bookmaker par défaut.")
        elif kind == "dg":
            clear_buttons(chat, msg_id)
            rem = state["papi_rem"]
            send(chat, "🧪 Le diagnostic utilise jusqu’à 5 requêtes OddsPapi (le test historique est gratuit) "
                       f"(restantes : {'inconnu' if rem is None else rem}). Lancer ?",
                 kb([[btn("✅ Lancer", "dgok"), btn("❌ Non", "no")]]))
        elif kind == "dgok":
            clear_buttons(chat, msg_id)
            run_diag(chat)
    except Exception as e:
        print("Erreur bouton :", e)
        send(chat, f"⚠️ {esc(e)}")


def polling_loop():
    offset = None
    while True:
        try:
            r = requests.get(f"{TG}/getUpdates",
                             params={"timeout": 30, "offset": offset,
                                     "allowed_updates": json.dumps(["message", "callback_query"])},
                             timeout=40)
            data = r.json()
            if not data.get("ok"):
                print("Erreur Telegram :", data)
                time.sleep(5)
                continue
            for u in data["result"]:
                offset = u["update_id"] + 1
                if "message" in u:
                    handle_text(u["message"])
                elif "callback_query" in u:
                    handle_callback(u["callback_query"])
        except requests.RequestException as e:
            print("Erreur réseau :", type(e).__name__)
            time.sleep(5)


if __name__ == "__main__":
    load_state()
    if GITHUB_TOKEN and GITHUB_REPOSITORY:
        threading.Thread(target=github_save_worker, daemon=True).start()
        save_state()
    threading.Thread(target=run_web_server, daemon=True).start()
    threading.Thread(target=scheduler, daemon=True).start()
    try:
        requests.get(f"{TG}/deleteWebhook", timeout=15)
    except requests.RequestException:
        pass
    print("Bot démarré.")
    polling_loop()
