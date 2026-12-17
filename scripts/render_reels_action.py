import asyncio
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

import edge_tts
import httpx
from playwright.async_api import async_playwright

SUPABASE_URL = os.environ["SUPABASE_URL"].strip().rstrip("/")
SUPABASE_KEY = os.environ["SUPABASE_KEY"].strip()
PROXY_API_KEY = os.environ["PROXY_API_KEY"].strip()
PROXY_BASE_URL = os.environ.get("PROXY_BASE_URL", "https://api.proxyapi.ru/v1").strip().rstrip("/")

BOT_TOKEN = os.environ["BOT_TOKEN"].strip()
DRAFT_ID = os.environ["DRAFT_ID"].strip()
CHAT_ID = os.environ["CHAT_ID"].strip()
PHOTO_LIMIT = max(int(os.environ.get("PHOTO_COUNT", "40")), 12)

WIDTH = 1080
HEIGHT = 1920
FPS = 24

# Сначала более бюджетные и быстрые модели, затем тяжёлые как fallback
MODEL_CASCADE = [
    "deepseek-chat",
    "google/gemini-3.5-flash-lite",
    "claude-sonnet-4-6",
    "claude-opus-4-6",
]


def _log_step(step: str, t0: float) -> None:
    print(f"[+{time.perf_counter() - t0:.1f}s] {step}", flush=True)


def _sb_headers() -> dict[str, str]:
    return {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json",
    }


async def fetch_draft(draft_id: str) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=20.0) as client:
        r = await client.get(
            f"{SUPABASE_URL}/rest/v1/smm_drafts",
            params={"draft_id": f"eq.{draft_id}", "select": "*"},
            headers=_sb_headers(),
        )
        r.raise_for_status()
        rows = r.json()
    if not rows:
        raise RuntimeError(f"Черновик {draft_id} не найден в smm_drafts")
    return rows[0]


async def fetch_photo_catalog(limit: int = 40) -> list[dict[str, Any]]:
    async with httpx.AsyncClient(timeout=20.0) as client:
        r = await client.get(
            f"{SUPABASE_URL}/rest/v1/stock_media",
            params={
                "select": "id,public_url,tags,file_name",
                "media_type": "eq.photo",
                "is_active": "eq.true",
                "public_url": "not.is.null",
                "limit": str(limit),
            },
            headers=_sb_headers(),
        )
        r.raise_for_status()
        rows = r.json()

    catalog: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        url = str(row.get("public_url") or "").strip()
        if not url.startswith(("http://", "https://")):
            continue
        raw_tags = row.get("tags")
        if isinstance(raw_tags, list):
            tags = [str(t).strip() for t in raw_tags if str(t).strip()]
        elif isinstance(raw_tags, str):
            tags = [t.strip() for t in raw_tags.split(",") if t.strip()]
        else:
            tags = []
        catalog.append(
            {
                "id": row.get("id"),
                "url": url,
                "tags": tags,
            }
        )
    return catalog


def _extract_scenes(draft: dict[str, Any]) -> list[dict[str, Any]]:
    reels = draft.get("reels")
    if isinstance(reels, str):
        try:
            reels = json.loads(reels)
        except json.JSONDecodeError:
            reels = {}
    if not isinstance(reels, dict):
        reels = {}

    scenes = reels.get("scenes")
    if isinstance(scenes, list) and scenes:
        cleaned: list[dict[str, Any]] = []
        for idx, item in enumerate(scenes, start=1):
            if isinstance(item, dict):
                cleaned.append(
                    {
                        "scene_number": item.get("scene_number", idx),
                        "duration_sec": item.get("duration_sec", 4),
                        "voiceover": str(item.get("voiceover") or "").strip(),
                        "on_screen_text": str(item.get("on_screen_text") or "").strip(),
                        "visual_hint": str(item.get("visual_hint") or "").strip(),
                    }
                )
        if cleaned:
            return cleaned

    fallback_text = (
        str(draft.get("tg_post") or "").strip()
        or str(draft.get("raw_input") or "").strip()
        or "Экспертный разбор ухода и эстетики от Института красоты Beaugen."
    )
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", fallback_text) if s.strip()]
    if not sentences:
        sentences = [fallback_text]

    return [
        {
            "scene_number": i + 1,
            "duration_sec": 4,
            "voiceover": sent,
            "on_screen_text": sent[:55],
            "visual_hint": sent[:80],
        }
        for i, sent in enumerate(sentences[:6])
    ]


async def synthesize_voice(scenes: list[dict[str, Any]], audio_path: str) -> float:
    text = " ".join(
        str(s.get("voiceover") or "").strip()
        for s in scenes
        if str(s.get("voiceover") or "").strip()
    )
    if not text:
        text = "Актуальный разбор эстетики и ухода от Института красоты Beaugen."

    tts_ok = False
    for voice in ("ru-RU-SvetlanaNeural", "ru-RU-DmitryNeural"):
        for attempt in range(2):
            try:
                communicate = edge_tts.Communicate(text, voice=voice, rate="+8%")
                with open(audio_path, "wb") as f:
                    async for chunk in communicate.stream():
                        if chunk["type"] == "audio":
                            f.write(chunk["data"])
                if os.path.exists(audio_path) and os.path.getsize(audio_path) > 1024:
                    print(f"Озвучка готова через edge-tts ({voice})", flush=True)
                    tts_ok = True
                    break
            except Exception as exc:
                print(f"edge-tts ({voice}, попытка {attempt + 1}) ошибка: {exc}", flush=True)
                await asyncio.sleep(1.0)
        if tts_ok:
            break

    if not tts_ok:
        from gtts import gTTS

        print("Переключаюсь на резервный gTTS...", flush=True)
        gTTS(text=text, lang="ru").save(audio_path)

    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            audio_path,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return max(float(probe.stdout.strip()), 6.0)


def _clean_html(raw: str) -> str:
    text = raw.strip()
    text = re.sub(r"^```(?:html)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text)
    idx = text.find("<!DOCTYPE")
    if idx == -1:
        idx = text.find("<html")
    if idx > 0:
        text = text[idx:]
    return text.strip()


async def generate_motion_html(
    scenes: list[dict[str, Any]],
    photo_catalog: list[dict[str, Any]],
    total_duration: float,
) -> str:
    system_prompt = (
        "Ты — режиссёр монтажа и моушн-дизайнер виральных коротких видео (Instagram Reels) "
        "для «Beaugen • Институт красоты» (beaugen.ru).\n"
        "Сгенерируй ОДИН самодостаточный HTML-файл (встроенный CSS и JS) размером строго 1080x1920 px "
        "(body { width: 1080px; height: 1920px; margin: 0; overflow: hidden; }).\n\n"
        "ЖЁСТКИЕ ТРЕБОВАНИЯ:\n"
        "1. АКТУАЛЬНЫЙ ГОД: Сейчас 2026 год. Никогда не используй 2025 как текущий год.\n"
        "2. ЦВЕТОВАЯ ГАММА И БРЕНД BEAUGEN (beaugen.ru): Опирайся на фирменную палитру сайта beaugen.ru — "
        "изумрудно-бирюзовый акцент (#008577 / #006B60), чистый белый (#FFFFFF) и светлые акценты, "
        "тёмно-графитовый текст (#182221), аккуратный брендинг «Beaugen • Институт красоты» "
        "(beaugen.ru, Москва, ул. Рябиновая, д. 3, к. 2).\n"
        "3. ЗАПРЕТ НА ПРЕЗЕНТАЦИИ И СЛАЙДЫ: Никаких статичных слайдов, карточек-презентаций, длинных абзацев "
        "или списков. Это должен быть быстрый, живой вертикальный монтаж в ритме Reels.\n"
        "4. ВИРАЛЬНЫЙ МОНТАЖ И РИТМ: Смена визуальных кадров каждые 1.8–2.4 секунды в рамках total_duration_sec. "
        "Первые 0–2 сек — резкий цепляющий хук (3–5 крупных слов, быстрый вход). "
        "На экране одновременно максимум 4–6 слов крупным шрифтом, плавное движение камеры "
        "(Ken Burns / панорамирование / зум) на полноэкранных фото и финальный CTA.\n"
        "5. ПОДБОР ФОТО ПО СМЫСЛУ: В user_prompt передан photo_catalog (список объектов с url и русскими tags). "
        "Выбирай только те URL из photo_catalog, чьи tags реально подходят по смыслу к сцене и кадру.\n"
        "6. СТАБИЛЬНОСТЬ И ЛЁГКИЙ РЕНДЕР: Анимация по window.__REELS_TIME_MS__ и событию reels:tick "
        "(с fallback на requestAnimationFrame), без тяжёлых blur-фильтров на весь экран и внешних шрифтов.\n"
        "Верни ТОЛЬКО готовый HTML-код без пояснений и markdown-блоков."
    )

    user_prompt = json.dumps(
        {
            "year": 2026,
            "brand": "Beaugen • Институт красоты",
            "website": "beaugen.ru",
            "address": "г. Москва, ул. Рябиновая, д. 3, к. 2",
            "palette": {
                "primary_teal": "#008577",
                "deep_teal": "#006B60",
                "white": "#FFFFFF",
                "ink": "#182221",
            },
            "total_duration_sec": round(total_duration, 2),
            "photo_catalog": photo_catalog,
            "scenes": scenes,
        },
        ensure_ascii=False,
    )

    headers = {
        "Authorization": f"Bearer {PROXY_API_KEY}",
        "Content-Type": "application/json",
    }

    last_error: Exception | None = None
    async with httpx.AsyncClient(timeout=75.0) as client:
        for model in MODEL_CASCADE:
            try:
                print(f"Генерирую motion HTML через модель: {model}", flush=True)
                resp = await client.post(
                    f"{PROXY_BASE_URL}/chat/completions",
                    headers=headers,
                    json={
                        "model": model,
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt},
                        ],
                        "temperature": 0.7,
                        "max_tokens": 6000,
                    },
                )
                resp.raise_for_status()
                data = resp.json()
                content = data["choices"][0]["message"]["content"]
                html = _clean_html(content)
                if "<html" in html.lower() or "<body" in html.lower() or "<div" in html.lower():
                    return html
                raise ValueError("Ответ модели не похож на валидный HTML")
            except httpx.HTTPStatusError as exc:
                last_error = exc
                body = exc.response.text[:300] if exc.response is not None else ""
                print(f"Модель {model} не сработала: {exc} | {body}", flush=True)
            except Exception as exc:
                last_error = exc
                print(f"Модель {model} не сработала: {exc}", flush=True)

    raise RuntimeError(f"Ни одна модель из MODEL_CASCADE не вернула валидный HTML: {last_error}")


async def record_html_to_video(html_path: str, raw_video_path: str, duration_sec: float) -> None:
    total_frames = max(int(duration_sec * FPS), FPS * 6)
    frame_interval = 1.0 / FPS

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu-sandbox",
                "--headless=new",
            ],
        )
        page = await browser.new_page(viewport={"width": WIDTH, "height": HEIGHT})
        page.set_default_timeout(15000)

        await page.goto(Path(html_path).resolve().as_uri(), wait_until="domcontentloaded", timeout=20000)
        await page.evaluate(
            """async () => {
                const imgs = Array.from(document.querySelectorAll('img'));
                await Promise.all(imgs.map((img) => {
                    if (img.complete) return Promise.resolve();
                    return new Promise((resolve) => {
                        const timer = setTimeout(resolve, 2000);
                        img.addEventListener('load', () => { clearTimeout(timer); resolve(); }, { once: true });
                        img.addEventListener('error', () => { clearTimeout(timer); resolve(); }, { once: true });
                    });
                }));
            }"""
        )

        ffmpeg_proc = subprocess.Popen(
            [
                "ffmpeg",
                "-y",
                "-f",
                "image2pipe",
                "-vcodec",
                "mjpeg",
                "-r",
                str(FPS),
                "-i",
                "-",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-r",
                str(FPS),
                "-crf",
                "23",
                "-preset",
                "ultrafast",
                raw_video_path,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )

        last_good_jpg: bytes | None = None
        try:
            for frame_idx in range(total_frames):
                elapsed_ms = frame_idx * frame_interval * 1000.0
                await page.evaluate(
                    """(tMs) => {
                        window.__REELS_TIME_MS__ = tMs;
                        window.dispatchEvent(new CustomEvent('reels:tick', { detail: { elapsedMs: tMs } }));
                    }""",
                    elapsed_ms,
                )

                jpg_bytes: bytes | None = None
                for _attempt in range(2):
                    try:
                        jpg_bytes = await page.screenshot(type="jpeg", quality=80, timeout=10000)
                        last_good_jpg = jpg_bytes
                        break
                    except Exception:
                        await asyncio.sleep(0.2)

                if jpg_bytes is None:
                    jpg_bytes = last_good_jpg

                if jpg_bytes and ffmpeg_proc.stdin:
                    try:
                        ffmpeg_proc.stdin.write(jpg_bytes)
                    except BrokenPipeError:
                        break
        finally:
            _, stderr_data = ffmpeg_proc.communicate(timeout=120)
            await browser.close()

        if ffmpeg_proc.returncode != 0:
            raise RuntimeError(
                f"FFmpeg завершился с ошибкой ({ffmpeg_proc.returncode}): "
                f"{stderr_data.decode('utf-8', errors='ignore')[-500:]}"
            )


def mux_audio_and_video(raw_video_path: str, audio_path: str, final_video_path: str) -> None:
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-i",
            raw_video_path,
            "-i",
            audio_path,
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-b:a",
            "160k",
            "-shortest",
            final_video_path,
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )


async def send_telegram_video(video_path: str, caption: str) -> None:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendVideo"
    async with httpx.AsyncClient(timeout=120.0) as client:
        with open(video_path, "rb") as f:
            resp = await client.post(
                url,
                data={"chat_id": CHAT_ID, "caption": caption[:1024], "supports_streaming": "true"},
                files={"video": (f"reels_{DRAFT_ID}.mp4", f, "video/mp4")},
            )
        resp.raise_for_status()


async def send_telegram_error(message: str) -> None:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    async with httpx.AsyncClient(timeout=20.0) as client:
        await client.post(url, data={"chat_id": CHAT_ID, "text": message[:4000]})


async def main() -> None:
    t0 = time.perf_counter()
    try:
        draft = await fetch_draft(DRAFT_ID)
        scenes = _extract_scenes(draft)
        photo_catalog = await fetch_photo_catalog(PHOTO_LIMIT)
        _log_step(f"Загружен черновик ({len(scenes)} сцен) и каталог ({len(photo_catalog)} фото)", t0)

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            audio_path = str(tmp / "voice.mp3")
            html_path = str(tmp / "motion.html")
            raw_video_path = str(tmp / "raw.mp4")
            final_video_path = str(tmp / f"reels_{DRAFT_ID}.mp4")

            duration_sec = await synthesize_voice(scenes, audio_path)
            _log_step(f"Озвучка готова ({duration_sec:.1f}s)", t0)

            html = await generate_motion_html(scenes, photo_catalog, duration_sec)
            Path(html_path).write_text(html, encoding="utf-8")
            _log_step("HTML сгенерирован", t0)

            await record_html_to_video(html_path, raw_video_path, duration_sec)
            _log_step("Кадры записаны в видео", t0)

            mux_audio_and_video(raw_video_path, audio_path, final_video_path)
            _log_step("Аудио и видео сведены", t0)

            await send_telegram_video(final_video_path, f"Beaugen Reels • Черновик #{DRAFT_ID}")
            _log_step(f"Видео отправлено в чат {CHAT_ID}", t0)
    except Exception as exc:
        err_text = f"Ошибка сборки AI Reels #{DRAFT_ID}: {exc}"
        print(err_text, flush=True)
        try:
            await send_telegram_error(err_text)
        except Exception as tg_exc:
            print(f"Не удалось отправить ошибку в Telegram: {tg_exc}", flush=True)
        raise


if __name__ == "__main__":
    asyncio.run(main())
