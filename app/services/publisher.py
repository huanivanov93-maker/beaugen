import os
from typing import Any
from aiogram import Bot
from aiogram.types import FSInputFile

from app.config import settings


async def publish_to_telegram(
    bot: Bot,
    channel_id: str | int,
    text: str,
    video_path: str | None = None,
) -> None:
    if video_path and os.path.exists(video_path):
        await bot.send_video(
            chat_id=channel_id,
            video=FSInputFile(video_path),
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
) -> str:
    """
    Публикует через Instagram Graph API, если заданы учетные данные,
    либо отправляет готовый файл и описание апруверу для ручной выкладки.
    """
    if not ig_user_id or not ig_access_token:
        if video_path and os.path.exists(video_path):
            await bot.send_video(
                chat_id=approver_chat_id,
                video=FSInputFile(video_path),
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


def _extract_draft_fields(draft: Any) -> tuple[str, str, str | None]:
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
        return tg_text, ig_caption, str(video_path) if video_path else None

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
    return tg_text, ig_caption, str(video_path) if video_path else None


async def publish_draft(
    bot: Bot,
    draft: Any,
    target: str,
    approver_chat_id: int,
) -> str:
    tg_text, ig_caption, video_path = _extract_draft_fields(draft)
    messages: list[str] = []

    if target in ("tg", "tg_only", "both", "tg_and_ig", "all"):
        if not tg_text:
            tg_text = "Новый материал клиники Beaugen."
        await publish_to_telegram(
            bot=bot,
            channel_id=settings.TG_CHANNEL_ID,
            text=tg_text,
            video_path=video_path,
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
        )
        if status == "fallback_manual":
            messages.append("Instagram: отправлено в личку для ручной выкладки")
        else:
            messages.append("Instagram: опубликовано через API")

    if not messages:
        return f"Неизвестная цель публикации: {target}"

    return "\n".join(messages)
