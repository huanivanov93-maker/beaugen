import asyncio
import json
import os
import re

import httpx

SUPABASE_URL = os.environ["SUPABASE_URL"].strip().rstrip("/")
SUPABASE_KEY = os.environ["SUPABASE_KEY"].strip()
PROXY_API_KEY = os.environ["PROXY_API_KEY"].strip()
PROXY_BASE_URL = os.environ.get("PROXY_BASE_URL", "https://api.proxyapi.ru/v1").strip().rstrip("/")

VISION_MODELS = [
    "google/gemini-3.5-flash-lite",
    "claude-sonnet-4-6",
]


def _headers_sb() -> dict[str, str]:
    return {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json",
    }


async def fetch_untagged_photos(client: httpx.AsyncClient) -> list[dict]:
    r = await client.get(
        f"{SUPABASE_URL}/rest/v1/stock_media",
        params={
            "select": "id,public_url,file_name,tags",
            "media_type": "eq.photo",
            "is_active": "eq.true",
            "public_url": "not.is.null",
            "limit": "500",
        },
        headers=_headers_sb(),
    )
    r.raise_for_status()
    rows = r.json()
    return [
        row for row in rows
        if row.get("public_url") and not (row.get("tags") or [])
    ]


def _parse_tags(raw: str) -> list[str]:
    text = raw.strip()
    match = re.search(r"\[.*?\]", text, re.DOTALL)
    if match:
        try:
            arr = json.loads(match.group(0))
            if isinstance(arr, list):
                return [str(t).strip().lower() for t in arr if str(t).strip()][:10]
        except json.JSONDecodeError:
            pass
    parts = [p.strip(" -•\"'").lower() for p in re.split(r"[,;\n]+", text)]
    return [p for p in parts if 2 <= len(p) <= 40][:10]


async def describe_image(client: httpx.AsyncClient, image_url: str) -> list[str]:
    prompt = (
        "Опиши это фото для стока эстетической клиники Beaugen. "
        "Верни ТОЛЬКО JSON-массив из 5–8 коротких русских тегов (по 1–3 слова), "
        "отражающих что на фото: процедура, часть тела, аппарат, врач/пациент, настроение, цвет. "
        'Пример: ["косметолог", "уход за лицом", "светлый кабинет", "крупный план", "сыворотка"]'
    )
    headers = {
        "Authorization": f"Bearer {PROXY_API_KEY}",
        "Content-Type": "application/json",
    }
    for model in VISION_MODELS:
        try:
            resp = await client.post(
                f"{PROXY_BASE_URL}/chat/completions",
                headers=headers,
                json={
                    "model": model,
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": prompt},
                                {"type": "image_url", "image_url": {"url": image_url}},
                            ],
                        }
                    ],
                    "temperature": 0.2,
                },
            )
            resp.raise_for_status()
            content = resp.json()["choices"][0]["message"]["content"]
            tags = _parse_tags(content)
            if tags:
                return tags
        except Exception as exc:
            print(f"  [{model}] ошибка для {image_url}: {exc}")
    return []


async def update_tags(client: httpx.AsyncClient, row_id, tags: list[str]) -> None:
    r = await client.patch(
        f"{SUPABASE_URL}/rest/v1/stock_media",
        params={"id": f"eq.{row_id}"},
        headers={**_headers_sb(), "Prefer": "return=minimal"},
        json={"tags": tags},
    )
    r.raise_for_status()


async def main() -> None:
    async with httpx.AsyncClient(timeout=45.0) as client:
        rows = await fetch_untagged_photos(client)
        print(f"Найдено фото без тегов: {len(rows)}")
        for idx, row in enumerate(rows, start=1):
            url = str(row["public_url"]).strip()
            tags = await describe_image(client, url)
            if tags:
                await update_tags(client, row["id"], tags)
                print(f"[{idx}/{len(rows)}] id={row['id']} -> {tags}")
            else:
                print(f"[{idx}/{len(rows)}] id={row['id']} -> не удалось получить теги")
            await asyncio.sleep(0.4)


if __name__ == "__main__":
    asyncio.run(main())
