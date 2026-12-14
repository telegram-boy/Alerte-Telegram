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
OWNER_ID = int(os.environ["OWNER_ID"]) if os.environ.get("OWNER_ID") else None
if not BOT_TOKEN or not ODDS_KEY:
    raise SystemExit("ERREUR : BOT_TOKEN ou ODDS_API_KEY manquant")

TG = f"https://api.telegram.org/bot{BOT_TOKEN}"
ODDS = "https://api.the-odds-api.com/v4"
REGIONS = os.environ.get("REGIONS", "eu,uk")
STATE_FILE = "state.json"

lock = threading.RLock()
state = {"matches": [], "credits": None, "day": "", "used_today": 0,
         "warned_day": "", "pre": 10, "sig": 15, "next_mid": 1}
pending = {}
_cache = {"t": 0.0, "events": []}

M_PROG = "➕ Programmer un match"
M_DAY = "📅 Matchs du jour"
M_LIST = "📋 Mes matchs"
M_CRED = "💳 Crédits"
M_SET = "⚙️ Réglages"
MENU = {
    "keyboard": [[{"text": M_PROG}, {"text": M_DAY}],
                 [{"text": M_LIST}, {"text": M_CRED}],
                 [{"text": M_SET}]],
    "resize_keyboard": True,
    "is_persistent": True,
}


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


def btn(text, data):
    return {"text": text, "callback_data": data}


def kb(rows):
    return {"inline_keyboard": rows}


def match_markup(mid):
    return kb([[btn("🔄 Vérifier maintenant", f"chk:{mid}"),
                btn("⏹️ Arrêter", f"stp:{mid}")]])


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


def clear_buttons(chat_id, message_id):
    if not message_id:
        return
    try:
        requests.post(f"{TG}/editMessageReplyMarkup",
                      json={"chat_id": chat_id, "message_id": message_id,
                            "reply_markup": {"inline_keyboard": []}}, timeout=10)
    except requests.RequestException:
        pass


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
        raise RuntimeError(f"Erreur API ({r.status_code}) : {r.text[:150]}")
    return r.json()


def daily_cap():
    rem = state["credits"]
    if rem is None:
        return 16
    today = now_utc()
    first_next = (today.replace(day=28) + timedelta(days=4)).replace(day=1)
    days_left = max(1, (first_next.date() - today.date()).days)
    return max(1, (rem + state["used_today"]) // days_left)


def soccer_events():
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
            e["sport_title"] = s.get("title", s["key"])
            events.append(e)
    _cache.update(t=time.time(), events=events)
    return events


def find_events(query):
    tokens = [t for t in norm(query).split() if t not in ("vs", "v", "contre", "et")]
    if not tokens:
        return []
    now = now_utc()
    res = []
    for e in soccer_events():
        if parse_t(e["commence_time"]) <= now:
            continue
        hay = norm(e["home_team"] + " " + e["away_team"])
        if all(t in hay for t in tokens):
            res.append(e)
    res.sort(key=lambda e: e["commence_time"])
    return res[:8]


def parse_totals(bm):
    """Retourne {ligne: (cote Over, cote Under)} pour un bookmaker."""
    lines = {}
    for mk in bm.get("markets", []):
        if mk.get("key") != "totals":
            continue
        for o in mk.get("outcomes", []):
            if o.get("point") is None:
                continue
            lines.setdefault(o["point"], {})[o["name"]] = o["price"]
    return {p: (d["Over"], d["Under"]) for p, d in lines.items()
            if "Over" in d and "Under" in d}


def fmt_event(e):
    dt = parse_t(e["commence_time"])
    return (f"{esc(e['home_team'])} vs {esc(e['away_team'])} "
            f"({esc(e['sport_title'])}, {dt.strftime('%d/%m')} à {hhmm(dt)} GMT)")


# ---------- Alertes et surveillance ----------
def build_alert(m, side, cur, drop, signal):
    ref = m["ref"][side]
    idx = 1 if side == "Over" else 2
    head = ("🚨 <b>SIGNAL — BAISSE DE COTE</b>" if signal
            else "⚠️ <b>PRÉ-ALERTE — COTE EN BAISSE</b>")
    table = "Heure  Ligne  Cote\n"
    for row in m["history"]:
        table += f"{row[0]:<6} {m['point']:<5} {row[idx]:.2f}\n"
    return (
        f"{head}\n\n"
        f"🏆 {esc(m['comp'])}\n"
        f"⚽ <b>{esc(m['home'])} vs {esc(m['away'])}</b>\n"
        f"🏦 {esc(m['bm_title'])}\n"
        f"📊 Marché : Totals — {side} {m['point']}\n"
        f"📉 Cote : {ref:.2f} → {cur:.2f} (-{drop:.0f}%)\n"
        f"🕐 {m['ref_hhmm']} : {ref:.2f}  |  {hhmm(now_utc())} : {cur:.2f}\n"
        f"⏰ Coup d'envoi : {hhmm(parse_t(m['kickoff']))} GMT\n\n"
        f"<pre>{esc(table)}</pre>"
    )


def interval_for(minutes_to_kickoff):
    if minutes_to_kickoff > 240:
        return 120
    if minutes_to_kickoff > 60:
        return 60
    return 20


def process(m, ev):
    """Lit les cotes, envoie les alertes. Retourne {'Over': x, 'Under': y} ou None."""
    if not ev:
        return None
    bm = next((b for b in ev.get("bookmakers", []) if b["key"] == m["bm_key"]), None)
    if not bm:
        return None
    lines = parse_totals(bm)
    if m["point"] not in lines:
        if not m.get("line_warned"):
            m["line_warned"] = True
            dispo = ", ".join(str(p) for p in sorted(lines)) or "aucune"
            send(m["chat"], f"ℹ️ {esc(m['bm_title'])} ne propose plus la ligne {m['point']} "
                            f"pour {esc(m['home'])} vs {esc(m['away'])}. Lignes actuelles : {dispo}.")
        return None
    m["line_warned"] = False
    over, under = lines[m["point"]]
    cur = {"Over": over, "Under": under}
    m["history"].append([hhmm(now_utc()), over, under])
    m["history"] = m["history"][-6:]
    pre, sig = state["pre"], state["sig"]
    for side in m["sides"]:
        ref = m["ref"][side]
        c = cur[side]
        drop = (ref - c) / ref * 100
        lvl = int(drop // 5 * 5) if drop >= pre else 0
        if lvl > m["level"][side]:
            m["level"][side] = lvl
            send(m["chat"], build_alert(m, side, c, drop, lvl >= sig), match_markup(m["mid"]))
    return cur


def run_checks():
    now = now_utc()
    with lock:
        expired_ms = [m for m in state["matches"] if parse_t(m["kickoff"]) <= now]
        for m in expired_ms:
            state["matches"].remove(m)
        due = [m for m in state["matches"] if parse_t(m["next_check"]) <= now]
    for m in expired_ms:
        send(m["chat"], f"⏹️ Match commencé, surveillance terminée : "
                        f"<b>{esc(m['home'])} vs {esc(m['away'])}</b>")
    groups = {}
    for m in due:
        groups.setdefault((m["sport"], m["bm_key"]), []).append(m)
    for (sport, bm_key), ms in groups.items():
        with lock:
            roll_day()
            rem = state["credits"]
            over_budget = state["used_today"] >= daily_cap() or (rem is not None and rem <= 3)
        if over_budget:
            for m in ms:
                m["next_check"] = (now + timedelta(minutes=60)).isoformat()
            if state["warned_day"] != state["day"]:
                state["warned_day"] = state["day"]
                send(ms[0]["chat"], "⚠️ Budget de crédits du jour atteint : "
                                    "les vérifications reprendront plus tard (voir 💳 Crédits).")
            continue
        try:
            data = api_get(f"/sports/{sport}/odds", bookmakers=bm_key,
                           markets="totals", oddsFormat="decimal")
        except Exception as e:
            print("Erreur vérification :", e)
            for m in ms:
                m["next_check"] = (now + timedelta(minutes=10)).isoformat()
            continue
        by_id = {e["id"]: e for e in data}
        for m in ms:
            mins = (parse_t(m["kickoff"]) - now).total_seconds() / 60
            m["next_check"] = min(now + timedelta(minutes=interval_for(mins)),
                                  parse_t(m["kickoff"])).isoformat()
            process(m, by_id.get(m["id"]))
    if due or expired_ms:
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


def start_program(chat):
    pending[chat] = {"step": "search"}
    send(chat, "✍️ Écris le nom d'une équipe ou des deux.\n"
               "Exemples : <code>Real Madrid</code> ou <code>Real Madrid Arsenal</code>\n"
               "(souvent en anglais : Bayern Munich, Atletico Madrid...)")


def show_events(chat, evs, title):
    pending[chat] = {"step": "events", "choices": evs}
    rows = []
    for i, e in enumerate(evs):
        dt = parse_t(e["commence_time"])
        label = f"{dt.strftime('%d/%m %H:%M')} {e['home_team']} - {e['away_team']}"[:60]
        rows.append([btn(label, f"ev:{i}")])
    rows.append([btn("❌ Annuler", "cancel")])
    send(chat, title, kb(rows))


def do_search(chat, query):
    send(chat, "🔎 Recherche du match (gratuit)...")
    evs = find_events(query)
    if not evs:
        send(chat, "Aucun match à venir trouvé. Essaie avec une seule équipe, "
                   "ou touche « 📅 Matchs du jour ».")
        return
    show_events(chat, evs, "Touche le bon match :")


def cmd_day(chat):
    send(chat, "🔎 Recherche des matchs des prochaines 24 h (gratuit)...")
    now = now_utc()
    lim = now + timedelta(hours=24)
    comps = {}
    for e in soccer_events():
        t = parse_t(e["commence_time"])
        if now < t <= lim:
            comps.setdefault(e["sport_title"], []).append(e)
    if not comps:
        send(chat, "Aucun match dans les prochaines 24 h.")
        return
    names = sorted(comps, key=lambda k: -len(comps[k]))[:20]
    pending[chat] = {"step": "comps",
                     "comps": [(n, sorted(comps[n], key=lambda e: e["commence_time"])) for n in names]}
    rows = [[btn(f"{n} ({len(comps[n])})", f"cp:{i}")] for i, n in enumerate(names)]
    rows.append([btn("❌ Annuler", "cancel")])
    send(chat, "🏆 Choisis une compétition :", kb(rows))


def pick_event(chat, idx):
    p = pending.get(chat)
    if not p or p.get("step") != "events" or not 0 <= idx < len(p["choices"]):
        return expired(chat)
    ev = p["choices"][idx]
    n_reg = len(REGIONS.split(","))
    send(chat, f"🔎 Vérification des bookmakers ({n_reg} crédit(s))...")
    try:
        data = api_get(f"/sports/{ev['sport_key']}/events/{ev['id']}/odds",
                       regions=REGIONS, markets="totals", oddsFormat="decimal")
    except Exception as e:
        send(chat, f"⚠️ {esc(e)}")
        return
    bms = []
    for b in data.get("bookmakers", []):
        lines = parse_totals(b)
        if lines:
            bms.append({"key": b["key"], "title": b["title"], "lines": lines})
    if not bms:
        pending.pop(chat, None)
        send(chat, "Aucun bookmaker ne propose l'Over/Under pour ce match pour le moment.")
        return
    pending[chat] = {"step": "bm", "event": ev, "bms": bms}
    rows, row = [], []
    for i, b in enumerate(bms):
        row.append(btn(b["title"], f"bk:{i}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([btn("📊 Comparer les bookmakers", "cmp")])
    rows.append([btn("❌ Annuler", "cancel")])
    send(chat, f"✅ {fmt_event(ev)}\n\nQuel bookmaker surveiller ?\n"
               "Touche un bouton, ou écris son nom.", kb(rows))


def cmd_compare(chat):
    p = pending.get(chat)
    if not p or p.get("step") != "bm":
        return expired(chat)
    bms = p["bms"]
    count = {}
    for b in bms:
        for pt in b["lines"]:
            count[pt] = count.get(pt, 0) + 1
    ref = max(count, key=lambda x: (count[x], -abs(x - 2.5)))
    rows = [(b["title"], b["lines"][ref]) for b in bms if ref in b["lines"]]
    rows.sort(key=lambda r: -r[1][0])
    table = "Bookmaker       Over  Under\n"
    for name, (o, u) in rows:
        table += f"{name[:14]:<14} {o:<5.2f} {u:.2f}\n"
    send(chat, f"📊 <b>Comparaison — ligne {ref}</b> (déjà payée, aucun crédit en plus)\n"
               f"<pre>{esc(table)}</pre>")


def pick_bm(chat, b):
    p = pending[chat]
    p["bm"] = b
    lines = sorted(b["lines"])
    if len(lines) == 1:
        p["point"] = lines[0]
        return ask_side(chat)
    p["line_list"] = lines
    p["step"] = "line"
    rows = [[btn(f"Ligne {pt} (Over {b['lines'][pt][0]:.2f} | Under {b['lines'][pt][1]:.2f})", f"ln:{i}")]
            for i, pt in enumerate(lines)]
    rows.append([btn("❌ Annuler", "cancel")])
    send(chat, f"🏦 <b>{esc(b['title'])}</b> propose plusieurs lignes. Laquelle suivre ?", kb(rows))


def ask_side(chat):
    p = pending[chat]
    p["step"] = "side"
    o, u = p["bm"]["lines"][p["point"]]
    send(chat, f"🏦 <b>{esc(p['bm']['title'])}</b> — ligne {p['point']}\n"
               f"Over {o:.2f} | Under {u:.2f}\n\nQuel côté surveiller ?",
         kb([[btn("📈 Over", "sd:Over"), btn("📉 Under", "sd:Under")],
             [btn("↕️ Les deux", "sd:Both")],
             [btn("❌ Annuler", "cancel")]]))


def ask_confirm(chat, side):
    p = pending[chat]
    p["side"] = side
    p["step"] = "confirm"
    ev, b = p["event"], p["bm"]
    o, u = b["lines"][p["point"]]
    cote = {"Over": f"Over {o:.2f}", "Under": f"Under {u:.2f}",
            "Both": f"Over {o:.2f} | Under {u:.2f}"}[side]
    send(chat, f"📝 <b>Récapitulatif</b>\n⚽ {fmt_event(ev)}\n🏦 {esc(b['title'])}\n"
               f"📊 Totals, ligne {p['point']}\n🎯 Suivi : {cote}\n\n"
               f"Pré-alerte à {state['pre']} %, signal à {state['sig']} %.",
         kb([[btn("✅ Confirmer", "ok"), btn("❌ Annuler", "cancel")]]))


def confirm_match(chat):
    p = pending.get(chat)
    if not p or p.get("step") != "confirm":
        return expired(chat)
    ev, b, pt = p["event"], p["bm"], p["point"]
    o, u = b["lines"][pt]
    sides = ["Over", "Under"] if p["side"] == "Both" else [p["side"]]
    now = now_utc()
    mins = (parse_t(ev["commence_time"]) - now).total_seconds() / 60
    with lock:
        mid = state["next_mid"]
        state["next_mid"] += 1
        m = {
            "mid": mid, "id": ev["id"], "sport": ev["sport_key"], "comp": ev["sport_title"],
            "home": ev["home_team"], "away": ev["away_team"], "kickoff": ev["commence_time"],
            "bm_key": b["key"], "bm_title": b["title"], "chat": chat, "point": pt,
            "sides": sides, "ref": {"Over": o, "Under": u}, "ref_hhmm": hhmm(now),
            "history": [[hhmm(now), o, u]], "level": {"Over": 0, "Under": 0},
            "next_check": min(now + timedelta(minutes=interval_for(mins)),
                              parse_t(ev["commence_time"])).isoformat(),
        }
        state["matches"].append(m)
    save_state()
    pending.pop(chat, None)
    cote = " | ".join(f"{s} {m['ref'][s]:.2f}" for s in sides)
    send(chat, f"👀 <b>Surveillance lancée</b>\n⚽ {esc(m['home'])} vs {esc(m['away'])} "
               f"({esc(m['bm_title'])})\n📊 Ligne {pt} — cotes de départ à {m['ref_hhmm']} : {cote}",
         match_markup(mid))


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
    for m in ms:
        last = m["history"][-1]
        cur = {"Over": last[1], "Under": last[2]}
        lignes = "\n".join(f"{s} {m['point']} : {m['ref'][s]:.2f} → {cur[s]:.2f}" for s in m["sides"])
        send(chat,
             f"⚽ <b>{esc(m['home'])} vs {esc(m['away'])}</b>\n🏦 {esc(m['bm_title'])} — "
             f"coup d'envoi {hhmm(parse_t(m['kickoff']))} GMT\n{lignes}",
             match_markup(m["mid"]))


def ask_check(chat, mid):
    m = find_match(mid)
    if not m:
        send(chat, "Ce match n'est plus surveillé.")
        return
    rem = state["credits"]
    rem_txt = "inconnu" if rem is None else str(rem)
    send(chat, f"🔄 Vérifier <b>{esc(m['home'])} vs {esc(m['away'])}</b> maintenant ?\n"
               f"Coût : 1 crédit. Crédits restants : <b>{rem_txt}</b>.",
         kb([[btn("✅ Oui, vérifier", f"chkok:{mid}"), btn("❌ Non", "no")]]))


def do_check(chat, mid):
    m = find_match(mid)
    if not m:
        send(chat, "Ce match n'est plus surveillé.")
        return
    rem = state["credits"]
    if rem is not None and rem <= 1:
        send(chat, "⚠️ Plus assez de crédits pour vérifier.")
        return
    try:
        data = api_get(f"/sports/{m['sport']}/odds", bookmakers=m["bm_key"],
                       markets="totals", oddsFormat="decimal")
    except Exception as e:
        send(chat, f"⚠️ {esc(e)}")
        return
    ev = next((e for e in data if e["id"] == m["id"]), None)
    cur = process(m, ev)
    save_state()
    if not cur:
        send(chat, "Cotes indisponibles pour le moment.")
        return
    lignes = "\n".join(
        f"{s} {m['point']} : {m['ref'][s]:.2f} → {cur[s]:.2f} "
        f"({(cur[s] - m['ref'][s]) / m['ref'][s] * 100:+.0f}%)" for s in m["sides"])
    send(chat, f"🔄 <b>{esc(m['home'])} vs {esc(m['away'])}</b> à {hhmm(now_utc())} GMT\n{lignes}")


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


def cmd_credits(chat):
    with lock:
        roll_day()
        rem, used, cap = state["credits"], state["used_today"], daily_cap()
    rem_txt = "inconnu (aucun appel payant encore)" if rem is None else str(rem)
    send(chat, f"💳 Crédits restants : <b>{rem_txt}</b>\n"
               f"Utilisés aujourd'hui : {used} (limite du jour : {cap})")


def cmd_settings(chat):
    def lab(a, b):
        ok = "✔ " if (state["pre"], state["sig"]) == (a, b) else ""
        return btn(f"{ok}{a} % / {b} %", f"th:{a}:{b}")
    send(chat, f"⚙️ <b>Seuils d'alerte</b> (pré-alerte / signal)\n"
               f"Actuel : {state['pre']} % / {state['sig']} %",
         kb([[lab(5, 10)], [lab(10, 15)], [lab(15, 20)]]))


def welcome(chat):
    send(chat, "🤖 <b>Bot de baisse de cotes (Over/Under)</b>\n\n"
               f"{M_PROG} : tu écris une équipe, puis tu choisis match, bookmaker, ligne et côté.\n"
               f"{M_DAY} : matchs des prochaines 24 h par compétition.\n"
               f"{M_LIST} : matchs surveillés, avec vérification et arrêt.\n"
               f"{M_CRED} : crédits restants.\n"
               f"{M_SET} : seuils d'alerte.\n\n"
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
        elif text == M_LIST:
            cmd_list(chat)
        elif text == M_SET:
            cmd_settings(chat)
        else:
            p = pending.get(chat, {})
            if p.get("step") == "search":
                do_search(chat, text)
            elif p.get("step") == "bm":
                n = squash(text)
                b = next((x for x in p["bms"]
                          if n and (n in squash(x["title"]) or n in squash(x["key"]))), None)
                if b:
                    pick_bm(chat, b)
                else:
                    names = "\n".join("• " + esc(x["title"]) for x in p["bms"])
                    send(chat, f"❌ <b>{esc(text)}</b> ne propose pas ce match en Over/Under.\n\n"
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
        elif kind == "ev":
            clear_buttons(chat, msg_id)
            pick_event(chat, int(arg))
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
            p["point"] = p["line_list"][int(arg)]
            ask_side(chat)
        elif kind == "sd":
            if p.get("step") != "side" or arg not in ("Over", "Under", "Both"):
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
        elif kind == "th":
            a, b = arg.split(":")
            state["pre"], state["sig"] = int(a), int(b)
            save_state()
            clear_buttons(chat, msg_id)
            send(chat, f"✅ Seuils : pré-alerte à {a} %, signal à {b} %.")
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
