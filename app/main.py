"""
FastAPI application main file.
"""

import asyncio

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from app.core.config import settings
from app.routers import general, traders, positions, orders, pnl, profile_stats, activity, trades, leaderboard, closed_positions, scoring, trade_history, dashboard, auth, websocket, goldsky_webhook, admin
from app.db.session import init_db
import os
import logging

logger = logging.getLogger(__name__)

app = FastAPI(
    title=settings.API_TITLE,
    version=settings.API_VERSION,
    description=settings.API_DESCRIPTION,
    docs_url="/docs",
    redoc_url="/redoc"
)

# Configure CORS
# Production: Frontend https://polyrating.com | Backend https://backend.polyrating.com
# Allow requests from frontend domains (must match browser Origin exactly for credentialed requests)
allowed_origins = [
    "https://polyrating.com",
    "https://www.polyrating.com",
    "https://web.polyrating.com",
    "https://polymarket-ui-one.vercel.app",
    "https://polymarket-uimain.vercel.app",
    "https://polymarket-ui-git-leaderboard-digamber-jhas-projects-633ab8de.vercel.app",
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:5174",
    "http://127.0.0.1:5174",
    "http://localhost:5175",
    "http://127.0.0.1:5175",
    "http://127.0.0.1:3000",
]

# Add production origins from env (e.g. ALLOW_ORIGINS=https://www.polyrating.com,https://polyrating.com)
env_origins = os.getenv("ALLOW_ORIGINS", "")
if env_origins:
    allowed_origins.extend([origin.strip() for origin in env_origins.split(",") if origin.strip()])

# Regex fallback: allow any polyrating.com subdomain or Vercel preview deployment
allow_origin_regex = r"https?://(([a-z0-9-]+\.)?polyrating\.com|.*\.vercel\.app)"

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_origin_regex=allow_origin_regex,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS", "PATCH", "HEAD"],
    allow_headers=["*"],
    expose_headers=["*"],
    max_age=600,  # Cache preflight requests for 10 minutes
)

@app.on_event("startup")
async def startup_event():
    """Initialize database on application startup."""
    await init_db()
    
    # Activity broadcaster: fetches Polymarket live trades and pushes to /ws/activity.
    # It runs either (1) on startup if ENABLE_ACTIVITY_BROADCASTER=true, or
    # (2) when the first client connects to the WebSocket (e.g. Dashboard "Live Feed").
    # Requires outbound internet (gamma-api + data-api + CLOB WS). If DNS/network fails,
    # it backs off to avoid log spam (see activity_broadcaster backoff).
    enable_broadcaster = os.getenv("ENABLE_ACTIVITY_BROADCASTER", "false").lower() == "true"

    if enable_broadcaster:
        from app.services.activity_broadcaster import broadcaster
        asyncio.create_task(broadcaster.start())
        logger.info("🚀 Activity broadcaster auto-start enabled")
    else:
        logger.info("⏸️  Activity broadcaster disabled (set ENABLE_ACTIVITY_BROADCASTER=true to enable)")

    # Biggest winners: auto-populate DB on startup + refresh every 15 min
    try:
        from app.services.biggest_winners_scheduler import start_biggest_winners_scheduler
        start_biggest_winners_scheduler()
        logger.info("📅 Biggest winners monthly scheduler started.")
    except Exception as e:
        logger.warning("Biggest winners scheduler not started: %s", e)

    # Auto-populate all periods in background on startup + enrich with scoring
    async def auto_populate_winners():
        await asyncio.sleep(5)  # Wait for app to fully start
        from app.services.data_fetcher import fetch_biggest_winners_by_period
        from app.services.biggest_winners_db import save_winners_to_db
        from app.services.dashboard_service import get_profile_stat_data

        while True:
            # Phase 1: Quick save (PnL + stake yield — instant)
            all_winners_by_period = {}
            for period in ["all", "month", "week", "day"]:
                try:
                    winners = await fetch_biggest_winners_by_period(time_period=period, limit=3000)
                    if winners:
                        quick = []
                        for w in winners:
                            pnl = float(w.get("pnl", 0.0))
                            vol = float(w.get("vol", 0.0))
                            quick.append({
                                "user": w.get("user", ""),
                                "userName": w.get("userName"),
                                "xUsername": w.get("xUsername"),
                                "profileImage": w.get("profileImage"),
                                "pnl": pnl,
                                "all_time_pnl": pnl,
                                "vol": vol,
                                "rank": w.get("rank", 0),
                                "win_rate": None,
                                "stake_yield": (pnl / vol * 100) if vol > 0 else None,
                                "final_score": None,
                            })
                        saved = await save_winners_to_db(period, quick, category="overall")
                        all_winners_by_period[period] = quick
                        logger.info(f"[AUTO] Phase 1: Saved {saved} winners for period={period}")
                except Exception as e:
                    logger.warning(f"[AUTO] Phase 1 failed period={period}: {e}")

            # Phase 2: Enrich with win_rate + final_score (slower, 3 at a time)
            # Collect unique wallets across all periods
            seen = set()
            unique_wallets = []
            for period, winners in all_winners_by_period.items():
                for w in winners:
                    wallet = w.get("user", "")
                    if wallet and wallet not in seen:
                        seen.add(wallet)
                        unique_wallets.append(wallet)

            logger.info(f"[AUTO] Phase 2: Enriching {len(unique_wallets)} unique wallets...")
            wallet_scores = {}
            BATCH = 5
            for i in range(0, len(unique_wallets), BATCH):
                batch = unique_wallets[i:i + BATCH]
                tasks = []
                for wallet in batch:
                    tasks.append(_safe_enrich(wallet, get_profile_stat_data))
                results = await asyncio.gather(*tasks, return_exceptions=True)
                for wallet, result in zip(batch, results):
                    if isinstance(result, dict):
                        wallet_scores[wallet] = result
                done = min(i + BATCH, len(unique_wallets))
                if done % 15 == 0 or done == len(unique_wallets):
                    logger.info(f"[AUTO] Phase 2: Enriched {done}/{len(unique_wallets)}")
                await asyncio.sleep(0.5)

            # Phase 3: Update win_rate directly in DB for ALL rows of enriched wallets
            from sqlalchemy import text as sa_text
            from app.db.session import AsyncSessionLocal
            updated_count = 0
            async with AsyncSessionLocal() as session:
                for wallet, sc in wallet_scores.items():
                    wr = sc.get("win_rate")
                    fs = sc.get("final_score")
                    pred = sc.get("total_trades")
                    swr = sc.get("score_win_rate")
                    if wr is not None or fs is not None:
                        try:
                            # Always overwrite with latest values from profile-stat pipeline.
                            # final_score is the BASE rating; total_trades + score_win_rate let
                            # the frontend apply the same display bonus as the profile page.
                            updates = []
                            params = {"w": wallet}
                            if wr is not None:
                                updates.append("win_rate = :wr")
                                params["wr"] = wr
                            if fs is not None:
                                updates.append("final_score = :fs")
                                params["fs"] = fs
                            if pred is not None:
                                updates.append("total_trades = :pred")
                                params["pred"] = pred
                            if swr is not None:
                                updates.append("score_win_rate = :swr")
                                params["swr"] = swr
                            if updates:
                                await session.execute(
                                    sa_text(f"UPDATE biggest_winners SET {', '.join(updates)} WHERE wallet_address = :w"),
                                    params
                                )
                                updated_count += 1
                        except Exception:
                            pass
                await session.commit()
            logger.info(f"[AUTO] Phase 3: Updated {updated_count} wallets across all periods")

            logger.info("[AUTO] Full refresh complete. Next in 15 min.")
            await asyncio.sleep(3600)  # 60 minutes (3K traders takes longer to enrich)

    async def _safe_enrich(wallet, get_profile_stat_data):
        """
        Uses the SAME profile-stat scoring pipeline as the profile page.
        Returns the BASE win_rate + final_score (the frontend applies the Polyrating
        display bonus at render). Also returns total_trades + score_win_rate so the
        leaderboard frontend can apply that SAME bonus and match the profile page.
        """
        try:
            data = await asyncio.wait_for(
                get_profile_stat_data(wallet, force_refresh=False, skip_trades=True),
                timeout=45.0,
            )
            metrics = data.get("scoring_metrics") or {}
            profile = data.get("profile") or {}
            return {
                "win_rate": metrics.get("win_rate"),
                "final_score": metrics.get("final_score"),
                "all_time_pnl": metrics.get("total_pnl"),
                "profileImage": profile.get("profileImage"),
                "total_trades": metrics.get("total_trades"),
                "score_win_rate": metrics.get("score_win_rate"),
            }
        except Exception:
            return {}

    asyncio.create_task(auto_populate_winners())

@app.on_event("shutdown")
async def shutdown_event():
    """Cleanup tasks on application shutdown."""
    from app.services.activity_broadcaster import broadcaster
    await broadcaster.stop()
    try:
        from app.services.biggest_winners_scheduler import stop_biggest_winners_scheduler
        stop_biggest_winners_scheduler()
    except Exception:
        pass

# Include routers
app.include_router(auth.router)
app.include_router(dashboard.router)
app.include_router(general.router)
app.include_router(traders.router)
app.include_router(positions.router)
app.include_router(orders.router)
app.include_router(pnl.router)
app.include_router(profile_stats.router)
app.include_router(activity.router)
app.include_router(trades.router)
app.include_router(leaderboard.router)
app.include_router(closed_positions.router)
app.include_router(scoring.router)
app.include_router(trade_history.router)
app.include_router(websocket.router)  # WebSocket for real-time activity feed
app.include_router(goldsky_webhook.router)  # Goldsky Mirror: POST /webhook for polymarket.user_positions
app.include_router(admin.router)

