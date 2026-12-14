import asyncio
import logging
from contextlib import asynccontextmanager

from aiogram import Bot, Dispatcher
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI

from app.bot.handlers import router as bot_router
from app.config import settings
from app.services.trend_watcher import run_weekly_trend_digest

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

bot = Bot(token=settings.BOT_TOKEN)
dp = Dispatcher()
dp.include_router(bot_router)

scheduler = AsyncIOScheduler(timezone=settings.TIMEZONE)


@asynccontextmanager
async def lifespan(app: FastAPI):
    scheduler.add_job(
        run_weekly_trend_digest,
        trigger="cron",
        day_of_week="sun",
        hour=10,
        minute=0,
        kwargs={"bot": bot},
        id="weekly_trend_digest",
        replace_existing=True,
    )
    scheduler.start()

    polling_task = asyncio.create_task(dp.start_polling(bot))
    logger.info("Beaugen SMM Agent started")

    yield

    polling_task.cancel()
    scheduler.shutdown(wait=False)
    await bot.session.close()


app = FastAPI(title="Beaugen SMM Agent", lifespan=lifespan)


app = FastAPI(title="Beaugen SMM Agent", lifespan=lifespan)


@app.api_route("/health", methods=["GET", "HEAD"])
async def health():
    return {"status": "ok"}


@app.api_route("/", methods=["GET", "HEAD"])
async def root():
    return {"service": "beaugen-smm-agent", "status": "ok"}
