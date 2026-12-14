import os
import subprocess
import edge_tts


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


async def build_reels_video(
    scenes: list[dict],
    video_clips: list[str],
    output_path: str,
) -> str:
    """
    Собирает вертикальный ролик 1080x1920 с субтитрами через ffmpeg.
    Озвучку через edge-tts подключает при успехе, а при 403/ошибке собирает видео без падения бота.
    """
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    audio_path = f"{output_path}.mp3"
    subs_path = f"{output_path}.srt"

    voice_text = " ".join(
        str(s.get("voiceover", "")).strip() for s in scenes if str(s.get("voiceover", "")).strip()
    )
    if not voice_text:
        voice_text = "Подробный разбор ухода за кожей от клиники Beaugen."

    has_audio = await _synthesize_voice(voice_text, audio_path)
    total_duration = _build_srt_from_scenes(scenes, subs_path)

    valid_clips = [c for c in video_clips if c and os.path.exists(c)]
    escaped_subs = subs_path.replace(":", "\\:").replace("'", "\\'")
    vf_filter = (
        "scale=1080:1920:force_original_aspect_ratio=increase,"
        "crop=1080:1920,"
        f"subtitles='{escaped_subs}':force_style='FontName=DejaVu Sans,FontSize=18,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BorderStyle=3,Outline=2,Alignment=10'"
    )

    if valid_clips:
        concat_list = f"{output_path}.txt"
        with open(concat_list, "w", encoding="utf-8") as f:
            for clip in valid_clips:
                f.write(f"file '{os.path.abspath(clip)}'\n")
        video_inputs = ["-stream_loop", "-1", "-f", "concat", "-safe", "0", "-i", concat_list]
    else:
        video_inputs = ["-f", "lavfi", "-i", f"color=c=#1b1719:s=1080x1920:d={total_duration}:r=25"]

    if has_audio:
        cmd = [
            "ffmpeg",
            "-y",
            *video_inputs,
            "-i",
            audio_path,
            "-t",
            str(total_duration),
            "-vf",
            vf_filter,
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "26",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            output_path,
        ]
    else:
        cmd = [
            "ffmpeg",
            "-y",
            *video_inputs,
            "-t",
            str(total_duration),
            "-vf",
            vf_filter,
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "26",
            "-an",
            output_path,
        ]

    subprocess.run(cmd, check=True)
    return output_path
