import logging
from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, Message

from app.config import settings
from app.services.publisher import publish_draft
from app.services.trend_watcher import (
    DRAFTS_STORE,
    build_draft_from_note,
    run_weekly_trend_digest,
    send_draft_for_approval,
)

router = Router()
logger = logging.getLogger(__name__)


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
    draft = await run_weekly_trend_digest(bot=message.bot, notify_approvers=False)
    if draft:
        await send_draft_for_approval(bot=message.bot, draft=draft)


@router.callback_query(F.data.startswith("pub:"))
async def cb_publish_draft(callback: CallbackQuery) -> None:
    user_id = callback.from_user.id if callback.from_user else None
    if not _is_approver(user_id):
        await callback.answer("Нет прав для публикации", show_alert=True)
        return

    if not callback.data:
        await callback.answer("Некорректные данные кнопки", show_alert=True)
        return

    parts = callback.data.split(":")
    if len(parts) != 3:
        await callback.answer("Некорректный формат действия", show_alert=True)
        return

    _, target, draft_id = parts
    draft = DRAFTS_STORE.get(draft_id)
    if not draft:
        await callback.answer("Черновик не найден или устарел", show_alert=True)
        return

    await callback.answer("Публикую...")
    result_text = await publish_draft(
        bot=callback.bot,
        draft=draft,
        target=target,
        approver_chat_id=callback.message.chat.id if callback.message else user_id,
    )
    if callback.message:
        await callback.message.answer(result_text)


@router.message(F.text)
async def handle_team_note(message: Message) -> None:
    user_id = message.from_user.id if message.from_user else None
    if not _is_approver(user_id):
        return

    note_text = (message.text or "").strip()
    if not note_text or note_text.startswith("/"):
        return

    await message.answer("Принял заметку, готовлю пост для Telegram и Reels...")
    draft = await build_draft_from_note(note_text)
    await send_draft_for_approval(bot=message.bot, draft=draft)
