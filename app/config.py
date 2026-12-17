from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    BOT_TOKEN: str
    APPROVER_CHAT_ID: str = ""
    APPROVER_CHAT_ID_1: str = ""
    APPROVER_CHAT_ID_2: str = ""
    TG_CHANNEL_ID: str | int

    PROXY_API_KEY: str
    PROXY_BASE_URL: str

    SUPABASE_URL: str = ""
    SUPABASE_KEY: str = ""

    IG_USER_ID: str = ""
    IG_ACCESS_TOKEN: str = ""
    MEDIA_PUBLIC_BASE_URL: str = ""

    TIMEZONE: str = "Europe/Moscow"
    PORT: int = 8000

    GITHUB_TOKEN: str = ""

    @property
    def approver_ids(self) -> set[int]:
        raw_sources = [
            self.APPROVER_CHAT_ID,
            self.APPROVER_CHAT_ID_1,
            self.APPROVER_CHAT_ID_2,
        ]
        result: set[int] = set()
        for source in raw_sources:
            for part in str(source).split(","):
                cleaned = part.strip()
                if cleaned.lstrip("-").isdigit():
                    result.add(int(cleaned))
        return result


settings = Settings()
