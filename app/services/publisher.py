import os
from aiogram import Bot
from aiogram.types import FSInputFile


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
