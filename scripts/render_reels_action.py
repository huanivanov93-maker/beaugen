import asyncio
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx

SUPABASE_URL = os.environ["SUPABASE_URL"].strip().rstrip("/")
SUPABASE_KEY = os.environ["SUPABASE_KEY"].strip()
PROXY_API_KEY = os.environ["PROXY_API_KEY"].strip()
PROXY_BASE_URL = os.environ.get("PROXY_BASE_URL", "https://api.proxyapi.ru/v1").strip().rstrip("/")

BOT_TOKEN = os.environ["BOT_TOKEN"].strip()
DRAFT_ID = os.environ["DRAFT_ID"].strip()
CHAT_ID = os.environ["CHAT_ID"].strip()
PHOTO_LIMIT = max(int(os.environ.get("PHOTO_COUNT", "12")), 3)

SEEDANCE_MODEL = "bytedance/seedance-2.0-mini"
MAX_DURATION_SEC = 30
RESOLUTION = "720p"
ASPECT_RATIO = "9:16"
POLL_INTERVAL_SEC = 5.0
MAX_POLL_SEC = 420.0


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


async def fetch_photo_catalog(limit: int = 12) -> list[dict[str, Any]]:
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
        or "Экспертный разбор ухода и эстетики от клиники Beaugen в 2026 году."
    )
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", fallback_text) if s.strip()]
    if not sentences:
        sentences = [fallback_text]

    return [
        {
            "scene_number": i + 1,
            "duration_sec": 4,
            "voiceover": sent,
            "on_screen_text": sent[:50],
            "visual_hint": sent[:80],
        }
        for i, sent in enumerate(sentences[:6])
    ]


def _compute_duration_sec(scenes: list[dict[str, Any]]) -> int:
    total = 0
    for s in scenes:
        try:
            d = int(round(float(s.get("duration_sec") or 4)))
        except (TypeError, ValueError):
            d = 4
        total += max(d, 2)
    if total <= 0:
        total = 20
    return min(total, MAX_DURATION_SEC)


def build_viral_seedance_prompt(
    scenes: list[dict[str, Any]],
    photo_catalog: list[dict[str, Any]],
    duration_sec: int,
) -> str:
    tags_summary = []
    for item in photo_catalog[:10]:
        tags = item.get("tags") or []
        if tags:
            tags_summary.append(", ".join(tags[:5]))
    visual_motifs = (
        "; ".join(tags_summary)
        if tags_summary
        else "modern aesthetic clinic, glowing skin care, serene studio lighting"
    )

    beat_count = max(3, min(6, max(duration_sec // 4, 3)))
    step = duration_sec / beat_count
    beats: list[str] = []

    for i in range(beat_count):
        start_s = round(i * step, 1)
        end_s = round(min((i + 1) * step, float(duration_sec)), 1)
        scene = scenes[i] if i < len(scenes) else scenes[-1]
        hint = (scene.get("visual_hint") or scene.get("voiceover") or "").strip()
        hint_clean = re.sub(r"\s+", " ", hint)[:110]

        if i == 0:
            beats.append(
                f"{start_s}-{end_s}s: Punchy viral hook in a modern luxury aesthetic clinic (Beaugen, 2026). "
                f"Fast dynamic push-in camera, crisp studio lighting, natural radiant skin texture, "
                f"high-contrast modern motion energy. Concept: {hint_clean}."
            )
        elif i == beat_count - 1:
            beats.append(
                f"{start_s}-{end_s}s: Confident resolution and magnetic closing beat with smooth slow-motion pull-back, "
                f"emerald-teal (#008577) & clean alabaster aesthetic accents, inviting premium clinic atmosphere. Focus: {hint_clean}."
            )
        else:
            camera_moves = [
                "snappy whip-pan transition into a close-up detail shot",
                "smooth tracking glide across sleek skincare textures and clinic ambiance",
                "dynamic tilt-up with crisp depth of field and soft rim light",
            ]
            move = camera_moves[(i - 1) % len(camera_moves)]
            beats.append(
                f"{start_s}-{end_s}s: {move.capitalize()} highlighting {hint_clean or visual_motifs}. "
                f"Keep pacing brisk, engaging, and visually varied."
            )

    prompt = (
        f"High-retention vertical viral social media video (9:16, 2026 aesthetic) for Beaugen aesthetic clinic. "
        f"Style: editorial luxury beauty & medical aesthetics, clean white/ivory and deep emerald-teal (#008577) "
        f"visual cues, crisp natural lighting, shallow depth of field, zero boring slide-show look. "
        f"Visual motifs from clinic library: {visual_motifs}. "
        f"Timed shot list ({duration_sec}s total): " + " ".join(beats) + " "
        f"Audio direction: subtle modern ambient pulse with crisp tactile sound accents matching cuts and camera motion. "
        f"Negative constraints: no static presentation slides, no walls of text, no gibberish letters, "
        f"no watermark, no distorted hands or faces."
    )
    return prompt[:1900]


def _extract_job_id(payload: dict[str, Any]) -> str | None:
    for key in ("id", "task_id", "job_id", "request_id", "video_id"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    data = payload.get("data")
    if isinstance(data, dict):
        for key in ("id", "task_id", "job_id", "request_id", "video_id"):
            val = data.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _extract_status(payload: dict[str, Any]) -> str:
    for key in ("status", "state"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip().lower()
    data = payload.get("data")
    if isinstance(data, dict):
        for key in ("status", "state"):
            val = data.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip().lower()
    return ""


def _extract_video_url(payload: dict[str, Any]) -> str | None:
    candidates: list[Any] = [
        payload.get("url"),
        payload.get("video_url"),
        payload.get("output_url"),
        payload.get("download_url"),
    ]
    data = payload.get("data")
    if isinstance(data, dict):
        candidates.extend(
            [
                data.get("url"),
                data.get("video_url"),
                data.get("output_url"),
                data.get("download_url"),
            ]
        )
        output = data.get("output")
        if isinstance(output, dict):
            candidates.extend([output.get("url"), output.get("video_url")])
        elif isinstance(output, list) and output:
            first = output[0]
            if isinstance(first, str):
                candidates.append(first)
            elif isinstance(first, dict):
                candidates.extend([first.get("url"), first.get("video_url")])

    output_top = payload.get("output")
    if isinstance(output_top, dict):
        candidates.extend([output_top.get("url"), output_top.get("video_url")])
    elif isinstance(output_top, list) and output_top:
        first = output_top[0]
        if isinstance(first, str):
            candidates.append(first)
        elif isinstance(first, dict):
            candidates.extend([first.get("url"), first.get("video_url")])

    for c in candidates:
        if isinstance(c, str) and c.startswith(("http://", "https://")):
            return c.strip()
    return None


def _collect_urls(obj: Any, found: list[str], depth: int = 0) -> None:
    if depth > 6 or obj is None:
        return
    if isinstance(obj, str):
        s = obj.strip()
        if s.startswith(("http://", "https://")) and "/videos/" not in s.rstrip("/"):
            found.append(s)
        return
    if isinstance(obj, list):
        for item in obj:
            _collect_urls(item, found, depth + 1)
        return
    if isinstance(obj, dict):
        priority_keys = (
            "url",
            "video_url",
            "download_url",
            "output_url",
            "file_url",
            "content_url",
            "media_url",
            "mp4_url",
            "video",
            "result",
            "output",
            "data",
            "assets",
            "files",
        )
        for k in priority_keys:
            if k in obj:
                _collect_urls(obj[k], found, depth + 1)
        for k, v in obj.items():
            if k not in priority_keys and k != "polling_url":
                _collect_urls(v, found, depth + 1)


def _resolve_video_url(payload: dict[str, Any], job_id: str) -> str | None:
    # 1. Прямо смотрим unsigned_urls / signed_urls / urls
    for list_key in ("unsigned_urls", "signed_urls", "urls"):
        arr = payload.get(list_key)
        if isinstance(arr, list):
            for item in arr:
                if isinstance(item, str) and item.strip():
                    raw = item.strip()
                    if raw.startswith(("http://", "https://")):
                        return raw
                    if raw.startswith("/"):
                        base = PROXY_BASE_URL.rstrip("/")
                        if base.endswith("/v1") and raw.startswith("/v1/"):
                            return base[:-3] + raw
                        return base + raw
                    return f"{PROXY_BASE_URL}/{raw.lstrip('/')}"

    # 2. Рекурсивный поиск полных URL в остальных полях
    found: list[str] = []

    def _walk(obj: Any, depth: int = 0) -> None:
        if depth > 6 or obj is None:
            return
        if isinstance(obj, str):
            s = obj.strip()
            if s.startswith(("http://", "https://")) and not s.rstrip("/").endswith(f"/videos/{job_id}"):
                found.append(s)
        elif isinstance(obj, list):
            for x in obj:
                _walk(x, depth + 1)
        elif isinstance(obj, dict):
            for k, v in obj.items():
                if k != "polling_url":
                    _walk(v, depth + 1)

    _walk(payload)
    for u in found:
        low = u.lower()
        if any(t in low for t in ("content", "mp4", "video", "download", "cdn", "storage")):
            return u
    if found:
        return found[0]

    # 3. Запасной стандартный эндпоинт контента задачи
    if job_id:
        return f"{PROXY_BASE_URL}/videos/{job_id}/content?index=0"
    return None


async def generate_seedance_video(prompt: str, out_mp4_path: str, duration_sec: int) -> None:
    headers = {
        "Authorization": f"Bearer {PROXY_API_KEY}",
        "Content-Type": "application/json",
    }

    safe_duration = min(max(int(duration_sec), 5), 10)
    candidate_bodies: list[dict[str, Any]] = [
        {
            "model": SEEDANCE_MODEL,
            "prompt": prompt,
            "duration": safe_duration,
            "resolution": RESOLUTION,
            "aspect_ratio": ASPECT_RATIO,
            "generate_audio": True,
        },
        {
            "model": SEEDANCE_MODEL,
            "prompt": prompt,
            "duration": safe_duration,
            "aspect_ratio": ASPECT_RATIO,
        },
        {
            "model": SEEDANCE_MODEL,
            "prompt": prompt,
            "seconds": str(safe_duration),
            "size": "720x1280",
        },
        {
            "model": SEEDANCE_MODEL,
            "prompt": prompt,
        },
    ]

    async with httpx.AsyncClient(timeout=60.0) as client:
        create_data: dict[str, Any] | None = None
        last_err = ""

        for idx, body in enumerate(candidate_bodies, start=1):
            print(
                f"Пробую вариант запроса Seedance #{idx}: {list(body.keys())} (dur={safe_duration}s)...",
                flush=True,
            )
            resp = await client.post(f"{PROXY_BASE_URL}/videos", headers=headers, json=body)
            if resp.status_code < 400:
                create_data = resp.json()
                break
            last_err = f"({resp.status_code}): {resp.text[:400]}"
            print(f"Вариант #{idx} отклонён: {last_err}", flush=True)
            if resp.status_code not in (400, 422):
                raise RuntimeError(f"Ошибка создания задачи Seedance {last_err}")

        if create_data is None:
            raise RuntimeError(
                f"Ни один формат параметров Seedance не подошёл. Последняя ошибка: {last_err}"
            )

        job_id = _extract_job_id(create_data) or ""
        video_url = _resolve_video_url(create_data, job_id) if _extract_status(create_data) in {"completed", "succeeded", "done", "success"} else None

        if not video_url and job_id:
            deadline = time.monotonic() + MAX_POLL_SEC
            last_poll_data: dict[str, Any] = {}

            while time.monotonic() < deadline:
                await asyncio.sleep(POLL_INTERVAL_SEC)
                poll_resp = await client.get(f"{PROXY_BASE_URL}/videos/{job_id}", headers=headers)
                if poll_resp.status_code >= 400:
                    raise RuntimeError(
                        f"Ошибка опроса задачи {job_id} ({poll_resp.status_code}): {poll_resp.text[:400]}"
                    )
                poll_data = poll_resp.json()
                last_poll_data = poll_data
                status = _extract_status(poll_data)

                if status in {"failed", "error", "cancelled", "canceled"}:
                    raise RuntimeError(
                        f"Задача Seedance {job_id} завершилась со статусом '{status}': "
                        f"{json.dumps(poll_data, ensure_ascii=False)[:500]}"
                    )
                if status in {"completed", "succeeded", "done", "success"}:
                    video_url = _resolve_video_url(poll_data, job_id)
                    break

                print(f"Задача {job_id} в процессе (status={status or 'pending'})...", flush=True)

            if not video_url:
                raise RuntimeError(
                    f"Не удалось получить ссылку на видео из ответа Seedance ({job_id}): "
                    f"{json.dumps(last_poll_data or create_data, ensure_ascii=False)[:600]}"
                )

        # Скачиваем видео: сначала с авторизацией ProxyAPI, при необходимости — без заголовка
        async with httpx.AsyncClient(timeout=120.0, follow_redirects=True) as dl_client:
            dl_resp = await dl_client.get(video_url, headers={"Authorization": f"Bearer {PROXY_API_KEY}"})
            if dl_resp.status_code in (401, 403):
                dl_resp = await dl_client.get(video_url)
            dl_resp.raise_for_status()
            content = dl_resp.content
            if len(content) < 1024:
                raise RuntimeError(
                    f"Скачан слишком маленький файл ({len(content)} байт) по URL {video_url}: "
                    f"{content.decode('utf-8', errors='ignore')[:300]}"
                )
            Path(out_mp4_path).write_bytes(content)


def normalize_reels_mp4(raw_mp4_path: str, final_mp4_path: str, duration_sec: int) -> None:
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        raw_mp4_path,
        "-t",
        str(min(duration_sec, MAX_DURATION_SEC)),
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-b:a",
        "160k",
        "-movflags",
        "+faststart",
        final_mp4_path,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-i",
                raw_mp4_path,
                "-t",
                str(min(duration_sec, MAX_DURATION_SEC)),
                "-vf",
                "scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-crf",
                "22",
                "-preset",
                "fast",
                "-c:a",
                "aac",
                "-b:a",
                "160k",
                "-movflags",
                "+faststart",
                final_mp4_path,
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
        duration_sec = _compute_duration_sec(scenes)
        _log_step(
            f"Черновик #{DRAFT_ID}: {len(scenes)} сцен, лимит длительности {duration_sec}s (max {MAX_DURATION_SEC}s)",
            t0,
        )

        prompt = build_viral_seedance_prompt(scenes, photo_catalog, duration_sec)
        _log_step("Сформирован виральный промпт для Seedance 2.0 Mini", t0)

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            raw_mp4 = str(tmp / "raw_seedance.mp4")
            final_mp4 = str(tmp / f"reels_{DRAFT_ID}.mp4")

            await generate_seedance_video(prompt, raw_mp4, duration_sec)
            _log_step("Видео скачано из Seedance 2.0 Mini", t0)

            normalize_reels_mp4(raw_mp4, final_mp4, duration_sec)
            _log_step("Видео нормализовано (до 30s, 720p, 9:16, со звуком)", t0)

            await send_telegram_video(
                final_mp4,
                f"Beaugen Reels • #{DRAFT_ID} • Seedance 2.0 Mini (720p, 9:16, {duration_sec}s)",
            )
            _log_step(f"Готовый Reels отправлен в чат {CHAT_ID}", t0)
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
