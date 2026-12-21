# github_uploader_bot.py
import os
import logging
from pathlib import Path

from telegram import Update
from telegram.ext import (
    ApplicationBuilder, CommandHandler, MessageHandler,
    ContextTypes, filters
)
from github import Github, GithubException

# ---------- تنظیمات ----------
TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]
GITHUB_TOKEN = os.environ["GITHUB_TOKEN"]
REPO_FULL_NAME = os.environ["REPO_FULL_NAME"]   # مثلاً: username/my-project
BRANCH = os.environ.get("BRANCH", "main")
UPLOAD_DIR = Path("./uploads")
UPLOAD_DIR.mkdir(exist_ok=True)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

github = Github(GITHUB_TOKEN)
repo = github.get_repo(REPO_FULL_NAME)


def get_branch_sha(branch: str) -> str:
    ref = repo.get_git_ref(f"heads/{branch}")
    return ref.object.sha


def commit_files(files: list[tuple[Path, str]], message: str, author: str):
    """files: [(local_path, path_in_repo)]"""
    base = repo.get_git_commit(BRANCH)
    tree = repo.create_git_tree(
        base.tree, {p: open(lp, "rb") for lp, p in files}
    )
    parent = repo.get_git_commit(BRANCH)
    commit = repo.create_git_commit(
        message=message, tree=tree, parents=[parent]
    )
    repo.update_git_ref(f"heads/{BRANCH}", commit.sha)
    return commit


async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "سلام ✨ من فایل‌هات رو به گیت‌هاب می‌فرستم.\n"
        f"مخزن: `{REPO_FULL_NAME}` — شاخه: `{BRANCH}`\n"
        "فایل رو بفرست، یا با /commit <پیام> یک commit سفارشی بساز."
    )


async def handle_file(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    doc = msg.document

    if doc is None:
        await msg.reply_text("لطفاً یک فایل بفرست 🌸")
        return

    local = UPLOAD_DIR / doc.file_name
    await doc.download_to_drive(custom_path=local)

    try:
        repo_path = doc.file_name
        try:
            existing = repo.get_contents(repo_path, ref=BRANCH)
            action = "آپدیت شد ✅"
        except GithubException:
            existing = None
            action = "فایل جدید اضافه شد ✨"

        if existing is not None:
            repo.delete_file(existing.path, existing.sha, BRANCH, message="temp")

        commit = commit_files(
            [(local, repo_path)],
            message=f"Update {repo_path} via Telegram bot",
            author=update.effective_user.username or "telegram-bot",
        )

        await msg.reply_text(
            f"{action}\n\n"
            f"📄 `{repo_path}`\n"
            f"🔗 https://github.com/{REPO_FULL_NAME}/blob/{BRANCH}/{repo_path}\n"
            f"🔑 commit: `{commit.sha[:7]}`"
        )
    except Exception as e:
        logger.exception(e)
        await msg.reply_text(f"خطا در کامیت: {e}")


async def commit_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """commit آخرین فایل‌های ارسالی با پیام دلخواه"""
    msg = update.message
    message = " ".join(ctx.args) or "Update files via Telegram bot"
    files = sorted(UPLOAD_DIR.glob("*"))
    if not files:
        await msg.reply_text("هنوز فایلی نفرستی 🌙")
        return
    pairs = [(f, f.name) for f in files if f.is_file()]
    try:
        commit = commit_files(pairs, message, "telegram-bot")
        await msg.reply_text(
            f"✅ کامیت شد: `{commit.sha[:7]}`\n"
            f"پیام: {message}\n"
            f"تعداد فایل: {len(pairs)}"
        )
    except Exception as e:
        logger.exception(e)
        await msg.reply_text(f"خطا: {e}")


def main():
    app = ApplicationBuilder().token(TELEGRAM_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("commit", commit_cmd))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_file))
    app.run_polling()


if __name__ == "__main__":
    main()
