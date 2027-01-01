"""TradeMind Telegram Mini App + webhook server."""
import asyncio
import hashlib
import hmac
import json
import os
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qsl

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from telegram import MenuButtonWebApp, Update, WebAppInfo
from telegram.ext import (
    Application, CallbackQueryHandler, CommandHandler, InlineQueryHandler,
    MessageHandler, filters,
)

import bot as bot_handlers
from config import BOT_TOKEN, AVAILABLE_PAIRS
from market_data import fetch_ohlcv
from signal_engine import generate_signal

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
MINI_APP_URL = os.getenv("MINI_APP_URL", "https://trademind-bot.ethiodeploy.app").rstrip("/")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET") or secrets.token_urlsafe(32)
TIMEFRAME_SECONDS = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600}
application: Application | None = None


def build_bot_application() -> Application:
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN environment variable is missing")
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", bot_handlers.start))
    app.add_handler(CommandHandler("help", bot_handlers.help_cmd))
    app.add_handler(CommandHandler("pairs", bot_handlers.pairs))
    app.add_handler(CommandHandler("signal", bot_handlers.signal_cmd))
    app.add_handler(CommandHandler("analysis", bot_handlers.analysis_cmd))
    app.add_handler(CommandHandler("subscribe", bot_handlers.subscribe_cmd))
    app.add_handler(CommandHandler("unsubscribe", bot_handlers.unsubscribe_cmd))
    if bot_handlers._PO_AVAILABLE:
        app.add_handler(CommandHandler("posignal", bot_handlers.posignal_cmd))
        app.add_handler(CommandHandler("pocookie", bot_handlers.pocookie_cmd))
    app.add_handler(CallbackQueryHandler(bot_handlers.main_algo_callback, pattern=r"^main_algo$"))
    app.add_handler(CallbackQueryHandler(bot_handlers.main_scraper_callback, pattern=r"^main_scraper$"))
    app.add_handler(CallbackQueryHandler(bot_handlers.category_callback, pattern=r"^cat_"))
    app.add_handler(CallbackQueryHandler(bot_handlers.pair_select_callback, pattern=r"^pair_"))
    app.add_handler(CallbackQueryHandler(bot_handlers.page_callback, pattern=r"^pg_"))
    app.add_handler(CallbackQueryHandler(bot_handlers.signal_timeframe_callback, pattern=r"^tf_"))
    app.add_handler(CallbackQueryHandler(bot_handlers.back_main_callback, pattern=r"^back_main$"))
    app.add_handler(CallbackQueryHandler(bot_handlers.back_cat_callback, pattern=r"^back_cat$"))
    app.add_handler(CallbackQueryHandler(bot_handlers.back_pairs_callback, pattern=r"^back_pairs_"))
    app.add_handler(CallbackQueryHandler(bot_handlers.noop_callback, pattern=r"^noop$"))
    app.add_handler(InlineQueryHandler(bot_handlers.inline_search))
    app.add_handler(MessageHandler(
        filters.Regex(r"^[A-Z]{2,8}/[A-Z]{2,8}$") & ~filters.COMMAND,
        bot_handlers.handle_pair_message,
    ))
    app.add_handler(MessageHandler(filters.COMMAND, bot_handlers.unknown_command))
    return app


def validate_telegram_init_data(init_data: str) -> dict:
    if not init_data or not BOT_TOKEN:
        raise HTTPException(status_code=401, detail="Open this Mini App from the Telegram bot.")
    values = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = values.pop("hash", None)
    if not received_hash:
        raise HTTPException(status_code=401, detail="Telegram authentication is missing.")
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(values.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    calculated_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calculated_hash, received_hash):
        raise HTTPException(status_code=401, detail="Telegram authentication failed.")
    try:
        auth_date = int(values.get("auth_date", "0"))
    except ValueError:
        raise HTTPException(status_code=401, detail="Invalid Telegram authentication date.")
    if auth_date <= 0 or time.time() - auth_date > 86400 or auth_date > time.time() + 60:
        raise HTTPException(status_code=401, detail="Telegram session expired. Reopen the Mini App.")
    return values


def require_telegram_user(init_data: str | None) -> dict:
    return validate_telegram_init_data(init_data or "")


def forex_pairs() -> list[str]:
    return sorted(
        name for name, info in AVAILABLE_PAIRS.items()
        if info.get("type") == "forex"
        and not info.get("otc")
        and " OTC" not in name.upper()
        and "/" in name
        and bool(info.get("yfinance_symbol"))
    )


def candle_age_limit(timeframe: str) -> int:
    return max(180, TIMEFRAME_SECONDS[timeframe] * 2 + 60)


@asynccontextmanager
async def lifespan(_: FastAPI):
    global application
    application = build_bot_application()
    await application.initialize()
    await application.start()
    webhook_url = f"{MINI_APP_URL}/telegram/webhook"
    await application.bot.set_webhook(
        url=webhook_url,
        allowed_updates=Update.ALL_TYPES,
        secret_token=WEBHOOK_SECRET or None,
    )
    await application.bot.set_chat_menu_button(
        menu_button=MenuButtonWebApp(
            text="TradeMind",
            web_app=WebAppInfo(url=MINI_APP_URL),
        )
    )
    yield
    await application.stop()
    await application.shutdown()
    application = None


app = FastAPI(title="TradeMind Mini App", version="1.0.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
async def home():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/health")
async def health():
    return {"status": "ok", "service": "trademind-miniapp"}


@app.post("/telegram/webhook")
async def telegram_webhook(request: Request, x_telegram_bot_api_secret_token: str | None = Header(default=None)):
    if WEBHOOK_SECRET and not hmac.compare_digest(WEBHOOK_SECRET, x_telegram_bot_api_secret_token or ""):
        raise HTTPException(status_code=403, detail="Invalid webhook secret.")
    if application is None:
        raise HTTPException(status_code=503, detail="Bot is starting.")
    payload = await request.json()
    update = Update.de_json(payload, application.bot)
    await application.update_queue.put(update)
    return {"ok": True}


@app.get("/api/pairs")
async def api_pairs(x_telegram_init_data: str | None = Header(default=None)):
    require_telegram_user(x_telegram_init_data)
    return {"pairs": forex_pairs(), "source": "Yahoo Finance", "feed_note": "Third-party market data; not a Quotex or Pocket Option broker feed."}


@app.get("/api/market")
async def api_market(
    pair: str = "EUR/USD",
    timeframe: str = "1m",
    x_telegram_init_data: str | None = Header(default=None),
):
    require_telegram_user(x_telegram_init_data)
    if pair not in forex_pairs():
        raise HTTPException(status_code=400, detail="Select a supported standard Forex pair.")
    if timeframe not in TIMEFRAME_SECONDS:
        raise HTTPException(status_code=400, detail="Unsupported timeframe.")
    df = await asyncio.to_thread(fetch_ohlcv, pair, timeframe, 100)
    if df is None or df.empty:
        return JSONResponse({
            "pair": pair, "timeframe": timeframe, "status": "UNAVAILABLE",
            "signal": "WAIT", "reason": "Market data is unavailable from the configured source.",
            "candles": [], "updated_at": None,
        })
    candles = []
    for ts, row in df.tail(120).iterrows():
        candles.append({
            "time": int(ts.timestamp()),
            "open": float(row["open"]), "high": float(row["high"]),
            "low": float(row["low"]), "close": float(row["close"]),
        })
    latest_time = candles[-1]["time"]
    age = max(0, int(time.time()) - latest_time)
    fresh = age <= candle_age_limit(timeframe)
    direction, confidence, details = "WAIT", 0, []
    reason = "Feed is stale; waiting for a fresh candle."
    if fresh:
        signal = await asyncio.to_thread(generate_signal, pair, timeframe)
        if signal:
            confidence = int(signal.get("confidence", 0))
            details = signal.get("details", [])
            if signal.get("direction") == "CALL" and confidence >= 55:
                direction = "BUY"
            elif signal.get("direction") == "PUT" and confidence >= 55:
                direction = "SELL"
            reason = "Technical indicator consensus; score is not a win-probability estimate."
        else:
            reason = "Not enough candle data to calculate a signal."
    return {
        "pair": pair, "timeframe": timeframe,
        "status": "LIVE" if fresh else "STALE",
        "signal": direction, "score": confidence,
        "reason": reason, "details": details,
        "candles": candles, "updated_at": latest_time,
        "age_seconds": age, "source": "Yahoo Finance",
    }
