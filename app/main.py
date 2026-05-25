"""
FastAPI application main file.
"""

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
        import asyncio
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
        import asyncio
        await asyncio.sleep(5)  # Wait for app to fully start
        from app.services.data_fetcher import fetch_biggest_winners_by_period
        from app.services.biggest_winners_db import save_winners_to_db
        from app.services.dashboard_service import get_profile_stat_data

        while True:
            # Phase 1: Quick save (PnL + stake yield — instant)
            all_winners_by_period = {}
            for period in ["all", "month", "week", "day"]:
                try:
                    winners = await fetch_biggest_winners_by_period(time_period=period, limit=100)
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
            BATCH = 3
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

            # Phase 3: Update DB with enriched data
            for period, winners in all_winners_by_period.items():
                for w in winners:
                    sc = wallet_scores.get(w.get("user", ""), {})
                    if sc.get("win_rate") is not None:
                        w["win_rate"] = sc["win_rate"]
                    if sc.get("final_score") is not None:
                        w["final_score"] = sc["final_score"]
                    if sc.get("all_time_pnl") is not None:
                        w["all_time_pnl"] = sc["all_time_pnl"]
                    if sc.get("profileImage"):
                        w["profileImage"] = sc["profileImage"]
                try:
                    saved = await save_winners_to_db(period, winners, category="overall")
                    logger.info(f"[AUTO] Phase 3: Updated {saved} enriched winners for period={period}")
                except Exception as e:
                    logger.warning(f"[AUTO] Phase 3 failed period={period}: {e}")

            logger.info("[AUTO] Full refresh complete. Next in 15 min.")
            await asyncio.sleep(900)  # 15 minutes

    async def _safe_enrich(wallet, get_profile_stat_data):
        """Lightweight enrichment — fetch limited positions for win rate, use cache if available."""
        try:
            import asyncio
            from app.services.dashboard_service import _PROFILE_STAT_CACHE

            # Check if already cached from a profile page visit
            cache_key = wallet.lower()
            cached = _PROFILE_STAT_CACHE.get(cache_key)
            if cached and cached.get("data"):
                metrics = cached["data"].get("scoring_metrics") or {}
                profile = cached["data"].get("profile") or {}
                return {
                    "win_rate": metrics.get("win_rate"),
                    "final_score": metrics.get("final_score"),
                    "all_time_pnl": metrics.get("total_pnl"),
                    "profileImage": profile.get("profileImage"),
                }

            # Lightweight: fetch only 200 closed positions (enough for win rate estimate)
            from app.services.data_fetcher import async_client
            r = await asyncio.wait_for(
                async_client.get("https://data-api.polymarket.com/v1/closed-positions", params={
                    "user": wallet, "sortBy": "timestamp", "sortDirection": "DESC", "limit": 200,
                }),
                timeout=10.0,
            )
            if r.status_code != 200:
                return {}
            positions = r.json()
            if not isinstance(positions, list) or not positions:
                return {}

            wins = sum(1 for p in positions if float(p.get("realizedPnl") or p.get("realized_pnl") or 0) > 0)
            total = len(positions)
            win_rate = (wins / total * 100) if total > 0 else None

            return {
                "win_rate": win_rate,
                "final_score": None,  # Requires full scoring pipeline — skip for speed
                "all_time_pnl": None,
                "profileImage": None,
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

