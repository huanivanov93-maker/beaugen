import os
import shutil
import subprocess
import tempfile
import logging
import httpx
import edge_tts

logger = logging.getLogger(__name__)


def _format_srt_time(seconds: float) -> str:
    if seconds < 0:
        seconds = 0.0
    total_ms = int(round(seconds * 1000))
    hours = total_ms // 3_600_000
    minutes = (total_ms % 3_600_000) // 60_000
    secs = (total_ms % 60_000) // 1000
    millis = total_ms % 1000
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def _build_srt_from_scenes(scenes: list[dict], srt_path: str) -> float:
    cursor = 0.0
    lines: list[str] = []
    idx = 1

    for scene in scenes:
        duration = float(scene.get("duration_sec", 4))
        subtitle = str(scene.get("subtitle", "")).strip() or str(scene.get("voiceover", "")).strip()
        if subtitle:
            start_str = _format_srt_time(cursor)
            end_str = _format_srt_time(cursor + duration)
            lines.append(f"{idx}\n{start_str} --> {end_str}\n{subtitle}\n")
            idx += 1
        cursor += duration

    with open(srt_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    return max(cursor, 5.0)


async def _synthesize_voice(voice_text: str, audio_path: str) -> bool:
    try:
        communicate = edge_tts.Communicate(voice_text, voice="ru-RU-SvetlanaNeural", rate="+5%")
        with open(audio_path, "wb") as audio_file:
            async for chunk in communicate.stream():
                if chunk["type"] == "audio":
                    audio_file.write(chunk["data"])
        return os.path.exists(audio_path) and os.path.getsize(audio_path) > 0
    except Exception:
        return False


def _download_photo(url: str, dest_path: str) -> bool:
    try:
        with httpx.Client(timeout=30.0, follow_redirects=True) as client:
            resp = client.get(url)
            resp.raise_for_status()
            with open(dest_path, "wb") as f:
                f.write(resp.content)
        return os.path.exists(dest_path) and os.path.getsize(dest_path) > 0
    except Exception as exc:
        logger.warning("Не удалось скачать фото %s: %s", url, exc)
        return False


def _photo_to_clip(photo_path: str, clip_path: str, duration_sec: float = 4.0) -> bool:
    frames = max(int(round(duration_sec * 25)), 25)
    cmd = [
        "ffmpeg",
        "-y",
        "-threads", "2",
        "-loop", "1",
        "-i", photo_path,
        "-vf",
        (
            f"scale=1440:2560:force_original_aspect_ratio=increase,"
            f"crop=1440:2560,"
            f"zoompan=z='min(zoom+0.0015,1.15)':d={frames}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s=720x1280:fps=25,"
            f"format=yuv420p"
        ),
        "-t", str(duration_sec),
        "-c:v", "libx264",
        "-preset", "ultrafast",
        "-crf", "28",
        "-threads", "2",
        "-an",
        clip_path,
    ]
    try:
        subprocess.run(cmd, check=True, timeout=60)
        return os.path.exists(clip_path) and os.path.getsize(clip_path) > 0
    except Exception as exc:
        logger.warning("Не удалось сделать клип из фото %s: %s", photo_path, exc)
        return False


async def build_reels_video(
    scenes: list[dict],
    video_clips: list[str],
    output_path: str,
    photo_urls: list[str] | None = None,
) -> str:
    """
    Собирает вертикальный ролик 720x1280 с субтитрами через ffmpeg.
    Использует локальные видеоклипы и/или фото из public_url (с лёгким зумом).
    """
    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    audio_path = f"{output_path}.mp3"
    subs_path = f"{output_path}.srt"
    temp_dir = tempfile.mkdtemp(prefix="beaugen_vb_")

    voice_text = " ".join(
        str(s.get("voiceover", "")).strip() for s in scenes if str(s.get("voiceover", "")).strip()
    )
    if not voice_text:
        voice_text = "Подробный разбор ухода за кожей от клиники Beaugen."

    has_audio = await _synthesize_voice(voice_text, audio_path)
    total_duration = _build_srt_from_scenes(scenes, subs_path)

    valid_clips: list[str] = [c for c in (video_clips or []) if c and os.path.exists(c)]

    if photo_urls:
        per_photo_dur = max(2.5, min(5.0, total_duration / max(len(photo_urls), 1)))
        for idx, url in enumerate(photo_urls):
            if not url:
                continue
            ext = os.path.splitext(url.split("?")[0])[1].lower() or ".jpg"
            img_path = os.path.join(temp_dir, f"photo_{idx}{ext}")
            clip_path = os.path.join(temp_dir, f"clip_{idx}.mp4")
            if _download_photo(url, img_path) and _photo_to_clip(img_path, clip_path, per_photo_dur):
                valid_clips.append(clip_path)

    escaped_subs = subs_path.replace(":", "\\:").replace("'", "\\'")
    vf_filter = (
        "scale=720:1280:force_original_aspect_ratio=increase,"
        "crop=720:1280,"
        f"subtitles='{escaped_subs}':force_style='FontName=DejaVu Sans,FontSize=14,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BorderStyle=3,Outline=1,Alignment=10'"
    )

    concat_list = f"{output_path}.txt"
    try:
        if valid_clips:
            with open(concat_list, "w", encoding="utf-8") as f:
                for clip in valid_clips:
                    f.write(f"file '{os.path.abspath(clip)}'\n")
            video_inputs = ["-stream_loop", "-1", "-f", "concat", "-safe", "0", "-i", concat_list]
        else:
            video_inputs = ["-f", "lavfi", "-i", f"color=c=#1b1719:s=720x1280:d={total_duration}:r=25"]

        cmd = [
            "ffmpeg",
            "-y",
            "-threads", "2",
            *video_inputs,
        ]
        if has_audio:
            cmd.extend(["-i", audio_path])

        cmd.extend([
            "-t", str(total_duration),
            "-vf", vf_filter,
            "-c:v", "libx264",
            "-preset", "ultrafast",
            "-crf", "28",
            "-threads", "2",
        ])

        if has_audio:
            cmd.extend(["-c:a", "aac", "-b:a", "96k"])
        else:
            cmd.append("-an")

        cmd.append(output_path)
        subprocess.run(cmd, check=True, timeout=120)
    except Exception as exc:
        logger.warning("ffmpeg failed: %s", exc)
        raise
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
        for temp_file in (concat_list, audio_path, subs_path):
            if os.path.exists(temp_file):
                try:
                    os.remove(temp_file)
                except OSError:
                    pass

    return output_path
