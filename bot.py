import base64
import datetime
import io
import os
import sqlite3
import threading
import time
from http.server import HTTPServer, BaseHTTPRequestHandler

import requests
import schedule
import telebot
from telebot import types, apihelper

# ================= কনফিগারেশন =================
# Render-এর Environment Variables থেকে নেবে; না থাকলে ডিফল্ট ব্যবহার করবে
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "9035402421:AAE_kb4u6zDhlNAfVG3A5cUScYhJLI164fg")
ADMIN_ID = int(os.environ.get("ADMIN_ID", "9035402421"))
AUTO_REPORT_TIME = "09:00"
# ==============================================

# Connection Reset Error সমাধান
apihelper.SESSION_TIME_TO_LIVE = 5 * 60

bot = telebot.TeleBot(TELEGRAM_TOKEN)
DB_FILE = "users.db"
CACHE = {}


# ---------- Render Health Check Server ----------
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Bot is running!")

    def log_message(self, format, *args):
        pass  # লগ স্প্যাম এড়াতে


def run_health_server():
    port = int(os.environ.get("PORT", 8080))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    server.serve_forever()


# ---------- ডেটাবেজ ----------
def init_db():
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("PRAGMA journal_mode=WAL")  # লকিং সমস্যা কমাতে
    c.execute("""
        CREATE TABLE IF NOT EXISTS users (
            chat_id INTEGER PRIMARY KEY,
            api_key TEXT NOT NULL,
            auto_report INTEGER DEFAULT 1,
            report_time TEXT DEFAULT '09:00'
        )
    """)
    conn.commit()
    conn.close()


def encode_key(k):
    return base64.b64encode(k.encode()).decode()


def decode_key(k):
    try:
        return base64.b64decode(k.encode()).decode()
    except Exception:
        return k


def save_api_key(chat_id, api_key):
    conn = sqlite3.connect(DB_FILE)
    conn.execute(
        "REPLACE INTO users (chat_id, api_key, auto_report, report_time) VALUES (?, ?, 1, '09:00')",
        (chat_id, encode_key(api_key)),
    )
    conn.commit()
    conn.close()


def get_api_key(chat_id):
    conn = sqlite3.connect(DB_FILE)
    row = conn.execute("SELECT api_key FROM users WHERE chat_id=?", (chat_id,)).fetchone()
    conn.close()
    return decode_key(row[0]) if row else None


def remove_api_key(chat_id):
    conn = sqlite3.connect(DB_FILE)
    conn.execute("DELETE FROM users WHERE chat_id=?", (chat_id,))
    conn.commit()
    conn.close()


def toggle_auto_report(chat_id, status):
    conn = sqlite3.connect(DB_FILE)
    conn.execute("UPDATE users SET auto_report=? WHERE chat_id=?", (status, chat_id))
    conn.commit()
    conn.close()


def set_report_time(chat_id, t):
    conn = sqlite3.connect(DB_FILE)
    conn.execute("UPDATE users SET report_time=? WHERE chat_id=?", (t, chat_id))
    conn.commit()
    conn.close()


def get_all_users(only_auto=False):
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    if only_auto:
        c.execute("SELECT chat_id, api_key, report_time FROM users WHERE auto_report=1")
        rows = c.fetchall()
        conn.close()
        return [(cid, decode_key(k), rt) for cid, k, rt in rows]
    c.execute("SELECT chat_id, api_key FROM users")
    rows = c.fetchall()
    conn.close()
    return [(cid, decode_key(k)) for cid, k in rows]


# ---------- ক্যাশ ----------
def cached_stats(api_key, start, end, country=None, domain=None):
    key = (api_key[-6:], start, end, country, domain)
    now = time.time()
    if key in CACHE and now - CACHE[key][0] < 300:
        return CACHE[key][1]
    res = get_adsterra_stats(api_key, start, end, country, domain)
    CACHE[key] = (now, res)
    return res


# ---------- Adsterra API ----------
def get_adsterra_stats(api_key, start_date, finish_date, country=None, domain=None):
    url = "https://api3.adsterratools.com/publisher/stats.json"
    headers = {"X-API-Key": api_key}
    params = {"start_date": start_date, "finish_date": finish_date, "group_by": "date"}
    if country:
        params["country"] = country.upper()
    if domain:
        params["domain"] = domain
    try:
        r = requests.get(url, headers=headers, params=params, timeout=15)
        if r.status_code == 200:
            items = r.json().get("items", [])
            if not items:
                return "ℹ️ এই ফিল্টারে কোনো ডেটা পাওয়া যায়নি।"
            imp = sum(i.get("impression", 0) for i in items)
            clk = sum(i.get("clicks", 0) for i in items)
            rev = sum(i.get("revenue", 0) for i in items)
            cpm = (rev / imp * 1000) if imp else 0
            ctr = (clk / imp * 100) if imp else 0
            extra = ""
            if country:
                extra += f"\n🌍 <b>Country:</b> {country.upper()}"
            if domain:
                extra += f"\n🌐 <b>Domain ID:</b> {domain}"
            return (
                f"📊 <b>Adsterra রিপোর্ট</b>\n"
                f"📅 <b>তারিখ:</b> {start_date} থেকে {finish_date}{extra}\n\n"
                f"👁 <b>Impressions:</b> {imp:,}\n"
                f"🖱 <b>Clicks:</b> {clk:,}\n"
                f"📈 <b>CTR:</b> {ctr:.3f}%\n"
                f"💰 <b>CPM:</b> ${cpm:.3f}\n"
                f"💵 <b>Revenue:</b> ${rev:.3f}"
            )
        elif r.status_code == 401:
            return "❌ API Key সঠিক নয়! সঠিক কী সেট করুন।"
        elif r.status_code == 429:
            return "⏳ রেট লিমিট! একটু পরে চেষ্টা করুন।"
        else:
            return f"⚠️ API এরর! স্ট্যাটাস কোড: {r.status_code}"
    except Exception as e:
        return f"⚠️ সমস্যা হয়েছে: {e}"


def get_domains(api_key):
    url = "https://api3.adsterratools.com/publisher/domains.json"
    try:
        r = requests.get(url, headers={"X-API-Key": api_key}, timeout=15)
        if r.status_code == 200:
            return r.json().get("items", [])
    except Exception:
        pass
    return []


def get_placements(api_key):
    url = "https://api3.adsterratools.com/publisher/placements.json"
    try:
        r = requests.get(url, headers={"X-API-Key": api_key}, timeout=15)
        if r.status_code == 200:
            return r.json().get("items", [])
    except Exception:
        pass
    return []


def get_top_countries(api_key, start, end):
    url = "https://api3.adsterratools.com/publisher/stats.json"
    params = {"start_date": start, "finish_date": end, "group_by": "country"}
    try:
        r = requests.get(url, headers={"X-API-Key": api_key}, params=params, timeout=15)
        if r.status_code == 200:
            items = r.json().get("items", [])
            items.sort(key=lambda x: x.get("revenue", 0), reverse=True)
            return items[:5]
    except Exception:
        pass
    return []


def get_top_domains(api_key, start, end):
    url = "https://api3.adsterratools.com/publisher/stats.json"
    params = {"start_date": start, "finish_date": end, "group_by": "domain"}
    try:
        r = requests.get(url, headers={"X-API-Key": api_key}, params=params, timeout=15)
        if r.status_code == 200:
            items = r.json().get("items", [])
            items.sort(key=lambda x: x.get("revenue", 0), reverse=True)
            return items[:5]
    except Exception:
        pass
    return []


def make_chart_url(api_key, start, end):
    url = "https://api3.adsterratools.com/publisher/stats.json"
    params = {"start_date": start, "finish_date": end, "group_by": "date"}
    try:
        r = requests.get(url, headers={"X-API-Key": api_key}, params=params, timeout=15)
        if r.status_code != 200:
            return None
        items = r.json().get("items", [])
        if not items:
            return None
        labels = [i.get("date", "")[-5:] for i in items]
        data = [round(i.get("revenue", 0), 3) for i in items]
        chart = {
            "type": "line",
            "data": {
                "labels": labels,
                "datasets": [{
                    "label": "Revenue ($)",
                    "data": data,
                    "borderColor": "rgb(75,192,192)",
                    "fill": False,
                }],
            },
        }
        import json, urllib.parse
        return "https://quickchart.io/chart?c=" + urllib.parse.quote(json.dumps(chart))
    except Exception:
        return None


def get_excel(api_key, start, end):
    try:
        import openpyxl
        url = "https://api3.adsterratools.com/publisher/stats.json"
        params = {"start_date": start, "finish_date": end, "group_by": "date"}
        r = requests.get(url, headers={"X-API-Key": api_key}, params=params, timeout=15)
        if r.status_code != 200:
            return None
        items = r.json().get("items", [])
        if not items:
            return None
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Adsterra Stats"
        ws.append(["Date", "Impressions", "Clicks", "CTR", "CPM", "Revenue"])
        for i in items:
            ws.append([
                i.get("date"),
                i.get("impression", 0),
                i.get("clicks", 0),
                i.get("ctr", 0),
                i.get("cpm", 0),
                i.get("revenue", 0),
            ])
        bio = io.BytesIO()
        wb.save(bio)
        bio.seek(0)
        bio.name = f"adsterra_{start}_{end}.xlsx"
        return bio
    except Exception:
        return None


def get_adsterra_csv(api_key, start, end):
    url = "https://api3.adsterratools.com/publisher/stats.csv"
    params = {"start_date": start, "finish_date": end, "group_by": "date"}
    try:
        r = requests.get(url, headers={"X-API-Key": api_key}, params=params, timeout=15)
        if r.status_code == 200:
            return r.content
    except Exception:
        pass
    return None


# ---------- মেনু ----------
def main_menu():
    m = types.InlineKeyboardMarkup(row_width=2)
    m.add(
        types.InlineKeyboardButton("📅 আজ", callback_data="today"),
        types.InlineKeyboardButton("⏪ গতকাল", callback_data="yesterday"),
        types.InlineKeyboardButton("📈 ৭ দিন", callback_data="week"),
        types.InlineKeyboardButton("📆 ৩০ দিন", callback_data="month"),
        types.InlineKeyboardButton("📊 গ্রাফ", callback_data="chart"),
        types.InlineKeyboardButton("🌍 টপ কান্ট্রি", callback_data="topcountry"),
        types.InlineKeyboardButton("🌐 টপ ডোমেইন", callback_data="topdomain"),
        types.InlineKeyboardButton("📥 CSV", callback_data="export_csv"),
        types.InlineKeyboardButton("📊 Excel", callback_data="export_xlsx"),
        types.InlineKeyboardButton("ℹ️ হেল্প", callback_data="help"),
    )
    return m


def check_key(chat_id):
    k = get_api_key(chat_id)
    if not k:
        bot.send_message(
            chat_id,
            "⚠️ আগে API Key সেট করুন:\nশুধু আপনার API Key পাঠান অথবা <code>/setkey YOUR_KEY</code>",
            parse_mode="HTML",
        )
    return k


# ---------- কমান্ড ----------
@bot.message_handler(commands=["start"])
def start(m):
    bot.send_message(
        m.chat.id,
        "👋 <b>স্বাগতম Adsterra Stats Bot!</b>\n\n"
        "প্রথমে আপনার Adsterra API Key পাঠান (শুধু কী-টি কপি করে পাঠালেই হবে)\n"
        "অথবা: <code>/setkey YOUR_API_KEY</code>\n\n"
        "তারপর নিচের বাটন ব্যবহার করুন 👇",
        parse_mode="HTML",
        reply_markup=main_menu(),
    )


@bot.message_handler(commands=["help"])
def help_cmd(m):
    bot.reply_to(
        m,
        (
            "📖 <b>কমান্ড:</b>\n"
            "🔑 শুধু API Key পাঠান — অটো সেভ হবে\n"
            "অথবা <code>/setkey KEY</code>\n"
            "🗑 <code>/removekey</code> — কী ডিলিট\n\n"
            "📊 <b>রিপোর্ট:</b>\n"
            "/today /yesterday /week /month\n"
            "/stats 2026-12-01 2026-12-28\n"
            "/country BD\n/domain 12345\n\n"
            "🌍 <b>ইনসাইট:</b>\n"
            "/topcountry /topdomain /chart\n\n"
            "📥 <b>এক্সপোর্ট:</b>\n"
            "/export /excel\n\n"
            "🌐 <b>লিস্ট:</b>\n/domains /placements\n\n"
            "🔔 <b>অটো-রিপোর্ট:</b>\n"
            "/auto on|off\n/settime HH:MM\n\n"
            "👑 <b>অ্যাডমিন:</b>\n/admin /broadcast"
        ),
        parse_mode="HTML",
    )


@bot.message_handler(commands=["setkey"])
def setkey(m):
    p = m.text.split(maxsplit=1)
    if len(p) < 2:
        bot.reply_to(m, "ব্যবহার: <code>/setkey YOUR_KEY</code>", parse_mode="HTML")
        return
    save_api_key(m.chat.id, p[1].strip())
    bot.send_message(m.chat.id, "✅ API Key সেভ হয়েছে!", reply_markup=main_menu())
    try:
        bot.delete_message(m.chat.id, m.message_id)
    except Exception:
        pass


@bot.message_handler(commands=["removekey"])
def removekey(m):
    remove_api_key(m.chat.id)
    bot.reply_to(m, "🗑 API Key ডিলিট হয়েছে।")


@bot.message_handler(commands=["auto"])
def auto_cmd(m):
    if not check_key(m.chat.id):
        return
    p = m.text.split()
    if len(p) < 2 or p[1].lower() not in ("on", "off"):
        bot.reply_to(m, "ব্যবহার: <code>/auto on</code> বা <code>/auto off</code>", parse_mode="HTML")
        return
    status = 1 if p[1].lower() == "on" else 0
    toggle_auto_report(m.chat.id, status)
    bot.reply_to(m, f"🔔 অটো-রিপোর্ট <b>{'চালু' if status else 'বন্ধ'}</b>", parse_mode="HTML")


@bot.message_handler(commands=["settime"])
def settime_cmd(m):
    if not check_key(m.chat.id):
        return
    p = m.text.split()
    if len(p) < 2:
        bot.reply_to(m, "ব্যবহার: <code>/settime 09:00</code>", parse_mode="HTML")
        return
    t = p[1].strip()
    try:
        datetime.datetime.strptime(t, "%H:%M")
        set_report_time(m.chat.id, t)
        bot.reply_to(m, f"⏰ রিপোর্টের সময় <b>{t}</b> সেট হয়েছে।", parse_mode="HTML")
    except Exception:
        bot.reply_to(m, "⚠️ সঠিক ফরম্যাট: HH:MM (যেমন 09:00)")


@bot.message_handler(commands=["today"])
def today_cmd(m):
    k = check_key(m.chat.id)
    if not k:
        return
    d = datetime.date.today().strftime("%Y-%m-%d")
    bot.reply_to(m, cached_stats(k, d, d), parse_mode="HTML")


@bot.message_handler(commands=["yesterday"])
def yest_cmd(m):
    k = check_key(m.chat.id)
    if not k:
        return
    d = (datetime.date.today() - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    bot.reply_to(m, cached_stats(k, d, d), parse_mode="HTML")


@bot.message_handler(commands=["week"])
def week_cmd(m):
    k = check_key(m.chat.id)
    if not k:
        return
    t = datetime.date.today()
    s = (t - datetime.timedelta(days=6)).strftime("%Y-%m-%d")
    bot.reply_to(m, cached_stats(k, s, t.strftime("%Y-%m-%d")), parse_mode="HTML")


@bot.message_handler(commands=["month"])
def month_cmd(m):
    k = check_key(m.chat.id)
    if not k:
        return
    t = datetime.date.today()
    s = (t - datetime.timedelta(days=29)).strftime("%Y-%m-%d")
    bot.reply_to(m, cached_stats(k, s, t.strftime("%Y-%m-%d")), parse_mode="HTML")


@bot.message_handler(commands=["stats"])
def stats_cmd(m):
    k = check_key(m.chat.id)
    if not k:
        return
    p = m.text.split()
    if len(p) < 3:
        bot.reply_to(m, "ব্যবহার: <code>/stats 2026-12-01 2026-12-28</code>", parse_mode="HTML")
        return
    bot.reply_to(m, cached_stats(k, p[1], p[2]), parse_mode="HTML")


@bot.message_handler(commands=["country"])
def country_cmd(m):
    k = check_key(m.chat.id)
    if not k:
        return
    p = m.text.split()
    if len(p) < 2:
        bot.reply_to(m, "ব্যবহার: <code>/country BD</code>", parse_mode="HTML")
        return
    d = datetime.date.today().strftime("%Y-%m-%d")
    bot.reply_to(m, cached_stats(k, d, d, country=p[1]), parse_mode="HTML")


@bot.message_handler(commands=["domain"])
def domain_cmd(m):
    k = check_key(m.chat.id)
    if not k:
        return
    p = m.text.split()
    if len(p) < 2:
        bot.reply_to(m, "ব্যবহার: <code>/domain 12345</code>", parse_mode="HTML")
        return
    d = datetime.date.today().strftime("%Y-%m-%d")
    bot.reply_to(m, cached_stats(k, d, d, domain=p[1]), parse_mode="HTML")


@bot.message_handler(commands=["topcountry"])
def topcountry_cmd(m):
    k = check_key(m.chat.id)
    if not k:
        return
    d = datetime.date.today().strftime("%Y-%m-%d")
    items = get_top_countries(k, d, d)
    if not items:
        bot.reply_to(m, "ℹ️ ডেটা নেই।")
        return
    text = "🌍 <b>টপ কান্ট্রি (আজ)</b>\n\n"
    for idx, i in enumerate(items, 1):
        text += f"{idx}. {i.get('country', '?')} — ${i.get('revenue', 0):.3f}\n"
    bot.reply_to(m, text, parse_mode="HTML")


@bot.message_handler(commands=["topdomain"])
def topdomain_cmd(m):
    k = check_key(m.chat.id)
    if not k:
        return
    d = datetime.date.today().strftime("%Y-%m-%d")
    items = get_top_domains(k, d, d)
    if not items:
        bot.reply_to(m, "ℹ️ ডেটা নেই।")
        return
    text = "🌐 <b>টপ ডোমেইন (আজ)</b>\n\n"
    for idx, i in enumerate(items, 1):
        text += f"{idx}. {i.get('domain', '?')} — ${i.get('revenue', 0):.3f}\n"
    bot.reply_to(m, text, parse_mode="HTML")


@bot.message_handler(commands=["domains"])
def domains_cmd(m):
    k = check_key(m.chat.id)
    if not k:
        return
    items = get_domains(k)
    if not items:
        bot.reply_to(m, "ℹ️ ডোমেইন পাওয়া যায়নি।")
        return
    text = "🌐 <b>আপনার ডোমেইনসমূহ:</b>\n\n"
    for i in items[:30]:
        text += f"• ID: <code>{i.get('id')}</code> — {i.get('name', '?')}\n"
    bot.reply_to(m, text, parse_mode="HTML")


@bot.message_handler(commands=["placements"])
def placements_cmd(m):
    k = check_key(m.chat.id)
    if not k:
        return
    items = get_placements(k)
    if not items:
        bot.reply_to(m, "ℹ️ প্লেসমেন্ট পাওয়া যায়নি।")
        return
    text = "📦 <b>আপনার প্লেসমেন্ট:</b>\n\n"
    for i in items[:30]:
        text += f"• ID: <code>{i.get('id')}</code> — {i.get('name', '?')}\n"
    bot.reply_to(m, text, parse_mode="HTML")


@bot.message_handler(commands=["chart"])
def chart_cmd(m):
    k = check_key(m.chat.id)
    if not k:
        return
    t = datetime.date.today()
    s = (t - datetime.timedelta(days=6)).strftime("%Y-%m-%d")
    url = make_chart_url(k, s, t.strftime("%Y-%m-%d"))
    if url:
        bot.send_photo(m.chat.id, url, caption="📊 গত ৭ দিনের রেভিনিউ গ্রাফ")
    else:
        bot.reply_to(m, "⚠️ গ্রাফ তৈরি করা যায়নি।")


@bot.message_handler(commands=["export"])
def export_cmd(m):
    k = check_key(m.chat.id)
    if not k:
        return
    t = datetime.date.today()
    s = (t - datetime.timedelta(days=29)).strftime("%Y-%m-%d")
    data = get_adsterra_csv(k, s, t.strftime("%Y-%m-%d"))
    if data:
        bio = io.BytesIO(data)
        bio.name = f"adsterra_{s}_{t}.csv"
        bot.send_document(m.chat.id, bio, caption="📥 CSV রিপোর্ট")
    else:
        bot.reply_to(m, "⚠️ CSV ডাউনলোড ব্যর্থ।")


@bot.message_handler(commands=["excel"])
def excel_cmd(m):
    k = check_key(m.chat.id)
    if not k:
        return
    t = datetime.date.today()
    s = (t - datetime.timedelta(days=29)).strftime("%Y-%m-%d")
    bio = get_excel(k, s, t.strftime("%Y-%m-%d"))
    if bio:
        bot.send_document(m.chat.id, bio, caption="📊 Excel রিপোর্ট")
    else:
        bot.reply_to(m, "⚠️ Excel তৈরি ব্যর্থ।")


# ---------- Callback ----------
@bot.callback_query_handler(func=lambda c: True)
def cb(c):
    cid = c.message.chat.id
    bot.answer_callback_query(c.id)
    if c.data == "help":
        help_cmd(c.message)
        return
    k = check_key(cid)
    if not k:
        return
    t = datetime.date.today()
    if c.data == "today":
        d = t.strftime("%Y-%m-%d")
        bot.send_message(cid, cached_stats(k, d, d), parse_mode="HTML", reply_markup=main_menu())
    elif c.data == "yesterday":
        d = (t - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
        bot.send_message(cid, cached_stats(k, d, d), parse_mode="HTML", reply_markup=main_menu())
    elif c.data == "week":
        s = (t - datetime.timedelta(days=6)).strftime("%Y-%m-%d")
        bot.send_message(cid, cached_stats(k, s, t.strftime("%Y-%m-%d")), parse_mode="HTML", reply_markup=main_menu())
    elif c.data == "month":
        s = (t - datetime.timedelta(days=29)).strftime("%Y-%m-%d")
        bot.send_message(cid, cached_stats(k, s, t.strftime("%Y-%m-%d")), parse_mode="HTML", reply_markup=main_menu())
    elif c.data == "chart":
        s = (t - datetime.timedelta(days=6)).strftime("%Y-%m-%d")
        url = make_chart_url(k, s, t.strftime("%Y-%m-%d"))
        if url:
            bot.send_photo(cid, url, caption="📊 গত ৭ দিনের রেভিনিউ")
        else:
            bot.send_message(cid, "⚠️ গ্রাফ তৈরি ব্যর্থ।")
    elif c.data == "topcountry":
        d = t.strftime("%Y-%m-%d")
        items = get_top_countries(k, d, d)
        if not items:
            bot.send_message(cid, "ℹ️ ডেটা নেই।")
            return
        text = "🌍 <b>টপ কান্ট্রি</b>\n\n" + "\n".join(
            f"{i}. {x.get('country', '?')} — ${x.get('revenue', 0):.3f}"
            for i, x in enumerate(items, 1)
        )
        bot.send_message(cid, text, parse_mode="HTML")
    elif c.data == "topdomain":
        d = t.strftime("%Y-%m-%d")
        items = get_top_domains(k, d, d)
        if not items:
            bot.send_message(cid, "ℹ️ ডেটা নেই।")
            return
        text = "🌐 <b>টপ ডোমেইন</b>\n\n" + "\n".join(
            f"{i}. {x.get('domain', '?')} — ${x.get('revenue', 0):.3f}"
            for i, x in enumerate(items, 1)
        )
        bot.send_message(cid, text, parse_mode="HTML")
    elif c.data == "export_csv":
        export_cmd(c.message)
    elif c.data == "export_xlsx":
        excel_cmd(c.message)


# ---------- অ্যাডমিন ----------
@bot.message_handler(commands=["admin"])
def cmd_admin(m):
    if m.chat.id != ADMIN_ID:
        return
    users = get_all_users()
    bot.reply_to(
        m,
        f"👑 <b>Admin Panel</b>\n\n👥 মোট ইউজার: <b>{len(users)}</b>\n📢 ব্রডকাস্ট: <code>/broadcast মেসেজ</code>",
        parse_mode="HTML",
    )


@bot.message_handler(commands=["broadcast"])
def cmd_broadcast(m):
    if m.chat.id != ADMIN_ID:
        return
    text = m.text.replace("/broadcast", "", 1).strip()
    if not text:
        bot.reply_to(m, "ব্যবহার: <code>/broadcast মেসেজ</code>", parse_mode="HTML")
        return
    users = get_all_users()
    sent = 0
    for cid, _ in users:
        try:
            bot.send_message(cid, f"📢 <b>নোটিশ:</b>\n\n{text}", parse_mode="HTML")
            sent += 1
        except Exception:
            pass
    bot.reply_to(m, f"✅ মোট {sent} জনকে মেসেজ পাঠানো হয়েছে।")


# ---------- অটো রিপোর্ট ----------
def send_daily_reports():
    y = (datetime.date.today() - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    for cid, key, rt in get_all_users(only_auto=True):
        text = "🔔 <b>দৈনিক অটো রিপোর্ট</b>\n\n" + get_adsterra_stats(key, y, y)
        try:
            bot.send_message(cid, text, parse_mode="HTML")
        except Exception:
            pass


def scheduler_loop():
    schedule.every().day.at(AUTO_REPORT_TIME).do(send_daily_reports)
    while True:
        now = datetime.datetime.now().strftime("%H:%M")
        for cid, key, rt in get_all_users(only_auto=True):
            if rt == now:
                y = (datetime.date.today() - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
                text = "🔔 <b>দৈনিক অটো রিপোর্ট</b>\n\n" + get_adsterra_stats(key, y, y)
                try:
                    bot.send_message(cid, text, parse_mode="HTML")
                except Exception:
                    pass
        schedule.run_pending()
        time.sleep(60)


# ---------- Direct API Key Auto-Save ----------
@bot.message_handler(func=lambda message: True)
def auto_save_key(message):
    text = message.text.strip() if message.text else ""
    if 20 <= len(text) <= 40 and " " not in text and "/" not in text:
        save_api_key(message.chat.id, text)
        bot.send_message(
            message.chat.id,
            "✅ আপনার API Key স্বয়ংক্রিয়ভাবে সেভ হয়েছে!\nএখন বাটন ব্যবহার করুন 👇",
            reply_markup=main_menu(),
        )
        try:
            bot.delete_message(message.chat.id, message.message_id)
        except Exception:
            pass
    else:
        bot.reply_to(
            message,
            "⚠️ সঠিক API Key পাঠান (স্পেস ছাড়া) অথবা <code>/setkey YOUR_KEY</code> ব্যবহার করুন।",
            parse_mode="HTML",
        )


# ---------- MAIN ----------
if __name__ == "__main__":
    init_db()
    # Render-এর জন্য HTTP সার্ভার চালু
    threading.Thread(target=run_health_server, daemon=True).start()
    # অটো রিপোর্ট থ্রেড চালু
    threading.Thread(target=scheduler_loop, daemon=True).start()
    print("✅ Bot চালু হয়েছে...")
    while True:
        try:
            bot.infinity_polling(timeout=30, long_polling_timeout=30)
        except Exception as e:
            print(f"⚠️ Polling error: {e}. 5 সেকেন্ড পরে পুনরায় চেষ্টা...")
            time.sleep(5)
