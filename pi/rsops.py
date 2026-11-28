"""Ops-bot screens for a web app on the Pi: today's numbers, searches, security, API keys, limits, activity.

Loaded by opsbot.py only when RS_OPS_DB is set in .env. The web app keeps its keys, bans, settings and event log in
that SQLite file (WAL mode) and re-reads keys, bans and settings every few seconds, so changes made here apply
without a restart. Keys are stored as SHA-256 hashes; a new key is shown once and the message deletes itself.

Every screen is a function returning (html, keyboard[, options]). Buttons carry "rs:..." callback data. Screens
that need typed input use "ask:<kind>[:<arg>]" buttons: opsbot sends ask_prompt() as a reply prompt and passes the
answer to answer().

.env:
    RS_OPS_DB=/home/<user>/<app>/data/ops.db
    RS_UNIT=<app>.service            systemd unit (start/stop/restart need a sudoers entry)
    RS_HEALTH=http://127.0.0.1:8000/health
    RS_NAME=Website                  label shown in the bot
    RS_DOCS=https://example.com/api  optional: API docs link sent with new keys
"""
import hashlib
import html
import ipaddress
import os
import secrets
import sqlite3
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone

import requests

IST = timezone(timedelta(hours=5, minutes=30))
DB = os.environ.get("RS_OPS_DB", "")
UNIT = os.environ.get("RS_UNIT", "")
HEALTH = os.environ.get("RS_HEALTH", "http://127.0.0.1:8000/health")
NAME = os.environ.get("RS_NAME", "Website")
DOCS = os.environ.get("RS_DOCS", "")   # API docs link shown with a new key
ENABLED = bool(DB)
e = html.escape


def B(text, data):
    return {"text": text, "callback_data": data}


def nav(refresh=None, back=None, back_label="← Back"):
    """The same bottom row on every screen: refresh, back one level, home."""
    row = []
    if refresh:
        row.append(B("🔄 Refresh", refresh))
    if back:
        row.append(B(back_label, back))
    row.append(B("🏠 Home", "menu"))
    return row


# ---------- database ----------
def _db():
    conn = sqlite3.connect(DB, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def q(sql, params=()):
    with _db() as c:
        return [dict(r) for r in c.execute(sql, params)]


def run(sql, params=()):
    with _db() as c:
        n = c.execute(sql, params).rowcount
        c.commit()
        return n


def sh(*cmd, timeout=30):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return (r.stdout + r.stderr).strip()
    except Exception as ex:
        return str(ex)


def midnight():
    return datetime.now(IST).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def when(ts):
    """'14:02' today, 'Thu 14:02' this week, '21 Nov 14:02' before that."""
    d = datetime.fromtimestamp(ts, IST)
    age = time.time() - ts
    return d.strftime("%H:%M") if ts >= midnight() else d.strftime("%a %H:%M") if age < 6 * 86400 else d.strftime("%d %b %H:%M")


def health():
    try:
        return requests.get(HEALTH, timeout=4).json()
    except Exception:
        return None


def setting(name):
    rows = q("SELECT value FROM settings WHERE key = ?", (name,))
    return rows[0]["value"] if rows else "?"


def n(x):
    return f"{x or 0:,}"


def pl(count, one, many):
    """'1 search', '3 searches'."""
    return f"{n(count)} {one if count == 1 else many}"


# ---------- words ----------
# What each logged event means, in plain words (singular, plural)
KIND_WORDS = {
    "search_public": ("search", "searches"), "search_api": ("API search", "API searches"),
    "api_record": ("API record lookup", "API record lookups"), "api_stats": ("API totals call", "API totals calls"),
    "api_states": ("API state list", "API state lists"),
    "block_ua": ("bot blocked", "bots blocked"), "block_signal": ("script blocked", "scripts blocked"),
    "captcha_fail": ("failed captcha", "failed captchas"), "rate_limited": ("too-fast request", "too-fast requests"),
    "auth_fail": ("wrong API key", "wrong API keys"), "blocked_banned": ("visit from a blocked address", "visits from blocked addresses"),
    "ban": ("address blocked automatically", "addresses blocked automatically"), "error": ("server error", "server errors"),
    "search_timeout": ("search too slow", "searches too slow"), "block_direct": ("direct visit (not via Cloudflare)", "direct visits"),
}
KIND_ICON = {
    "search_public": "🔍", "search_api": "🔑", "api_record": "🔑", "api_stats": "🔑", "api_states": "🔑",
    "block_ua": "🚫", "block_signal": "🚫", "captcha_fail": "🚫", "rate_limited": "⏳", "auth_fail": "🔒",
    "blocked_banned": "⛔", "ban": "⛔", "error": "💥", "search_timeout": "🐢", "block_direct": "🚫",
}
BLOCK_KINDS = ("block_ua", "block_signal", "captcha_fail", "rate_limited", "auth_fail", "blocked_banned", "block_direct")
API_KINDS = ("search_api", "api_record", "api_stats", "api_states")


def words(kind, count):
    one, many = KIND_WORDS.get(kind, (kind, kind))
    return f"{n(count)} {one if count == 1 else many}"


def _in(kinds):
    return ",".join("?" * len(kinds))


def today_numbers():
    t0 = midnight()
    counts = {r["kind"]: r["n"] for r in q("SELECT kind, COUNT(*) n FROM events WHERE ts >= ? GROUP BY kind", (t0,))}
    visitors = q("SELECT COUNT(DISTINCT ip) n FROM events WHERE ts >= ? AND kind = 'search_public'", (t0,))[0]["n"]
    return {
        "searches": counts.get("search_public", 0), "visitors": visitors,
        "api": sum(counts.get(k, 0) for k in API_KINDS), "blocked": sum(counts.get(k, 0) for k in BLOCK_KINDS),
        "errors": counts.get("error", 0), "slow": counts.get("search_timeout", 0),
        "bans": q("SELECT COUNT(*) n FROM bans WHERE until > ?", (time.time(),))[0]["n"],
    }


# ---------- home (website part) ----------
def home_lines():
    """Website lines for the bot's home screen."""
    h = health()
    if not h:
        act = sh("systemctl", "is-active", UNIT) if UNIT else "?"
        return [f"🔴 <b>{e(NAME)} is not answering</b> (service {e(act)})", "Open 🖥 Server to restart it."]
    pub, api = setting("public_enabled") == "1", setting("api_enabled") == "1"
    state = "🟢" if h.get("database_ready") and pub and api else "🟡"
    up = f"{state} <b>{e(NAME)}</b> is up" if h.get("database_ready") else f"🟡 <b>{e(NAME)}</b>: database not ready"
    switches = " · ".join(x for x in ("search paused" if not pub else "", "API paused" if not api else "") if x)
    try:
        t = today_numbers()
    except Exception as ex:
        return [up, f"No numbers ({e(type(ex).__name__)})"]
    lines = [up + (f" · <b>{switches}</b>" if switches else ""), "", "<b>Today</b>",
             f"🔍 {pl(t['searches'], 'search', 'searches')} by {pl(t['visitors'], 'visitor', 'visitors')}",
             f"🔑 {pl(t['api'], 'API call', 'API calls')}",
             f"🛡 {n(t['blocked'])} blocked" + (f" · {pl(t['bans'], 'address', 'addresses')} blocked now" if t["bans"] else "")]
    trouble = [x for x in (pl(t["errors"], "error", "errors") if t["errors"] else "",
                           pl(t["slow"], "slow search", "slow searches") if t["slow"] else "") if x]
    if trouble:
        lines.append("⚠️ " + " · ".join(trouble))
    return lines


def service_line():
    """One line about the web app process, for the Server screen."""
    if not UNIT:
        return ""
    act = sh("systemctl", "is-active", UNIT)
    mem = sh("systemctl", "show", UNIT, "-p", "MemoryCurrent", "--value")
    since = sh("systemctl", "show", UNIT, "-p", "ActiveEnterTimestamp", "--value")
    try:
        mem = f" · {int(mem) / 1e6:.0f} MB"
    except ValueError:
        mem = ""
    since = f" · since {e(' '.join(since.split()[1:3])[:16])}" if since and act == "active" else ""
    return f"🔎 Website service: <b>{e(act)}</b>{mem}{since}"


# ---------- searches ----------
def searches_view(count=15):
    rows = q("SELECT ts, kind, ip, key_id, query, state, results, ms FROM events "
             "WHERE kind IN ('search_public', 'search_api') ORDER BY id DESC LIMIT ?", (count,))
    t = today_numbers()
    lines = ["🔍 <b>Latest searches</b>",
             f"Today: {pl(t['searches'], 'search', 'searches')} on the site, {pl(t['api'], 'API call', 'API calls')}", ""]
    for r in rows:
        who = f"key #{r['key_id']}" if r["key_id"] else (r["ip"] or "?")
        found = "no match" if not r["results"] else f"{r['results']} found"
        lines.append(f"{when(r['ts'])}  {'🔑' if r['kind'] == 'search_api' else '🔍'} <b>{e((r['query'] or '').title())}</b>"
                     + (f" · {e(r['state'].title())}" if r["state"] else ""))
        lines.append(f"      {found} · {r['ms'] or 0} ms · <code>{e(str(who))}</code>")
    if not rows:
        lines.append("No searches yet.")
    kb = []
    if count < 40 and len(rows) == count:
        kb.append([B("Show more", "rs:searches:40")])
    return "\n".join(lines)[:4000], kb + [nav("rs:searches" + (f":{count}" if count != 15 else ""))]


# ---------- security ----------
def security_view():
    since = time.time() - 86400
    kinds = q(f"SELECT kind, COUNT(*) n FROM events WHERE ts >= ? AND kind IN ({_in(BLOCK_KINDS + ('ban',))}) "
              "GROUP BY kind ORDER BY n DESC", (since, *BLOCK_KINDS, "ban"))
    top = q(f"SELECT ip, COUNT(*) n FROM events WHERE ts >= ? AND kind IN ({_in(BLOCK_KINDS)}) AND ip IS NOT NULL "
            "GROUP BY ip ORDER BY n DESC LIMIT 4", (since, *BLOCK_KINDS))
    heavy = q("SELECT ip, COUNT(*) n FROM events WHERE ts >= ? AND kind = 'search_public' AND ip IS NOT NULL "
              "GROUP BY ip ORDER BY n DESC LIMIT 3", (since,))
    bans = q("SELECT ip, until, manual FROM bans WHERE until > ? ORDER BY until DESC LIMIT 6", (time.time(),))
    lines = ["🛡 <b>Security</b> · last 24 hours", ""]
    if kinds:
        lines += [f"• {words(k['kind'], k['n'])}" for k in kinds]
    else:
        lines.append("✅ Nothing was blocked.")
    lines.append("")
    lines.append(f"<b>Blocked addresses now: {len(bans)}</b>" if bans else "No address is blocked right now.")
    if top or heavy or bans:
        lines.append("\nTap an address to see what it did, or to block or unblock it.")
    kb = []
    for b in bans:
        left = (b["until"] - time.time()) / 3600
        kb.append([B(f"⛔ {b['ip']} · {left:.0f} h left" if left < 24 * 30 else f"⛔ {b['ip']} · long term", f"rs:ip:{b['ip']}")])
    banned = {b["ip"] for b in bans}
    for t in top:
        if t["ip"] not in banned:
            kb.append([B(f"🚫 {t['ip']} · blocked {t['n']}×", f"rs:ip:{t['ip']}")])
    seen = banned | {t["ip"] for t in top}
    for h in heavy:
        if h["ip"] not in seen:
            kb.append([B(f"🔍 {h['ip']} · {pl(h['n'], 'search', 'searches')}", f"rs:ip:{h['ip']}")])
    kb.append([B("⛔ Block an address", "ask:ban")])
    return "\n".join(lines)[:4000], kb + [nav("rs:sec")]


def ip_view(ip):
    rows = q("SELECT ts, kind, query, state, results, detail FROM events WHERE ip = ? ORDER BY id DESC LIMIT 20", (ip,))
    ban = q("SELECT until, reason, manual FROM bans WHERE ip = ? AND until > ?", (ip, time.time()))
    day = q("SELECT COUNT(*) n FROM events WHERE ip = ? AND ts >= ? AND kind = 'search_public'", (ip, midnight()))[0]["n"]
    lines = [f"👤 <b>{e(ip)}</b>", f"{pl(day, 'search', 'searches')} today"]
    if ban:
        left = (ban[0]["until"] - time.time()) / 3600
        lines.append(f"⛔ <b>Blocked</b> for {left:.0f} more hours" + (" (by you)" if ban[0]["manual"] else f" · {e(ban[0]['reason'][:80])}"))
    lines += ["", "<b>Latest activity</b>"]
    for r in rows:
        one = KIND_WORDS.get(r["kind"], (r["kind"],))[0]
        what = f"<b>{e((r['query'] or '').title())}</b>" + (f" · {e(r['state'].title())}" if r["state"] else "") if r["query"] else one
        if r["kind"] not in ("search_public", "search_api") and r["query"]:
            what = f"{one}: {what}"
        lines.append(f"{when(r['ts'])}  {KIND_ICON.get(r['kind'], '•')} {what}"
                     + (f" → {r['results']}" if r["results"] is not None else ""))
    if not rows:
        lines.append("Nothing from this address.")
    if ban:
        act = [[B("✅ Unblock", f"rs:unban:{ip}")]]
    else:
        act = [[B("⛔ Block 1 day", f"rs:ban:24:{ip}"), B("⛔ Block 7 days", f"rs:ban:168:{ip}")],
               [B("⛔ Block for good", f"rs:ban:87600:{ip}")]]
    return "\n".join(lines)[:4000], act + [nav(f"rs:ip:{ip}", "rs:sec", "← Security")]


def _valid_ip(ip):
    try:
        ipaddress.ip_address(ip)
        return True
    except ValueError:
        return False


def ban(ip, hours):
    run("INSERT INTO bans(ip, until, reason, created, manual) VALUES (?, ?, 'blocked from the ops bot', ?, 1) "
        "ON CONFLICT(ip) DO UPDATE SET until = excluded.until, reason = excluded.reason, manual = 1",
        (ip, time.time() + hours * 3600, time.time()))


# ---------- API keys ----------
PRESETS = {"L": ("Light", 10, 500), "S": ("Standard", 30, 2000), "H": ("Heavy", 60, 10000)}
VALIDITY = (("30 days", 30), ("90 days", 90), ("1 year", 365), ("No end date", 0))
DRAFTS = {}   # new-key names waiting for limits/validity, by short token (lost on restart, which is fine)


def _used_today():
    return {r["key_id"]: r["n"] for r in q("SELECT key_id, COUNT(*) n FROM events WHERE ts >= ? AND key_id IS NOT NULL "
                                           "GROUP BY key_id", (midnight(),))}


def _expired(k):
    return bool(k["expires_at"]) and k["expires_at"] < datetime.now(IST).isoformat(timespec="seconds")


def keys_view():
    rows = q("SELECT id, label, per_min, per_day, enabled, expires_at FROM api_keys ORDER BY id")
    used = _used_today()
    lines = ["🔑 <b>API keys</b>", ""]
    if rows:
        lines.append("Tap a key to turn it off, change its limits or delete it.")
        lines.append("🟢 working · ⏸ turned off · ⌛ expired")
    else:
        lines.append("No keys yet. Make one for each person or app that uses the API.")
    kb = []
    for k in rows:
        icon = "⌛" if _expired(k) else "🟢" if k["enabled"] else "⏸"
        kb.append([B(f"{icon} #{k['id']} {k['label'][:22]} · {used.get(k['id'], 0)}/{n(k['per_day'])} today", f"rs:key:{k['id']}")])
    kb.append([B("➕ New key", "ask:newkey")])
    return "\n".join(lines), kb + [nav("rs:keys")]


def key_view(kid, note=""):
    rows = q("SELECT * FROM api_keys WHERE id = ?", (kid,))
    if not rows:
        return "That key no longer exists.", [nav(None, "rs:keys", "← Keys")]
    k = rows[0]
    used = _used_today().get(kid, 0)
    status = "⌛ expired" if _expired(k) else "🟢 working" if k["enabled"] else "⏸ turned off"
    lines = ([note, ""] if note else []) + [
        f"🔑 <b>Key #{k['id']} · {e(k['label'])}</b>",
        f"Status: <b>{status}</b>",
        f"Starts with <code>{e(k['prefix'])}…</code>",
        "",
        f"Limits: {n(k['per_min'])} a minute, {n(k['per_day'])} a day",
        f"Used today: {n(used)} of {n(k['per_day'])}",
        f"Last used: {e((k['last_used'] or 'never')[:16].replace('T', ' '))}",
        f"Made: {e((k['created_at'] or '?')[:10])}" + (f" · ends {e(k['expires_at'][:10])}" if k["expires_at"] else " · no end date"),
    ]
    kb = [[B("⏸ Turn off" if k["enabled"] else "▶️ Turn on", f"rs:key:{kid}:{'off' if k['enabled'] else 'on'}"),
           B("📏 Change limits", f"rs:key:{kid}:lim")],
          [B("📅 Add 30 days", f"rs:key:{kid}:ext"), B("🗑 Delete", f"rs:key:{kid}:askdel")]]
    return "\n".join(lines), kb + [nav(f"rs:key:{kid}", "rs:keys", "← Keys")]


def key_limits_view(kid):
    rows = q("SELECT label, per_min, per_day FROM api_keys WHERE id = ?", (kid,))
    if not rows:
        return "That key no longer exists.", [nav(None, "rs:keys", "← Keys")]
    k = rows[0]
    text = (f"📏 <b>Limits for key #{kid} · {e(k['label'])}</b>\nNow: {n(k['per_min'])} a minute, {n(k['per_day'])} a day\n\n"
            "Pick a level, or type your own numbers.")
    kb = [[B(f"{name} · {pm}/min, {n(pd)}/day", f"rs:key:{kid}:set:{pm}:{pd}")] for name, pm, pd in PRESETS.values()]
    kb.append([B("✏️ Type my own", f"ask:keylim:{kid}")])
    return text, kb + [nav(None, f"rs:key:{kid}", "← Key")]


def new_key(label, per_min, per_day, days):
    raw = "rk_" + secrets.token_urlsafe(30)
    now = datetime.now(IST)
    expires = (now + timedelta(days=days)).isoformat(timespec="seconds") if days else None
    with _db() as c:
        cur = c.execute("INSERT INTO api_keys(label, prefix, key_hash, per_min, per_day, enabled, created_at, expires_at) "
                        "VALUES (?, ?, ?, ?, ?, 1, ?, ?)",
                        (label[:60], raw[:10], hashlib.sha256(raw.encode()).hexdigest(), per_min, per_day,
                         now.isoformat(timespec="seconds"), expires))
        c.commit()
        return cur.lastrowid, raw, expires


def newkey_limits_view(tok):
    label = DRAFTS.get(tok)
    if not label:
        return "That draft has expired. Start again.", [[B("➕ New key", "ask:newkey")], nav(None, "rs:keys", "← Keys")]
    kb = [[B(f"{name} · {pm}/min, {n(pd)}/day", f"rs:nk:{tok}:{code}")] for code, (name, pm, pd) in PRESETS.items()]
    return (f"➕ <b>New key for {e(label)}</b>\n\nStep 2 of 3: how much may it be used?",
            kb + [nav(None, "rs:keys", "✖️ Cancel")])


def newkey_validity_view(tok, code):
    label = DRAFTS.get(tok)
    if not label or code not in PRESETS:
        return newkey_limits_view(tok)
    name, pm, pd = PRESETS[code]
    kb = [[B(lbl, f"rs:nk:{tok}:{code}:{days}") for lbl, days in VALIDITY[:2]],
          [B(lbl, f"rs:nk:{tok}:{code}:{days}") for lbl, days in VALIDITY[2:]]]
    return (f"➕ <b>New key for {e(label)}</b> · {name}, {pm}/min, {n(pd)}/day\n\nStep 3 of 3: how long should it work?",
            kb + [nav(None, f"rs:nk:{tok}", "← Back")])


def newkey_create(tok, code, days):
    label = DRAFTS.pop(tok, None)
    if not label or code not in PRESETS:
        return newkey_limits_view(tok)
    _, pm, pd = PRESETS[code]
    kid, raw, exp = new_key(label, pm, pd, days)
    text = (f"✅ <b>Key #{kid} made for {e(label)}</b>\n{pm} a minute · {n(pd)} a day · "
            + (f"works until {e(exp[:10])}" if exp else "no end date")
            + f"\n\n<code>{e(raw)}</code>\n\nTap the key to copy it and send it to them. It is stored only as a hash, so "
            "this is the only time it is shown. <b>This message deletes itself in 5 minutes.</b>\n\n"
            "They send it in the <code>X-API-Key</code> header." + (f" Docs: {e(DOCS)}" if DOCS else ""))
    return text, [[B("Open key", f"rs:key:{kid}"), B("🔑 All keys", "rs:keys")]], {"delete_after": 300}


# ---------- limits and switches ----------
# (setting, short button label, sentence) in the order shown; names must match the app's DEFAULT_SETTINGS
LIMITS = [
    ("pub_per_min", "Visitor per minute", "searches one visitor may make in a minute"),
    ("pub_per_hour", "Visitor per hour", "searches one visitor may make in an hour"),
    ("pub_per_day", "Visitor per day", "searches one visitor may make in a day (then blocked until midnight)"),
    ("subnet_per_day", "Network per day", "searches from one network (a /24 block of addresses) in a day"),
    ("global_per_day", "Whole site per day", "searches on the whole site in a day (then search pauses)"),
    ("pub_max_results", "Results per page", "results shown per page"),
    ("pub_max_pages", "Pages per search", "pages a visitor may open per search"),
    ("key_per_min", "New key per minute", "default per-minute limit for new API keys"),
    ("key_per_day", "New key per day", "default daily limit for new API keys"),
    ("ban_hours", "Auto-block hours", "how long an automatic block lasts, in hours"),
]
LIMIT_INFO = {k: (label, sentence) for k, label, sentence in LIMITS}
# kept for typed /setlimit
SETTINGS = {k: sentence for k, _, sentence in LIMITS}
SETTINGS.update({"public_enabled": "public search on (1) / off (0)", "api_enabled": "API on (1) / off (0)"})


def set_setting(name, value):
    run("INSERT INTO settings(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (name, value))


def limits_view(note=""):
    v = {r["key"]: r["value"] for r in q("SELECT key, value FROM settings")}
    g = lambda k: n(int(v[k])) if str(v.get(k, "")).isdigit() else "?"
    pub, api = v.get("public_enabled") == "1", v.get("api_enabled") == "1"
    lines = ([note, ""] if note else []) + [
        "⚙️ <b>Limits and switches</b>",
        f"Public search: <b>{'on' if pub else 'PAUSED'}</b> · API: <b>{'on' if api else 'PAUSED'}</b>",
        "",
        f"<b>Each visitor</b>: {g('pub_per_min')} a minute, {g('pub_per_hour')} an hour, {g('pub_per_day')} a day",
        f"<b>Each network</b>: {g('subnet_per_day')} a day",
        f"<b>Whole site</b>: {g('global_per_day')} a day",
        f"<b>Results</b>: {g('pub_max_results')} per page, up to {g('pub_max_pages')} pages",
        f"<b>New API keys</b>: {g('key_per_min')} a minute, {g('key_per_day')} a day",
        f"<b>Automatic blocks</b> last {g('ban_hours')} hours",
        "",
        "Changes apply within 5 seconds. Tap one to change it.",
    ]
    kb = [[B("⏸ Pause search" if pub else "▶️ Resume search", f"rs:sw:public_enabled:{0 if pub else 1}"),
           B("⏸ Pause API" if api else "▶️ Resume API", f"rs:sw:api_enabled:{0 if api else 1}")]]
    row = []
    for k, label, _ in LIMITS:
        row.append(B(f"{label} · {g(k)}", f"ask:set:{k}"))
        if len(row) == 2:
            kb.append(row)
            row = []
    if row:
        kb.append(row)
    return "\n".join(lines), kb + [nav("rs:lim")]


# ---------- activity ----------
def activity_view(count=25):
    """Everything that happened on the website, newest first."""
    rows = q("SELECT ts, kind, ip, key_id, query, state, results, detail FROM events ORDER BY id DESC LIMIT ?", (count,))
    lines = ["📜 <b>Activity</b> · newest first", ""]
    for r in rows:
        who = f"key #{r['key_id']}" if r["key_id"] else (r["ip"] or "?")
        one = KIND_WORDS.get(r["kind"], (r["kind"],))[0]
        if r["query"]:
            what = f"<b>{e(r['query'].title())}</b>" + (f" · {e(r['state'].title())}" if r["state"] else "")
            what += f" → {r['results']}" if r["results"] is not None else ""
            if r["kind"] not in ("search_public", "search_api"):
                what = f"{one}: {what}"
        else:
            what = one + (f" · {e(r['detail'][:40])}" if r["detail"] and r["kind"] in ("error", "ban") else "")
        lines.append(f"{when(r['ts'])}  {KIND_ICON.get(r['kind'], '•')} {what} · <code>{e(str(who))}</code>")
    if not rows:
        lines.append("Nothing yet.")
    return "\n".join(lines)[:4000], [[B("🔍 Only searches", "rs:searches"), B("🛡 Security", "rs:sec")],
                                     [B("🖥 Technical log", "rs:applog")], nav("logs")]


def applog_view():
    out = sh("journalctl", "-u", UNIT, "-n", "25", "--no-pager", "-o", "short-iso") if UNIT else "RS_UNIT is not set."
    return (f"🖥 <b>Technical log</b> (website service)\n<pre>{e(out[-3500:] or 'No log lines yet.')}</pre>",
            [nav("rs:applog", "logs", "← Activity")])


def service(act):
    if not UNIT:
        return "RS_UNIT is not set."
    out = sh("sudo", "-n", "systemctl", act, UNIT, timeout=60)
    time.sleep(2)
    now = sh("systemctl", "is-active", UNIT)
    word = {"restart": "Restarted", "stop": "Stopped", "start": "Started"}.get(act, act)
    return (f"{'✅' if (now == 'active') != (act == 'stop') else '⚠️'} {word}. The website service is now <b>{e(now)}</b>."
            + (f"\n<pre>{e(out[-500:])}</pre>" if out else ""))


# ---------- button callbacks ----------
def view(data):
    """Callbacks starting with 'rs'. Returns (html, keyboard[, options])."""
    if not ENABLED:
        return "This bot has no web app configured (RS_OPS_DB is not set).", [nav()]
    p = data.split(":")
    v = p[1] if len(p) > 1 else ""
    if v == "searches":
        return searches_view(int(p[2]) if len(p) > 2 and p[2].isdigit() else 15)
    if v in ("sec", "abuse"):
        return security_view()
    if v == "ip" and len(p) >= 3:
        return ip_view(":".join(p[2:]))
    if v == "ban" and len(p) >= 4 and p[2].isdigit():
        ip = ":".join(p[3:])
        if _valid_ip(ip):
            ban(ip, int(p[2]))
        return ip_view(ip)
    if v == "unban" and len(p) >= 3:
        ip = ":".join(p[2:])
        run("DELETE FROM bans WHERE ip = ?", (ip,))
        return ip_view(ip)
    if v == "keys":
        return keys_view()
    if v == "key" and len(p) >= 3 and p[2].isdigit():
        kid = int(p[2])
        act = p[3] if len(p) > 3 else ""
        if act in ("on", "off"):
            run("UPDATE api_keys SET enabled = ? WHERE id = ?", (int(act == "on"), kid))
            return key_view(kid, f"{'▶️ Turned on' if act == 'on' else '⏸ Turned off'}. Applies within 5 seconds.")
        if act == "lim":
            return key_limits_view(kid)
        if act == "set" and len(p) == 6 and p[4].isdigit() and p[5].isdigit():
            run("UPDATE api_keys SET per_min = ?, per_day = ? WHERE id = ?", (int(p[4]), int(p[5]), kid))
            return key_view(kid, f"📏 Limits changed to {p[4]} a minute, {n(int(p[5]))} a day.")
        if act == "ext":
            rows = q("SELECT expires_at FROM api_keys WHERE id = ?", (kid,))
            if rows:
                base = max(datetime.now(IST), datetime.fromisoformat(rows[0]["expires_at"])) if rows[0]["expires_at"] else None
                if base is None:
                    return key_view(kid, "This key has no end date, so there is nothing to extend.")
                new = (base + timedelta(days=30)).isoformat(timespec="seconds")
                run("UPDATE api_keys SET expires_at = ? WHERE id = ?", (new, kid))
                return key_view(kid, f"📅 Now works until {new[:10]}.")
        if act == "askdel":
            return (f"🗑 <b>Delete key #{kid}?</b>\nAnything using it stops working within 5 seconds. This can't be undone.",
                    [[B("🗑 Yes, delete it", f"rs:key:{kid}:del"), B("Keep it", f"rs:key:{kid}")]])
        if act == "del":
            run("DELETE FROM api_keys WHERE id = ?", (kid,))
            return keys_view()
        return key_view(kid)
    if v == "nk" and len(p) >= 3:
        tok = p[2]
        if len(p) == 3:
            return newkey_limits_view(tok)
        if len(p) == 4:
            return newkey_validity_view(tok, p[3])
        if len(p) == 5 and p[4].isdigit():
            return newkey_create(tok, p[3], int(p[4]))
    if v == "lim":
        return limits_view()
    if v == "sw" and len(p) == 4 and p[2] in ("public_enabled", "api_enabled"):
        set_setting(p[2], "1" if p[3] == "1" else "0")
        what = "Public search" if p[2] == "public_enabled" else "The API"
        return limits_view(f"{'▶️' if p[3] == '1' else '⏸'} {what} is now <b>{'on' if p[3] == '1' else 'paused'}</b>.")
    if v == "applog":
        return applog_view()
    if v == "restart":
        return ("🔁 <b>Restart the website?</b>\nSearches pause for a few seconds.",
                [[B("✅ Yes, restart", "rs:restart!"), B("No", "srv")]])
    if v == "restart!":
        return service("restart"), [nav(None, "srv", "← Server")]
    return activity_view()


# ---------- typed input ----------
def ask_prompt(kind, arg=""):
    """Text and input placeholder for a reply prompt, or None if the kind is unknown."""
    if kind == "newkey":
        return ("➕ <b>New API key</b>\n\nStep 1 of 3: send a name for it, such as the person or app it is for.\n"
                "Send /cancel to stop.", "Name, e.g. Partner app")
    if kind == "ban":
        return ("⛔ <b>Block an address</b>\n\nSend the IP address. Add hours after it to block it for a while, "
                "e.g. <code>1.2.3.4 24</code>; without hours it is blocked for good.\nSend /cancel to stop.", "1.2.3.4")
    if kind == "keylim" and arg.isdigit():
        return (f"📏 <b>Limits for key #{arg}</b>\n\nSend two numbers: per minute and per day, e.g. <code>30 2000</code>.\n"
                "Send /cancel to stop.", "30 2000")
    if kind == "set" and arg in LIMIT_INFO:
        label, sentence = LIMIT_INFO[arg]
        return (f"⚙️ <b>{e(label)}</b>\nThe number of {e(sentence)}.\nNow: <b>{e(setting(arg))}</b>\n\n"
                "Send the new number, or /cancel.", "New number")
    return None


def answer(kind, arg, text):
    """The owner's reply to an ask_prompt. Returns a screen."""
    text = text.strip()
    if kind == "newkey":
        label = " ".join(text.split())[:60]
        if not label:
            return "The name can't be empty.", [[B("➕ Try again", "ask:newkey")], nav(None, "rs:keys", "← Keys")]
        tok = secrets.token_hex(4)
        DRAFTS[tok] = label
        return newkey_limits_view(tok)
    if kind == "ban":
        parts = text.split()
        ip = parts[0] if parts else ""
        if not _valid_ip(ip):
            return (f"<code>{e(ip)}</code> is not an IP address.", [[B("⛔ Try again", "ask:ban")], nav(None, "rs:sec", "← Security")])
        hours = float(parts[1]) if len(parts) > 1 and parts[1].replace(".", "", 1).isdigit() else 24 * 3650
        ban(ip, hours)
        return ip_view(ip)
    if kind == "keylim" and arg.isdigit():
        nums = [x for x in text.replace(",", " ").split() if x.isdigit()]
        if len(nums) != 2 or not (0 < int(nums[0]) <= 10000 and 0 < int(nums[1]) <= 10_000_000):
            return ("Send two numbers, per minute and per day, e.g. <code>30 2000</code>.",
                    [[B("✏️ Try again", f"ask:keylim:{arg}")], nav(None, f"rs:key:{arg}", "← Key")])
        run("UPDATE api_keys SET per_min = ?, per_day = ? WHERE id = ?", (int(nums[0]), int(nums[1]), int(arg)))
        return key_view(int(arg), f"📏 Limits changed to {nums[0]} a minute, {n(int(nums[1]))} a day.")
    if kind == "set" and arg in LIMIT_INFO:
        val = text.replace(",", "")
        if not val.isdigit() or int(val) > 10_000_000:
            return ("Send a whole number, e.g. <code>100</code>.", [[B("✏️ Try again", f"ask:set:{arg}")], nav(None, "rs:lim", "← Limits")])
        set_setting(arg, str(int(val)))
        return limits_view(f"✅ <b>{e(LIMIT_INFO[arg][0])}</b> is now {n(int(val))}.")
    return "That prompt has expired.", [nav()]


# ---------- typed commands (shortcuts; everything is also on the buttons) ----------
HELP = """📖 <b>How to use this bot</b>

Everything is on the buttons: send /menu to open the home screen. Each screen ends with
🔄 Refresh · ← Back · 🏠 Home.

<b>Shortcuts</b>
/menu · home screen
/searches · latest searches
/security · blocked visitors and blocks
/keys · API keys (➕ New key is on that screen)
/limits · limits and on/off switches
/activity · everything happening on the site
/server · Pi, website service, fans, power, updates

<b>Quick actions</b>
/ip 1.2.3.4 · what one address did
/ban 1.2.3.4 · block it (add hours: /ban 1.2.3.4 24)
/unban 1.2.3.4 · unblock it
/newkey Name · make a key with standard limits"""

ALIASES = {
    "site": "rs_home", "sitestatus": "rs_home", "searches": "rs_searches", "security": "rs_sec", "blocked": "rs_sec",
    "abuse": "rs_sec", "ip": "rs_ip", "ban": "rs_ban", "unban": "rs_unban", "keys": "rs_keys", "newkey": "rs_newkey",
    "keylimit": "rs_limit", "keyoff": "rs_keyoff", "keyon": "rs_keyon", "keydel": "rs_keydel",
    "limits": "rs_settings", "setlimit": "rs_set", "public": "rs_public", "api": "rs_api", "applog": "rs_applog",
    "activity": "rs_activity", "restartsite": "rs_restart", "stopsite": "rs_stop", "startsite": "rs_start", "help": "rs_help",
}


def handles(word):
    """True when a typed command (without the slash) belongs to this module."""
    return word in ALIASES or word == "rs" or word.startswith("rs_")


def command(text, send, delete_later):
    """Typed commands with arguments. `send(html, kb=None)` posts a message and returns its id;
    `delete_later(message_id, seconds)` removes a message after a while (used for new keys)."""
    if not ENABLED:
        send("This bot has no web app configured (RS_OPS_DB is not set).")
        return
    parts = text.split()
    cmd = parts[0].lstrip("/").split("@")[0].lower()
    cmd = ALIASES.get(cmd, cmd)
    a = parts[1:]
    screens = {"rs_searches": lambda: searches_view(min(40, int(a[0])) if a and a[0].isdigit() else 15),
               "rs_sec": security_view, "rs_abuse": security_view, "rs_keys": keys_view, "rs_settings": limits_view,
               "rs_activity": activity_view, "rs_logs": activity_view, "rs_applog": applog_view}
    try:
        if cmd in screens:
            return send(*screens[cmd]()[:2])
        if cmd == "rs_help":
            return send(HELP, [nav()])
        if cmd == "rs_ip" and a:
            return send(*ip_view(a[0]))
        if cmd == "rs_ban" and a and _valid_ip(a[0]):
            hours = float(a[1]) if len(a) > 1 else 24 * 3650
            ban(a[0], hours)
            return send(*ip_view(a[0]))
        if cmd == "rs_unban" and a:
            run("DELETE FROM bans WHERE ip = ?", (a[0],))
            return send(*ip_view(a[0]))
        if cmd == "rs_newkey" and a:
            nums = [int(x) for x in a[1:4] if x.isdigit()] + [None, None, None]
            label = " ".join(x for x in a if not x.isdigit())[:60] or a[0]
            pm = nums[0] or int(setting("key_per_min") or 30)
            pd = nums[1] or int(setting("key_per_day") or 2000)
            kid, raw, exp = new_key(label, pm, pd, nums[2])
            mid = send(f"✅ <b>Key #{kid} made for {e(label)}</b>\n{pm} a minute · {n(pd)} a day · "
                       + (f"works until {e(exp[:10])}" if exp else "no end date")
                       + f"\n\n<code>{e(raw)}</code>\n\nTap to copy. Shown only once; <b>this message deletes itself in "
                       "5 minutes.</b>", [[B("Open key", f"rs:key:{kid}"), B("🔑 All keys", "rs:keys")]])
            if mid:
                delete_later(mid, 300)
            return
        if cmd == "rs_limit" and len(a) == 3 and all(x.isdigit() for x in a):
            run("UPDATE api_keys SET per_min = ?, per_day = ? WHERE id = ?", (int(a[1]), int(a[2]), int(a[0])))
            return send(*key_view(int(a[0]), f"📏 Limits changed to {a[1]} a minute, {a[2]} a day."))
        if cmd in ("rs_keyoff", "rs_keyon") and a and a[0].isdigit():
            run("UPDATE api_keys SET enabled = ? WHERE id = ?", (int(cmd == "rs_keyon"), int(a[0])))
            return send(*key_view(int(a[0]), "Done. Applies within 5 seconds."))
        if cmd == "rs_keydel" and a and a[0].isdigit():
            return send(*view(f"rs:key:{int(a[0])}:askdel")[:2])
        if cmd == "rs_set" and len(a) == 2 and a[0].lower() in SETTINGS and a[1].isdigit():
            set_setting(a[0].lower(), a[1])
            return send(*limits_view(f"✅ <code>{e(a[0].lower())}</code> = {e(a[1])}"))
        if cmd in ("rs_public", "rs_api") and a and a[0].lower() in ("on", "off"):
            name = "public_enabled" if cmd == "rs_public" else "api_enabled"
            return send(*view(f"rs:sw:{name}:{1 if a[0].lower() == 'on' else 0}")[:2])
        if cmd in ("rs_restart", "rs_stop", "rs_start"):
            return send(service(cmd[3:]), [nav(None, "srv", "← Server")])
    except (sqlite3.Error, ValueError) as ex:
        return send(f"⚠️ {e(type(ex).__name__)}: {e(str(ex))[:300]}")
    if cmd in USAGE:   # the command was used without (valid) details: show exactly how to use it
        text, kb = USAGE[cmd]
        return send(text, kb + [nav()])
    send(HELP, [nav()])


# How to use each command that needs details, with an example and the button that does the same thing
USAGE = {
    "rs_ip": ("👤 <b>/ip</b> shows what one address did.\n\nSend: <code>/ip 1.2.3.4</code>\n\n"
              "Or open Security and tap an address.", [[B("🛡 Security", "rs:sec")]]),
    "rs_ban": ("⛔ <b>/ban</b> blocks an address.\n\nFor good: <code>/ban 1.2.3.4</code>\n"
               "For 24 hours: <code>/ban 1.2.3.4 24</code>", [[B("⛔ Block an address", "ask:ban")]]),
    "rs_unban": ("✅ <b>/unban</b> removes a block.\n\nSend: <code>/unban 1.2.3.4</code>\n\n"
                 "Or open Security: blocked addresses are listed there.", [[B("🛡 Security", "rs:sec")]]),
    "rs_newkey": ("🔑 <b>/newkey</b> makes an API key.\n\nStandard limits: <code>/newkey Partner</code>\n"
                  "Own limits (per minute, per day, days valid): <code>/newkey Partner 30 2000 90</code>\n\n"
                  "Or use the button for a guided setup.", [[B("➕ New key", "ask:newkey")]]),
    "rs_limit": ("📏 <b>/keylimit</b> changes a key's limits.\n\nKey 2 to 60 a minute, 5,000 a day:\n"
                 "<code>/keylimit 2 60 5000</code>", [[B("🔑 API keys", "rs:keys")]]),
    "rs_keyoff": ("⏸ <b>/keyoff</b> turns a key off.\n\nSend: <code>/keyoff 2</code> (the key's number)",
                  [[B("🔑 API keys", "rs:keys")]]),
    "rs_keyon": ("▶️ <b>/keyon</b> turns a key back on.\n\nSend: <code>/keyon 2</code> (the key's number)",
                 [[B("🔑 API keys", "rs:keys")]]),
    "rs_keydel": ("🗑 <b>/keydel</b> deletes a key (you confirm first).\n\nSend: <code>/keydel 2</code> (the key's number)",
                  [[B("🔑 API keys", "rs:keys")]]),
    "rs_set": ("⚙️ <b>/setlimit</b> changes one limit.\n\nExample: <code>/setlimit pub_per_day 100</code>\n\nNames:\n"
               + "\n".join(f"<code>{k}</code> · {e(label)}" for k, label, _ in LIMITS)
               + "\n\nEasier: open Limits and tap the one to change.", [[B("⚙️ Limits", "rs:lim")]]),
    "rs_public": ("🔍 <b>/public</b> pauses or resumes the search page.\n\n<code>/public off</code> or <code>/public on</code>",
                  [[B("⚙️ Limits and switches", "rs:lim")]]),
    "rs_api": ("🔑 <b>/api</b> pauses or resumes the API.\n\n<code>/api off</code> or <code>/api on</code>",
               [[B("⚙️ Limits and switches", "rs:lim")]]),
}


def delete_after(tg, chat, message_id, seconds):
    def _run():
        time.sleep(seconds)
        tg("deleteMessage", chat_id=chat, message_id=message_id)
    threading.Thread(target=_run, daemon=True).start()
