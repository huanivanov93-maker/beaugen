import logging
from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, Message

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
        await callback.answer("Собираю Reels...")
        if callback.message:
            await callback.message.answer(
                f"Собираю Reels для черновика #{draft_id}...\n"
                "(Пока без стоковых фото — будет простой фон. "
                "Когда загрузишь фото в Supabase Storage — подключу их.)"
            )

        reels = draft.get("reels") if isinstance(draft.get("reels"), dict) else {}
        scenes = reels.get("scenes", [])
        temp_video = f"/tmp/renders/reels_{draft_id}_reels.mp4"
        try:
            if scenes:
                # TODO: подтягивать стоковые фото из Supabase Storage как video_clips
                await build_reels_video(scenes=scenes, video_clips=[], output_path=temp_video)
                if callback.message and callback.bot:
                    from aiogram.types import FSInputFile
                    import os
                    if os.path.exists(temp_video):
                        await callback.bot.send_video(
                            chat_id=callback.message.chat.id,
                            video=FSInputFile(temp_video),
                            caption=f"Reels для черновика #{draft_id}",
                        )
            else:
                if callback.message:
                    await callback.message.answer("Нет сцен для Reels.")
        except Exception as exc:
            logger.warning("Reels build failed for %s: %s", draft_id, exc)
            if callback.message:
                await callback.message.answer(f"Не удалось собрать Reels: {exc}")
        finally:
            cleanup_render_files(temp_video)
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
