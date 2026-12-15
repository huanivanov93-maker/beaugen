import json
import logging
import os
import uuid
from aiogram import Bot
from aiogram.types import FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup

from app.config import settings
from app.services.draft_store import cleanup_render_files, save_draft
from app.services.llm_router import TaskComplexity, generate_with_routing
from app.services.prompts import BEAUGEN_CONTEXT, REELS_JSON_PROMPT
from app.services.video_builder import build_reels_video

logger = logging.getLogger(__name__)


def _safe_parse_reels_json(raw: str) -> dict:
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].startswith("```"):
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()

    try:
        data = json.loads(cleaned)
        if isinstance(data, dict):
            return data
    except json.JSONDecodeError:
        pass

    return {
        "hook_title": "Уход за кожей от Beaugen",
        "caption_ig": "Подробный разбор и запись на консультацию — в нашем Telegram-канале Beaugen.",
        "scenes": [
            {
                "duration_sec": 5,
                "voiceover": cleaned[:300] or "Разбираем актуальные тренды ухода за кожей.",
                "subtitle": "Тренд недели в Beaugen",
            }
        ],
    }


async def create_content_package(raw_input: str, source_type: str = "team_note") -> dict:
    text_complexity = (
        TaskComplexity.MEDICAL_TREND if source_type == "weekly_trends" else TaskComplexity.SIMPLE_TEXT
    )

    tg_post = await generate_with_routing(
        complexity=text_complexity,
        system_prompt=(
            BEAUGEN_CONTEXT
            + "\nНапиши пост для Telegram-канала Beaugen (700–1300 знаков). "
            "Дай заголовок, структурированную пользу, мягкий призыв подписаться на канал и короткую оговорку "
            "о необходимости консультации специалиста. Без таблиц и без постановки диагнозов."
        ),
        user_prompt=f"Тип источника: {source_type}\nМатериал:\n{raw_input}",
        temperature=0.65,
    )

    reels_raw = await generate_with_routing(
        complexity=TaskComplexity.VIRAL_VIDEO,
        system_prompt=REELS_JSON_PROMPT,
        user_prompt=f"Сформируй концепт Reels по материалу:\n{raw_input}",
        temperature=0.75,
        json_mode=True,
    )

    reels_data = _safe_parse_reels_json(reels_raw)
    draft_id = str(uuid.uuid4())[:8]

    return {
        "draft_id": draft_id,
        "source_type": source_type,
        "raw_input": raw_input,
        "tg_post": tg_post,
        "reels": reels_data,
        "video_path": None,
    }


def approval_keyboard(draft_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Опубликовать ТГ + ИГ", callback_data=f"pub_all:{draft_id}"),
                InlineKeyboardButton(text="Только в ТГ", callback_data=f"pub_tg:{draft_id}"),
            ],
            [
                InlineKeyboardButton(text="Переписать", callback_data=f"regen:{draft_id}"),
                InlineKeyboardButton(text="Отклонить", callback_data=f"reject:{draft_id}"),
            ],
        ]
    )


async def send_draft_for_approval(
    bot: Bot,
    draft: dict,
    video_clips: list[str] | None = None,
) -> None:
    draft_id = draft["draft_id"]
    reels = draft.get("reels", {})
    scenes = reels.get("scenes", [])
    out_video = f"/tmp/renders/reels_{draft_id}.mp4"

    # Сначала сохраняем черновик и отправляем текст — чтобы утверждение пришло даже если видео упадёт
    await save_draft(draft)

    hook_title = reels.get("hook_title", "-")
    caption_ig = reels.get("caption_ig", "-")
    summary_text = (
        f"Черновик #{draft_id} ({draft['source_type']})\n\n"
        f"Пост для Telegram:\n{draft['tg_post']}\n\n"
        f"Обложка Reels: {hook_title}\n"
        f"Описание для Instagram:\n{caption_ig}"
    )

    for approver_id in settings.approver_ids:
        try:
            await bot.send_message(
                chat_id=approver_id,
                text=summary_text[:4000],
                reply_markup=approval_keyboard(draft_id),
            )
        except Exception as exc:
            logger.warning("Failed to send text draft %s to approver %s: %s", draft_id, approver_id, exc)

    # Видео — best-effort, не блокирует основной ответ
    video_sent = False
    try:
        await build_reels_video(
            scenes=scenes,
            video_clips=video_clips or [],
            output_path=out_video,
        )
        draft["video_path"] = out_video
        await save_draft(draft)  # обновляем с video_path

        if os.path.exists(out_video):
            for approver_id in settings.approver_ids:
                try:
                    await bot.send_video(
                        chat_id=approver_id,
                        video=FSInputFile(out_video),
                        caption=f"Собранный Reels #{draft_id}",
                    )
                    video_sent = True
                except Exception as exc:
                    logger.warning("Failed to send video %s to approver %s: %s", draft_id, approver_id, exc)
    except Exception as exc:
        logger.warning("Video build failed for draft %s: %s", draft_id, exc)
        # Текст уже отправлен, видео просто не придёт
    finally:
        cleanup_render_files(out_video)

    if not video_sent:
        logger.info("Draft %s text sent, video skipped/failed", draft_id)


async def run_weekly_trend_digest(bot: Bot) -> None:
    prompt = (
        "Воскресный разбор трендов косметологии и ухода за кожей за неделю. "
        "Выбери актуальный тренд или частый миф и свяжи его с услугами клиники Beaugen (beaugen.ru) "
        "для роста подписчиков в Telegram-канале."
    )
    draft = await create_content_package(raw_input=prompt, source_type="weekly_trends")
    await send_draft_for_approval(bot=bot, draft=draft)
