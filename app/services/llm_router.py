from enum import Enum
from openai import AsyncOpenAI

from app.config import settings


class TaskComplexity(str, Enum):
    SIMPLE_TEXT = "simple_text"
    MEDICAL_TREND = "medical_trend"
    VIRAL_VIDEO = "viral_video"


MODEL_ROUTING: dict[TaskComplexity, list[str]] = {
    TaskComplexity.SIMPLE_TEXT: [
        "deepseek-chat",
        "deepseek-reasoner",
        "gpt-4o-mini",
    ],
    TaskComplexity.MEDICAL_TREND: [
        "claude-sonnet-4-6",
        "claude-sonnet-4-5",
        "deepseek-reasoner",
    ],
    TaskComplexity.VIRAL_VIDEO: [
        "claude-opus-4-6",
        "gemini-2.5-pro",
        "claude-sonnet-4-6",
    ],
}

client = AsyncOpenAI(
    api_key=settings.PROXY_API_KEY,
    base_url=settings.PROXY_BASE_URL,
)


async def generate_with_routing(
    complexity: TaskComplexity,
    system_prompt: str,
    user_prompt: str,
    temperature: float = 0.7,
    json_mode: bool = False,
) -> str:
    models = MODEL_ROUTING[complexity]
    last_error: Exception | None = None

    for model_name in models:
        try:
            kwargs: dict = {
                "model": model_name,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "temperature": temperature,
            }
            if json_mode:
                kwargs["response_format"] = {"type": "json_object"}

            response = await client.chat.completions.create(**kwargs)
            content = response.choices[0].message.content
            if content:
                return content.strip()
        except Exception as exc:
            last_error = exc
            continue

    raise RuntimeError(f"Все модели для уровня {complexity} недоступны: {last_error}")
