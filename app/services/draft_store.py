import logging
import os
from typing import Any

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

_MEMORY_FALLBACK: dict[str, dict[str, Any]] = {}


def _supabase_enabled() -> bool:
    return bool(settings.SUPABASE_URL.strip() and settings.SUPABASE_KEY.strip())


def _base_endpoint() -> str:
    return f"{settings.SUPABASE_URL.rstrip('/')}/rest/v1/smm_drafts"


def _headers(prefer: str | None = None) -> dict[str, str]:
    headers = {
        "apikey": settings.SUPABASE_KEY,
        "Authorization": f"Bearer {settings.SUPABASE_KEY}",
        "Content-Type": "application/json",
    }
    if prefer:
        headers["Prefer"] = prefer
    return headers


def cleanup_render_files(video_path: str | None) -> None:
    if not video_path:
        return
    for candidate in (
        video_path,
        f"{video_path}.mp3",
        f"{video_path}.srt",
        f"{video_path}.txt",
    ):
        try:
            if os.path.exists(candidate):
                os.remove(candidate)
        except OSError:
            pass


async def save_draft(draft: dict[str, Any]) -> None:
    draft_id = str(draft["draft_id"])
    payload = {
        "draft_id": draft_id,
        "source_type": str(draft.get("source_type", "team_note")),
        "raw_input": str(draft.get("raw_input", "")),
        "tg_post": str(draft.get("tg_post", "")),
        "reels": draft.get("reels") if isinstance(draft.get("reels"), dict) else {},
        "video_path": draft.get("video_path"),
    }

    if not _supabase_enabled():
        _MEMORY_FALLBACK[draft_id] = payload
        return

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                _base_endpoint(),
                headers=_headers("resolution=merge-duplicates,return=minimal"),
                json=payload,
            )
            resp.raise_for_status()
    except Exception as exc:
        logger.warning("Supabase save_draft fallback to memory for %s: %s", draft_id, exc)
        _MEMORY_FALLBACK[draft_id] = payload


async def get_draft(draft_id: str) -> dict[str, Any] | None:
    if not _supabase_enabled():
        return _MEMORY_FALLBACK.get(draft_id)

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                _base_endpoint(),
                headers=_headers(),
                params={"draft_id": f"eq.{draft_id}", "select": "*"},
            )
            resp.raise_for_status()
            rows = resp.json()
            if isinstance(rows, list) and rows:
                return rows[0]
    except Exception as exc:
        logger.warning("Supabase get_draft fallback to memory for %s: %s", draft_id, exc)

    return _MEMORY_FALLBACK.get(draft_id)


async def delete_draft(draft_id: str) -> None:
    existing = _MEMORY_FALLBACK.pop(draft_id, None)
    if existing:
        cleanup_render_files(existing.get("video_path"))

    if not _supabase_enabled():
        return

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.delete(
                _base_endpoint(),
                headers=_headers("return=minimal"),
                params={"draft_id": f"eq.{draft_id}"},
            )
            resp.raise_for_status()
    except Exception as exc:
        logger.warning("Supabase delete_draft failed for %s: %s", draft_id, exc)
