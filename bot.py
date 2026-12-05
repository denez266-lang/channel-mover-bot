#!/usr/bin/env python3
"""Channel mover bot: reads posts from a public Telegram channel page (t.me/s/NAME)
and republishes one post every N hours/days to a destination channel.
Admin-only. Never edits or deletes channel posts. Needs: requests, beautifulsoup4.
Env: BOT_TOKEN (required), ADMIN_ID (default 6938948183), DATA_DIR (default .), TG_API (testing only)."""
import os, re, json, time, html, logging, threading, base64, zlib
import requests
from bs4 import BeautifulSoup, NavigableString

TOKEN = os.environ["BOT_TOKEN"]
ADMIN = int(os.environ.get("ADMIN_ID", "6938948183"))
DATA = os.environ.get("DATA_DIR", ".")
API = os.environ.get("TG_API", "https://api.telegram.org") + "/bot" + TOKEN
WEB = os.environ.get("WEB_BASE", "https://t.me/s/")
STATE_FILE = os.path.join(DATA, "state.json")
log = logging.getLogger("mover")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
LOCK = threading.Lock()
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120 Safari/537.36"}

DEFAULT = {"source": None, "dest": None, "dest_title": None, "interval_h": 48.0,
           "order": "oldest", "min_id": 0, "enabled": False, "posted": [], "last_post_ts": 0,
           "awaiting": None, "log": []}

def load():
    try:
        with open(STATE_FILE) as f:
            s = json.load(f)
    except Exception:
        s = {}
    return {**DEFAULT, **s}

def save(s):
    os.makedirs(DATA, exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(s, f, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)
    backup(s)

# Free hosts wipe the disk on restart, so settings are also kept in one pinned
# message in the admin's private chat with the bot (edited in place, not a channel post).
def backup(s):
    try:
        keep = {k: v for k, v in s.items() if k not in ("awaiting", "backup_mid", "log")}
        blob = "STATE:" + base64.b64encode(zlib.compress(json.dumps(keep).encode())).decode()
        if len(blob) > 4000: return
        mid = s.get("backup_mid")
        if mid:
            try: tg("editMessageText", chat_id=ADMIN, message_id=mid, text=blob); return
            except RuntimeError as e:
                if "not modified" in str(e): return
        r = tg("sendMessage", chat_id=ADMIN, text=blob, disable_notification=True)
        s["backup_mid"] = r["message_id"]
        json.dump(s, open(STATE_FILE, "w"), ensure_ascii=False)
        try: tg("pinChatMessage", chat_id=ADMIN, message_id=r["message_id"], disable_notification=True)
        except Exception: pass
    except Exception as e:
        log.warning("backup failed: %s", e)

def restore():
    if os.path.exists(STATE_FILE): return
    try:
        pm = tg("getChat", chat_id=ADMIN).get("pinned_message") or {}
        t = pm.get("text", "")
        if t.startswith("STATE:"):
            s = {**DEFAULT, **json.loads(zlib.decompress(base64.b64decode(t[6:]))), "backup_mid": pm["message_id"]}
            os.makedirs(DATA, exist_ok=True)
            json.dump(s, open(STATE_FILE, "w"), ensure_ascii=False)
            log.info("state restored from pinned backup")
    except Exception as e:
        log.warning("restore failed: %s", e)

def keepalive():
    from http.server import BaseHTTPRequestHandler, HTTPServer
    port = os.environ.get("PORT")
    if not port: return
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200); self.end_headers(); self.wfile.write(b"ok")
        def log_message(self, *a): pass
    threading.Thread(target=HTTPServer(("0.0.0.0", int(port)), H).serve_forever, daemon=True).start()
    url = os.environ.get("RENDER_EXTERNAL_URL")
    def ping():
        while url:
            time.sleep(600)
            try: requests.get(url, timeout=20)
            except Exception: pass
    threading.Thread(target=ping, daemon=True).start()

def tg(method, **params):
    r = requests.post(f"{API}/{method}", json=params, timeout=70)
    try:
        j = r.json()
    except Exception:
        raise RuntimeError(f"{method}: HTTP {r.status_code}")
    if not j.get("ok"):
        raise RuntimeError(f"{method}: {j.get('description')}")
    return j["result"]

def say(text, kb=None):
    p = {"chat_id": ADMIN, "text": text, "disable_web_page_preview": True}
    if kb: p["reply_markup"] = {"inline_keyboard": kb}
    try: tg("sendMessage", **p)
    except Exception as e: log.warning("say failed %s", e)

# ---------- reading the public page ----------
def norm_chan(x):
    x = x.strip()
    m = re.search(r"(?:t\.me/(?:s/)?|^@)([A-Za-z0-9_]{4,})", x) or re.fullmatch(r"([A-Za-z0-9_]{4,})", x)
    return m.group(1) if m else None

def to_html(node):
    out = []
    for c in node.children:
        if isinstance(c, NavigableString):
            out.append(html.escape(str(c)))
        elif c.name == "br":
            out.append("\n")
        elif c.name in ("b", "strong", "i", "em", "u", "s", "code", "pre", "tg-spoiler"):
            t = {"strong": "b", "em": "i", "tg-spoiler": "tg-spoiler"}.get(c.name, c.name)
            out.append(f"<{t}>{to_html(c)}</{t}>")
        elif c.name == "a":
            href = c.get("href", "")
            if href.startswith("/"): href = "https://t.me" + href
            out.append(f'<a href="{html.escape(href)}">{to_html(c)}</a>' if href.startswith("http") else to_html(c))
        else:
            out.append(to_html(c))
    return "".join(out)

def parse_page(text):
    soup = BeautifulSoup(text, "html.parser")
    posts = []
    for m in soup.select("div.tgme_widget_message[data-post]"):
        try: pid = int(m["data-post"].split("/")[-1])
        except Exception: continue
        t = m.select_one(".tgme_widget_message_text")
        photos = []
        for a in m.select("a.tgme_widget_message_photo_wrap"):
            mm = re.search(r"url\('([^']+)'\)", a.get("style", ""))
            if mm: photos.append(mm.group(1))
        video = None
        v = m.select_one("video")
        if v and v.get("src"): video = v["src"]
        has_other = bool(m.select(".tgme_widget_message_poll, .tgme_widget_message_voice, .tgme_widget_message_document, .tgme_widget_message_sticker, .tgme_widget_message_roundvideo"))
        posts.append({"id": pid, "html": to_html(t).strip() if t else "", "photos": photos,
                      "video": video, "unsupported": has_other and not (t or photos or video)})
    return posts

def fetch_page(chan, before=None):
    url = WEB + chan + (f"?before={before}" if before else "")
    r = requests.get(url, headers=UA, timeout=30)
    r.raise_for_status()
    return parse_page(r.text)

def fetch_all(chan, max_pages=80):
    seen, before = {}, None
    for _ in range(max_pages):
        page = fetch_page(chan, before)
        if not page: break
        for p in page: seen[p["id"]] = p
        lo = min(p["id"] for p in page)
        if before is not None and lo >= before: break
        before = lo
        if lo <= 1: break
        time.sleep(0.5)
    return [seen[k] for k in sorted(seen)]

# ---------- publishing (only sends new posts, never edits/deletes) ----------
def publish(dest, p):
    txt, cap_ok = p["html"], len(p["html"]) <= 1000
    def send(method, **kw):
        try: return tg(method, chat_id=dest, parse_mode="HTML", **kw)
        except RuntimeError as e:
            if "parse entities" in str(e):
                kw = {k: (re.sub(r"<[^>]+>", "", html.unescape(v)) if k in ("text", "caption") else v) for k, v in kw.items()}
                return tg(method, chat_id=dest, **kw)
            raise
    if p["video"]:
        send("sendVideo", video=p["video"], **({"caption": txt} if cap_ok and txt else {}))
        if txt and not cap_ok: send("sendMessage", text=txt, disable_web_page_preview=True)
    elif len(p["photos"]) > 1:
        media = [{"type": "photo", "media": u} for u in p["photos"][:10]]
        if cap_ok and txt: media[0].update(caption=txt, parse_mode="HTML")
        tg("sendMediaGroup", chat_id=dest, media=media)
        if txt and not cap_ok: send("sendMessage", text=txt, disable_web_page_preview=True)
    elif p["photos"]:
        send("sendPhoto", photo=p["photos"][0], **({"caption": txt} if cap_ok and txt else {}))
        if txt and not cap_ok: send("sendMessage", text=txt, disable_web_page_preview=True)
    elif txt:
        send("sendMessage", text=txt, disable_web_page_preview=True)
    else:
        return False
    return True

def next_post(s):
    posts = [p for p in fetch_all(s["source"]) if p["id"] >= s["min_id"] and p["id"] not in set(s["posted"])
             and (p["html"] or p["photos"] or p["video"])]
    if not posts: return None
    return posts[0] if s["order"] == "oldest" else posts[-1]

def do_post(s, manual=False):
    if not (s["source"] and s["dest"]):
        say("لازم تحدد القناة القديمة والجديدة أول."); return
    try:
        p = next_post(s)
        if not p:
            say("ما بقى منشورات جديدة بالقناة القديمة. أنتظر لين ينزل منشور جديد."); s["last_post_ts"] = time.time(); save(s); return
        if publish(s["dest"], p):
            s["posted"].append(p["id"])
            s["log"] = (s["log"] + [f"{time.strftime('%Y-%m-%d %H:%M')} #{p['id']}"])[-20:]
            s["last_post_ts"] = time.time(); save(s)
            if manual: say(f"اننشر المنشور #{p['id']} بالقناة الجديدة.")
    except Exception as e:
        log.exception("post failed")
        s["last_post_ts"] = time.time() - s["interval_h"] * 3600 + 1800  # retry in 30 min
        save(s)
        say(f"فشل النشر: {e}\nأعيد المحاولة بعد نص ساعة.")

# ---------- admin interface ----------
def fmt_int(h):
    return f"{h/24:g} يوم" if h >= 24 else f"{h:g} ساعة"

def status(s):
    nxt = ""
    if s["enabled"] and s["last_post_ts"]:
        left = s["last_post_ts"] + s["interval_h"] * 3600 - time.time()
        nxt = f"\nالمنشور الجاي: بعد {fmt_int(max(left,0)/3600)}" if left > 0 else "\nالمنشور الجاي: بأقرب فرصة"
    return (f"القناة القديمة: {'@'+s['source'] if s['source'] else 'غير محددة'}\n"
            f"القناة الجديدة: {s['dest_title'] or s['dest'] or 'غير محددة'}\n"
            f"المدة بين المنشورات: {fmt_int(s['interval_h'])}\n"
            f"الترتيب: {'من الأقدم' if s['order']=='oldest' else 'من الأحدث'}"
            f"{'، يبدأ من منشور #'+str(s['min_id']) if s['min_id'] else ''}\n"
            f"الحالة: {'شغال ▶️' if s['enabled'] else 'متوقف ⏸'}\n"
            f"المنشورات اللي اننشرت: {len(s['posted'])}{nxt}")

MENU = [[{"text": "📥 القناة القديمة", "callback_data": "set_source"}, {"text": "📤 القناة الجديدة", "callback_data": "set_dest"}],
        [{"text": "⏱ المدة", "callback_data": "set_interval"}, {"text": "↕️ الترتيب", "callback_data": "toggle_order"}],
        [{"text": "▶️ تشغيل / ⏸ إيقاف", "callback_data": "toggle"}, {"text": "🚀 انشر الآن", "callback_data": "now"}],
        [{"text": "🔢 ابدأ من منشور رقم", "callback_data": "set_from"}, {"text": "🔄 تصفير", "callback_data": "reset"}]]

def show_menu(s): say("إعدادات بوت نقل المنشورات\n\n" + status(s), MENU)

PROMPTS = {"source": "ارسل معرف القناة القديمة (@name أو رابط t.me/name). لازم تكون عامة.",
           "dest": "ارسل معرف القناة الجديدة (@name)، أو حوّل لي أي منشور منها. لازم البوت يكون أدمن فيها بصلاحية النشر.",
           "interval": "ارسل المدة بين كل منشور: مثلاً 2d (يومين) أو 3d أو 12h. الحد الأدنى ساعة.",
           "from": "ارسل رقم المنشور اللي يبدأ منه (الرقم اللي بآخر رابط المنشور، مثلاً t.me/name/57 يعني 57). 0 = من البداية."}

def set_source(s, text):
    c = norm_chan(text)
    if not c: return "ما فهمت المعرف. مثال: @mychannel"
    try: page = fetch_page(c)
    except Exception as e: return f"ما قدرت أفتح صفحة القناة: {e}"
    if not page: return "القناة مو عامة أو ما اكو منشورات تظهر بصفحتها (t.me/s/" + c + ")."
    s.update(source=c, posted=[], min_id=0); save(s)
    return f"تمام. القناة القديمة @{c}، قريت آخر {len(page)} منشور من صفحتها."

def set_dest(s, msg):
    chat = None
    fo = msg.get("forward_origin") or {}
    if fo.get("type") == "channel": ref = fo["chat"]["id"]
    else:
        t = (msg.get("text") or "").strip()
        c = norm_chan(t) if not re.fullmatch(r"-100\d+", t) else None
        ref = ("@" + c) if c else (int(t) if re.fullmatch(r"-100\d+", t) else None)
    if ref is None: return "ما فهمت المعرف. مثال: @newchannel"
    try:
        chat = tg("getChat", chat_id=ref)
        me = tg("getMe")
        mem = tg("getChatMember", chat_id=chat["id"], user_id=me["id"])
    except Exception as e:
        return f"ما قدرت أوصل للقناة: {e}\nتأكد البوت مضاف أدمن فيها."
    if chat.get("type") != "channel": return "هاي مو قناة."
    if mem.get("status") != "administrator" or not mem.get("can_post_messages"):
        return "البوت مو أدمن بصلاحية نشر الرسائل بهالقناة. ضيفه أدمن وفعّل (Post messages) وارسل مرة ثانية."
    s.update(dest=chat["id"], dest_title=chat.get("title") or str(chat["id"])); save(s)
    return f"تمام. القناة الجديدة: {s['dest_title']}"

def parse_interval(t):
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([dhDH]?)\s*", t)
    if not m: return None
    v = float(m.group(1)) * (24 if m.group(2).lower() != "h" else 1)
    return v if v >= 1 else None

def handle_text(s, msg):
    text = (msg.get("text") or "").strip()
    aw = s.get("awaiting")
    if text.startswith("/"):
        s["awaiting"] = None
        cmd, _, arg = text.partition(" "); cmd = cmd.split("@")[0].lower(); arg = arg.strip()
        if cmd in ("/start", "/menu", "/settings"): return show_menu(s)
        if cmd == "/status": return say(status(s), MENU)
        if cmd == "/source" and arg: say(set_source(s, arg)); return
        if cmd == "/dest" and arg: say(set_dest(s, {"text": arg})); return
        if cmd == "/interval" and arg:
            h = parse_interval(arg)
            if h is None: return say("مثال: /interval 2d أو /interval 12h")
            s["interval_h"] = h; save(s); return say(f"المدة صارت {fmt_int(h)}.")
        return show_menu(s)
    if aw == "source": r = set_source(s, text)
    elif aw == "dest": r = set_dest(s, msg)
    elif aw == "interval":
        h = parse_interval(text)
        if h is None: return say("ما فهمت. اكتب مثلاً 2d أو 12h")
        s["interval_h"] = h; save(s); r = f"المدة صارت {fmt_int(h)}."
    elif aw == "from":
        if not text.isdigit(): return say("ارسل رقم فقط.")
        s["min_id"] = int(text); save(s); r = f"يبدأ من منشور #{text}."
    else: return show_menu(s)
    s["awaiting"] = None; save(s); say(r); show_menu(s)

def handle_cb(s, cb):
    d = cb["data"]
    try: tg("answerCallbackQuery", callback_query_id=cb["id"])
    except Exception: pass
    if d in ("set_source", "set_dest", "set_interval", "set_from"):
        s["awaiting"] = d[4:]; save(s); return say(PROMPTS[d[4:]])
    if d == "toggle_order":
        s["order"] = "newest" if s["order"] == "oldest" else "oldest"; save(s); return show_menu(s)
    if d == "toggle":
        if not s["enabled"] and not (s["source"] and s["dest"]): return say("حدد القناتين أول.")
        s["enabled"] = not s["enabled"]
        if s["enabled"]: s["last_post_ts"] = 0
        save(s); return show_menu(s)
    if d == "now": return do_post(s, manual=True)
    if d == "reset":
        s["posted"] = []; s["last_post_ts"] = 0; save(s); return say("صفّرت السجل. يبدأ من جديد.")

def scheduler():
    while True:
        time.sleep(30)
        try:
            with LOCK:
                s = load()
                if s["enabled"] and s["source"] and s["dest"] and time.time() - s["last_post_ts"] >= s["interval_h"] * 3600:
                    do_post(s)
        except Exception: log.exception("scheduler")

def main():
    keepalive()
    try: log.info("bot started as @%s", tg("getMe").get("username"))
    except Exception as e: log.error("getMe failed (bad token?): %s", e)
    restore()
    threading.Thread(target=scheduler, daemon=True).start()
    offset = None
    while True:
        try:
            ups = tg("getUpdates", offset=offset, timeout=50, allowed_updates=["message", "callback_query"])
        except Exception as e:
            log.warning("poll: %s", e); time.sleep(5); continue
        for u in ups:
            offset = u["update_id"] + 1
            msg = u.get("message"); cb = u.get("callback_query")
            uid = (msg or cb or {}).get("from", {}).get("id")
            if uid != ADMIN: continue  # ignore everyone else
            with LOCK:
                s = load()
                try:
                    if msg and msg.get("chat", {}).get("type") == "private": handle_text(s, msg)
                    elif cb: handle_cb(s, cb)
                except Exception: log.exception("handler")

if __name__ == "__main__":
    main()
