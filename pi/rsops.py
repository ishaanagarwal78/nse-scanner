"""Ops-bot controls for a web app on the Pi: status, logs, searches, abuse, API keys, bans and live settings.

Loaded by opsbot.py only when RS_OPS_DB is set in .env. The web app keeps its keys, bans, settings and event log in
that SQLite file (WAL mode) and re-reads keys, bans and settings every few seconds, so changes made here apply
without a restart. Keys are stored as SHA-256 hashes; a new key is shown once and the message deletes itself.

.env:
    RS_OPS_DB=/home/<user>/<app>/data/ops.db
    RS_UNIT=<app>.service            systemd unit (start/stop/restart need a sudoers entry)
    RS_HEALTH=http://127.0.0.1:8000/health
    RS_NAME=Website                  label shown in the bot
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
ENABLED = bool(DB)

# must match the app's DEFAULT_SETTINGS names; descriptions shown in /limits
SETTINGS = {
    "public_enabled": "public search page on (1) / off (0)",
    "api_enabled": "API on (1) / off (0)",
    "pub_per_min": "public searches per IP per minute",
    "pub_per_hour": "public searches per IP per hour",
    "pub_per_day": "public searches per IP per day (then banned until midnight)",
    "subnet_per_day": "public searches per network (/24) per day",
    "global_per_day": "all public searches per day (then paused)",
    "pub_max_results": "results per page",
    "pub_max_pages": "pages per search",
    "key_per_min": "default per-minute limit for new keys",
    "key_per_day": "default daily quota for new keys",
    "ban_hours": "automatic ban length (hours)",
}
BLOCK_KINDS = ("block_ua", "block_signal", "captcha_fail", "rate_limited", "auth_fail", "blocked_banned",
               "block_direct", "ban", "error", "search_timeout")
e = html.escape


def B(text, data):
    return {"text": text, "callback_data": data}


BACK = [B("🔎 " + NAME, "rs"), B("⬅️ Menu", "menu")]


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


def hm(ts):
    return datetime.fromtimestamp(ts, IST).strftime("%d %b %H:%M")


def health():
    try:
        return requests.get(HEALTH, timeout=4).json()
    except Exception:
        return None


def setting(name):
    rows = q("SELECT value FROM settings WHERE key = ?", (name,))
    return rows[0]["value"] if rows else "?"


def status_line():
    """One line for the main Pi status screen."""
    if not ENABLED:
        return ""
    h = health()
    act = sh("systemctl", "is-active", UNIT) if UNIT else "?"
    if not h:
        return f"🔎 {e(NAME)}: <b>{e(act)}</b>, not answering"
    try:
        n = q("SELECT COUNT(*) n FROM events WHERE ts >= ? AND kind = 'search_public'", (midnight(),))[0]["n"]
    except Exception:
        n = "?"
    return (f"🔎 {e(NAME)}: <b>{'up' if h.get('database_ready') else 'degraded'}</b> · {n} searches today"
            + ("" if h.get("public_search") else " · public search OFF"))


def usage_line():
    """Website numbers for the Usage screen."""
    try:
        t0 = midnight()
        r = q("SELECT SUM(kind = 'search_public') s, COUNT(DISTINCT CASE WHEN kind = 'search_public' THEN ip END) v, "
              "SUM(kind IN ('search_api', 'api_record', 'api_stats')) a, "
              "SUM(kind IN ('block_ua', 'block_signal', 'captcha_fail', 'rate_limited', 'auth_fail', 'blocked_banned')) b "
              "FROM events WHERE ts >= ?", (t0,))[0]
        return (f"🔎 {e(NAME)} today: {r['s'] or 0:,} searches by {r['v'] or 0:,} visitors · "
                f"{r['a'] or 0:,} API calls · {r['b'] or 0:,} blocked")
    except Exception as ex:
        return f"🔎 {e(NAME)}: no data ({e(type(ex).__name__)})"


KIND_WORDS = {
    "search_public": "🔍 search", "search_api": "🔑 API search", "api_record": "🔑 API record", "api_stats": "🔑 API stats",
    "block_ua": "🚫 bot blocked", "block_signal": "🚫 non-browser blocked", "captcha_fail": "🚫 captcha failed",
    "rate_limited": "⏳ rate limited", "auth_fail": "🔒 bad key", "blocked_banned": "⛔ banned visitor",
    "ban": "⛔ BANNED", "error": "💥 error", "search_timeout": "🐢 slow search", "block_direct": "🚫 direct access",
}


def activity_view(n=30):
    """Everything that happened on the website, newest first: searches, API calls, blocks, bans, errors."""
    rows = q("SELECT ts, kind, ip, key_id, query, state, results, ms, detail FROM events ORDER BY id DESC LIMIT ?", (n,))
    lines = [f"📜 <b>{e(NAME)} activity</b> (latest {len(rows)})", usage_line(), ""]
    for r in rows:
        who = f"key #{r['key_id']}" if r["key_id"] else (r["ip"] or "?")
        what = KIND_WORDS.get(r["kind"], r["kind"])
        extra = ""
        if r["query"]:
            extra += f" <code>{e(r['query'])}</code>"
        if r["state"]:
            extra += f" {e(r['state'].title())}"
        if r["results"] is not None:
            extra += f" → {r['results']}"
        if r["kind"] not in ("search_public", "search_api") and r["detail"]:
            extra += f" · {e(r['detail'][:40])}"
        lines.append(f"{datetime.fromtimestamp(r['ts'], IST):%H:%M} {what}{extra} · {e(str(who))}")
    if not rows:
        lines.append("Nothing yet.")
    return "\n".join(lines)[:4000], [[B("🔄 Refresh", "logs"), B("🔍 Searches", "rs:searches"), B("🛡 Abuse", "rs:abuse")],
                                     [B("🖥 App log", "rs:logs"), B("⬅️ Menu", "menu")]]


# ---------- views: each returns (html, keyboard) ----------
def menu_view():
    pub = setting("public_enabled") == "1"
    text = f"🔎 <b>{e(NAME)}</b>\n{status_line()}\n\nType /help for every command."
    kb = [[B("📊 Status", "rs:status"), B("🔍 Searches", "rs:searches")],
          [B("🛡 Abuse", "rs:abuse"), B("🔑 API keys", "rs:keys")],
          [B("📜 Logs", "rs:logs"), B("⚙️ Limits", "rs:settings")],
          [B("⏸ Pause public search" if pub else "▶️ Resume public search", "rs:public:" + ("0" if pub else "1"))],
          [B("🔁 Restart app", "rs:restart"), B("⬅️ Menu", "menu")]]
    return text, kb


def status_view():
    h = health()
    act = sh("systemctl", "is-active", UNIT) if UNIT else "?"
    mem = sh("systemctl", "show", UNIT, "-p", "MemoryCurrent", "--value") if UNIT else ""
    since = sh("systemctl", "show", UNIT, "-p", "ActiveEnterTimestamp", "--value") if UNIT else ""
    restarts = sh("systemctl", "show", UNIT, "-p", "NRestarts", "--value") if UNIT else ""
    try:
        mem = f"{int(mem) / 1e6:.0f} MB"
    except ValueError:
        mem = "?"
    t0 = midnight()
    counts = {r["kind"]: r["n"] for r in q("SELECT kind, COUNT(*) n FROM events WHERE ts >= ? GROUP BY kind", (t0,))}
    visitors = q("SELECT COUNT(DISTINCT ip) n FROM events WHERE ts >= ? AND kind = 'search_public'", (t0,))[0]["n"]
    hour = q("SELECT COUNT(*) n FROM events WHERE ts >= ? AND kind = 'search_public'", (time.time() - 3600,))[0]["n"]
    speed = q("SELECT CAST(AVG(ms) AS INT) a, MAX(ms) m FROM events WHERE ts >= ? AND kind = 'search_public'", (t0,))[0]
    bans = q("SELECT COUNT(*) n FROM bans WHERE until > ?", (time.time(),))[0]["n"]
    api = sum(counts.get(k, 0) for k in ("search_api", "api_record", "api_stats"))
    blocked = sum(counts.get(k, 0) for k in BLOCK_KINDS if k != "ban")
    text = "\n".join([
        f"📊 <b>{e(NAME)} status</b>",
        f"Service: <b>{e(act)}</b> · {mem} · restarts {e(restarts or '0')}",
        f"Running since {e(since or '?')}",
        f"Health: {'✅ database ready' if h and h.get('database_ready') else '❌ not answering' if not h else '⚠️ database not ready'}",
        f"Public search: {'on' if setting('public_enabled') == '1' else '<b>OFF</b>'} · API: {'on' if setting('api_enabled') == '1' else '<b>OFF</b>'}",
        "",
        f"Today: {counts.get('search_public', 0):,} searches by {visitors:,} visitors · {hour} in the last hour",
        f"Speed: avg {speed['a'] or 0} ms · slowest {speed['m'] or 0} ms · {counts.get('search_timeout', 0)} timed out",
        f"API calls: {api:,} · blocked: {blocked:,} · errors: {counts.get('error', 0)} · active bans: {bans}",
    ])
    return text, [[B("🔄 Refresh", "rs:status")], BACK]


def searches_view(n=20):
    rows = q("SELECT ts, kind, ip, key_id, query, state, results, ms FROM events "
             "WHERE kind IN ('search_public', 'search_api') ORDER BY id DESC LIMIT ?", (n,))
    lines = [f"🔍 <b>Last {len(rows)} searches</b>"]
    for r in rows:
        who = f"key #{r['key_id']}" if r["kind"] == "search_api" else r["ip"]
        lines.append(f"{hm(r['ts'])} · <code>{e(r['query'] or '')}</code>" + (f" · {e(r['state'].title())}" if r["state"] else "")
                     + f" → {r['results']} · {r['ms']} ms · {e(str(who))}")
    if len(rows) == 0:
        lines.append("No searches yet.")
    return "\n".join(lines)[:4000], [[B("🔄 Refresh", "rs:searches")], BACK]


def abuse_view():
    since = time.time() - 86400
    kinds = q("SELECT kind, COUNT(*) n FROM events WHERE ts >= ? AND kind IN (%s) GROUP BY kind ORDER BY n DESC"
              % ",".join("?" * len(BLOCK_KINDS)), (since, *BLOCK_KINDS))
    top = q("SELECT ip, COUNT(*) n, GROUP_CONCAT(DISTINCT kind) k FROM events WHERE ts >= ? AND kind IN (%s) "
            "GROUP BY ip ORDER BY n DESC LIMIT 8" % ",".join("?" * len(BLOCK_KINDS)), (since, *BLOCK_KINDS))
    heavy = q("SELECT ip, COUNT(*) n, COUNT(DISTINCT UPPER(query)) d FROM events WHERE ts >= ? AND kind = 'search_public' "
              "GROUP BY ip ORDER BY n DESC LIMIT 5", (since,))
    bans = q("SELECT ip, until, reason, manual FROM bans WHERE until > ? ORDER BY until DESC LIMIT 10", (time.time(),))
    lines = ["🛡 <b>Abuse, last 24 h</b>"]
    lines.append(" · ".join(f"{e(k['kind'])} {k['n']}" for k in kinds) or "Nothing blocked. ✅")
    if top:
        lines.append("\n<b>Most blocked</b>")
        lines += [f"<code>{e(t['ip'] or '?')}</code> {t['n']}× ({e(t['k'] or '')})" for t in top]
    if heavy:
        lines.append("\n<b>Heaviest searchers</b>")
        lines += [f"<code>{e(h['ip'] or '?')}</code> {h['n']} searches, {h['d']} different names" for h in heavy]
    lines.append(f"\n<b>Active bans ({len(bans)})</b>")
    lines += [f"<code>{e(b['ip'])}</code> {(b['until'] - time.time()) / 3600:.0f} h left · {e(b['reason'][:60])}"
              + (" · manual" if b["manual"] else "") for b in bans] or ["none"]
    lines.append("\nOne address: /ip IP\nBlock: /ban IP [hours]   Unblock: /unban IP")
    return "\n".join(lines)[:4000], [[B("🔄 Refresh", "rs:abuse")], BACK]


def ip_view(ip):
    rows = q("SELECT ts, kind, query, results, status, detail FROM events WHERE ip = ? ORDER BY id DESC LIMIT 25", (ip,))
    ban = q("SELECT until, reason FROM bans WHERE ip = ? AND until > ?", (ip, time.time()))
    lines = [f"👤 <b>{e(ip)}</b>" + (f" · ⛔ banned {(ban[0]['until'] - time.time()) / 3600:.0f} h ({e(ban[0]['reason'])})" if ban else "")]
    for r in rows:
        lines.append(f"{hm(r['ts'])} {e(r['kind'])}" + (f" <code>{e(r['query'])}</code>" if r["query"] else "")
                     + (f" → {r['results']}" if r["results"] is not None else "")
                     + (f" · {e((r['detail'] or '')[:50])}" if r["detail"] else ""))
    if not rows:
        lines.append("No events from this address.")
    kb = [[B("✅ Unban", f"rs:unban:{ip}") if ban else B("⛔ Ban 7 days", f"rs:ban:{ip}")], BACK]
    return "\n".join(lines)[:4000], kb


def keys_view():
    rows = q("SELECT id, label, prefix, per_min, per_day, enabled, expires_at, last_used FROM api_keys ORDER BY id")
    t0 = midnight()
    used = {r["key_id"]: r["n"] for r in q("SELECT key_id, COUNT(*) n FROM events WHERE ts >= ? AND key_id IS NOT NULL "
                                           "GROUP BY key_id", (t0,))}
    lines = ["🔑 <b>API keys</b>"]
    kb = []
    for k in rows:
        lines.append(f"{'🟢' if k['enabled'] else '⏸'} <b>#{k['id']}</b> {e(k['label'])} · <code>{e(k['prefix'])}…</code>\n"
                     f"   {k['per_min']}/min · {used.get(k['id'], 0)}/{k['per_day']} today · last used {e((k['last_used'] or 'never')[:16])}"
                     + (f" · expires {e(k['expires_at'][:10])}" if k["expires_at"] else ""))
        kb.append([B(("⏸ Disable #" if k["enabled"] else "▶️ Enable #") + str(k["id"]), f"rs:key:{'off' if k['enabled'] else 'on'}:{k['id']}"),
                   B(f"🗑 Delete #{k['id']}", f"rs:key:askdel:{k['id']}")])
    if not rows:
        lines.append("No keys yet.")
    lines.append("\nNew key: /newkey Name [per_min] [per_day] [days valid]\n"
                 "Change limits: /keylimit ID per_min per_day")
    return "\n".join(lines)[:4000], kb + [[B("🔄 Refresh", "rs:keys")], BACK]


def settings_view():
    vals = {r["key"]: r["value"] for r in q("SELECT key, value FROM settings")}
    lines = ["⚙️ <b>Live limits</b> (apply within 5 seconds)"]
    lines += [f"<code>{k}</code> = <b>{e(vals.get(k, '?'))}</b> · {e(d)}" for k, d in SETTINGS.items()]
    lines.append("\nChange one: /setlimit name value\nExample: /setlimit pub_per_day 100")
    return "\n".join(lines), [BACK]


def logs_view():
    out = sh("journalctl", "-u", UNIT, "-n", "30", "--no-pager", "-o", "short-iso") if UNIT else "RS_UNIT is not set."
    return f"📜 <b>{e(NAME)} log</b>\n<pre>{e(out[-3500:] or 'No log lines yet.')}</pre>", [[B("🔄 Refresh", "rs:logs")], BACK]


HELP = f"""📖 <b>Commands</b>

<b>Website</b>
/site · website menu
/sitestatus · health and today's numbers
/logs · everything happening on the site
/searches · latest searches (/searches 50 for more)

<b>Blocking</b>
/blocked · blocked visitors and bans
/ip 1.2.3.4 · what one address did
/ban 1.2.3.4 · block an address (add hours: /ban 1.2.3.4 24)
/unban 1.2.3.4 · remove a block

<b>API keys</b>
/keys · list keys and today's use
/newkey Name · make a key (optional: per minute, per day, days valid)
   e.g. /newkey Partner 30 2000 90
/keylimit 2 60 5000 · key #2 gets 60/min, 5000/day
/keyoff 2 · /keyon 2 · /keydel 2

<b>Limits and switches</b>
/limits · all live limits
/setlimit pub_per_day 100 · change one
/public off · /public on · public search page
/api off · /api on · the API

<b>Server</b>
/status · Pi and website status
/usage · CPU, memory, traffic
/fan · /power · /updates
/restartsite · /stopsite · /startsite
/menu · buttons"""

# plain command names -> internal names (the old /rs_... forms keep working)
ALIASES = {
    "site": "rs", "sitestatus": "rs_status", "searches": "rs_searches", "blocked": "rs_abuse", "abuse": "rs_abuse",
    "ip": "rs_ip", "ban": "rs_ban", "unban": "rs_unban", "keys": "rs_keys", "newkey": "rs_newkey",
    "keylimit": "rs_limit", "keyoff": "rs_keyoff", "keyon": "rs_keyon", "keydel": "rs_keydel",
    "limits": "rs_settings", "setlimit": "rs_set", "public": "rs_public", "api": "rs_api", "applog": "rs_logs",
    "restartsite": "rs_restart", "stopsite": "rs_stop", "startsite": "rs_start", "help": "rs_help",
}


def handles(word):
    """True when a typed command (without the slash) belongs to this module."""
    return word in ALIASES or word == "rs" or word.startswith("rs_")


# ---------- actions ----------
def _valid_ip(ip):
    try:
        ipaddress.ip_address(ip)
        return True
    except ValueError:
        return False


def ban(ip, hours):
    run("INSERT INTO bans(ip, until, reason, created, manual) VALUES (?, ?, 'manual (ops bot)', ?, 1) "
        "ON CONFLICT(ip) DO UPDATE SET until = excluded.until, reason = excluded.reason, manual = 1",
        (ip, time.time() + hours * 3600, time.time()))


def set_setting(name, value):
    run("INSERT INTO settings(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (name, value))


def new_key(label, per_min=None, per_day=None, days=None):
    raw = "rk_" + secrets.token_urlsafe(30)
    now = datetime.now(IST)
    per_min = per_min or int(setting("key_per_min") or 30)
    per_day = per_day or int(setting("key_per_day") or 2000)
    expires = (now + timedelta(days=days)).isoformat(timespec="seconds") if days else None
    with _db() as c:
        cur = c.execute("INSERT INTO api_keys(label, prefix, key_hash, per_min, per_day, enabled, created_at, expires_at) "
                        "VALUES (?, ?, ?, ?, ?, 1, ?, ?)",
                        (label[:60], raw[:10], hashlib.sha256(raw.encode()).hexdigest(), per_min, per_day,
                         now.isoformat(timespec="seconds"), expires))
        c.commit()
        return cur.lastrowid, raw, per_min, per_day, expires


def service(act):
    if not UNIT:
        return "RS_UNIT is not set."
    out = sh("sudo", "-n", "systemctl", act, UNIT, timeout=60)
    time.sleep(2)
    return f"{act}: {sh('systemctl', 'is-active', UNIT)}" + (f"\n<pre>{e(out[-500:])}</pre>" if out else "")


def view(data):
    """Inline-button callbacks (data starts with 'rs'). Returns (html, keyboard)."""
    if not ENABLED:
        return "This bot has no web app configured (RS_OPS_DB is not set).", [[B("⬅️ Menu", "menu")]]
    parts = data.split(":")
    v = parts[1] if len(parts) > 1 else ""
    if v == "" or data == "rs":
        return menu_view()
    if v == "status":
        return status_view()
    if v == "searches":
        return searches_view()
    if v == "abuse":
        return abuse_view()
    if v == "keys":
        return keys_view()
    if v == "settings":
        return settings_view()
    if v == "logs":
        return logs_view()
    if v == "public":
        set_setting("public_enabled", "1" if parts[2] == "1" else "0")
        return menu_view()
    if v == "restart":
        return (f"🔁 Restart {e(NAME)}? Searches pause for a few seconds.",
                [[B("✅ Yes, restart", "rs:restart!"), B("⬅️ No", "rs")]])
    if v == "restart!":
        return service("restart"), [BACK]
    if v == "key" and len(parts) == 4:
        act, kid = parts[2], int(parts[3])
        if act in ("on", "off"):
            run("UPDATE api_keys SET enabled = ? WHERE id = ?", (int(act == "on"), kid))
        elif act == "askdel":
            return (f"🗑 Delete key #{kid} for good? Anything using it stops working within 5 seconds.",
                    [[B("✅ Delete", f"rs:key:del:{kid}"), B("⬅️ No", "rs:keys")]])
        elif act == "del":
            run("DELETE FROM api_keys WHERE id = ?", (kid,))
        return keys_view()
    if v == "ban" and len(parts) >= 3:
        ip = ":".join(parts[2:])
        if _valid_ip(ip):
            ban(ip, 24 * 7)
        return ip_view(ip)
    if v == "unban" and len(parts) >= 3:
        ip = ":".join(parts[2:])
        run("DELETE FROM bans WHERE ip = ?", (ip,))
        return ip_view(ip)
    return menu_view()


def command(text, send, delete_later):
    """Typed /rs... commands (with arguments). `send(html, kb=None)` posts a message and returns its id;
    `delete_later(message_id, seconds)` removes a message after a while (used for new keys)."""
    if not ENABLED:
        send("This bot has no web app configured (RS_OPS_DB is not set).")
        return
    parts = text.split()
    cmd = parts[0].lstrip("/").split("@")[0].lower()
    cmd = ALIASES.get(cmd, cmd)
    a = parts[1:]
    try:
        if cmd == "rs":
            return send(*menu_view())
        if cmd == "rs_help":
            return send(HELP)
        if cmd == "rs_status":
            return send(*status_view())
        if cmd == "rs_searches":
            return send(*searches_view(min(50, int(a[0])) if a and a[0].isdigit() else 20))
        if cmd == "rs_abuse":
            return send(*abuse_view())
        if cmd == "rs_keys":
            return send(*keys_view())
        if cmd == "rs_settings":
            return send(*settings_view())
        if cmd == "rs_logs":
            return send(*logs_view())
        if cmd == "rs_ip" and a:
            return send(*ip_view(a[0]))
        if cmd == "rs_ban" and a and _valid_ip(a[0]):
            hours = float(a[1]) if len(a) > 1 else 24 * 365
            ban(a[0], hours)
            return send(f"⛔ Banned <code>{e(a[0])}</code> for {hours:g} h. Applies within 5 seconds.")
        if cmd == "rs_unban" and a:
            n = run("DELETE FROM bans WHERE ip = ?", (a[0],))
            return send(f"✅ Unbanned <code>{e(a[0])}</code>." if n else "That address was not banned.")
        if cmd == "rs_newkey" and a:
            label = a[0]
            nums = [int(x) for x in a[1:4] if x.isdigit()] + [None, None, None]
            kid, raw, pm, pd, exp = new_key(label, nums[0], nums[1], nums[2])
            mid = send(f"🔑 <b>Key #{kid}</b> for {e(label)} · {pm}/min · {pd}/day"
                       + (f" · expires {e(exp[:10])}" if exp else "")
                       + f"\n\n<code>{e(raw)}</code>\n\nCopy it now: it is stored only as a hash and this message "
                       "deletes itself in 5 minutes. Send it as the X-API-Key header.")
            if mid:
                delete_later(mid, 300)
            return
        if cmd == "rs_limit" and len(a) == 3 and all(x.isdigit() for x in a):
            n = run("UPDATE api_keys SET per_min = ?, per_day = ? WHERE id = ?", (int(a[1]), int(a[2]), int(a[0])))
            return send(f"✅ Key #{a[0]}: {a[1]}/min, {a[2]}/day." if n else "No such key.")
        if cmd in ("rs_keyoff", "rs_keyon") and a and a[0].isdigit():
            n = run("UPDATE api_keys SET enabled = ? WHERE id = ?", (int(cmd == "rs_keyon"), int(a[0])))
            return send((f"✅ Key #{a[0]} {'enabled' if cmd == 'rs_keyon' else 'disabled'} (within 5 seconds).") if n else "No such key.")
        if cmd == "rs_keydel" and a and a[0].isdigit():
            n = run("DELETE FROM api_keys WHERE id = ?", (int(a[0]),))
            return send(f"🗑 Key #{a[0]} deleted." if n else "No such key.")
        if cmd == "rs_set" and len(a) == 2 and a[0].lower() in SETTINGS and a[1].isdigit():
            a[0] = a[0].lower()
            set_setting(a[0], a[1])
            return send(f"✅ <code>{a[0]}</code> = {a[1]} (applies within 5 seconds).")
        if cmd in ("rs_public", "rs_api") and a and a[0].lower() in ("on", "off"):
            name = "public_enabled" if cmd == "rs_public" else "api_enabled"
            set_setting(name, "1" if a[0].lower() == "on" else "0")
            return send(f"✅ {'Public search' if cmd == 'rs_public' else 'API'} is now <b>{a[0].lower()}</b>.")
        if cmd in ("rs_restart", "rs_stop", "rs_start"):
            return send(service(cmd[3:]))
    except (sqlite3.Error, ValueError) as ex:
        return send(f"⚠️ {e(type(ex).__name__)}: {e(str(ex))[:300]}")
    send(HELP)


def delete_after(tg, chat, message_id, seconds):
    def _run():
        time.sleep(seconds)
        tg("deleteMessage", chat_id=chat, message_id=message_id)
    threading.Thread(target=_run, daemon=True).start()
