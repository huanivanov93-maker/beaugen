import logging
import os
import random
import httpx
from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, FSInputFile, Message

from app.config import settings
from app.services.draft_store import cleanup_render_files, delete_draft, get_draft
from app.services.publisher import publish_draft
from app.services.trend_watcher import (
    create_content_package,
    run_weekly_trend_digest,
    send_draft_for_approval,
)
from app.services.video_builder import build_reels_video

router = Router()
logger = logging.getLogger(__name__)


async def _fetch_stock_photo_urls(limit: int = 4) -> list[str]:
    base_url = str(getattr(settings, "SUPABASE_URL", "") or "").strip().rstrip("/")
    api_key = str(getattr(settings, "SUPABASE_KEY", "") or "").strip()
    if not base_url or not api_key:
        return []

    url = f"{base_url}/rest/v1/stock_media"
    params = {
        "select": "public_url",
        "media_type": "eq.photo",
        "is_active": "eq.true",
        "public_url": "not.is.null",
    }
    headers = {
        "apikey": api_key,
        "Authorization": f"Bearer {api_key}",
    }

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(url, params=params, headers=headers)
            resp.raise_for_status()
            rows = resp.json()

        urls = [
            str(r["public_url"]).strip()
            for r in rows
            if isinstance(r, dict) and str(r.get("public_url") or "").startswith(("http://", "https://"))
        ]
        if not urls:
            return []
        random.shuffle(urls)
        return urls[:limit]
    except Exception as exc:
        logger.warning("Не удалось получить фото из stock_media: %s", exc)
        return []


def _is_approver(user_id: int | None) -> bool:
    return user_id is not None and user_id in settings.approver_ids


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    user_id = message.from_user.id if message.from_user else None
    if not _is_approver(user_id):
        return
    await message.answer(
        "Бот клиники Beaugen активен. Пришли заметку от врача/команды или используй /digest."
    )


@router.message(Command("digest"))
async def cmd_digest(message: Message) -> None:
    user_id = message.from_user.id if message.from_user else None
    if not _is_approver(user_id):
        logger.warning("Unauthorized /digest attempt from user_id=%s", user_id)
        return
    await message.answer("Формирую недельный разбор трендов и черновик для Beaugen...")
    await run_weekly_trend_digest(bot=message.bot)


@router.callback_query(F.data.startswith(("pub_tg:", "make_reels:", "regen:", "reject:")))
async def cb_draft_actions(callback: CallbackQuery) -> None:
    user_id = callback.from_user.id if callback.from_user else None
    if not _is_approver(user_id):
        await callback.answer("Нет прав для этого действия", show_alert=True)
        return

    if not callback.data or ":" not in callback.data:
        await callback.answer("Некорректные данные кнопки", show_alert=True)
        return

    action, draft_id = callback.data.split(":", 1)
    draft = await get_draft(draft_id)
    if not draft:
        await callback.answer("Черновик не найден или устарел", show_alert=True)
        return

    if action == "reject":
        await delete_draft(draft_id)
        await callback.answer("Черновик отклонен")
        if callback.message:
            await callback.message.answer(f"Черновик #{draft_id} отклонен и удален.")
        return

    if action == "regen":
        await callback.answer("Перегенерирую черновик...")
        if callback.message:
            await callback.message.answer(f"Пересобираю черновик #{draft_id}...")
        new_draft = await create_content_package(
            raw_input=draft.get("raw_input", ""),
            source_type=draft.get("source_type", "team_note"),
        )
        await send_draft_for_approval(bot=callback.bot, draft=new_draft)
        return

    if action == "make_reels":
        gh_token = str(getattr(settings, "GITHUB_TOKEN", "") or "").strip()
        if not gh_token:
            await callback.answer("Не задан GITHUB_TOKEN на Render", show_alert=True)
            return

        chat_id = callback.message.chat.id if callback.message else user_id
        gh_url = "https://api.github.com/repos/huanivanov93-maker/beaugen/actions/workflows/build_reels.yml/dispatches"
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                r = await client.post(
                    gh_url,
                    headers={
                        "Accept": "application/vnd.github+json",
                        "Authorization": f"Bearer {gh_token}",
                    },
                    json={
                        "ref": "main",
                        "inputs": {
                            "draft_id": str(draft_id),
                            "chat_id": str(chat_id),
                            "photo_count": "4",
                        },
                    },
                )
                r.raise_for_status()
            await callback.answer("Задача отправлена в GitHub Actions!")
            if callback.message:
                await callback.message.answer(
                    f"Сборка AI Reels для черновика #{draft_id} запущена в GitHub Actions. "
                    "Видео придёт сюда примерно через 1–2 минуты."
                )
        except Exception as exc:
            logger.warning("GitHub Actions dispatch failed for %s: %s", draft_id, exc)
            await callback.answer("Ошибка запуска сборки", show_alert=True)
            if callback.message:
                await callback.message.answer(f"Не удалось запустить GitHub Actions: {exc}")
        return

    # pub_tg
    await callback.answer("Публикую в Telegram...")
    try:
        result_text = await publish_draft(
            bot=callback.bot,
            draft=draft,
            target="tg",
            approver_chat_id=callback.message.chat.id if callback.message else user_id,
        )
        if callback.message:
            await callback.message.answer(result_text)
    except Exception as exc:
        logger.warning("Publish failed for %s: %s", draft_id, exc)
        if callback.message:
            await callback.message.answer(f"Ошибка публикации: {exc}")


@router.message(F.text)
async def handle_team_note(message: Message) -> None:
    user_id = message.from_user.id if message.from_user else None
    if not _is_approver(user_id):
        return

    note_text = (message.text or "").strip()
    if not note_text or note_text.startswith("/"):
        return

    await message.answer("Принял заметку от врача. Готовлю пост для Telegram (Reels — отдельной кнопкой)...")
    draft = await create_content_package(raw_input=note_text, source_type="team_note")
    await send_draft_for_approval(bot=message.bot, draft=draft)
