import asyncio
import base64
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

SUPABASE_URL = os.environ["SUPABASE_URL"].strip().rstrip("/")
SUPABASE_KEY = os.environ["SUPABASE_KEY"].strip()
PROXY_API_KEY = os.environ["PROXY_API_KEY"].strip()
PROXY_BASE_URL = os.environ.get("PROXY_BASE_URL", "https://api.proxyapi.ru/v1").strip().rstrip("/")

BOT_TOKEN = os.environ["BOT_TOKEN"].strip()
DRAFT_ID = os.environ["DRAFT_ID"].strip()
CHAT_ID = os.environ["CHAT_ID"].strip()
PHOTO_LIMIT = max(int(os.environ.get("PHOTO_COUNT", "20")), 5)

# Сценарий через DeepSeek (через ProxyAPI)
DEEPSEEK_MODEL = os.environ.get("DEEPSEEK_MODEL", "deepseek-chat").strip()
USE_DEEPSEEK_DIRECTOR = os.environ.get("USE_DEEPSEEK_DIRECTOR", "1").strip() == "1"

# Видео: тестовый режим 480p (480x854, 9:16)
PRIMARY_VIDEO_MODEL = os.environ.get("SEEDANCE_MODEL", "bytedance/seedance-2.0-mini").strip()
MAX_DURATION_SEC = 30
AI_CLIP_SEC = max(min(int(os.environ.get("AI_CLIP_SEC", "4")), 10), 3)
MAX_AI_CLIPS = max(int(os.environ.get("MAX_AI_CLIPS", "6")), 0)

RESOLUTION = "480p"
WIDTH, HEIGHT = 480, 854
FPS = 24
ASPECT_RATIO = "9:16"
POLL_INTERVAL_SEC = 5.0
MAX_POLL_SEC = 360.0

# Озвучка: женский голос coral (fish-audio/drama-3 через ProxyAPI + резерв edge-tts / gTTS)
TTS_MODEL = os.environ.get("TTS_MODEL", "fish-audio/drama-3").strip()
TTS_VOICE = os.environ.get("TTS_VOICE", "coral").strip()
TTS_STYLE_PREFIX = os.environ.get(
    "TTS_STYLE_PREFIX",
    "[soft, warm, confident female voice, aesthetic beauty clinic expert, natural pacing]",
).strip()


def _log_step(step: str, t0: float) -> None:
    print(f"[+{time.perf_counter() - t0:.1f}s] {step}", flush=True)


def _sb_headers() -> dict[str, str]:
    return {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json",
    }


def _strip_style_tags(text: str) -> str:
    cleaned = re.sub(r"\[[^\]]{2,80}\]", " ", text)
    return re.sub(r"\s+", " ", cleaned).strip()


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


async def fetch_photo_catalog(limit: int = 20) -> list[dict[str, Any]]:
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
    for idx, row in enumerate(rows):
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
        file_name = str(row.get("file_name") or f"photo_{idx + 1}").strip()
        catalog.append(
            {
                "id": row.get("id") or f"p{idx + 1}",
                "url": url,
                "tags": tags,
                "file_name": file_name,
            }
        )
    return catalog


def _extract_json_block(raw: str) -> dict[str, Any] | None:
    s = raw.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", s, flags=re.DOTALL)
    if fence:
        s = fence.group(1)
    else:
        start = s.find("{")
        end = s.rfind("}")
        if start != -1 and end != -1 and end > start:
            s = s[start : end + 1]
    try:
        parsed = json.loads(s)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


def _fallback_scenes_from_draft(draft: dict[str, Any], photo_catalog: list[dict[str, Any]]) -> list[dict[str, Any]]:
    reels = draft.get("reels")
    if isinstance(reels, str):
        try:
            reels = json.loads(reels)
        except json.JSONDecodeError:
            reels = {}
    if not isinstance(reels, dict):
        reels = {}

    raw_scenes = reels.get("scenes")
    scenes: list[dict[str, Any]] = []
    if isinstance(raw_scenes, list) and raw_scenes:
        for idx, item in enumerate(raw_scenes[:8], start=1):
            if not isinstance(item, dict):
                continue
            vo = _strip_style_tags(str(item.get("voiceover") or "").strip())
            sub = _strip_style_tags(str(item.get("on_screen_text") or "").strip()) or vo
            hint = _strip_style_tags(str(item.get("visual_hint") or "").strip())
            photo = photo_catalog[(idx - 1) % len(photo_catalog)] if photo_catalog else {}
            if vo:
                scenes.append(
                    {
                        "scene_number": idx,
                        "photo_url": photo.get("url", ""),
                        "has_person": False,
                        "camera_move": "smooth dolly push-in with subtle parallax",
                        "motion_prompt": hint or "Calm luxury clinic atmosphere with natural light and gentle camera glide.",
                        "voiceover": vo,
                        "subtitle": sub,
                    }
                )
    if scenes:
        return scenes

    source_text = (
        str(draft.get("tg_post") or "").strip()
        or str(draft.get("raw_input") or "").strip()
        or "Как работает бережная эстетика в клинике Beaugen и кому подойдёт процедура."
    )
    parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+|\n+", source_text) if len(p.strip()) > 3]
    if not parts:
        parts = [source_text]

    short_beats: list[str] = []
    for p in parts:
        words = p.split()
        if len(words) > 12:
            mid = len(words) // 2
            short_beats.append(" ".join(words[:mid]))
            short_beats.append(" ".join(words[mid:]))
        else:
            short_beats.append(p)
        if len(short_beats) >= 8:
            break

    moves = [
        "fast dynamic hook push-in into subject",
        "smooth 3D camera glide and subtle parallax across interior",
        "cinematic lateral tracking shot with soft depth of field",
        "confident close-up zoom with gentle natural movement",
    ]
    result: list[dict[str, Any]] = []
    for idx, beat in enumerate(short_beats[:8], start=1):
        photo = photo_catalog[(idx - 1) % len(photo_catalog)] if photo_catalog else {}
        result.append(
            {
                "scene_number": idx,
                "photo_url": photo.get("url", ""),
                "has_person": False,
                "camera_move": moves[(idx - 1) % len(moves)],
                "motion_prompt": f"High-retention vertical cinema shot based on the reference photo: {beat[:90]}.",
                "voiceover": beat,
                "subtitle": beat,
            }
        )
    return result


async def build_director_script_with_deepseek(
    draft: dict[str, Any],
    photo_catalog: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    fallback = _fallback_scenes_from_draft(draft, photo_catalog)
    if not USE_DEEPSEEK_DIRECTOR or not PROXY_API_KEY or not DEEPSEEK_MODEL:
        return fallback

    post_body = (
        f"tg_post:\n{str(draft.get('tg_post') or '')[:1800]}\n\n"
        f"raw_input:\n{str(draft.get('raw_input') or '')[:1000]}"
    ).strip()

    photos_brief = [
        {
            "index": i,
            "file_name": p.get("file_name"),
            "tags": p.get("tags", [])[:8],
            "url": p.get("url"),
        }
        for i, p in enumerate(photo_catalog[:20])
    ]

    system_prompt = (
        "Ты — режиссёр виральных вертикальных роликов (Reels/Shorts, 9:16) для клиники эстетики Beaugen. "
        "Переработай пост в динамичный сценарий из 7-8 коротких сцен (итого ~22-30 секунд, каждая сцена 2.5-4 секунды, "
        "лёгкий СДВГ-ритм: сильный хук в 1-й сцене, частая смена ракурсов и фото). "
        "КАЖДАЯ сцена обязана использовать реальное фото из каталога stock_media по photo_index. "
        "Если на фото есть человек — ставь has_person=true, описывай естественную живую мимику, взгляд в камеру и спокойную речь. "
        "Если на фото интерьер/детали — ставь has_person=false и описывай плавный кинематографичный пролёт камеры строго внутри этого фото. "
        "Верни ТОЛЬКО валидный JSON:\n"
        '{"scenes":[{"photo_index":0,"has_person":false,"camera_move":"...","motion_prompt":"...","voiceover":"...","subtitle":"..."}]}'
    )

    user_prompt = (
        f"Пост из канала:\n{post_body}\n\n"
        f"Доступные фото из stock_media:\n{json.dumps(photos_brief, ensure_ascii=False)}"
    )

    headers = {
        "Authorization": f"Bearer {PROXY_API_KEY}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": DEEPSEEK_MODEL,
        "temperature": 0.7,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }

    try:
        async with httpx.AsyncClient(timeout=45.0) as client:
            resp = await client.post(f"{PROXY_BASE_URL}/chat/completions", headers=headers, json=payload)
            if resp.status_code >= 400:
                print(f"DeepSeek ({resp.status_code}): {resp.text[:250]} -> запасной сценарий", flush=True)
                return fallback
            data = resp.json()
            content = (
                data.get("choices", [{}])[0]
                .get("message", {})
                .get("content", "")
            )
            parsed = _extract_json_block(str(content))
            raw_scenes = parsed.get("scenes") if isinstance(parsed, dict) else None
            if not isinstance(raw_scenes, list) or not raw_scenes:
                print("DeepSeek вернул неструктурированный ответ -> запасной сценарий", flush=True)
                return fallback

            built: list[dict[str, Any]] = []
            for idx, sc in enumerate(raw_scenes[:8], start=1):
                if not isinstance(sc, dict):
                    continue
                vo = _strip_style_tags(str(sc.get("voiceover") or "").strip())
                if not vo:
                    continue
                sub = _strip_style_tags(str(sc.get("subtitle") or sc.get("on_screen_text") or "").strip()) or vo
                p_idx = sc.get("photo_index", idx - 1)
                try:
                    p_idx_int = int(p_idx)
                except (TypeError, ValueError):
                    p_idx_int = idx - 1
                chosen_photo = (
                    photo_catalog[p_idx_int % len(photo_catalog)]
                    if photo_catalog
                    else {"url": ""}
                )
                built.append(
                    {
                        "scene_number": idx,
                        "photo_url": chosen_photo.get("url", ""),
                        "has_person": bool(sc.get("has_person", False)),
                        "camera_move": _strip_style_tags(str(sc.get("camera_move") or "smooth dolly camera glide")),
                        "motion_prompt": _strip_style_tags(
                            str(sc.get("motion_prompt") or f"Dynamic cinema motion from reference image: {vo[:80]}")
                        ),
                        "voiceover": vo,
                        "subtitle": sub,
                    }
                )

            if built:
                print(f"DeepSeek собрал сценарий из {len(built)} сцен", flush=True)
                return built
    except Exception as exc:
        print(f"Ошибка обращения к DeepSeek ({DEEPSEEK_MODEL}): {exc} -> запасной сценарий", flush=True)

    return fallback


def _probe_media_duration(media_path: str) -> float:
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            media_path,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return max(float(probe.stdout.strip()), 0.5)


async def synthesize_voice_clip(script_text: str, audio_path: str) -> float:
    tts_ok = False
    clean_text = _strip_style_tags(script_text) or "Институт красоты Beaugen."

    if PROXY_API_KEY and TTS_MODEL:
        styled_input = f"{TTS_STYLE_PREFIX} {clean_text}".strip() if TTS_STYLE_PREFIX else clean_text
        headers = {
            "Authorization": f"Bearer {PROXY_API_KEY}",
            "Content-Type": "application/json",
        }
        payload: dict[str, Any] = {
            "model": TTS_MODEL,
            "voice": TTS_VOICE,
            "input": styled_input,
            "response_format": "mp3",
        }
        try:
            async with httpx.AsyncClient(timeout=45.0) as client:
                resp = await client.post(f"{PROXY_BASE_URL}/audio/speech", headers=headers, json=payload)
                if resp.status_code < 400 and len(resp.content) > 512:
                    Path(audio_path).write_bytes(resp.content)
                    tts_ok = True
                else:
                    print(f"ProxyAPI TTS ({resp.status_code}): {resp.text[:200]}", flush=True)
        except Exception as exc:
            print(f"Ошибка ProxyAPI TTS ({TTS_MODEL}): {exc}", flush=True)

    if not tts_ok:
        for voice, pitch, rate in (
            ("ru-RU-DariyaNeural", "-3Hz", "+6%"),
            ("ru-RU-SvetlanaNeural", "-2Hz", "+6%"),
        ):
            try:
                communicate = edge_tts.Communicate(clean_text, voice=voice, rate=rate, pitch=pitch)
                with open(audio_path, "wb") as f:
                    async for chunk in communicate.stream():
                        if chunk["type"] == "audio":
                            f.write(chunk["data"])
                if os.path.exists(audio_path) and os.path.getsize(audio_path) > 512:
                    tts_ok = True
                    break
            except Exception as exc:
                print(f"edge-tts ({voice}) ошибка: {exc}", flush=True)

    if not tts_ok:
        from gtts import gTTS

        gTTS(text=clean_text, lang="ru").save(audio_path)

    return _probe_media_duration(audio_path)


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


def _resolve_video_url(payload: dict[str, Any], job_id: str) -> str | None:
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
    if job_id:
        return f"{PROXY_BASE_URL}/videos/{job_id}/content?index=0"
    return None


def prepare_vertical_photo_and_b64(src_img_path: str, out_jpg_path: str) -> str:
    """
    Приводит НАШЕ реальное фото к строгому 9:16 (480x854), чтобы Seedance не дорисовывал
    чужие стены/интерьеры по краям, и возвращает base64 data URI для прямой передачи в API.
    """
    subprocess.run(
        [
            "ffmpeg", "-y",
            "-i", src_img_path,
            "-vf", f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase,crop={WIDTH}:{HEIGHT}",
            "-q:v", "2",
            out_jpg_path,
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    b64 = base64.b64encode(Path(out_jpg_path).read_bytes()).decode("ascii")
    return f"data:image/jpeg;base64,{b64}"


def _build_seedance_film_prompt(scene: dict[str, Any], clip_sec: int) -> str:
    camera_move = scene.get("camera_move") or "smooth dolly push-in with subtle parallax"
    motion_prompt = scene.get("motion_prompt") or "Luxury aesthetic clinic scene with natural motion."
    speaking_clause = (
        " If people are present in the reference photo, keep their exact identity and appearance while giving them "
        "natural lifelike facial expressions, subtle head/hand movement, and realistic speech articulation in sync with the scene."
        if scene.get("has_person")
        else " Preserve the exact clinic interior, lighting, and objects from the reference photo with smooth cinema camera flight."
    )
    return (
        f"High-production vertical 9:16 cinema film shot ({clip_sec}s) for Beaugen aesthetic clinic, "
        f"built directly from the provided reference photograph. Camera trajectory: {camera_move}. "
        f"Action & atmosphere: {motion_prompt}.{speaking_clause} "
        f"Rich editorial color grading, crisp depth of field, high-retention social media pacing. "
        f"STRICT RULE: NO text, NO subtitles, NO captions, NO letters, NO numbers, NO logos, NO watermarks."
    )[:1850]


async def generate_scene_with_seedance(
    scene: dict[str, Any],
    out_mp4_path: str,
    clip_sec: int,
    photo_b64_uri: str,
) -> bool:
    photo_url = str(scene.get("photo_url") or "").strip()
    img_input = photo_url if photo_url.startswith(("http://", "https://")) else photo_b64_uri
    if not img_input:
        return False

    prompt = _build_seedance_film_prompt(scene, clip_sec)
    headers = {
        "Authorization": f"Bearer {PROXY_API_KEY}",
        "Content-Type": "application/json",
    }

    # Правильные форматы Seedance 2.x по документации ProxyAPI:
    # 1) input_references с типом image_url
    # 2) frame_images с frame_type="first_frame" и aspect_ratio="adaptive"
    # (не смешиваем frame_images и input_references в одном запросе)
    candidates: list[tuple[str, dict[str, Any]]] = [
        (
            "input_references+no_audio",
            {
                "model": PRIMARY_VIDEO_MODEL,
                "prompt": prompt,
                "duration": clip_sec,
                "resolution": RESOLUTION,
                "aspect_ratio": ASPECT_RATIO,
                "generate_audio": False,
                "input_references": [
                    {
                        "type": "image_url",
                        "image_url": {"url": img_input},
                    }
                ],
            },
        ),
        (
            "frame_images_first_frame+adaptive",
            {
                "model": PRIMARY_VIDEO_MODEL,
                "prompt": prompt,
                "duration": clip_sec,
                "resolution": RESOLUTION,
                "aspect_ratio": "adaptive",
                "generate_audio": False,
                "frame_images": [
                    {
                        "type": "image_url",
                        "image_url": {"url": img_input},
                        "frame_type": "first_frame",
                    }
                ],
            },
        ),
    ]

    async with httpx.AsyncClient(timeout=60.0) as client:
        create_data: dict[str, Any] | None = None
        for mode_name, body in candidates:
            print(f"Сцена #{scene.get('scene_number')} -> Seedance [{mode_name}] ({clip_sec}s)...", flush=True)
            resp = await client.post(f"{PROXY_BASE_URL}/videos", headers=headers, json=body)
            if resp.status_code < 400:
                create_data = resp.json()
                print(f"Сцена #{scene.get('scene_number')} принята с НАШИМ фото [{mode_name}]", flush=True)
                break
            print(f"Seedance отклонил [{mode_name}]: {resp.status_code} {resp.text[:220]}", flush=True)
            if resp.status_code not in (400, 422):
                return False

        if not create_data:
            return False

        job_id = _extract_job_id(create_data) or ""
        video_url = (
            _resolve_video_url(create_data, job_id)
            if _extract_status(create_data) in {"completed", "succeeded", "done", "success"}
            else None
        )

        if not video_url and job_id:
            deadline = time.monotonic() + MAX_POLL_SEC
            while time.monotonic() < deadline:
                await asyncio.sleep(POLL_INTERVAL_SEC)
                poll_resp = await client.get(f"{PROXY_BASE_URL}/videos/{job_id}", headers=headers)
                if poll_resp.status_code >= 400:
                    return False
                poll_data = poll_resp.json()
                status = _extract_status(poll_data)
                if status in {"failed", "error", "cancelled", "canceled"}:
                    print(f"Задача {job_id} failed: {json.dumps(poll_data, ensure_ascii=False)[:220]}", flush=True)
                    return False
                if status in {"completed", "succeeded", "done", "success"}:
                    video_url = _resolve_video_url(poll_data, job_id)
                    break

        if not video_url:
            return False

        async with httpx.AsyncClient(timeout=90.0, follow_redirects=True) as dl_client:
            dl_resp = await dl_client.get(video_url, headers={"Authorization": f"Bearer {PROXY_API_KEY}"})
            if dl_resp.status_code in (401, 403):
                dl_resp = await dl_client.get(video_url)
            if dl_resp.status_code >= 400 or len(dl_resp.content) < 1024:
                return False
            Path(out_mp4_path).write_bytes(dl_resp.content)
            return True

    async with httpx.AsyncClient(timeout=60.0) as client:
        create_data: dict[str, Any] | None = None
        for mode_name, body in candidates:
            print(f"Сцена #{scene.get('scene_number')} -> Seedance [{mode_name}] ({clip_sec}s)...", flush=True)
            resp = await client.post(f"{PROXY_BASE_URL}/videos", headers=headers, json=body)
            if resp.status_code < 400:
                create_data = resp.json()
                print(f"Сцена #{scene.get('scene_number')} принята с НАШИМ фото [{mode_name}]", flush=True)
                break
            print(f"Seedance отклонил [{mode_name}]: {resp.status_code} {resp.text[:220]}", flush=True)
            if resp.status_code not in (400, 422):
                return False

        if not create_data:
            return False

        job_id = _extract_job_id(create_data) or ""
        video_url = (
            _resolve_video_url(create_data, job_id)
            if _extract_status(create_data) in {"completed", "succeeded", "done", "success"}
            else None
        )

        if not video_url and job_id:
            deadline = time.monotonic() + MAX_POLL_SEC
            while time.monotonic() < deadline:
                await asyncio.sleep(POLL_INTERVAL_SEC)
                poll_resp = await client.get(f"{PROXY_BASE_URL}/videos/{job_id}", headers=headers)
                if poll_resp.status_code >= 400:
                    return False
                poll_data = poll_resp.json()
                status = _extract_status(poll_data)
                if status in {"failed", "error", "cancelled", "canceled"}:
                    print(f"Задача {job_id} failed: {json.dumps(poll_data, ensure_ascii=False)[:220]}", flush=True)
                    return False
                if status in {"completed", "succeeded", "done", "success"}:
                    video_url = _resolve_video_url(poll_data, job_id)
                    break

        if not video_url:
            return False

        async with httpx.AsyncClient(timeout=90.0, follow_redirects=True) as dl_client:
            dl_resp = await dl_client.get(video_url, headers={"Authorization": f"Bearer {PROXY_API_KEY}"})
            if dl_resp.status_code in (401, 403):
                dl_resp = await dl_client.get(video_url)
            if dl_resp.status_code >= 400 or len(dl_resp.content) < 1024:
                return False
            Path(out_mp4_path).write_bytes(dl_resp.content)
            return True


async def download_image(url: str, out_path: str) -> None:
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
        r = await client.get(url)
        r.raise_for_status()
        Path(out_path).write_bytes(r.content)


def _escape_drawtext(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "’")
        .replace("%", "\\%")
        .replace("[", "\\[")
        .replace("]", "\\]")
    )


def _find_cyrillic_font() -> str:
    for path in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
    ):
        if os.path.exists(path):
            return path
    return ""


def _wrap_lines(text: str, max_chars: int = 20, max_lines: int = 2) -> list[str]:
    clean = _strip_style_tags(text)
    words = [w for w in clean.split(" ") if w]
    if not words:
        return []
    lines: list[str] = []
    cur = ""
    for w in words:
        cand = f"{cur} {w}".strip() if cur else w
        if len(cand) <= max_chars:
            cur = cand
        else:
            if cur:
                lines.append(cur)
            cur = w[:max_chars]
            if len(lines) >= max_lines:
                break
    if cur and len(lines) < max_lines:
        lines.append(cur)
    return lines


def _build_subtitle_filters(text: str, seg_dur: float, font_arg: str) -> list[str]:
    words = [w for w in _strip_style_tags(text).split(" ") if w]
    if not words:
        return []
    chunks = [" ".join(words[i : i + 3]) for i in range(0, len(words), 3)]
    weights = [max(len(c), 4) for c in chunks]
    total_w = sum(weights)

    filters: list[str] = []
    cur_t = 0.0
    for idx, (chunk, w) in enumerate(zip(chunks, weights)):
        t0 = round(cur_t, 2)
        if idx == len(chunks) - 1:
            t1 = round(seg_dur, 2)
        else:
            cur_t += seg_dur * (w / total_w)
            t1 = round(min(cur_t, seg_dur), 2)

        lines = _wrap_lines(chunk, max_chars=20, max_lines=2)
        line_h = 30
        base_y = HEIGHT - 205 - max(len(lines) - 1, 0) * line_h
        for li, line in enumerate(lines):
            escaped = _escape_drawtext(line)
            y_pos = base_y + li * line_h
            filters.append(
                f"drawtext=text='{escaped}'{font_arg}:fontcolor=#FFE600:fontsize=22:"
                f"borderw=3:bordercolor=black@0.92:shadowcolor=black@0.75:shadowx=2:shadowy=2:"
                f"x=(w-text_w)/2:y={y_pos}:enable='between(t,{t0},{t1})'"
            )
    return filters


def render_photo_segment(
    img_path: str,
    audio_path: str,
    sub_text: str,
    dur: float,
    out_mp4: str,
    scene_idx: int,
    font_arg: str,
) -> None:
    frames = max(int(round(dur * FPS)), 12)
    mode = scene_idx % 3
    if mode == 0:
        zp = f"zoompan=z='min(zoom+0.0026,1.20)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s={WIDTH}x{HEIGHT}:fps={FPS}"
    elif mode == 1:
        zp = f"zoompan=z='1.14':x='(iw-iw/zoom)*on/{frames}':y='ih/2-(ih/zoom/2)':d={frames}:s={WIDTH}x{HEIGHT}:fps={FPS}"
    else:
        zp = f"zoompan=z='1.14':x='(iw-iw/zoom)*(1-on/{frames})':y='(ih-ih/zoom)*(on/{frames})':d={frames}:s={WIDTH}x{HEIGHT}:fps={FPS}"

    vf = [
        f"scale={WIDTH * 2}:{HEIGHT * 2}:force_original_aspect_ratio=increase,crop={WIDTH * 2}:{HEIGHT * 2}",
        zp,
        "eq=contrast=1.06:saturation=1.10",
    ]
    vf.extend(_build_subtitle_filters(sub_text, dur, font_arg))
    vf_chain = ",".join(vf)

    cmd = [
        "ffmpeg", "-y",
        "-loop", "1", "-i", img_path,
        "-i", audio_path,
        "-filter_complex", f"[0:v]{vf_chain}[v];[1:a]aresample=44100,apad[a]",
        "-map", "[v]", "-map", "[a]",
        "-t", f"{dur:.2f}",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "23", "-preset", "fast",
        "-c:a", "aac", "-b:a", "128k",
        out_mp4,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"FFmpeg photo segment error: {res.stderr[-500:]}")


def render_video_segment(
    raw_mp4: str,
    audio_path: str,
    sub_text: str,
    dur: float,
    out_mp4: str,
    font_arg: str,
) -> None:
    vf = [
        f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase,crop={WIDTH}:{HEIGHT}",
        f"fps={FPS}",
        "eq=contrast=1.06:saturation=1.10",
    ]
    vf.extend(_build_subtitle_filters(sub_text, dur, font_arg))
    vf_chain = ",".join(vf)

    cmd = [
        "ffmpeg", "-y",
        "-stream_loop", "-1", "-i", raw_mp4,
        "-i", audio_path,
        "-filter_complex", f"[0:v]{vf_chain}[v];[1:a]aresample=44100,apad[a]",
        "-map", "[v]", "-map", "[a]",
        "-t", f"{dur:.2f}",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "23", "-preset", "fast",
        "-c:a", "aac", "-b:a", "128k",
        out_mp4,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"FFmpeg video segment error: {res.stderr[-500:]}")


def concat_and_add_progress_bar(segment_paths: list[str], total_dur: float, final_mp4: str) -> None:
    list_file = final_mp4 + ".concat.txt"
    with open(list_file, "w", encoding="utf-8") as f:
        for p in segment_paths:
            f.write(f"file '{p}'\n")

    merged_mp4 = final_mp4 + ".merged.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", list_file, "-c", "copy", merged_mp4],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )

    progress_filter = (
        f"drawbox=x=0:y=0:w=iw:h=7:color=black@0.35:t=fill,"
        f"drawbox=x=0:y=0:w='iw*min(t/{max(total_dur, 0.1):.2f},1)':h=7:color=#00E5B0:t=fill"
    )
    res = subprocess.run(
        [
            "ffmpeg", "-y",
            "-i", merged_mp4,
            "-vf", progress_filter,
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "23", "-preset", "fast",
            "-c:a", "copy",
            "-movflags", "+faststart",
            final_mp4,
        ],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        raise RuntimeError(f"FFmpeg concat/progress error: {res.stderr[-500:]}")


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
        photo_catalog = await fetch_photo_catalog(PHOTO_LIMIT)
        if not photo_catalog:
            raise RuntimeError("В stock_media нет активных фото с public_url")

        scenes = await build_director_script_with_deepseek(draft, photo_catalog)
        font_path = _find_cyrillic_font()
        font_arg = f":fontfile='{_escape_drawtext(font_path)}'" if font_path else ""

        _log_step(f"Черновик #{DRAFT_ID}: {len(scenes)} сцен готово, фото в каталоге={len(photo_catalog)}", t0)

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            segment_paths: list[str] = []
            total_dur = 0.0
            ai_clips_used = 0

            for idx, scene in enumerate(scenes):
                if total_dur >= MAX_DURATION_SEC:
                    break

                aud_path = str(tmp / f"aud_{idx}.mp3")
                seg_dur = await synthesize_voice_clip(scene["voiceover"], aud_path)
                remaining = MAX_DURATION_SEC - total_dur
                if seg_dur > remaining:
                    seg_dur = max(remaining, 1.0)
                total_dur += seg_dur

                photo_url = scene.get("photo_url") or photo_catalog[idx % len(photo_catalog)]["url"]
                raw_img_path = str(tmp / f"photo_raw_{idx}.jpg")
                img_path = str(tmp / f"photo_9x16_{idx}.jpg")
                await download_image(photo_url, raw_img_path)
                photo_b64_uri = prepare_vertical_photo_and_b64(raw_img_path, img_path)

                seg_mp4 = str(tmp / f"seg_{idx}.mp4")
                sub_text = scene.get("subtitle") or scene["voiceover"]

                animated = False
                if ai_clips_used < MAX_AI_CLIPS:
                    ai_raw = str(tmp / f"ai_{idx}.mp4")
                    clip_len = min(max(int(round(seg_dur)), 3), AI_CLIP_SEC)
                    animated = await generate_scene_with_seedance(scene, ai_raw, clip_len, photo_b64_uri)
                    if animated:
                        ai_clips_used += 1
                        render_video_segment(ai_raw, aud_path, sub_text, seg_dur, seg_mp4, font_arg)

                if not animated:
                    render_photo_segment(img_path, aud_path, sub_text, seg_dur, seg_mp4, idx, font_arg)

                segment_paths.append(seg_mp4)
                _log_step(
                    f"Сцена {idx + 1}/{len(scenes)} готова ({seg_dur:.1f}s, {'Seedance' if animated else 'фото+пролёт'})",
                    t0,
                )

            final_mp4 = str(tmp / f"reels_{DRAFT_ID}.mp4")
            concat_and_add_progress_bar(segment_paths, total_dur, final_mp4)
            _log_step(f"Финальный Reels собран ({RESOLUTION}, {WIDTH}x{HEIGHT}, {total_dur:.1f}s)", t0)

            await send_telegram_video(
                final_mp4,
                f"Beaugen Reels • #{DRAFT_ID} • {RESOLUTION} • {len(segment_paths)} сцен • Seedance: {ai_clips_used} • {round(total_dur, 1)}s • Voice: {TTS_VOICE}",
            )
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
