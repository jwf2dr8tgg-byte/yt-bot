"""
Simple Telegram bot for downloading YouTube videos.

Local run:
1. Install Python packages:
   pip3 install -r requirements.txt
2. Export your bot token:
   export TELEGRAM_BOT_TOKEN="YOUR_BOT_TOKEN"
3. Optional: change Telegram upload pre-check limit (default: 50 MB):
   export TELEGRAM_MAX_UPLOAD_MB=50
4. Run:
   python3 yt_bot.py
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path

from telegram import Update
from telegram.constants import ChatAction
from telegram.error import TelegramError
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from yt_dlp import DownloadError, YoutubeDL

START_MESSAGE = (
    "👋 أهلاً وسهلاً!\n"
    "📎 أرسل رابط فيديو من يوتيوب\n"
    "🎬 وسأقوم بتحميله لك بأفضل جودة مباشرة"
)
HELP_MESSAGE = "أرسل رابط فيديو صحيح من يوتيوب مثل: https://www.youtube.com/watch?v=..."
DOWNLOADING_MESSAGE = "جارٍ تحميل الفيديو، انتظر قليلاً..."
DOWNLOAD_FAILED_MESSAGE = "تعذر تحميل الفيديو حالياً. تأكد من الرابط وحاول مرة أخرى."
SEND_FAILED_MESSAGE = "تم تحميل الفيديو، لكن تعذر إرساله عبر تيليجرام."
NON_TEXT_MESSAGE = "أرسل رابط فيديو من يوتيوب فقط وسأقوم بتحميله لك."
YOUTUBE_RESTRICTED_MESSAGE = (
    "تعذر تحميل هذا الفيديو من يوتيوب حالياً.\n"
    "بعض المقاطع تحتاج تحققاً إضافياً من يوتيوب أو إعدادات cookies/PO Token."
)

YOUTUBE_URL_RE = re.compile(
    r"(?P<url>(?:https?://)?(?:www\.)?(?:youtube\.com|youtu\.be)/\S+)",
    re.IGNORECASE,
)
VIDEO_EXTENSIONS = {".mp4", ".mkv", ".webm", ".mov"}
TELEGRAM_MAX_UPLOAD_MB = int(os.getenv("TELEGRAM_MAX_UPLOAD_MB", "50"))
TELEGRAM_MAX_UPLOAD_BYTES = TELEGRAM_MAX_UPLOAD_MB * 1024 * 1024

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
LOGGER = logging.getLogger(__name__)


class FileTooLargeError(Exception):
    """Raised when the downloaded file is larger than the configured Telegram limit."""


def extract_youtube_url(text: str | None) -> str | None:
    if not text:
        return None

    match = YOUTUBE_URL_RE.search(text)
    if not match:
        return None

    url = match.group("url").strip("()[]{}<>.,!?\"'")
    if not url.startswith(("http://", "https://")):
        url = f"https://{url}"
    return url


def build_ydl_options(download_dir: Path) -> dict:
    ffmpeg_installed = shutil.which("ffmpeg") is not None
    format_selector = (
        "bestvideo[ext=mp4]+bestaudio[ext=m4a]/"
        "bestvideo+bestaudio/"
        "best[ext=mp4]/best"
        if ffmpeg_installed
        else "best[ext=mp4]/best"
    )

    options = {
        "format": format_selector,
        "merge_output_format": "mp4",
        "extractor_args": {"youtube": {"player_client": ["android"]}},
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "retries": 3,
        "outtmpl": str(download_dir / "%(title).200B [%(id)s].%(ext)s"),
    }

    if not ffmpeg_installed:
        options.pop("merge_output_format")

    cookies_file = os.getenv("YOUTUBE_COOKIES_FILE")
    if cookies_file and Path(cookies_file).is_file():
        options["cookiefile"] = cookies_file

    return options


def find_downloaded_video(download_dir: Path) -> Path:
    candidates = [
        path
        for path in download_dir.iterdir()
        if path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS
    ]
    if not candidates:
        raise FileNotFoundError("No video file was produced by yt-dlp.")
    return max(candidates, key=lambda path: path.stat().st_mtime)


def download_video(url: str) -> tuple[Path, Path]:
    download_dir = Path(tempfile.mkdtemp(prefix="ytbot_"))

    try:
        with YoutubeDL(build_ydl_options(download_dir)) as ydl:
            ydl.extract_info(url, download=True)

        video_path = find_downloaded_video(download_dir)
        file_size = video_path.stat().st_size

        if file_size > TELEGRAM_MAX_UPLOAD_BYTES:
            size_mb = file_size / (1024 * 1024)
            raise FileTooLargeError(
                f"حجم الملف {size_mb:.1f} MB أكبر من الحد المضبوط للبوت "
                f"({TELEGRAM_MAX_UPLOAD_MB} MB)."
            )

        return download_dir, video_path
    except Exception:
        shutil.rmtree(download_dir, ignore_errors=True)
        raise


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message:
        await update.message.reply_text(START_MESSAGE)


async def handle_text_message(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.message
    if not message:
        return

    url = extract_youtube_url(message.text)
    if not url:
        await message.reply_text(HELP_MESSAGE)
        return

    await context.bot.send_chat_action(
        chat_id=update.effective_chat.id,
        action=ChatAction.TYPING,
    )
    await message.reply_text(DOWNLOADING_MESSAGE)

    download_dir: Path | None = None
    video_path: Path | None = None

    try:
        download_dir, video_path = await asyncio.to_thread(download_video, url)

        await context.bot.send_chat_action(
            chat_id=update.effective_chat.id,
            action=ChatAction.UPLOAD_VIDEO,
        )
        with video_path.open("rb") as video_file:
            await message.reply_video(
                video=video_file,
                supports_streaming=True,
            )
    except FileTooLargeError as error:
        await message.reply_text(str(error))
    except DownloadError as error:
        LOGGER.exception("yt-dlp failed to download: %s", url)
        error_text = str(error)
        if "HTTP Error 403" in error_text or "Sign in to confirm you" in error_text:
            await message.reply_text(
                f"{YOUTUBE_RESTRICTED_MESSAGE}\n"
                "جرّب رابطاً آخر أو شغّل البوت مع كوكيز يوتيوب صالحة إذا كان الفيديو مقيّداً."
            )
        else:
            await message.reply_text(DOWNLOAD_FAILED_MESSAGE)
    except TelegramError:
        LOGGER.exception("Telegram failed to send the video: %s", url)
        await message.reply_text(
            f"{SEND_FAILED_MESSAGE}\n"
            "غالباً لأن الملف كبير جداً على تيليجرام أو لأن صيغة الملف غير مدعومة."
        )
    except Exception:
        LOGGER.exception("Unexpected error while handling URL: %s", url)
        await message.reply_text(DOWNLOAD_FAILED_MESSAGE)
    finally:
        if download_dir:
            shutil.rmtree(download_dir, ignore_errors=True)


async def handle_non_text_message(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if update.message:
        await update.message.reply_text(NON_TEXT_MESSAGE)


def main() -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError(
            "Missing TELEGRAM_BOT_TOKEN environment variable.\n"
            'Example:\nexport TELEGRAM_BOT_TOKEN="123456:ABCDEF"'
        )

    youtube_cookies = os.getenv("YOUTUBE_COOKIES", "").strip()
    if youtube_cookies:
        cookies_path = "/tmp/youtube_cookies.txt"
        try:
            with open(cookies_path, "w", encoding="utf-8") as cookies_file:
                cookies_file.write(youtube_cookies)
            os.environ["YOUTUBE_COOKIES_FILE"] = cookies_path
            LOGGER.info("YouTube cookies written to %s", cookies_path)
        except OSError:
            LOGGER.exception("Failed to write YouTube cookies file — cookies will not be used")

    application = (
        ApplicationBuilder()
        .token(token)
        .concurrent_updates(4)
        .build()
    )

    application.add_handler(CommandHandler("start", start))
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_message)
    )
    application.add_handler(
        MessageHandler(filters.ALL & ~filters.TEXT & ~filters.COMMAND, handle_non_text_message)
    )

    LOGGER.info("Bot is running...")
    application.run_polling()


if __name__ == "__main__":
    main()
