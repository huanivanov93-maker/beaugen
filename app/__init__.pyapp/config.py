from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    BOT_TOKEN: str
    APPROVER_CHAT_ID: int
    TG_CHANNEL_ID: str | int

    PROXY_API_KEY: str
    PROXY_BASE_URL: str

    IG_USER_ID: str = ""
    IG_ACCESS_TOKEN: str = ""
    MEDIA_PUBLIC_BASE_URL: str = ""

    TIMEZONE: str = "Europe/Moscow"
    PORT: int = 8000


settings = Settings()
