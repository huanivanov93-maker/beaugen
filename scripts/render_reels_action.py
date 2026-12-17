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
PHOTO_LIMIT = max(int(os.environ.get("PHOTO_COUNT", "12")), 3)

# Видео: тестовый режим 480p и короткий лимит клипа для экономии бюджета
PRIMARY_VIDEO_MODEL = os.environ.get("SEEDANCE_MODEL", "bytedance/seedance-2.0-mini").strip()
FALLBACK_VIDEO_MODELS = [
    m.strip()
    for m in os.environ.get("FALLBACK_VIDEO_MODELS", "").split(",")
    if m.strip()
]

MAX_DURATION_SEC = 30
TEST_MAX_CLIP_SEC = 10
RESOLUTION = "480p"
ASPECT_RATIO = "9:16"
POLL_INTERVAL_SEC = 5.0
MAX_POLL_SEC = 420.0

# Озвучка: fish-audio/drama-3 через ProxyAPI + резерв на edge-tts / gTTS
TTS_MODEL = os.environ.get("TTS_MODEL", "fish-audio/drama-3").strip()
TTS_VOICE = os.environ.get("TTS_VOICE", "alloy").strip()
TTS_STYLE_PREFIX = os.environ.get(
    "TTS_STYLE_PREFIX",
    "[warm, calm, confident aesthetic clinic expert]",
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


def _pick_reference_photos(
    scenes: list[dict[str, Any]],
    photo_catalog: list[dict[str, Any]],
    max_refs: int = 2,
) -> list[str]:
    if not photo_catalog:
        return []

    context_words = set(
        re.findall(
            r"[a-zа-яё]{3,}",
            " ".join(
                f"{s.get('visual_hint', '')} {s.get('voiceover', '')}" for s in scenes
            ).lower(),
        )
    )

    scored: list[tuple[int, str]] = []
    for item in photo_catalog:
        url = str(item.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            continue
        tags = [str(t).lower() for t in (item.get("tags") or [])]
        tag_text = " ".join(tags)
        score = sum(1 for w in context_words if w in tag_text)
        if any(k in tag_text for k in ("интерьер", "клиник", "кабинет", "косметолог", "уход", "кожа")):
            score += 2
        scored.append((score, url))

    scored.sort(key=lambda x: x[0], reverse=True)
    picked: list[str] = []
    for _, u in scored:
        if u not in picked:
            picked.append(u)
        if len(picked) >= max_refs:
            break
    return picked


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
                cleaned.append(
                    {
                        "scene_number": item.get("scene_number", idx),
                        "duration_sec": item.get("duration_sec", 5),
                        "voiceover": vo,
                        "on_screen_text": sub,
                        "visual_hint": _strip_style_tags(str(item.get("visual_hint") or "").strip()),
                    }
                )
        if cleaned:
            return cleaned

    fallback_text = (
        str(draft.get("tg_post") or "").strip()
        or str(draft.get("raw_input") or "").strip()
        or "Экспертный разбор ухода и эстетики от института красоты Beaugen в 2026 году."
    )
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", fallback_text) if s.strip()]
    if not sentences:
        sentences = [fallback_text]

    return [
        {
            "scene_number": i + 1,
            "duration_sec": 5,
            "voiceover": sent,
            "on_screen_text": sent,
            "visual_hint": sent[:90],
        }
        for i, sent in enumerate(sentences[:6])
    ]


def _build_voiceover_script(scenes: list[dict[str, Any]], max_chars: int = 360) -> str:
    parts = [str(s.get("voiceover") or "").strip() for s in scenes if str(s.get("voiceover") or "").strip()]
    text = _strip_style_tags(" ".join(parts))
    if not text:
        return "Рассказываем о бережном уходе и современных процедурах в институте красоты Beaugen."
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars]
    last_punct = max(cut.rfind("."), cut.rfind("!"), cut.rfind("?"))
    if last_punct > 100:
        return cut[: last_punct + 1].strip()
    last_space = cut.rfind(" ")
    return (cut[:last_space] if last_space > 70 else cut).strip() + "."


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
    return max(float(probe.stdout.strip()), 1.0)


async def synthesize_voice(script_text: str, audio_path: str) -> float:
    tts_ok = False

    # 1. Основной TTS через ProxyAPI (по умолчанию fish-audio/drama-3)
    if PROXY_API_KEY and TTS_MODEL:
        styled_input = f"{TTS_STYLE_PREFIX} {script_text}".strip() if TTS_STYLE_PREFIX else script_text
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
                if resp.status_code < 400 and len(resp.content) > 1024:
                    Path(audio_path).write_bytes(resp.content)
                    print(f"Озвучка готова через ProxyAPI ({TTS_MODEL}, voice={TTS_VOICE})", flush=True)
                    tts_ok = True
                else:
                    print(f"ProxyAPI TTS ({resp.status_code}): {resp.text[:250]}", flush=True)
        except Exception as exc:
            print(f"Ошибка ProxyAPI TTS ({TTS_MODEL}): {exc}", flush=True)

    # 2. Резерв: edge-tts с мягкой настройкой pitch/rate
    if not tts_ok:
        edge_voices = [
            ("ru-RU-DariyaNeural", "-4Hz", "-3%"),
            ("ru-RU-SvetlanaNeural", "-2Hz", "-2%"),
            ("ru-RU-DmitryNeural", "-3Hz", "-2%"),
        ]
        for voice, pitch, rate in edge_voices:
            for attempt in range(2):
                try:
                    communicate = edge_tts.Communicate(script_text, voice=voice, rate=rate, pitch=pitch)
                    with open(audio_path, "wb") as f:
                        async for chunk in communicate.stream():
                            if chunk["type"] == "audio":
                                f.write(chunk["data"])
                    if os.path.exists(audio_path) and os.path.getsize(audio_path) > 1024:
                        print(f"Озвучка готова через edge-tts ({voice}, pitch={pitch}, rate={rate})", flush=True)
                        tts_ok = True
                        break
                except Exception as exc:
                    print(f"edge-tts ({voice}, попытка {attempt + 1}) ошибка: {exc}", flush=True)
                    await asyncio.sleep(1.0)
            if tts_ok:
                break

    # 3. Крайний резерв: gTTS
    if not tts_ok:
        from gtts import gTTS

        print("Переключаюсь на резервный gTTS...", flush=True)
        gTTS(text=script_text, lang="ru").save(audio_path)

    raw_dur = _probe_media_duration(audio_path)
    capped_dur = min(max(raw_dur, 5.0), float(MAX_DURATION_SEC))
    if raw_dur > MAX_DURATION_SEC:
        trimmed_path = audio_path + ".trim.mp3"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-i",
                audio_path,
                "-t",
                str(MAX_DURATION_SEC),
                "-c:a",
                "copy",
                trimmed_path,
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        os.replace(trimmed_path, audio_path)
    return capped_dur


def build_calm_viral_seedance_prompt(
    scenes: list[dict[str, Any]],
    photo_catalog: list[dict[str, Any]],
    ref_urls: list[str],
    duration_sec: int,
) -> str:
    tags_summary = []
    for item in photo_catalog[:10]:
        tags = item.get("tags") or []
        if tags:
            tags_summary.append(", ".join(tags[:4]))
    visual_motifs = (
        "; ".join(tags_summary)
        if tags_summary
        else "serene aesthetic clinic interior, glowing healthy skin, soft skincare textures"
    )

    shot_count = 3 if duration_sec <= 15 else 4
    step = duration_sec / shot_count
    shots: list[str] = []

    motions = [
        "very slow smooth push-in camera movement with calm unhurried pace",
        "gentle slow lateral pan across the real clinic interior and lighting",
        "gradual unhurried zoom-in preserving interior details and depth of field",
        "calm slow pull-back with soft natural lighting and tranquil rhythm",
    ]

    for i in range(shot_count):
        t_start = round(i * step, 1)
        t_end = round(min((i + 1) * step, float(duration_sec)), 1)
        scene = scenes[min(i, len(scenes) - 1)]
        hint = re.sub(r"\s+", " ", (scene.get("visual_hint") or scene.get("voiceover") or "").strip())[:90]
        shots.append(
            f"{t_start}-{t_end}s: {motions[i % len(motions)]}, match the provided reference clinic interior "
            f"and visual style, focus on {hint or visual_motifs}."
        )

    ref_note = (
        f"Base the setting, interior design, props, and visual atmosphere strictly on the provided reference photo(s) ({len(ref_urls)} reference image(s)). "
        if ref_urls
        else ""
    )

    prompt = (
        f"Vertical 9:16 video (2026 aesthetic) for Beaugen beauty & medical aesthetics clinic. "
        f"{ref_note}"
        f"Calm, unhurried pacing with smooth slow camera motion so subtitles are easy to read. "
        f"Clean white, ivory, and deep emerald-teal (#008577) visual atmosphere. Motifs: {visual_motifs}. "
        f"Timeline ({duration_sec}s): " + " ".join(shots) + " "
        f"Strict rule: NO text, NO subtitles, NO captions, NO letters, NO numbers, NO logos, "
        f"NO watermarks anywhere in the video frame."
    )
    return prompt[:1850]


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

    if job_id:
        return f"{PROXY_BASE_URL}/videos/{job_id}/content?index=0"
    return None


def _build_candidate_bodies(
    model: str,
    prompt: str,
    duration_sec: int,
    ref_urls: list[str],
) -> list[tuple[str, dict[str, Any]]]:
    first_ref = ref_urls[0] if ref_urls else None
    candidates: list[tuple[str, dict[str, Any]]] = []

    if first_ref:
        candidates.append(
            (
                "ref_image_url+480p",
                {
                    "model": model,
                    "prompt": prompt,
                    "image_url": first_ref,
                    "duration": duration_sec,
                    "resolution": RESOLUTION,
                    "aspect_ratio": ASPECT_RATIO,
                    "generate_audio": True,
                },
            )
        )
        candidates.append(
            (
                "ref_images_list+480p",
                {
                    "model": model,
                    "prompt": prompt,
                    "reference_images": ref_urls[:2],
                    "duration": duration_sec,
                    "resolution": RESOLUTION,
                    "aspect_ratio": ASPECT_RATIO,
                },
            )
        )

    candidates.append(
        (
            "text+480p+duration",
            {
                "model": model,
                "prompt": prompt,
                "duration": duration_sec,
                "resolution": RESOLUTION,
                "aspect_ratio": ASPECT_RATIO,
                "generate_audio": True,
            },
        )
    )
    candidates.append(
        (
            "text+480p+aspect",
            {
                "model": model,
                "prompt": prompt,
                "duration": duration_sec,
                "resolution": RESOLUTION,
                "aspect_ratio": ASPECT_RATIO,
            },
        )
    )
    candidates.append(
        (
            "text+480x854_size",
            {
                "model": model,
                "prompt": prompt,
                "seconds": str(duration_sec),
                "size": "480x854",
            },
        )
    )
    candidates.append(
        (
            "text_minimal",
            {
                "model": model,
                "prompt": prompt,
            },
        )
    )
    return candidates


async def generate_video_with_references(
    prompt: str,
    out_mp4_path: str,
    duration_sec: int,
    ref_urls: list[str],
) -> str:
    headers = {
        "Authorization": f"Bearer {PROXY_API_KEY}",
        "Content-Type": "application/json",
    }

    test_dur = min(max(int(duration_sec), 5), TEST_MAX_CLIP_SEC)
    models_to_try = [PRIMARY_VIDEO_MODEL] + [m for m in FALLBACK_VIDEO_MODELS if m != PRIMARY_VIDEO_MODEL]

    async with httpx.AsyncClient(timeout=60.0) as client:
        create_data: dict[str, Any] | None = None
        used_model = PRIMARY_VIDEO_MODEL
        used_mode = ""
        last_err = ""

        for model in models_to_try:
            for mode_name, body in _build_candidate_bodies(model, prompt, test_dur, ref_urls):
                print(
                    f"Модель {model} [{mode_name}]: ключи={list(body.keys())}, dur={test_dur}s, res={RESOLUTION}...",
                    flush=True,
                )
                resp = await client.post(f"{PROXY_BASE_URL}/videos", headers=headers, json=body)
                if resp.status_code < 400:
                    create_data = resp.json()
                    used_model = model
                    used_mode = mode_name
                    break
                last_err = f"({resp.status_code}): {resp.text[:400]}"
                print(f"Отклонено [{model} / {mode_name}]: {last_err}", flush=True)
                if resp.status_code not in (400, 422):
                    raise RuntimeError(f"Ошибка создания задачи видео {last_err}")
            if create_data is not None:
                break

        if create_data is None:
            raise RuntimeError(
                f"Ни один вариант запроса видео не прошёл. Последняя ошибка: {last_err}"
            )

        print(f"Задача принята: модель={used_model}, режим={used_mode}", flush=True)
        job_id = _extract_job_id(create_data) or ""
        video_url = (
            _resolve_video_url(create_data, job_id)
            if _extract_status(create_data) in {"completed", "succeeded", "done", "success"}
            else None
        )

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
                        f"Задача {job_id} завершилась со статусом '{status}': "
                        f"{json.dumps(poll_data, ensure_ascii=False)[:500]}"
                    )
                if status in {"completed", "succeeded", "done", "success"}:
                    video_url = _resolve_video_url(poll_data, job_id)
                    break

                print(f"Задача {job_id} в процессе (status={status or 'pending'})...", flush=True)

            if not video_url:
                raise RuntimeError(
                    f"Не удалось получить ссылку на видео ({job_id}): "
                    f"{json.dumps(last_poll_data or create_data, ensure_ascii=False)[:600]}"
                )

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

    return f"{used_model} ({used_mode})"


def _wrap_cyrillic_lines(text: str, max_chars: int = 24, max_lines: int = 3) -> list[str]:
    clean = re.sub(r"\s+", " ", text).strip()
    if not clean:
        return []
    words = clean.split(" ")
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
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            return path
    return ""


def _has_stream(path: str, stream_type: str) -> bool:
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            stream_type,
            "-show_entries",
            "stream=index",
            "-of",
            "csv=p=0",
            path,
        ],
        capture_output=True,
        text=True,
    )
    return bool(probe.stdout.strip())


def compose_final_reels(
    raw_mp4_path: str,
    audio_path: str,
    scenes: list[dict[str, Any]],
    final_mp4_path: str,
    target_duration_sec: float,
) -> None:
    dur = min(max(float(target_duration_sec), 5.0), float(MAX_DURATION_SEC))

    sub_texts = [
        str(s.get("on_screen_text") or s.get("voiceover") or "").strip()
        for s in scenes
        if str(s.get("on_screen_text") or s.get("voiceover") or "").strip()
    ]
    if not sub_texts:
        sub_texts = ["Beaugen • Институт красоты"]

    max_blocks = min(len(sub_texts), max(2, int(dur // 4)))
    selected_subs = sub_texts[:max_blocks]
    seg_dur = dur / len(selected_subs)

    font_path = _find_cyrillic_font()
    font_arg = f":fontfile='{_escape_drawtext(font_path)}'" if font_path else ""

    vf_parts: list[str] = [
        "scale=480:854:force_original_aspect_ratio=decrease,pad=480:854:(ow-iw)/2:(oh-ih)/2:color=#182221",
        "fps=24",
    ]

    box_h = 170
    box_y = 854 - box_h - 95
    vf_parts.append(f"drawbox=x=24:y={box_y}:w=432:h={box_h}:color=0x182221@0.70:t=fill")

    for idx, raw_line in enumerate(selected_subs):
        t0 = round(idx * seg_dur, 2)
        t1 = round((idx + 1) * seg_dur, 2) if idx < len(selected_subs) - 1 else round(dur, 2)
        wrapped = _wrap_cyrillic_lines(raw_line, max_chars=24, max_lines=3)
        for line_i, line_str in enumerate(wrapped):
            y_pos = box_y + 18 + line_i * 42
            escaped = _escape_drawtext(line_str)
            vf_parts.append(
                f"drawtext=text='{escaped}'{font_arg}:fontcolor=white:fontsize=27:"
                f"x=(w-text_w)/2:y={y_pos}:enable='between(t,{t0},{t1})'"
            )

    vf_chain = ",".join(vf_parts)

    if _has_stream(raw_mp4_path, "a"):
        cmd = [
            "ffmpeg",
            "-y",
            "-stream_loop",
            "-1",
            "-i",
            raw_mp4_path,
            "-i",
            audio_path,
            "-filter_complex",
            f"[0:v]{vf_chain}[v];[0:a]volume=0.15[va];[1:a]volume=1.0[aa];[va][aa]amix=inputs=2:duration=shortest[a]",
            "-map",
            "[v]",
            "-map",
            "[a]",
            "-t",
            str(dur),
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-crf",
            "24",
            "-preset",
            "fast",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            final_mp4_path,
        ]
    else:
        cmd = [
            "ffmpeg",
            "-y",
            "-stream_loop",
            "-1",
            "-i",
            raw_mp4_path,
            "-i",
            audio_path,
            "-vf",
            vf_chain,
            "-map",
            "0:v",
            "-map",
            "1:a",
            "-t",
            str(dur),
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-crf",
            "24",
            "-preset",
            "fast",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-shortest",
            "-movflags",
            "+faststart",
            final_mp4_path,
        ]

    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"Ошибка сборки видео в FFmpeg: {res.stderr[-600:]}")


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
        ref_urls = _pick_reference_photos(scenes, photo_catalog, max_refs=2)
        script_text = _build_voiceover_script(scenes)
        _log_step(
            f"Черновик #{DRAFT_ID}: {len(scenes)} сцен, референсов={len(ref_urls)}, текст озвучки={len(script_text)} симв.",
            t0,
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = Path(tmp_dir)
            audio_path = str(tmp / "voice.mp3")
            raw_mp4 = str(tmp / "raw_seedance.mp4")
            final_mp4 = str(tmp / f"reels_{DRAFT_ID}.mp4")

            voice_dur = await synthesize_voice(script_text, audio_path)
            _log_step(f"Озвучка готова ({voice_dur:.1f}s)", t0)

            prompt = build_calm_viral_seedance_prompt(scenes, photo_catalog, ref_urls, int(round(voice_dur)))
            used_info = await generate_video_with_references(prompt, raw_mp4, int(round(voice_dur)), ref_urls)
            _log_step(f"Видео получено [{used_info}]", t0)

            compose_final_reels(raw_mp4, audio_path, scenes, final_mp4, voice_dur)
            _log_step(f"Готов тестовый Reels ({RESOLUTION}, 9:16, {round(voice_dur, 1)}s)", t0)

            await send_telegram_video(
                final_mp4,
                f"Beaugen Reels • #{DRAFT_ID} • {RESOLUTION} • {used_info} • TTS: {TTS_MODEL}",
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
