import asyncio
import json
import os
import random
import re
import subprocess
from pathlib import Path

import edge_tts
import httpx
from playwright.async_api import async_playwright

BOT_TOKEN = os.environ["BOT_TOKEN"].strip()
SUPABASE_URL = os.environ["SUPABASE_URL"].strip().rstrip("/")
SUPABASE_KEY = os.environ["SUPABASE_KEY"].strip()
PROXY_API_KEY = os.environ["PROXY_API_KEY"].strip()
PROXY_BASE_URL = os.environ["PROXY_BASE_URL"].strip().rstrip("/")
DRAFT_ID = os.environ["DRAFT_ID"].strip()
CHAT_ID = os.environ["CHAT_ID"].strip()
PHOTO_COUNT = int(os.environ.get("PHOTO_COUNT", "4"))

# Каскад моделей через ProxyAPI: от дешёвых/быстрых к более сильным
MODEL_CASCADE = [
    "claude-sonnet-4-6",
    "claude-opus-4-6",
    "deepseek-chat",
]


async def fetch_draft() -> dict | None:
    headers = {"apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}"}
    async with httpx.AsyncClient(timeout=20.0) as client:
        r = await client.get(
            f"{SUPABASE_URL}/rest/v1/smm_drafts",
            params={"draft_id": f"eq.{DRAFT_ID}", "select": "*"},
            headers=headers,
        )
        r.raise_for_status()
        rows = r.json()
        return rows[0] if rows else None


async def fetch_photo_urls(limit: int) -> list[str]:
    headers = {"apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}"}
    async with httpx.AsyncClient(timeout=20.0) as client:
        r = await client.get(
            f"{SUPABASE_URL}/rest/v1/stock_media",
            params={
                "select": "public_url",
                "media_type": "eq.photo",
                "is_active": "eq.true",
                "public_url": "not.is.null",
            },
            headers=headers,
        )
        r.raise_for_status()
        rows = r.json()

    urls = [
        str(row["public_url"]).strip()
        for row in rows
        if isinstance(row, dict) and str(row.get("public_url") or "").startswith(("http://", "https://"))
    ]
    random.shuffle(urls)
    return urls[:limit]


async def synthesize_voice(scenes: list[dict], audio_path: str) -> float:
    text = " ".join(
        str(s.get("voiceover", "")).strip()
        for s in scenes
        if str(s.get("voiceover", "")).strip()
    )
    if not text:
        text = "Подробный разбор ухода за кожей от клиники Beaugen."

    # 1. Пробуем edge-tts (два голоса, по 2 попытки на случай временного 1006)
    tts_ok = False
    for voice in ("ru-RU-SvetlanaNeural", "ru-RU-DmitryNeural"):
        for attempt in range(2):
            try:
                communicate = edge_tts.Communicate(text, voice=voice, rate="+5%")
                with open(audio_path, "wb") as f:
                    async for chunk in communicate.stream():
                        if chunk["type"] == "audio":
                            f.write(chunk["data"])
                if os.path.exists(audio_path) and os.path.getsize(audio_path) > 1024:
                    print(f"Озвучка создана через edge-tts ({voice})")
                    tts_ok = True
                    break
            except Exception as exc:
                print(f"edge-tts ({voice}, попытка {attempt + 1}) не сработал: {exc}")
                await asyncio.sleep(1.5)
        if tts_ok:
            break

    # 2. Резервный вариант: gTTS (работает по HTTP, без WebSocket)
    if not tts_ok:
        from gtts import gTTS

        print("Переключаюсь на резервный gTTS...")
        gTTS(text=text, lang="ru").save(audio_path)

    # Узнаём точную длительность аудио через ffprobe
    res = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            audio_path,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return max(float(res.stdout.strip()), 6.0)


def _extract_html(raw: str) -> str:
    cleaned = raw.strip()
    match = re.search(r"```(?:html)?\s*(<!DOCTYPE html.*?</html>)\s*```", cleaned, re.DOTALL | re.IGNORECASE)
    if match:
        return match.group(1)
    if "<!DOCTYPE html" in cleaned or "<html" in cleaned:
        return cleaned
    return ""


async def generate_motion_html(scenes: list[dict], photo_urls: list[str], total_duration: float) -> str:
    system_prompt = (
        "Ты — топ моушн-дизайнер. Сгенерируй ОДИН самодостаточный HTML-файл (с встроенным CSS и JS) "
        "для вертикального Instagram Reels размером строго 1080x1920 px (overflow: hidden). "
        "Стиль: премиальная эстетическая клиника Beaugen (глубокий тёмный фон #110e10, акценты шампань #e6c79c, "
        "чистый белый текст, glassmorphism-карточки, плавные CSS @keyframes анимации, fade/slide/scale, "
        "крупная читаемая типографика, анимированный прогресс-бар снизу). "
        "Обязательно используй ВСЕ переданные URL фотографий (через <img> с object-fit: cover и мягким Ken Burns зумом). "
        "Сцены должны автоматически сменять друг друга по таймингам так, чтобы суммарно занять указанную длительность. "
        "Верни ТОЛЬКО готовый HTML-код без пояснений."
    )
    user_prompt = json.dumps(
        {
            "total_duration_sec": round(total_duration, 1),
            "photo_urls": photo_urls,
            "scenes": scenes,
        },
        ensure_ascii=False,
    )

    headers = {
        "Authorization": f"Bearer {PROXY_API_KEY}",
        "Content-Type": "application/json",
    }

    last_error = None
    async with httpx.AsyncClient(timeout=90.0) as client:
        for model in MODEL_CASCADE:
            try:
                resp = await client.post(
                    f"{PROXY_BASE_URL}/chat/completions",
                    headers=headers,
                    json={
                        "model": model,
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt},
                        ],
                        "temperature": 0.6,
                    },
                )
                resp.raise_for_status()
                content = resp.json()["choices"][0]["message"]["content"]
                html = _extract_html(content)
                if html and len(html) > 300:
                    print(f"HTML сгенерирован моделью: {model}")
                    return html
            except httpx.HTTPStatusError as exc:
                last_error = exc
                print(f"Модель {model} не сработала: {exc} | {exc.response.text}")
            except Exception as exc:
                last_error = exc
                print(f"Модель {model} не сработала: {exc}")

    raise RuntimeError(f"Ни одна модель из MODEL_CASCADE не вернула валидный HTML: {last_error}")


async def record_html_to_mp4(html_path: str, audio_path: str, output_mp4: str, duration_sec: float) -> None:
    video_dir = Path("/tmp/pw_video")
    video_dir.mkdir(parents=True, exist_ok=True)

    async with async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(
            viewport={"width": 1080, "height": 1920},
            record_video_dir=str(video_dir),
            record_video_size={"width": 1080, "height": 1920},
        )
        page = await context.new_page()
        await page.goto(f"file://{os.path.abspath(html_path)}", wait_until="networkidle")
        # Даём проиграться всей анимации
        await page.wait_for_timeout(int((duration_sec + 0.8) * 1000))
        webm_path = await page.video.path()
        await context.close()
        await browser.close()

    # Склеиваем WebM из Playwright и MP3 из edge-tts в финальный MP4 (H.264)
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-i", str(webm_path),
            "-i", audio_path,
            "-t", str(duration_sec),
            "-c:v", "libx264",
            "-preset", "fast",
            "-crf", "23",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            "-b:a", "128k",
            "-movflags", "+faststart",
            output_mp4,
        ],
        check=True,
    )


async def send_telegram_video(video_path: str, caption: str) -> None:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendVideo"
    async with httpx.AsyncClient(timeout=120.0) as client:
        with open(video_path, "rb") as f:
            r = await client.post(
                url,
                data={"chat_id": CHAT_ID, "caption": caption[:1024]},
                files={"video": ("reels.mp4", f, "video/mp4")},
            )
            r.raise_for_status()


async def send_telegram_message(text: str) -> None:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    async with httpx.AsyncClient(timeout=20.0) as client:
        await client.post(url, data={"chat_id": CHAT_ID, "text": text[:4000]})


async def main() -> None:
    draft = await fetch_draft()
    if not draft:
        await send_telegram_message(f"Черновик #{DRAFT_ID} не найден в smm_drafts.")
        return

    reels = draft.get("reels") if isinstance(draft.get("reels"), dict) else {}
    scenes = reels.get("scenes", [])
    if not scenes:
        await send_telegram_message(f"В черновике #{DRAFT_ID} нет сцен для Reels.")
        return

    photo_urls = await fetch_photo_urls(PHOTO_COUNT)
    audio_path = f"/tmp/reels_{DRAFT_ID}.mp3"
    html_path = f"/tmp/reels_{DRAFT_ID}.html"
    output_mp4 = f"/tmp/reels_{DRAFT_ID}.mp4"

    duration_sec = await synthesize_voice(scenes, audio_path)
    html = await generate_motion_html(scenes, photo_urls, duration_sec)
    Path(html_path).write_text(html, encoding="utf-8")

    await record_html_to_mp4(html_path, audio_path, output_mp4, duration_sec)
    await send_telegram_video(output_mp4, f"AI Reels для черновика #{DRAFT_ID} (фото: {len(photo_urls)})")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:
        asyncio.run(send_telegram_message(f"Ошибка сборки AI Reels #{DRAFT_ID}: {exc}"))
        raise
