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

SUPABASE_URL = os.environ["SUPABASE_URL"].strip().rstrip("/")
SUPABASE_KEY = os.environ["SUPABASE_KEY"].strip()
PROXY_API_KEY = os.environ["PROXY_API_KEY"].strip()
PROXY_BASE_URL = os.environ.get("PROXY_BASE_URL", "https://api.proxyapi.ru/v1").strip().rstrip("/")

BOT_TOKEN = os.environ["BOT_TOKEN"].strip()
DRAFT_ID = os.environ["DRAFT_ID"].strip()
CHAT_ID = os.environ["CHAT_ID"].strip()
PHOTO_LIMIT = max(int(os.environ.get("PHOTO_COUNT", "15")), 4)

# Тестовый режим 480p (480x854, 9:16)
PRIMARY_VIDEO_MODEL = os.environ.get("SEEDANCE_MODEL", "bytedance/seedance-2.0-mini").strip()
USE_AI_I2V_CLIPS = os.environ.get("USE_AI_I2V_CLIPS", "1").strip() == "1"
MAX_AI_CLIPS = max(int(os.environ.get("MAX_AI_CLIPS", "1")), 0)  # 1 AI-клип в тесте для экономии, остальное — динамичный монтаж ваших фото

MAX_DURATION_SEC = 30
AI_CLIP_SEC = 5
RESOLUTION = "480p"
WIDTH, HEIGHT = 480, 854
FPS = 24
ASPECT_RATIO = "9:16"
POLL_INTERVAL_SEC = 5.0
MAX_POLL_SEC = 300.0

# Озвучка: fish-audio/drama-3 через ProxyAPI + резерв на edge-tts / gTTS
TTS_MODEL = os.environ.get("TTS_MODEL", "fish-audio/drama-3").strip()
TTS_VOICE = os.environ.get("TTS_VOICE", "alloy").strip()
TTS_STYLE_PREFIX = os.environ.get(
    "TTS_STYLE_PREFIX",
    "[warm, energetic yet calm aesthetic clinic expert, crisp pacing]",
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


async def fetch_photo_catalog(limit: int = 15) -> list[dict[str, Any]]:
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
        catalog.append({"id": row.get("id"), "url": url, "tags": tags})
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
                vo = _strip_style_tags(str(item.get("voiceover") or "").strip())
                sub = _strip_style_tags(str(item.get("on_screen_text") or "").strip()) or vo
                if vo:
                    cleaned.append(
                        {
                            "scene_number": item.get("scene_number", idx),
                            "voiceover": vo,
                            "on_screen_text": sub,
                            "visual_hint": _strip_style_tags(str(item.get("visual_hint") or "").strip()),
                        }
                    )
        if cleaned:
            return cleaned[:6]

    fallback_text = (
        str(draft.get("tg_post") or "").strip()
        or str(draft.get("raw_input") or "").strip()
        or "Экспертный разбор ухода и эстетики от института красоты Beaugen."
    )
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", fallback_text) if s.strip()]
    return [
        {
            "scene_number": i + 1,
            "voiceover": sent,
            "on_screen_text": sent,
            "visual_hint": sent[:90],
        }
        for i, sent in enumerate((sentences or [fallback_text])[:5])
    ]


def _pick_scene_photos(
    scenes: list[dict[str, Any]],
    photo_catalog: list[dict[str, Any]],
) -> list[str]:
    if not photo_catalog:
        return []

    used: set[str] = set()
    picked: list[str] = []
    all_urls = [p["url"] for p in photo_catalog]

    for scene in scenes:
        context_words = set(
            re.findall(r"[a-zа-яё]{3,}", f"{scene.get('visual_hint', '')} {scene.get('voiceover', '')}".lower())
        )
        best_url = None
        best_score = -1
        for item in photo_catalog:
            url = item["url"]
            if url in used and len(used) < len(all_urls):
                continue
            tag_text = " ".join(str(t).lower() for t in (item.get("tags") or []))
            score = sum(1 for w in context_words if w in tag_text)
            if any(k in tag_text for k in ("интерьер", "клиник", "кабинет", "косметолог", "уход", "кожа")):
                score += 2
            if score > best_score:
                best_score = score
                best_url = url
        chosen = best_url or all_urls[len(picked) % len(all_urls)]
        used.add(chosen)
        picked.append(chosen)

    return picked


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
            async with httpx.AsyncClient(timeout=40.0) as client:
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
            ("ru-RU-DariyaNeural", "-3Hz", "+5%"),
            ("ru-RU-SvetlanaNeural", "-2Hz", "+5%"),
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


async def try_animate_photo_with_seedance(photo_url: str, hint: str, out_mp4_path: str) -> bool:
    """
    Пытается оживить КОНКРЕТНОЕ фото клиники (image-to-video) без звука и без текста в кадре.
    Если шлюз не принимает image-to-video параметры — возвращает False, чтобы использовать
    динамичный монтаж этого же реального фото через FFmpeg (и не рисовать чужой интерьер!).
    """
    prompt = (
        f"Animate this exact clinic photo with subtle, realistic slow push-in camera motion and gentle natural light shimmer. "
        f"Keep the exact same interior, furniture, colors, and objects from the input photo without changing the room. "
        f"Visual vibe: {hint[:80] or 'luxury aesthetic clinic'}. "
        f"Silent visual only. STRICTLY NO text, NO subtitles, NO captions, NO logos, NO watermarks."
    )
    headers = {
        "Authorization": f"Bearer {PROXY_API_KEY}",
        "Content-Type": "application/json",
    }

    # ТОЛЬКО варианты с передачей реального фото (без fallback на text-to-video!)
    candidates = [
        (
            "image_url+no_audio",
            {
                "model": PRIMARY_VIDEO_MODEL,
                "prompt": prompt,
                "image_url": photo_url,
                "duration": AI_CLIP_SEC,
                "resolution": RESOLUTION,
                "aspect_ratio": ASPECT_RATIO,
                "generate_audio": False,
            },
        ),
        (
            "image+no_audio",
            {
                "model": PRIMARY_VIDEO_MODEL,
                "prompt": prompt,
                "image": photo_url,
                "duration": AI_CLIP_SEC,
                "resolution": RESOLUTION,
                "aspect_ratio": ASPECT_RATIO,
                "generate_audio": False,
            },
        ),
        (
            "reference_images+no_audio",
            {
                "model": PRIMARY_VIDEO_MODEL,
                "prompt": prompt,
                "reference_images": [photo_url],
                "duration": AI_CLIP_SEC,
                "resolution": RESOLUTION,
                "aspect_ratio": ASPECT_RATIO,
                "generate_audio": False,
            },
        ),
    ]

    async with httpx.AsyncClient(timeout=45.0) as client:
        create_data: dict[str, Any] | None = None
        for mode_name, body in candidates:
            print(f"I2V попытка {PRIMARY_VIDEO_MODEL} [{mode_name}]...", flush=True)
            resp = await client.post(f"{PROXY_BASE_URL}/videos", headers=headers, json=body)
            if resp.status_code < 400:
                create_data = resp.json()
                print(f"I2V задача принята [{mode_name}]", flush=True)
                break
            print(f"I2V отклонён [{mode_name}]: {resp.status_code} {resp.text[:200]}", flush=True)
            if resp.status_code not in (400, 422):
                return False

        if not create_data:
            print("Seedance не принял I2V-поля — использую реальные фото напрямую через FFmpeg.", flush=True)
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
                    print(f"I2V задача {job_id} failed: {json.dumps(poll_data, ensure_ascii=False)[:250]}", flush=True)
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


def _chunk_adhd_subtitles(text: str, words_per_chunk: int = 3) -> list[str]:
    words = [w for w in re.sub(r"\s+", " ", text).strip().split(" ") if w]
    if not words:
        return []
    chunks = [" ".join(words[i : i + words_per_chunk]) for i in range(0, len(words), words_per_chunk)]
    return chunks


def _build_subtitle_filters(text: str, seg_dur: float, font_arg: str) -> list[str]:
    chunks = _chunk_adhd_subtitles(text, words_per_chunk=3)
    if not chunks:
        return []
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
        escaped = _escape_drawtext(chunk.upper())
        # Контрастные динамичные субтитры в стиле Shorts/Reels
        filters.append(
            f"drawtext=text='{escaped}'{font_arg}:fontcolor=#FFE600:fontsize=34:"
            f"borderw=4:bordercolor=black:shadowcolor=black@0.8:shadowx=2:shadowy=2:"
            f"x=(w-text_w)/2:y=h-250:enable='between(t,{t0},{t1})'"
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
    # Чередуем разные направления динамичного движения (СДВГ-ритм без статики)
    mode = scene_idx % 3
    if mode == 0:
        zp = f"zoompan=z='min(zoom+0.0028,1.22)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s={WIDTH}x{HEIGHT}:fps={FPS}"
    elif mode == 1:
        zp = f"zoompan=z='if(lte(zoom,1.0),1.18,max(1.0,zoom-0.0024))':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s={WIDTH}x{HEIGHT}:fps={FPS}"
    else:
        zp = f"zoompan=z='1.15':x='(iw-iw/zoom)*on/{frames}':y='ih/2-(ih/zoom/2)':d={frames}:s={WIDTH}x{HEIGHT}:fps={FPS}"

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
        "eq=contrast=1.05:saturation=1.08",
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

    # Тонкая изумрудная полоса прогресса удержания вверху экрана
    progress_filter = (
        f"drawbox=x=0:y=0:w=iw:h=8:color=black@0.35:t=fill,"
        f"drawbox=x=0:y=0:w='iw*min(t/{max(total_dur, 0.1):.2f},1)':h=8:color=#00E5B0:t=fill"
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
        scenes = _extract_scenes(draft)
        photo_catalog = await fetch_photo_catalog(PHOTO_LIMIT)
        if not photo_catalog:
            raise RuntimeError("В stock_media нет активных фото с public_url")
        scene_photos = _pick_scene_photos(scenes, photo_catalog)
        font_path = _find_cyrillic_font()
        font_arg = f":fontfile='{_escape_drawtext(font_path)}'" if font_path else ""

        _log_step(f"Черновик #{DRAFT_ID}: {len(scenes)} сцен, подобрано {len(scene_photos)} реальных фото", t0)

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            segment_paths: list[str] = []
            total_dur = 0.0
            ai_clips_used = 0

            for idx, (scene, photo_url) in enumerate(zip(scenes, scene_photos)):
                if total_dur >= MAX_DURATION_SEC:
                    break

                aud_path = str(tmp / f"aud_{idx}.mp3")
                seg_dur = await synthesize_voice_clip(scene["voiceover"], aud_path)
                remaining = MAX_DURATION_SEC - total_dur
                if seg_dur > remaining:
                    seg_dur = max(remaining, 1.0)
                total_dur += seg_dur

                img_path = str(tmp / f"photo_{idx}.jpg")
                await download_image(photo_url, img_path)

                seg_mp4 = str(tmp / f"seg_{idx}.mp4")
                sub_text = scene["on_screen_text"] or scene["voiceover"]

                animated = False
                if USE_AI_I2V_CLIPS and ai_clips_used < MAX_AI_CLIPS:
                    ai_raw = str(tmp / f"ai_{idx}.mp4")
                    animated = await try_animate_photo_with_seedance(photo_url, scene["visual_hint"], ai_raw)
                    if animated:
                        ai_clips_used += 1
                        render_video_segment(ai_raw, aud_path, sub_text, seg_dur, seg_mp4, font_arg)

                if not animated:
                    render_photo_segment(img_path, aud_path, sub_text, seg_dur, seg_mp4, idx, font_arg)

                segment_paths.append(seg_mp4)
                _log_step(
                    f"Сцена {idx + 1}/{len(scenes)} готова ({seg_dur:.1f}s, {'Seedance I2V' if animated else 'реальное фото + motion'})",
                    t0,
                )

            final_mp4 = str(tmp / f"reels_{DRAFT_ID}.mp4")
            concat_and_add_progress_bar(segment_paths, total_dur, final_mp4)
            _log_step(f"Финальный Reels собран ({RESOLUTION}, {WIDTH}x{HEIGHT}, {total_dur:.1f}s)", t0)

            await send_telegram_video(
                final_mp4,
                f"Beaugen Reels • #{DRAFT_ID} • {RESOLUTION} • {len(segment_paths)} сцен • I2V: {ai_clips_used} • {round(total_dur, 1)}s",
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
