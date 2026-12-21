"""
GitHub Manager Bot
------------------
Env vars:
  BOT_PASS        رمز ورود به بات
  TELEGRAM_TOKEN  توکن بات از BotFather
  GITHUB_TOKEN    توکن classic گیت‌هاب (repo + delete_repo + codespace)
Optional:
  ALLOWED_IDS        آیدی عددی تلگرام‌هایی که بدون رمز وارد می‌شن (با کاما جدا کن)
  WEBHOOK_URL        آدرس عمومی سرویس (روی Render خودکار از RENDER_EXTERNAL_URL خونده می‌شه)
  USE_WEBHOOK=0      اجبار به حالت polling
  KEEPALIVE_SECONDS  فاصله‌ی پینگ خودکار (پیش‌فرض ۶۰۰ ثانیه)
  KEEPALIVE_URL      آدرسی که پینگ بشه (پیش‌فرض همون آدرس عمومی)
  PORT               پورت وب‌سرور (Render خودش می‌ده، پیش‌فرض 10000)
"""
import asyncio
import base64
import hashlib
import hmac
import html
import io
import json
import logging
import os
import re
import signal
import time
import zipfile
from urllib.parse import quote

import aiohttp
import requests
from aiohttp import web
from telegram import BotCommand
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram import LinkPreviewOptions, Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

try:  # دکمه‌ی کپی‌شونده (Bot API 7.11+)
    from telegram import CopyTextButton
except ImportError:  # pragma: no cover
    CopyTextButton = None

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("ghbot")

# ================================================================ config
BOT_PASS = os.environ["BOT_PASS"]
TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]
GITHUB_TOKEN = os.environ["GITHUB_TOKEN"]

PORT = int(os.environ.get("PORT", "10000"))
PUBLIC_URL = (os.environ.get("WEBHOOK_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")
USE_WEBHOOK = bool(PUBLIC_URL) and os.environ.get("USE_WEBHOOK", "1") != "0"
KEEPALIVE_SECONDS = int(os.environ.get("KEEPALIVE_SECONDS", "600"))
# راز وب‌هوک از خود توکن ساخته می‌شه؛ نیازی به متغیر جدید نیست
SECRET = hashlib.sha256(TELEGRAM_TOKEN.encode()).hexdigest()[:48]

API = "https://api.github.com"
HEADERS = {
    "Authorization": f"Bearer {GITHUB_TOKEN}",
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
}
AUTH_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "authorized.json")
PAGE_SIZE = 8
MAX_FAILS = 5
LOCK_SECONDS = 15 * 60
MAX_TG_FILE = 20 * 1024 * 1024  # سقف دانلود بات در تلگرام
MAX_ZIP_TOTAL = 100 * 1024 * 1024

# افکت‌های انیمیشنی پیام (در چت خصوصی برای همه‌ی بات‌ها رایگانه)
FX_PARTY = "5046509860389126442"  # 🎉
FX_FIRE = "5104841245755180586"  # 🔥

STATE = {"started": time.time(), "last_ping": None, "ping_status": None}
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
USE_STYLE = True  # دکمه‌های رنگی؛ اگه تلگرام رد کرد خودکار خاموش می‌شه


def esc(s) -> str:
    return html.escape(str(s), quote=False)


# ================================================================ auth
def load_auth():
    ids = set()
    for x in os.environ.get("ALLOWED_IDS", "").split(","):
        if x.strip().isdigit():
            ids.add(int(x.strip()))
    try:
        with open(AUTH_FILE, "r", encoding="utf-8") as f:
            ids |= set(json.load(f))
    except Exception:
        pass
    return ids


def save_auth():
    try:
        with open(AUTH_FILE, "w", encoding="utf-8") as f:
            json.dump(sorted(AUTHORIZED), f)
    except Exception:
        log.warning("could not save authorized users")


AUTHORIZED = load_auth()
FAILS = {}  # user_id -> (fail_count, locked_until)


# ================================================================ github
def gh(method, path, **kw):
    return requests.request(method, API + path, headers=HEADERS, timeout=60, **kw)


def err(r):
    try:
        m = r.json().get("message", "")
    except Exception:
        m = r.text[:100]
    return f"{r.status_code}: {m}"


_owner = None


def get_owner():
    global _owner
    if not _owner:
        r = gh("GET", "/user")
        r.raise_for_status()
        _owner = r.json()["login"]
    return _owner


def list_repos():
    repos, page = [], 1
    while True:
        r = gh(
            "GET",
            "/user/repos",
            params={"per_page": 100, "page": page, "affiliation": "owner", "sort": "updated"},
        )
        r.raise_for_status()
        batch = r.json()
        repos += [{"name": x["name"], "private": x["private"]} for x in batch]
        if len(batch) < 100:
            break
        page += 1
    return repos


def repo_info(name):
    r = gh("GET", f"/repos/{get_owner()}/{name}")
    r.raise_for_status()
    return r.json()


def create_repo(name, private):
    return gh("POST", "/user/repos", json={"name": name, "private": private})


def delete_repo(name):
    return gh("DELETE", f"/repos/{get_owner()}/{name}")


def list_codespaces():
    r = gh("GET", "/user/codespaces", params={"per_page": 30})
    r.raise_for_status()
    return r.json().get("codespaces", [])


def codespace_action(name, action):
    return gh("POST", f"/user/codespaces/{quote(name, safe='')}/{action}")


def blob_sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def upload_file(repo, path, data: bytes):
    """returns (status, error) where status in added/updated/unchanged"""
    url = f"/repos/{get_owner()}/{repo}/contents/{quote(path, safe='/')}"
    sha = None
    r = gh("GET", url)
    if r.status_code == 200 and isinstance(r.json(), dict):
        sha = r.json().get("sha")
        if sha == blob_sha(data):
            return "unchanged", None
    body = {
        "message": f"{'Update' if sha else 'Add'} {path}",
        "content": base64.b64encode(data).decode(),
    }
    if sha:
        body["sha"] = sha
    r = gh("PUT", url, json=body)
    if r.status_code in (200, 201):
        return ("updated" if sha else "added"), None
    return None, err(r)


# ================================================================ ui helpers
def B(text, data=None, *, url=None, copy=None, style=None):
    """ساخت دکمه. style: primary | success | danger (دکمه‌ی رنگی)"""
    kw = {}
    if style and USE_STYLE:
        kw["api_kwargs"] = {"style": style}
    if url:
        return InlineKeyboardButton(text, url=url, **kw)
    if copy and CopyTextButton:
        return InlineKeyboardButton(text, copy_text=CopyTextButton(text=copy[:256]), **kw)
    return InlineKeyboardButton(text, callback_data=data or "menu", **kw)


def kb_home():
    return InlineKeyboardMarkup([[B("🏠 منو", "menu")]])


def kb_main():
    return InlineKeyboardMarkup(
        [
            [B("📂 ریپوهای من", "l:sel:0", style="primary")],
            [B("➕ ریپوی جدید", "new", style="success"), B("🗑 حذف ریپو", "l:del:0", style="danger")],
            [B("💻 کدسپیس‌ها", "c:list")],
        ]
    )


async def _with_kb(kb, fn):
    """kb یک تابعه؛ اگه تلگرام استایل دکمه رو نپذیرفت، بدون رنگ دوباره می‌سازیم."""
    global USE_STYLE
    try:
        return await fn(kb() if kb else None)
    except BadRequest as e:
        m = str(e).lower()
        if kb and USE_STYLE and any(k in m for k in ("style", "button", "keyboard")):
            log.warning("button style rejected (%s); disabling colored buttons", e)
            USE_STYLE = False
            return await fn(kb())
        raise


async def render(update: Update, text, kb=None):
    q = update.callback_query

    async def fn(markup):
        if q:
            return await q.edit_message_text(
                text, parse_mode=ParseMode.HTML, reply_markup=markup, link_preview_options=NO_PREVIEW
            )
        return await update.effective_message.reply_text(
            text, parse_mode=ParseMode.HTML, reply_markup=markup, link_preview_options=NO_PREVIEW
        )

    try:
        await _with_kb(kb, fn)
    except BadRequest as e:
        if "not modified" in str(e).lower():
            return
        log.warning("render failed: %s", e)
        if q:  # پیام قدیمی قابل ویرایش نیست؛ یکی جدید می‌فرستیم
            await _with_kb(
                kb,
                lambda m: q.message.chat.send_message(
                    text, parse_mode=ParseMode.HTML, reply_markup=m, link_preview_options=NO_PREVIEW
                ),
            )


async def send(context, chat_id, text, kb=None, effect=None):
    async def fn(markup):
        kw = {}
        if effect:
            kw["api_kwargs"] = {"message_effect_id": effect}
        try:
            return await context.bot.send_message(
                chat_id,
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
                link_preview_options=NO_PREVIEW,
                **kw,
            )
        except BadRequest as e:
            if effect and "effect" in str(e).lower():
                return await context.bot.send_message(
                    chat_id,
                    text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=markup,
                    link_preview_options=NO_PREVIEW,
                )
            raise

    return await _with_kb(kb, fn)


def is_auth(update: Update) -> bool:
    return bool(update.effective_user) and update.effective_user.id in AUTHORIZED


# ================================================================ screens
async def show_menu(update, context):
    context.user_data["state"] = None
    repo = context.user_data.get("repo")
    text = "<b>🐙 GitHub Manager</b>\n"
    text += f"ریپوی فعال: <code>{esc(repo)}</code>" if repo else "<i>هنوز ریپویی انتخاب نشده</i>"
    await render(update, text, kb_main)


async def get_repos(context, refresh=False):
    repos = context.user_data.get("repos")
    if repos is None or refresh:
        repos = await asyncio.to_thread(list_repos)
        context.user_data["repos"] = repos
    return repos


async def show_repos(update, context, mode, page):
    try:
        repos = await get_repos(context, refresh=(page == 0))
    except Exception as e:
        await render(update, f"❌ خطا در گرفتن لیست:\n<code>{esc(e)}</code>", kb_home)
        return
    if not repos:
        await render(
            update,
            "هنوز ریپویی نداری.",
            lambda: InlineKeyboardMarkup([[B("➕ ریپوی جدید", "new", style="success")], [B("🏠 منو", "menu")]]),
        )
        return
    pages = max(1, (len(repos) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(page, 0), pages - 1)
    act = "s" if mode == "sel" else "d"
    style = None if mode == "sel" else "danger"

    def kb():
        rows = []
        for i in range(page * PAGE_SIZE, min(len(repos), (page + 1) * PAGE_SIZE)):
            r = repos[i]
            rows.append([B(("🔒 " if r["private"] else "🌐 ") + r["name"], f"{act}:{i}", style=style)])
        nav = []
        if page > 0:
            nav.append(B("◀️ قبلی", f"l:{mode}:{page - 1}"))
        if page < pages - 1:
            nav.append(B("بعدی ▶️", f"l:{mode}:{page + 1}"))
        if nav:
            rows.append(nav)
        rows.append([B("🏠 منو", "menu")])
        return InlineKeyboardMarkup(rows)

    title = "📂 <b>یک ریپو انتخاب کن</b>" if mode == "sel" else "⚠️ <b>کدوم ریپو حذف بشه؟</b>"
    await render(update, f"{title}\n<i>صفحه {page + 1} از {pages} · {len(repos)} ریپو</i>", kb)


async def show_selected(update, context, name):
    context.user_data["repo"] = name
    context.user_data["state"] = None
    try:
        info = await asyncio.to_thread(repo_info, name)
    except Exception:
        info = None
    repos = context.user_data.get("repos") or []
    names = [r["name"] for r in repos]
    if name not in names:
        try:
            repos = await get_repos(context, refresh=True)
            names = [r["name"] for r in repos]
        except Exception:
            names = []

    lines = [f"✅ <b>{esc(name)}</b> {'🔒' if info and info.get('private') else '🌐'}"]
    if info:
        if info.get("description"):
            lines.append(f"<blockquote>{esc(info['description'])}</blockquote>")
        lines.append(
            f"⭐ {info.get('stargazers_count', 0)}  🍴 {info.get('forks_count', 0)}  "
            f"📦 {info.get('size', 0)} KB  🌿 <code>{esc(info.get('default_branch', ''))}</code>"
        )
        lines.append(f"🕒 آخرین پوش: <code>{esc((info.get('pushed_at') or '—')[:10])}</code>")
    lines.append(
        "\n📤 حالا <b>فایل</b> یا <b>زیپ</b> بفرست.\n"
        "<blockquote expandable>اگه فایل وجود داشته باشه کامیت آپدیت می‌شه، وگرنه ساخته می‌شه.\n"
        "زیپ باز می‌شه و فایل‌ها یکی‌یکی همین‌طور بررسی می‌شن.\n"
        "برای ریختن داخل پوشه، اسم پوشه رو توی کپشن بنویس.</blockquote>"
    )

    def kb():
        rows = []
        if info:
            rows.append(
                [
                    B("🌐 گیت‌هاب", url=info["html_url"]),
                    B("📋 لینک کلون", copy=info.get("clone_url", info["html_url"])),
                ]
            )
        rows.append([B("📂 تغییر ریپو", "l:sel:0"), B("🏠 منو", "menu")])
        if name in names:
            rows.append([B("🗑 حذف این ریپو", f"d:{names.index(name)}", style="danger")])
        return InlineKeyboardMarkup(rows)

    await render(update, "\n".join(lines), kb)


async def show_codespaces(update, context):
    try:
        cs = await asyncio.to_thread(list_codespaces)
    except Exception as e:
        await render(
            update,
            f"❌ لیست کدسپیس‌ها گرفته نشد:\n<code>{esc(e)}</code>\n"
            "<i>توکن باید تیک <code>codespace</code> داشته باشه.</i>",
            kb_home,
        )
        return
    context.user_data["css"] = cs
    if not cs:
        await render(update, "💻 هنوز کدسپیسی نداری.", kb_home)
        return

    def kb():
        rows = []
        for i, c in enumerate(cs[:20]):
            dot = "🟢" if c.get("state") == "Available" else "⚫"
            label = c.get("display_name") or c["name"]
            rows.append([B(f"{dot} {label}"[:60], f"c:{i}")])
        rows.append([B("🔄 بازخوانی", "c:list"), B("🏠 منو", "menu")])
        return InlineKeyboardMarkup(rows)

    await render(update, "💻 <b>کدسپیس‌های تو</b>", kb)


async def show_codespace(update, context, i, note=""):
    cs = context.user_data.get("css") or []
    if i >= len(cs):
        await show_codespaces(update, context)
        return
    c = cs[i]
    on = c.get("state") == "Available"
    text = (
        f"💻 <b>{esc(c.get('display_name') or c['name'])}</b>\n"
        f"📦 <code>{esc((c.get('repository') or {}).get('full_name', '—'))}</code>\n"
        f"وضعیت: {'🟢' if on else '⚫'} <code>{esc(c.get('state'))}</code>\n"
        f"آخرین استفاده: <code>{esc((c.get('last_used_at') or '—')[:10])}</code>"
    )
    if note:
        text += f"\n\n{note}"

    def kb():
        rows = []
        if on:
            rows.append([B("⏹ خاموش کن", f"cs:stop:{i}", style="danger")])
        else:
            rows.append([B("▶️ روشن کن", f"cs:start:{i}", style="success")])
        if c.get("web_url"):
            rows.append([B("🌐 باز کردن در مرورگر", url=c["web_url"])])
        rows.append([B("◀️ لیست", "c:list"), B("🏠 منو", "menu")])
        return InlineKeyboardMarkup(rows)

    await render(update, text, kb)


# ================================================================ commands
HELP = (
    "<b>🤖 راهنما</b>\n"
    "/start یا /menu — منوی اصلی\n"
    "/status — وضعیت بات و محدودیت گیت‌هاب\n"
    "/cancel — لغو عملیات جاری\n\n"
    "<blockquote>1) ریپو انتخاب یا بساز\n2) فایل یا زیپ بفرست\n"
    "3) کپشن = اسم پوشه‌ی مقصد (اختیاری)</blockquote>"
)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_auth(update):
        await show_menu(update, context)
    else:
        await update.message.reply_text("🔐 رمز رو بفرست:")


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_auth(update):
        await update.message.reply_text("🔐 اول رمز رو بفرست.")
        return
    await render(update, HELP, kb_home)


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_auth(update):
        context.user_data.pop("new_name", None)
        context.user_data.pop("pending_delete", None)
        await show_menu(update, context)


def fmt_uptime(sec):
    sec = int(sec)
    d, sec = divmod(sec, 86400)
    h, sec = divmod(sec, 3600)
    m, _ = divmod(sec, 60)
    return (f"{d}d " if d else "") + f"{h}h {m}m"


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_auth(update):
        await update.message.reply_text("🔐 اول رمز رو بفرست.")
        return
    await update.message.chat.send_action(ChatAction.TYPING)
    try:
        owner = await asyncio.to_thread(get_owner)
        rl = (await asyncio.to_thread(lambda: gh("GET", "/rate_limit").json()))["resources"]["core"]
        gh_line = f"👤 <code>{esc(owner)}</code>\n🔋 محدودیت API: {rl['remaining']}/{rl['limit']}"
    except Exception as e:
        gh_line = f"❌ گیت‌هاب: <code>{esc(e)}</code>"
    ping = STATE["last_ping"]
    ping_line = (
        f"{STATE['ping_status']} ({fmt_uptime(time.time() - ping)} پیش)" if ping else "هنوز پینگی نرفته"
    ) if (PUBLIC_URL or os.environ.get("KEEPALIVE_URL")) else "غیرفعال (آدرس عمومی تنظیم نیست)"
    text = (
        "<b>📊 وضعیت</b>\n"
        f"⏱ آپتایم: <code>{fmt_uptime(time.time() - STATE['started'])}</code>\n"
        f"📡 حالت: <code>{'webhook' if USE_WEBHOOK else 'polling'}</code>\n"
        f"💓 کیپ‌الایو: <code>{esc(ping_line)}</code>\n"
        f"🎨 دکمه‌های رنگی: {'روشن' if USE_STYLE else 'خاموش'}\n"
        f"{gh_line}"
    )
    await render(update, text, kb_home)


# ================================================================ callbacks
async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    d = q.data
    if not is_auth(update):
        await q.answer("دسترسی نداری", show_alert=True)
        return
    await q.answer()

    if d == "menu":
        await show_menu(update, context)

    elif d.startswith("l:"):
        _, mode, page = d.split(":")
        await show_repos(update, context, mode, int(page))

    elif d.startswith("s:"):
        repos = context.user_data.get("repos") or []
        i = int(d[2:])
        if i >= len(repos):
            await show_repos(update, context, "sel", 0)
            return
        await show_selected(update, context, repos[i]["name"])

    elif d == "new":
        context.user_data["state"] = "new_name"
        await render(
            update,
            "➕ <b>ریپوی جدید</b>\nاسم ریپو رو بفرست:\n<i>فقط حروف انگلیسی، عدد و - _ .</i>",
            lambda: InlineKeyboardMarkup([[B("❌ انصراف", "menu", style="danger")]]),
        )

    elif d in ("v:priv", "v:pub"):
        name = context.user_data.pop("new_name", None)
        if not name:
            await show_menu(update, context)
            return
        await q.message.chat.send_action(ChatAction.TYPING)
        r = await asyncio.to_thread(create_repo, name, d == "v:priv")
        if r.status_code == 201:
            context.user_data["repos"] = None
            await show_selected(update, context, name)
        else:
            await render(update, f"❌ ساخته نشد:\n<code>{esc(err(r))}</code>", kb_home)

    elif d.startswith("d:"):
        repos = context.user_data.get("repos") or []
        i = int(d[2:])
        if i >= len(repos):
            await show_repos(update, context, "del", 0)
            return
        name = repos[i]["name"]
        context.user_data["pending_delete"] = name
        await render(
            update,
            f"⚠️ ریپوی <b>{esc(name)}</b> برای همیشه حذف بشه؟\n<i>این کار برگشت‌پذیر نیست.</i>",
            lambda: InlineKeyboardMarkup(
                [
                    [B("✅ آره، حذف کن", "dy", style="danger")],
                    [B("❌ نه، برگرد", "menu", style="success")],
                ]
            ),
        )

    elif d == "dy":
        name = context.user_data.pop("pending_delete", None)
        if not name:
            await show_menu(update, context)
            return
        r = await asyncio.to_thread(delete_repo, name)
        if r.status_code == 204:
            context.user_data["repos"] = None
            if context.user_data.get("repo") == name:
                context.user_data["repo"] = None
            await render(update, f"🗑 <b>{esc(name)}</b> حذف شد.", kb_home)
        else:
            await render(
                update,
                f"❌ حذف نشد:\n<code>{esc(err(r))}</code>\n<i>توکن باید دسترسی delete_repo داشته باشه.</i>",
                kb_home,
            )

    elif d == "c:list":
        await show_codespaces(update, context)

    elif re.fullmatch(r"c:\d+", d):
        await show_codespace(update, context, int(d[2:]))

    elif d.startswith("cs:"):
        _, action, i = d.split(":")
        i = int(i)
        cs = context.user_data.get("css") or []
        if i >= len(cs):
            await show_codespaces(update, context)
            return
        r = await asyncio.to_thread(codespace_action, cs[i]["name"], action)
        if r.status_code in (200, 202):
            cs[i]["state"] = "Available" if action == "start" else "Shutdown"
            note = "✅ دستور ارسال شد." + (" ممکنه چند لحظه طول بکشه." if action == "start" else "")
        else:
            note = f"❌ <code>{esc(err(r))}</code>"
        await show_codespace(update, context, i, note)


# ================================================================ messages
async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    uid = update.effective_user.id

    # --- هنوز احراز هویت نشده: هر متنی یک تلاش برای رمز حساب می‌شه
    if uid not in AUTHORIZED:
        count, until = FAILS.get(uid, (0, 0))
        if time.time() < until:
            await msg.reply_text("⛔ چند بار اشتباه زدی. بعداً دوباره تلاش کن.")
            return
        try:
            await msg.delete()  # رمز توی چت نمونه
        except Exception:
            pass
        if hmac.compare_digest((msg.text or "").encode(), BOT_PASS.encode()):
            AUTHORIZED.add(uid)
            save_auth()
            FAILS.pop(uid, None)
            await send(
                context,
                msg.chat_id,
                "✅ <b>خوش اومدی!</b>\n<i>برای راهنما /help</i>",
                kb_main,
                effect=FX_PARTY,
            )
        else:
            count += 1
            if count >= MAX_FAILS:
                FAILS[uid] = (0, time.time() + LOCK_SECONDS)
            else:
                FAILS[uid] = (count, 0)
            await context.bot.send_message(msg.chat_id, "❌ رمز اشتباهه.")
        return

    # --- اسم ریپوی جدید
    if context.user_data.get("state") == "new_name":
        name = (msg.text or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", name) or name in (".", ".."):
            await msg.reply_text("اسم نامعتبره. فقط حروف انگلیسی، عدد، - _ . مجازه. دوباره بفرست:")
            return
        context.user_data["new_name"] = name
        context.user_data["state"] = None
        await send(
            context,
            msg.chat_id,
            f"ریپوی <b>{esc(name)}</b> عمومی باشه یا خصوصی؟",
            lambda: InlineKeyboardMarkup(
                [
                    [B("🔒 خصوصی", "v:priv", style="primary"), B("🌐 عمومی", "v:pub")],
                    [B("❌ انصراف", "menu", style="danger")],
                ]
            ),
        )
        return

    await show_menu(update, context)


def read_zip(data: bytes):
    z = zipfile.ZipFile(io.BytesIO(data))
    items = []
    for info in z.infolist():
        if info.is_dir():
            continue
        n = info.filename.replace("\\", "/").lstrip("/")
        parts = n.split("/")
        if parts[0] in ("__MACOSX", ".git") or parts[-1] == ".DS_Store" or ".." in parts:
            continue
        items.append((n, info))
    # اگه همه چیز داخل یک پوشه‌ی ریشه‌ست، اون پوشه رو حذف کن
    if items and all("/" in n for n, _ in items) and len({n.split("/")[0] for n, _ in items}) == 1:
        items = [(n.split("/", 1)[1], i) for n, i in items]
    total = sum(i.file_size for _, i in items)
    if total > MAX_ZIP_TOTAL:
        raise ValueError("حجم محتوای زیپ بیشتر از ۱۰۰ مگابایته")
    return z, items


def bar(n, total, width=10):
    k = int(width * n / max(total, 1))
    return "▰" * k + "▱" * (width - k) + f" {int(100 * n / max(total, 1))}%"


async def on_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not is_auth(update):
        await msg.reply_text("🔐 اول رمز رو بفرست.")
        return
    repo = context.user_data.get("repo")
    if not repo:
        await send(context, msg.chat_id, "اول یه ریپو انتخاب کن.", kb_main)
        return
    if context.user_data.get("busy"):
        await msg.reply_text("⏳ هنوز آپلود قبلی تموم نشده.")
        return
    doc = msg.document
    if doc.file_size and doc.file_size > MAX_TG_FILE:
        await msg.reply_text("تلگرام اجازه نمی‌ده بات فایل بالای ۲۰ مگابایت دانلود کنه.")
        return

    context.user_data["busy"] = True
    try:
        folder = "/".join(p for p in re.split(r"[\\/]+", (msg.caption or "").strip()) if p not in ("", ".", ".."))
        await msg.chat.send_action(ChatAction.UPLOAD_DOCUMENT)
        status = await msg.reply_text("⏳ دارم فایل رو می‌گیرم...")
        tg_file = await doc.get_file()
        data = bytes(await tg_file.download_as_bytearray())
        name = (doc.file_name or "file").replace("\\", "/").split("/")[-1] or "file"

        z = None
        if name.lower().endswith(".zip"):
            try:
                z, items = read_zip(data)
            except zipfile.BadZipFile:
                await status.edit_text("❌ زیپ خرابه یا باز نمی‌شه.")
                return
            except ValueError as e:
                await status.edit_text(f"❌ {e}")
                return
            if not items:
                await status.edit_text("❌ زیپ فایل قابل آپلودی نداشت.")
                return
            jobs = items
        else:
            jobs = [(name, None)]

        counts = {"added": 0, "updated": 0, "unchanged": 0, "failed": 0}
        lines = []
        last_edit = 0.0
        for n, (path, info) in enumerate(jobs, 1):
            content = z.read(info) if info else data
            full = f"{folder}/{path}" if folder else path
            res, e = await asyncio.to_thread(upload_file, repo, full, content)
            if res:
                counts[res] += 1
                icon = {"added": "🆕", "updated": "✏️", "unchanged": "➖"}[res]
                lines.append(f"{icon} {full}")
                if res != "unchanged" and len(jobs) > 1:
                    await asyncio.sleep(1)  # برای رعایت rate limit گیت‌هاب
            else:
                counts["failed"] += 1
                lines.append(f"❌ {full} — {e}")
            if len(jobs) > 1 and time.time() - last_edit > 2.5 and n < len(jobs):
                last_edit = time.time()
                try:
                    await status.edit_text(f"⏳ <code>{bar(n, len(jobs))}</code>  {n}/{len(jobs)}", parse_mode=ParseMode.HTML)
                    await msg.chat.send_action(ChatAction.UPLOAD_DOCUMENT)
                except Exception:
                    pass

        shown = lines[:30]
        if len(lines) > 30:
            shown.append(f"... و {len(lines) - 30} مورد دیگه")
        ok = counts["failed"] == 0
        summary = (
            f"{'✅' if ok else '⚠️'} <b>{esc(repo)}</b>\n"
            f"🆕 {counts['added']}  ✏️ {counts['updated']}  ➖ {counts['unchanged']}  ❌ {counts['failed']}\n"
            f"<blockquote expandable>{esc(chr(10).join(shown))}</blockquote>"
        )
        await _with_kb(
            kb_home,
            lambda m: status.edit_text(
                summary[:4000], parse_mode=ParseMode.HTML, reply_markup=m, link_preview_options=NO_PREVIEW
            ),
        )
        try:
            await msg.set_reaction("👍" if ok else "👎")
        except Exception:
            pass
    finally:
        context.user_data["busy"] = False


async def on_error(update, context: ContextTypes.DEFAULT_TYPE):
    log.error("handler error", exc_info=context.error)
    try:
        if isinstance(update, Update) and update.effective_chat:
            await context.bot.send_message(update.effective_chat.id, "⚠️ خطای غیرمنتظره. دوباره امتحان کن.")
    except Exception:
        pass


# ================================================================ web server / keep-alive
async def health(request):
    return web.json_response({"status": "ok", "uptime": int(time.time() - STATE["started"])})


async def keepalive():
    """هر چند دقیقه آدرس عمومی خودمون رو صدا می‌زنیم تا Render بعد از ۱۵ دقیقه بیکاری سرویس رو نخوابونه."""
    base = (os.environ.get("KEEPALIVE_URL") or PUBLIC_URL).rstrip("/")
    if not base:
        log.warning("RENDER_EXTERNAL_URL/KEEPALIVE_URL تنظیم نیست؛ پینگ غیرفعال.")
        return
    url = base + "/health"
    log.info("keep-alive every %ss -> %s", KEEPALIVE_SECONDS, url)
    await asyncio.sleep(60)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25)) as s:
        while True:
            try:
                async with s.get(url) as r:
                    STATE["ping_status"] = r.status
                    log.info("[keepalive] %s -> %s", url, r.status)
            except Exception as e:
                STATE["ping_status"] = type(e).__name__
                log.warning("[keepalive] خطا: %r", e)
            STATE["last_ping"] = time.time()
            await asyncio.sleep(KEEPALIVE_SECONDS)


async def amain():
    builder = (
        Application.builder()
        .token(TELEGRAM_TOKEN)
        .concurrent_updates(True)
        .read_timeout(60)
        .write_timeout(60)
        .connect_timeout(30)
    )
    if USE_WEBHOOK:
        builder = builder.updater(None)
    app = builder.build()

    app.add_handler(CommandHandler(["start", "menu"], cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.Document.ALL, on_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)

    web_app = web.Application()
    web_app.router.add_get("/", health)
    web_app.router.add_get("/health", health)

    async def webhook(request):
        if request.headers.get("X-Telegram-Bot-Api-Secret-Token") != SECRET:
            return web.Response(status=403)
        try:
            data = await request.json()
            await app.update_queue.put(Update.de_json(data, app.bot))
        except Exception:
            log.exception("bad webhook payload")
            return web.Response(status=400)
        return web.Response(text="ok")

    if USE_WEBHOOK:
        web_app.router.add_post(f"/tg/{SECRET}", webhook)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass

    runner = web.AppRunner(web_app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    log.info("web server on :%s | mode=%s", PORT, "webhook" if USE_WEBHOOK else "polling")

    async with app:
        try:
            await app.bot.set_my_commands(
                [
                    BotCommand("start", "منوی اصلی"),
                    BotCommand("status", "وضعیت بات"),
                    BotCommand("help", "راهنما"),
                    BotCommand("cancel", "لغو عملیات"),
                ]
            )
            await app.bot.set_my_short_description("مدیریت ریپوهای گیت‌هاب از داخل تلگرام")
        except Exception:
            log.warning("could not set bot profile", exc_info=True)

        await app.start()
        if USE_WEBHOOK:
            await app.bot.set_webhook(
                url=f"{PUBLIC_URL}/tg/{SECRET}",
                secret_token=SECRET,
                allowed_updates=Update.ALL_TYPES,
            )
        else:
            await app.bot.delete_webhook()
            await app.updater.start_polling(allowed_updates=Update.ALL_TYPES)

        ka = asyncio.create_task(keepalive())
        await stop.wait()
        ka.cancel()
        if not USE_WEBHOOK:
            await app.updater.stop()
        await app.stop()
    await runner.cleanup()


if __name__ == "__main__":
    try:
        asyncio.run(amain())
    except KeyboardInterrupt:
        pass
