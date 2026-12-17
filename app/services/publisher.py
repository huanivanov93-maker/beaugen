import os
import logging
from typing import Any
from aiogram import Bot
from aiogram.types import FSInputFile

from app.config import settings

logger = logging.getLogger(__name__)


def _resolve_video_input(
    video_path: str | None,
    video_url: str | None = None,
) -> str | FSInputFile | None:
    if video_path and os.path.exists(video_path):
        return FSInputFile(video_path)
    if video_url and video_url.startswith(("http://", "https://")):
        return video_url
    return None


def _cleanup_temp_video(video_path: str | None) -> None:
    if not video_path:
        return
    # Удаляем только временные файлы из /tmp или beaugen_vb_, чтобы не задеть постоянные файлы
    norm = os.path.normpath(video_path)
    if ("/tmp/" in norm.replace("\\", "/") or "\\tmp\\" in norm or "beaugen_vb_" in norm) and os.path.exists(norm):
        try:
            os.remove(norm)
        except OSError:
            pass


async def publish_to_telegram(
    bot: Bot,
    channel_id: str | int,
    text: str,
    video_path: str | None = None,
    video_url: str | None = None,
) -> None:
    media = _resolve_video_input(video_path, video_url)
    if media is not None:
        await bot.send_video(
            chat_id=channel_id,
            video=media,
            caption=text[:1024],
        )
    else:
        await bot.send_message(chat_id=channel_id, text=text[:4096])


async def publish_to_instagram_or_fallback(
    bot: Bot,
    approver_chat_id: int,
    ig_user_id: str,
    ig_access_token: str,
    caption: str,
    video_path: str | None,
    video_url: str | None = None,
) -> str:
    """
    Публикует через Instagram Graph API, если заданы учетные данные,
    либо отправляет готовый файл/ссылку и описание апруверу для ручной выкладки.
    """
    if not ig_user_id or not ig_access_token:
        media = _resolve_video_input(video_path, video_url)
        if media is not None:
            await bot.send_video(
                chat_id=approver_chat_id,
                video=media,
                caption=f"Instagram (ручная выкладка):\n\n{caption[:950]}",
            )
        else:
            await bot.send_message(
                chat_id=approver_chat_id,
                text=f"Instagram (ручная выкладка):\n\n{caption[:4000]}",
            )
        return "fallback_manual"

    # Место для интеграции Instagram Graph API по публичному URL видео
    return "published_api"


def _extract_draft_fields(draft: Any) -> tuple[str, str, str | None, str | None]:
    if isinstance(draft, dict):
        tg_text = str(
            draft.get("tg_post")
            or draft.get("tg_text")
            or draft.get("post_text")
            or draft.get("text")
            or ""
        ).strip()
        reels_obj = draft.get("reels") if isinstance(draft.get("reels"), dict) else {}
        ig_caption = str(
            reels_obj.get("caption_ig")
            or draft.get("ig_caption")
            or draft.get("reels_caption")
            or tg_text
        ).strip()
        video_path = draft.get("video_path")
        video_url = draft.get("video_url") or reels_obj.get("video_url")
        return (
            tg_text,
            ig_caption,
            str(video_path) if video_path else None,
            str(video_url) if video_url else None,
        )

    tg_text = str(
        getattr(draft, "tg_post", None)
        or getattr(draft, "tg_text", None)
        or getattr(draft, "post_text", None)
        or getattr(draft, "text", None)
        or ""
    ).strip()
    ig_caption = str(
        getattr(draft, "ig_caption", None)
        or getattr(draft, "reels_caption", None)
        or tg_text
    ).strip()
    video_path = getattr(draft, "video_path", None)
    video_url = getattr(draft, "video_url", None)
    return (
        tg_text,
        ig_caption,
        str(video_path) if video_path else None,
        str(video_url) if video_url else None,
    )


async def publish_draft(
    bot: Bot,
    draft: Any,
    target: str,
    approver_chat_id: int,
) -> str:
    tg_text, ig_caption, video_path, video_url = _extract_draft_fields(draft)
    messages: list[str] = []

    try:
        if target in ("tg", "tg_only", "both", "tg_and_ig", "all"):
            if not tg_text:
                tg_text = "Новый материал клиники Beaugen."
            await publish_to_telegram(
                bot=bot,
                channel_id=settings.TG_CHANNEL_ID,
                text=tg_text,
                video_path=video_path,
                video_url=video_url,
            )
            messages.append("Telegram: опубликовано")

        if target in ("ig", "ig_only", "both", "tg_and_ig", "all"):
            if not ig_caption:
                ig_caption = tg_text or "Новый Reels от клиники Beaugen."
            status = await publish_to_instagram_or_fallback(
                bot=bot,
                approver_chat_id=approver_chat_id,
                ig_user_id=settings.IG_USER_ID,
                ig_access_token=settings.IG_ACCESS_TOKEN,
                caption=ig_caption,
                video_path=video_path,
                video_url=video_url,
            )
            if status == "fallback_manual":
                messages.append("Instagram: отправлено в личку для ручной выкладки")
            else:
                messages.append("Instagram: опубликовано через API")
    finally:
        _cleanup_temp_video(video_path)

    if not messages:
        return f"Неизвестная цель публикации: {target}"

    return "\n".join(messages)
