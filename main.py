import os
import re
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
APIF_KEY = os.environ.get("API_FOOTBALL_KEY")
OWNER_ID = int(os.environ["OWNER_ID"]) if os.environ.get("OWNER_ID") else None
if not BOT_TOKEN or not (ODDS_KEY or APIF_KEY):
    raise SystemExit("ERREUR : BOT_TOKEN et au moins une clé (ODDS_API_KEY ou API_FOOTBALL_KEY) sont requis")
HAS_ODDS = bool(ODDS_KEY)
HAS_APIF = bool(APIF_KEY)

TG = f"https://api.telegram.org/bot{BOT_TOKEN}"
ODDS = "https://api.the-odds-api.com/v4"
APIF = "https://v3.football.api-sports.io"
REGIONS = os.environ.get("REGIONS", "eu,uk")
STATE_FILE = "state.json"

lock = threading.RLock()
state = {"matches": [], "credits": None, "day": "", "used_today": 0,
         "warned_day": "", "warned_apif": "", "pre": 10, "sig": 15, "next_mid": 1,
         "apif_rem": None, "apif_lim": None, "favs": [], "bm_default": "",
         "last": None, "alerts": []}
pending = {}
_cache = {"t": 0.0, "events": []}
_fx = {}
_raw = {}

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

SRC_NAME = {"odds": "The Odds API", "apif": "API-Football"}
SRC_ICON = {"odds": "🔹", "apif": "🔸"}
ODDS_MK = {"win": "h2h", "ou": "totals", "ah": "spreads"}
MK_SHORT = {"win": "Victoire", "ou": "Over/Under", "ah": "Handicap"}
APIF_BET = {"win": "match winner", "ou": "goals over/under", "ah": "asian handicap"}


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


def save_state():
    with lock:
        try:
            with open(STATE_FILE, "w") as f:
                json.dump(state, f)
        except OSError as e:
            print("Sauvegarde impossible :", e)


def load_state():
    try:
        with open(STATE_FILE) as f:
            state.update(json.load(f))
    except (OSError, ValueError):
        pass
    state["matches"] = [m for m in state["matches"] if "market" in m and "src" in m]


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
            events.append({"src": "odds", "id": e["id"], "comp": s.get("title", s["key"]),
                           "home": e["home_team"], "away": e["away_team"],
                           "kickoff": e["commence_time"], "lg": s["key"]})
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


# ---------- API-Football ----------
def apif_get(path, **params):
    try:
        r = requests.get(APIF + path, params=params,
                         headers={"x-apisports-key": APIF_KEY}, timeout=30)
    except requests.RequestException:
        raise RuntimeError("Erreur réseau vers API-Football") from None
    with lock:
        try:
            rem = r.headers.get("x-ratelimit-requests-remaining")
            lim = r.headers.get("x-ratelimit-requests-limit")
            if rem is not None:
                state["apif_rem"] = int(float(rem))
            if lim is not None:
                state["apif_lim"] = int(float(lim))
        except ValueError:
            pass
    if r.status_code != 200:
        raise RuntimeError(f"Erreur API-Football ({r.status_code})")
    try:
        data = r.json()
    except ValueError:
        raise RuntimeError("Réponse API-Football illisible") from None
    errs = data.get("errors")
    if errs:
        vals = errs.values() if isinstance(errs, dict) else errs
        raise RuntimeError("API-Football : " + "; ".join(str(v) for v in vals)[:200])
    return data.get("response", [])


def apif_day(date_str):
    c = _fx.get(date_str)
    if c and time.time() - c[0] < 10800:
        return c[1]
    resp = apif_get("/fixtures", date=date_str)
    evs = []
    for it in resp:
        fx, lg, tm = it.get("fixture", {}), it.get("league", {}), it.get("teams", {})
        if (fx.get("status") or {}).get("short") != "NS" or not fx.get("timestamp"):
            continue
        kick = datetime.fromtimestamp(fx["timestamp"], tz=timezone.utc).isoformat()
        comp = " - ".join(x for x in (lg.get("country"), lg.get("name")) if x)
        evs.append({"src": "apif", "id": str(fx["id"]), "comp": comp,
                    "home": tm["home"]["name"], "away": tm["away"]["name"],
                    "kickoff": kick, "lg": str(lg.get("id"))})
    _fx[date_str] = (time.time(), evs)
    return evs


def apif_events(days):
    evs = []
    today = now_utc().date()
    for i in range(days):
        d = (today + timedelta(days=i)).isoformat()
        cached = d in _fx and time.time() - _fx[d][0] < 10800
        if not cached and i > 0:
            time.sleep(0.3)
        evs.extend(apif_day(d))
    return evs


def apif_lines(bets, market):
    """API-Football : liste de paris -> {ligne: {côté: cote}}."""
    lines = {}
    for bet in bets:
        if norm(bet.get("name", "")).strip() != norm(APIF_BET[market]).strip():
            continue
        for v in bet.get("values", []):
            val = str(v.get("value", "")).strip()
            try:
                odd = float(v.get("odd"))
            except (TypeError, ValueError):
                continue
            if market == "win":
                side = {"home": "Home", "draw": "Draw", "away": "Away"}.get(val.lower())
                if side:
                    lines.setdefault(0.0, {})[side] = odd
                continue
            mt = re.match(r"^(Over|Under|Home|Away)\s*([+-]?\d+(?:\.\d+)?)$", val, re.I)
            if not mt:
                continue
            side, line = mt.group(1).capitalize(), float(mt.group(2))
            if market == "ou" and side not in ("Over", "Under"):
                continue
            if market == "ah":
                if side not in ("Home", "Away"):
                    continue
                if side == "Away":
                    line = -line
            lines.setdefault(line, {})[side] = odd
    return complete(lines, market)


def apif_raw_odds(fixture_id, bookmaker=None):
    key = (fixture_id, bookmaker)
    c = _raw.get(key)
    if c and time.time() - c[0] < 300:
        return c[1]
    params = {"fixture": fixture_id}
    if bookmaker:
        params["bookmaker"] = bookmaker
    raw = apif_get("/odds", **params)
    _raw[key] = (time.time(), raw)
    return raw


# ---------- Événements (les deux sources) ----------
def gather(days):
    evs, warns, seen = [], [], set()
    if HAS_ODDS:
        try:
            for e in odds_events():
                seen.add(squash(e["home"]) + "|" + squash(e["away"]))
                evs.append(e)
        except Exception as e:
            warns.append(f"The Odds API : {e}")
    if HAS_APIF:
        try:
            for e in apif_events(days):
                if squash(e["home"]) + "|" + squash(e["away"]) in seen:
                    continue
                evs.append(e)
        except Exception as e:
            warns.append(f"{e}")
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


def fetch_books(ev, market):
    books = []
    if ev["src"] == "odds":
        data = api_get(f"/sports/{ev['lg']}/events/{ev['id']}/odds", regions=REGIONS,
                       markets=ODDS_MK[market], oddsFormat="decimal")
        for b in data.get("bookmakers", []):
            lines = odds_lines(b, market, ev["home"])
            if lines:
                books.append({"key": b["key"], "title": b["title"], "lines": lines})
    else:
        for item in apif_raw_odds(ev["id"]):
            for b in item.get("bookmakers", []):
                lines = apif_lines(b.get("bets", []), market)
                if lines:
                    books.append({"key": str(b["id"]), "title": b["name"], "lines": lines})
    books.sort(key=lambda b: b["title"].lower())
    return books


def find_book(books, name):
    n = squash(name)
    if not n:
        return None
    return next((b for b in books if n in squash(b["title"]) or n in squash(b["key"])), None)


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
        f"🏦 {esc(m['bm_title'])} ({SRC_NAME[m['src']]})\n"
        f"📊 Marché : {MK_SHORT[m['market']]} — {esc(lab)}\n"
        f"📉 Cote : {ref:.2f} → {cur:.2f} (-{drop:.0f}%)\n"
        f"🕐 {m['ref_hhmm']} : {ref:.2f}  |  {hhmm(now_utc())} : {cur:.2f}\n"
        f"⏰ Coup d'envoi : {hhmm(parse_t(m['kickoff']))} GMT\n\n"
        f"<pre>{esc(table)}</pre>"
    )


def interval_for(minutes_to_kickoff, src):
    steps = (120, 60, 20) if src == "odds" else (60, 30, 10)
    if minutes_to_kickoff > 240:
        return steps[0]
    if minutes_to_kickoff > 60:
        return steps[1]
    return steps[2]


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
    return cur


def odds_event_lines(m, ev):
    if not ev:
        return {}
    bm = next((b for b in ev.get("bookmakers", []) if b["key"] == m["bm_key"]), None)
    return odds_lines(bm, m["market"], m["home"]) if bm else {}


def apif_match_lines(m):
    for item in apif_raw_odds(m["id"], m["bm_key"]):
        for b in item.get("bookmakers", []):
            if str(b.get("id")) == m["bm_key"]:
                return apif_lines(b.get("bets", []), m["market"])
    return {}


def run_checks():
    now = now_utc()
    with lock:
        gone = [m for m in state["matches"] if parse_t(m["kickoff"]) <= now]
        for m in gone:
            state["matches"].remove(m)
        due = [m for m in state["matches"]
               if not m.get("paused") and parse_t(m["next_check"]) <= now]
    for m in gone:
        send(m["chat"], f"⏹️ Match commencé, surveillance terminée : "
                        f"<b>{esc(m['home'])} vs {esc(m['away'])}</b>")
    groups = {}
    for m in due:
        key = (("odds", m["lg"], m["bm_key"], m["market"]) if m["src"] == "odds"
               else ("apif", m["id"], m["bm_key"], m["market"]))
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
                rem = state["apif_rem"]
                over = rem is not None and rem <= 5
                warned = state["warned_apif"] == state["day"]
        if over:
            for m in ms:
                m["next_check"] = (now + timedelta(minutes=60)).isoformat()
            if not warned:
                with lock:
                    state["warned_day" if src == "odds" else "warned_apif"] = state["day"]
                send(ms[0]["chat"], f"⚠️ Budget de {SRC_NAME[src]} atteint pour aujourd'hui : "
                                    "les vérifications reprendront plus tard (voir 💳 Crédits).")
            continue
        try:
            if src == "odds":
                data = api_get(f"/sports/{key[1]}/odds", bookmakers=key[2],
                               markets=ODDS_MK[key[3]], oddsFormat="decimal")
                by_id = {e["id"]: e for e in data}
                snaps = {m["mid"]: odds_event_lines(m, by_id.get(m["id"])) for m in ms}
            else:
                snaps = {m["mid"]: apif_match_lines(m) for m in ms}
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
        except Exception as e:
            print("Erreur scheduler :", e)
        time.sleep(30)


# ---------- Programmation d'un match ----------
def expired(chat):
    send(chat, "⌛ Action expirée. Recommence avec « ➕ Programmer un match ».")


def legend():
    return "\n🔹 The Odds API • 🔸 API-Football" if HAS_ODDS and HAS_APIF else ""


def start_program(chat):
    pending[chat] = {"step": "search"}
    send(chat, "✍️ Écris le nom d'une équipe, ou d'un pays / d'une ligue.\n"
               "Exemples : <code>Real Madrid</code>, <code>Malta</code>, <code>Real Madrid Arsenal</code>")


def show_events(chat, evs, title):
    pending[chat] = {"step": "events", "choices": evs}
    rows = []
    for i, e in enumerate(evs):
        dt = parse_t(e["kickoff"])
        label = f"{SRC_ICON[e['src']]} {dt.strftime('%d/%m %H:%M')} {e['home']} - {e['away']}"[:60]
        rows.append([btn(label, f"ev:{i}")])
    rows.append([btn("❌ Annuler", "cancel")])
    send(chat, title + legend(), kb(rows))


def do_search(chat, query):
    send(chat, "🔎 Recherche du match...")
    evs, warns = find_events(query)
    for w in warns:
        send(chat, f"⚠️ {esc(w)}")
    if not evs:
        send(chat, "Aucun match à venir trouvé. Essaie avec une seule équipe, un pays, "
                   "ou touche « 📅 Matchs du jour ».")
        return
    show_events(chat, evs, "Touche le bon match :")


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
            else "1 requête API-Football")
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
    except Exception as e:
        send(chat, f"⚠️ {esc(e)}")
        return show_market_buttons(chat)
    if not books:
        send(chat, "Aucun bookmaker ne propose ce marché pour ce match. Essaie un autre marché.")
        return show_market_buttons(chat)
    pending[chat] = {"step": "bm", "event": ev, "market": market, "bms": books}
    if same:
        b = find_book(books, (state.get("last") or {}).get("bm_title", ""))
        if b:
            return pick_bm(chat, b, same=True)
    d = state.get("bm_default")
    if d:
        b = find_book(books, d)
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
            "history": [[hhmm(now), {s: d[s] for s in sides}]], "level": {s: 0 for s in sides},
            "paused": False,
            "next_check": min(now + timedelta(minutes=interval_for(mins, ev["src"])),
                              parse_t(ev["kickoff"])).isoformat(),
        }
        state["matches"].append(m)
        state["last"] = {"market": market, "bm_title": b["title"], "side": p["side"], "line": line}
    save_state()
    pending.pop(chat, None)
    suivi = " | ".join(f"{sel_label(market, line, s)} {m['ref'][s]:.2f}" for s in sides)
    send(chat, f"👀 <b>Surveillance lancée</b>\n⚽ {esc(m['home'])} vs {esc(m['away'])}\n"
               f"🏦 {esc(m['bm_title'])} — {MK_SHORT[market]}\n🕐 Cotes de départ à {m['ref_hhmm']} : {suivi}",
         match_markup(m))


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
    rem = state["apif_rem"]
    return f"Coût : 1 requête. Requêtes restantes aujourd'hui : <b>{'inconnu' if rem is None else rem}</b>."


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
        else:
            rem = state["apif_rem"]
            if rem is not None and rem <= 1:
                return send(chat, "⚠️ Plus assez de requêtes aujourd'hui.")
            _raw.pop((m["id"], m["bm_key"]), None)
            lines = apif_match_lines(m)
    except Exception as e:
        return send(chat, f"⚠️ {esc(e)}")
    cur = apply_snapshot(m, lines)
    save_state()
    if not cur:
        return send(chat, "Cotes indisponibles pour le moment.")
    txt = "\n".join(
        f"{sel_label(m['market'], m['line'], s)} : {m['ref'][s]:.2f} → {cur[s]:.2f} "
        f"({(cur[s] - m['ref'][s]) / m['ref'][s] * 100:+.0f}%)" for s in m["sides"] if cur.get(s))
    send(chat, f"🔄 <b>{esc(m['home'])} vs {esc(m['away'])}</b> à {hhmm(now_utc())} GMT\n{txt}")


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
        if HAS_APIF:
            rem, lim = state["apif_rem"], state["apif_lim"]
            if rem is None:
                lignes.append("🔸 <b>API-Football</b> : inconnu (aucune requête encore)")
            else:
                lignes.append(f"🔸 <b>API-Football</b> : {rem} requêtes restantes aujourd'hui"
                              + (f" sur {lim}" if lim else ""))
        else:
            lignes.append("🔸 API-Football : non configurée")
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
    rows = [[btn(f"❌ {n}"[:50], f"rf:{i}")] for i, n in enumerate(favs)]
    send(chat, "⭐ <b>Tes championnats</b>\nTouche ❌ pour en retirer un.", kb(rows))


def cmd_settings(chat):
    def lab(a, b):
        ok = "✔ " if (state["pre"], state["sig"]) == (a, b) else ""
        return btn(f"{ok}{a} % / {b} %", f"th:{a}:{b}")
    d = state["bm_default"] or "aucun"
    rows = [[lab(5, 10)], [lab(10, 15)], [lab(15, 20)],
            [btn(f"⭐ Bookmaker par défaut : {d}"[:60], "bmdef")]]
    if HAS_APIF:
        rows.append([btn("🧪 Diagnostic API-Football", "dg")])
    send(chat, f"⚙️ <b>Réglages</b>\nSeuils (pré-alerte / signal) : {state['pre']} % / {state['sig']} %",
         kb(rows))


def run_diag(chat):
    send(chat, "🧪 Diagnostic en cours (patiente environ 15 secondes)...")
    try:
        st = apif_get("/status")
        sub = (st.get("subscription") or {}) if isinstance(st, dict) else {}
        rq = (st.get("requests") or {}) if isinstance(st, dict) else {}
        evs = apif_events(2)
    except Exception as e:
        return send(chat, f"⚠️ {esc(e)}")
    evs = [e for e in evs if parse_t(e["kickoff"]) > now_utc()]
    comps = {}
    for e in evs:
        comps.setdefault(e["comp"], []).append(e)
    head = (f"✅ Plan : <b>{esc(sub.get('plan', '?'))}</b> — requêtes aujourd'hui : "
            f"{rq.get('current', '?')}/{rq.get('limit_day', '?')}\n"
            f"📅 Matchs à venir (aujourd'hui + demain) : {len(evs)} dans {len(comps)} compétitions")
    if not evs:
        return send(chat, head + "\n\nAucun match trouvé : si tu attends des matchs, "
                                  "regarde les messages d'erreur ci-dessus ou réessaie plus tard.")
    order = sorted(comps, key=lambda n: (n not in state["favs"], comps[n][0]["kickoff"]))[:6]
    out = []
    for n in order:
        e = comps[n][0]
        time.sleep(1)
        try:
            raw = apif_raw_odds(e["id"])
        except Exception as ex:
            out.append(f"• {esc(n)} : ⚠️ {esc(ex)}")
            continue
        nb, mk = 0, {"win": 0, "ou": 0, "ah": 0}
        upd = ""
        for item in raw:
            if item.get("update"):
                upd = item["update"]
            for b in item.get("bookmakers", []):
                nb += 1
                for k in mk:
                    if apif_lines(b.get("bets", []), k):
                        mk[k] += 1
        if not nb:
            out.append(f"• {esc(n)} — {esc(e['home'])} vs {esc(e['away'])} : ❌ aucune cote publiée")
            continue
        age = ""
        try:
            age = f" | mise à jour il y a {int((now_utc() - parse_t(upd)).total_seconds() // 60)} min"
        except Exception:
            pass
        out.append(f"• {esc(n)} — {esc(e['home'])} vs {esc(e['away'])} : {nb} bookmakers | "
                   f"Vic {mk['win']} | O/U {mk['ou']} | Hcp {mk['ah']}{age}")
    send(chat, head + "\n\n<b>Échantillon (1 match par compétition) :</b>\n" + "\n".join(out))


def welcome(chat):
    send(chat, "🤖 <b>Bot de baisse de cotes</b>\n\n"
               f"{M_PROG} : écris une équipe ou une ligue, puis choisis match, marché, bookmaker et côté.\n"
               f"{M_DAY} : matchs des prochaines 24 h (⭐ pour garder tes ligues).\n"
               f"{M_FAV} : tes championnats favoris.\n"
               f"{M_LIST} : matchs surveillés (vérifier, pause, arrêt).\n"
               f"{M_ALERT} : alertes du jour.\n"
               f"{M_CRED} : crédits des deux sources.\n"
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
            elif step == "bm":
                b = find_book(p["bms"], text)
                if b:
                    pick_bm(chat, b)
                else:
                    names = "\n".join("• " + esc(x["title"]) for x in p["bms"])
                    send(chat, f"❌ <b>{esc(text)}</b> ne propose pas ce match sur ce marché.\n\n"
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
        elif kind == "rf":
            if not arg.isdigit() or int(arg) >= len(state["favs"]):
                return expired(chat)
            with lock:
                name = state["favs"].pop(int(arg))
            save_state()
            clear_buttons(chat, msg_id)
            send(chat, f"❌ Retiré de tes championnats : {esc(name)}")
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
            rem = state["apif_rem"]
            send(chat, "🧪 Le diagnostic utilise environ 9 requêtes API-Football "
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
    threading.Thread(target=run_web_server, daemon=True).start()
    threading.Thread(target=scheduler, daemon=True).start()
    try:
        requests.get(f"{TG}/deleteWebhook", timeout=15)
    except requests.RequestException:
        pass
    print("Bot démarré.")
    polling_loop()
