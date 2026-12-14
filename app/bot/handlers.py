from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from app.config import settings
from app.services.publisher import publish_to_instagram_or_fallback, publish_to_telegram
from app.services.trend_watcher import (
    DRAFTS_STORE,
    create_content_package,
    send_draft_for_approval,
)

router = Router()


def _is_approver(user_id: int | None) -> bool:
    return user_id is not None and user_id == settings.APPROVER_CHAT_ID


@router.message(Command("start"))
async def cmd_start(message: Message):
    await message.answer(
        "Бот клиники Beaugen активен.\n"
        "• Отправьте текст или идею — соберу пост для Telegram и концепт Reels.\n"
        "• /digest — запустить воскресный разбор трендов прямо сейчас."
    )


@router.message(Command("digest"))
async def cmd_digest(message: Message):
    user_id = message.from_user.id if message.from_user else None
    if not _is_approver(user_id):
        await message.answer("Команда доступна только ответственному за утверждение.")
        return

    wait_msg = await message.answer("Формирую недельный разбор трендов и собираю Reels...")
    draft = await create_content_package(
        raw_input="Сформируй разбор трендов недели в косметологии для Beaugen и сценарий Reels.",
        source_type="weekly_trends",
    )
    await wait_msg.delete()
    await send_draft_for_approval(bot=message.bot, draft=draft)


@router.message(F.text & ~F.text.startswith("/"))
async def handle_team_note(message: Message):
    wait_msg = await message.answer("Принял заметку, готовлю пост для Telegram и Reels...")
    draft = await create_content_package(raw_input=message.text, source_type="team_note")
    await wait_msg.delete()
    await send_draft_for_approval(bot=message.bot, draft=draft)


@router.callback_query(F.data.startswith(("pub_all:", "pub_tg:", "regen:", "reject:")))
async def handle_approval_action(callback: CallbackQuery):
    user_id = callback.from_user.id if callback.from_user else None
    if not _is_approver(user_id):
        await callback.answer("Недостаточно прав для подтверждения.", show_alert=True)
        return

    action, draft_id = callback.data.split(":", 1)
    draft = DRAFTS_STORE.get(draft_id)
    if not draft:
        await callback.answer("Черновик не найден или устарел.", show_alert=True)
        return

    if action == "reject":
        DRAFTS_STORE.pop(draft_id, None)
        if callback.message:
            await callback.message.edit_text(f"Черновик #{draft_id} отклонен.")
        await callback.answer("Отклонено")
        return

    if action == "regen":
        await callback.answer("Переписываю черновик...")
        updated = await create_content_package(
            raw_input=f"{draft['raw_input']}\n\nУсиль хук, сделай подачу живее и четче.",
            source_type=draft["source_type"],
        )
        updated["draft_id"] = draft_id
        await send_draft_for_approval(bot=callback.message.bot, draft=updated)
        return

    await publish_to_telegram(
        bot=callback.message.bot,
        channel_id=settings.TG_CHANNEL_ID,
        text=draft["tg_post"],
        video_path=draft.get("video_path"),
    )

    if action == "pub_all":
        status_ig = await publish_to_instagram_or_fallback(
            bot=callback.message.bot,
            approver_chat_id=settings.APPROVER_CHAT_ID,
            ig_user_id=settings.IG_USER_ID,
            ig_access_token=settings.IG_ACCESS_TOKEN,
            caption=draft.get("reels", {}).get("caption_ig", draft["tg_post"]),
            video_path=draft.get("video_path"),
        )
        note = (
            "Опубликовано в ТГ + отправлено в IG."
            if status_ig == "published_api"
            else "Опубликовано в ТГ; материалы для IG отправлены в личку."
        )
    else:
        note = "Опубликовано только в Telegram."

    DRAFTS_STORE.pop(draft_id, None)
    if callback.message:
        await callback.message.edit_text(f"Черновик #{draft_id}: {note}")
    await callback.answer("Готово")
