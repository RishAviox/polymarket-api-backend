"""
Goldsky Webhook Router - Receives real-time Polymarket data via Goldsky Mirror.

Endpoints:
- GET  /webhook/health
- POST /webhook/          (main ingestion endpoint)
- POST /webhook/debug     (only when DEBUG=true)
"""

import logging
import time
from decimal import Decimal, InvalidOperation
from json import JSONDecodeError
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Request, HTTPException, status, Depends, BackgroundTasks
from fastapi.responses import JSONResponse
from sqlalchemy import select, insert, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_db
from app.db.models import ClosedPosition, Order, Position, Trade
from app.core.config import settings

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhook", tags=["goldsky"])


# ─────────────────────────────────────────────────────────────
# Helper Functions
# ─────────────────────────────────────────────────────────────

def _to_decimal(value: Any, field_name: str, default: Optional[Decimal] = None) -> Decimal:
    """Coerce incoming value to Decimal, raising ValueError on failure."""
    if value is None:
        if default is not None:
            return default
        raise ValueError(f"Missing numeric field '{field_name}'")
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        if default is not None:
            return default
        raise ValueError(f"Invalid numeric value for '{field_name}': {value!r}")


def _to_int(value: Any, field_name: str, default: Optional[int] = None) -> int:
    """Coerce incoming value to int, raising ValueError on failure."""
    if value is None:
        if default is not None:
            return default
        raise ValueError(f"Missing integer field '{field_name}'")
    try:
        return int(float(value))  # Handle scientific notation like "1e18"
    except (TypeError, ValueError):
        if default is not None:
            return default
        raise ValueError(f"Invalid integer value for '{field_name}': {value!r}")


def _truncate_str(value: Optional[str], max_length: int) -> Optional[str]:
    """Ensure string does not exceed the DB column max length."""
    if value is None:
        return None
    value = str(value).strip()
    return value[:max_length] if len(value) > max_length else value


def _to_id_string(value: Any, field_name: str) -> str:
    """
    Coerce large numeric identifiers (token_id / condition_id) to a stable string.
    
    Goldsky often sends very large integers or floats in scientific notation; 
    we normalize them via Decimal → int → str to avoid asyncpg type errors.
    """
    if value is None:
        raise ValueError(f"Missing identifier field '{field_name}'")
    if isinstance(value, str):
        return _truncate_str(value, 66)
    try:
        # Large numeric IDs → normalize then truncate to 66 chars to fit VARCHAR(66)
        normalized = str(int(Decimal(str(value))))
        return _truncate_str(normalized, 66)
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f"Invalid identifier value for '{field_name}': {value!r}")


def map_goldsky_record_to_order(record: Dict[str, Any]) -> Dict[str, Any]:
    """
    Map a single Goldsky record into an `Order` model payload.
    
    This mapping is based on observed / expected Goldsky fields for Polymarket orders.
    # TODO: verify field names and mappings against actual Goldsky Mirror schema.
    """
    # Identifiers (with truncation for VARCHAR(66) columns)
    raw_order_hash = record.get("id") or record.get("order_hash")
    order_hash = _truncate_str(raw_order_hash, 66) if raw_order_hash else None
    if not order_hash:
        raise ValueError("Missing required field 'id'/'order_hash' for order_hash")

    tx_hash_raw = (
        record.get("transaction_hash")
        or record.get("txHash")
        or record.get("tx_hash")
        or order_hash
        or record.get("_gs_gid")
        or "unknown_tx"
    )
    tx_hash = _truncate_str(tx_hash_raw, 66)

    # Parties (with fallbacks)
    user = record.get("maker") or record.get("user") or record.get("maker_address")
    taker = (
        record.get("taker")
        or record.get("taker_address")
        or user  # Fallback: mirror maker if taker missing
    )

    # Market / token context
    token_label = (
        record.get("token_label")
        or record.get("tokenLabel")
        or record.get("outcome")
        or record.get("token_name")
        or "Unknown"
    )
    market_slug = (
        record.get("market_slug")
        or record.get("slug")
        or record.get("market_slug_v2")
        or "unknown_market"
    )
    raw_token_id = (
        record.get("token_id")
        or record.get("asset")
        or record.get("token")
        or market_slug
    )
    token_id = _to_id_string(raw_token_id, "token_id")

    raw_condition_id = (
        record.get("condition_id")
        or record.get("conditionId")
        or record.get("market_condition_id")
        or record.get("condition")
        or token_id
    )
    condition_id = _to_id_string(raw_condition_id, "condition_id")

    # Amounts / price (with Decimal precision)
    shares_raw = (
        record.get("shares")
        or record.get("makerAmount")
        or record.get("size")
        or record.get("amount")
        or record.get("total_bought")
    )
    shares_normalized_raw = (
        record.get("shares_normalized")
        or record.get("sharesNormalized")
        or shares_raw
    )
    price_raw = (
        record.get("price")
        or record.get("outcome_price")
        or record.get("avg_price")
    )

    # Time / direction
    timestamp_raw = (
        record.get("timestamp")
        or record.get("block_timestamp")
        or record.get("blockTimestamp")
        or 0
    )
    side = (record.get("side") or record.get("direction") or "BUY").upper()

    # Validate required non-null fields for Order model
    required_simple_fields = {
        "order_hash": order_hash,
        "tx_hash": tx_hash,
        "user": user,
        "taker": taker,
        "token_id": token_id,
        "token_label": token_label,
        "market_slug": market_slug,
        "condition_id": condition_id,
        "side": side,
    }
    missing = [name for name, value in required_simple_fields.items() if not value]
    if missing:
        raise ValueError(f"Missing required field(s): {', '.join(missing)}")

    # Convert numeric fields with safe defaults
    shares = _to_decimal(shares_raw, "shares", default=Decimal("0"))
    shares_normalized = _to_decimal(shares_normalized_raw, "shares_normalized", default=Decimal("0"))
    price = _to_decimal(price_raw, "price", default=Decimal("0"))
    timestamp = _to_int(timestamp_raw, "timestamp", default=0)

    return {
        "order_hash": order_hash,
        "tx_hash": tx_hash,
        "user": user,
        "taker": taker,
        "token_id": token_id,
        "token_label": token_label,
        "side": side,
        "market_slug": market_slug,
        "condition_id": condition_id,
        "shares": shares,
        "price": price,
        "timestamp": timestamp,
        "shares_normalized": shares_normalized,
        # Optional fields (uncomment if your model supports them):
        # "title": _truncate_str(record.get("title") or record.get("market_title"), 255),
    }


def _validate_wallet_address(value: Any) -> str:
    wallet = (str(value).strip() if value is not None else "")
    if not (wallet.startswith("0x") and len(wallet) == 42):
        raise ValueError(f"Invalid wallet address: {value!r}")
    return wallet


def _check_webhook_auth(request: Request) -> None:
    """Enforce optional Bearer secret for Goldsky webhooks (disabled in DEBUG)."""
    secret = (settings.GOLDSKY_WEBHOOK_SECRET or "").strip()
    if not secret or settings.DEBUG:
        return
    auth_header = request.headers.get("authorization", "")
    if not auth_header.startswith("Bearer "):
        logger.warning("Missing Authorization header on Goldsky webhook")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unauthorized")
    token = auth_header[7:].strip()
    if token != secret:
        logger.warning("Goldsky webhook secret mismatch")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unauthorized")


async def _parse_goldsky_records(request: Request) -> List[Dict[str, Any]]:
    """Parse webhook JSON payload and return list of dict records."""
    # ── Validate Content-Type ─────────────────────────────
    content_type = request.headers.get("content-type", "")
    if not content_type.startswith("application/json"):
        logger.warning("Invalid content-type on webhook: %s", content_type)
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="Content-Type must be application/json",
        )

    try:
        payload = await request.json()
    except JSONDecodeError as e:
        logger.warning("Invalid JSON payload: %s", e)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid JSON payload",
        )

    # Handle both {"data": [...]} and raw [...] formats
    if isinstance(payload, dict):
        records = payload.get("data")
        if records is None or not isinstance(records, list):
            logger.warning("Malformed payload: 'data' must be an array")
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="'data' must be an array of records",
            )
    elif isinstance(payload, list):
        records = payload
    else:
        logger.warning("Malformed payload: expected object or array, got %s", type(payload))
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Payload must be a JSON object or array",
        )

    # Keep only dict records
    dict_records: List[Dict[str, Any]] = []
    for r in records:
        if isinstance(r, dict):
            dict_records.append(r)
    return dict_records


def map_goldsky_record_to_trade(record: Dict[str, Any]) -> Dict[str, Any]:
    proxy_wallet = _validate_wallet_address(
        record.get("proxy_wallet")
        or record.get("proxyWallet")
        or record.get("user")
        or record.get("maker")
        or record.get("wallet")
    )
    side = (record.get("side") or record.get("direction") or "").upper()
    if side not in {"BUY", "SELL"}:
        side = "BUY"

    asset = str(record.get("asset") or record.get("token_id") or record.get("token") or "").strip()
    if not asset:
        raise ValueError("Missing required field 'asset'")

    condition_id = _to_id_string(
        record.get("condition_id") or record.get("conditionId") or record.get("condition"),
        "condition_id",
    )

    size = _to_decimal(record.get("size") or record.get("shares") or record.get("amount"), "size", default=Decimal("0"))
    price = _to_decimal(record.get("price") or record.get("avg_price") or record.get("avgPrice"), "price", default=Decimal("0"))
    timestamp = _to_int(record.get("timestamp") or record.get("block_timestamp") or record.get("blockTimestamp"), "timestamp", default=0)

    tx_hash = _truncate_str(
        record.get("transaction_hash") or record.get("transactionHash") or record.get("txHash") or record.get("tx_hash"),
        66,
    )
    if not tx_hash:
        raise ValueError("Missing required field 'transaction_hash'")

    return {
        "proxy_wallet": proxy_wallet,
        "side": side,
        "asset": asset,
        "condition_id": condition_id,
        "size": size,
        "price": price,
        "timestamp": timestamp,
        "title": record.get("title"),
        "slug": record.get("slug"),
        "icon": record.get("icon"),
        "event_slug": record.get("event_slug") or record.get("eventSlug"),
        "outcome": record.get("outcome"),
        "outcome_index": record.get("outcome_index") or record.get("outcomeIndex"),
        "name": record.get("name"),
        "pseudonym": record.get("pseudonym"),
        "bio": record.get("bio"),
        "profile_image": record.get("profile_image") or record.get("profileImage"),
        "profile_image_optimized": record.get("profile_image_optimized") or record.get("profileImageOptimized"),
        "transaction_hash": tx_hash,
    }


def map_goldsky_record_to_position(record: Dict[str, Any]) -> Dict[str, Any]:
    proxy_wallet = _validate_wallet_address(
        record.get("proxy_wallet") or record.get("proxyWallet") or record.get("user") or record.get("wallet")
    )
    asset = str(record.get("asset") or record.get("token_id") or record.get("token") or "").strip()
    if not asset:
        raise ValueError("Missing required field 'asset'")
    condition_id = _to_id_string(
        record.get("condition_id") or record.get("conditionId") or record.get("condition"),
        "condition_id",
    )

    return {
        "proxy_wallet": proxy_wallet,
        "asset": asset,
        "condition_id": condition_id,
        "size": _to_decimal(record.get("size"), "size", default=Decimal("0")),
        "avg_price": _to_decimal(record.get("avg_price") or record.get("avgPrice"), "avg_price", default=Decimal("0")),
        "initial_value": _to_decimal(record.get("initial_value") or record.get("initialValue"), "initial_value", default=Decimal("0")),
        "current_value": _to_decimal(record.get("current_value") or record.get("currentValue"), "current_value", default=Decimal("0")),
        "cash_pnl": _to_decimal(record.get("cash_pnl") or record.get("cashPnl"), "cash_pnl", default=Decimal("0")),
        "percent_pnl": _to_decimal(record.get("percent_pnl") or record.get("percentPnl"), "percent_pnl", default=Decimal("0")),
        "total_bought": _to_decimal(record.get("total_bought") or record.get("totalBought"), "total_bought", default=Decimal("0")),
        "realized_pnl": _to_decimal(record.get("realized_pnl") or record.get("realizedPnl"), "realized_pnl", default=Decimal("0")),
        "percent_realized_pnl": _to_decimal(record.get("percent_realized_pnl") or record.get("percentRealizedPnl"), "percent_realized_pnl", default=Decimal("0")),
        "cur_price": _to_decimal(record.get("cur_price") or record.get("curPrice"), "cur_price", default=Decimal("0")),
        "redeemable": bool(record.get("redeemable", False)),
        "mergeable": bool(record.get("mergeable", False)),
        "title": record.get("title"),
        "slug": record.get("slug"),
        "icon": record.get("icon"),
        "event_id": record.get("event_id") or record.get("eventId"),
        "event_slug": record.get("event_slug") or record.get("eventSlug"),
        "outcome": record.get("outcome"),
        "outcome_index": record.get("outcome_index") or record.get("outcomeIndex"),
        "opposite_outcome": record.get("opposite_outcome") or record.get("oppositeOutcome"),
        "opposite_asset": record.get("opposite_asset") or record.get("oppositeAsset"),
        "end_date": record.get("end_date") or record.get("endDate"),
        "negative_risk": bool(record.get("negative_risk") or record.get("negativeRisk") or False),
    }


def map_goldsky_record_to_closed_position(record: Dict[str, Any]) -> Dict[str, Any]:
    proxy_wallet = _validate_wallet_address(
        record.get("proxy_wallet") or record.get("proxyWallet") or record.get("user") or record.get("wallet")
    )
    asset = str(record.get("asset") or record.get("token_id") or record.get("token") or "").strip()
    if not asset:
        raise ValueError("Missing required field 'asset'")
    condition_id = _to_id_string(
        record.get("condition_id") or record.get("conditionId") or record.get("condition"),
        "condition_id",
    )
    timestamp = _to_int(record.get("timestamp") or record.get("block_timestamp") or record.get("blockTimestamp"), "timestamp", default=0)
    if timestamp <= 0:
        raise ValueError("Missing/invalid 'timestamp' for closed position")

    return {
        "proxy_wallet": proxy_wallet,
        "asset": asset,
        "condition_id": condition_id,
        "avg_price": _to_decimal(record.get("avg_price") or record.get("avgPrice"), "avg_price", default=Decimal("0")),
        "total_bought": _to_decimal(record.get("total_bought") or record.get("totalBought"), "total_bought", default=Decimal("0")),
        "realized_pnl": _to_decimal(record.get("realized_pnl") or record.get("realizedPnl"), "realized_pnl", default=Decimal("0")),
        "cur_price": _to_decimal(record.get("cur_price") or record.get("curPrice"), "cur_price", default=Decimal("0")),
        "title": record.get("title"),
        "slug": record.get("slug"),
        "icon": record.get("icon"),
        "event_slug": record.get("event_slug") or record.get("eventSlug"),
        "outcome": record.get("outcome"),
        "outcome_index": record.get("outcome_index") or record.get("outcomeIndex"),
        "opposite_outcome": record.get("opposite_outcome") or record.get("oppositeOutcome"),
        "opposite_asset": record.get("opposite_asset") or record.get("oppositeAsset"),
        "end_date": record.get("end_date") or record.get("endDate"),
        "timestamp": timestamp,
    }


# ─────────────────────────────────────────────────────────────
# Endpoints
# ─────────────────────────────────────────────────────────────

@router.get("/health", summary="Health check for monitoring")
async def health_check() -> Dict[str, Any]:
    """Simple endpoint to verify webhook service is running."""
    return {
        "status": "healthy",
        "service": "goldsky-webhook",
        "version": settings.API_VERSION,
        "timestamp": int(time.time()),
    }


@router.post("/", summary="Receive Goldsky Mirror webhook payloads")
async def receive_goldsky_data(
    request: Request,
    db: AsyncSession = Depends(get_db),
    background_tasks: BackgroundTasks = None,
) -> JSONResponse:
    """
    Primary webhook endpoint for Goldsky Mirror.
    
    Goldsky POSTs JSON with a `data` array of order records.
    Uses PostgreSQL UPSERT (ON CONFLICT) to handle duplicates gracefully.
    """
    start_time = time.time()
    
    _check_webhook_auth(request)
    records = await _parse_goldsky_records(request)

    if not records:
        logger.info("Received empty 'data' array from Goldsky")
        return JSONResponse(
            content={"status": "empty", "message": "No records to process"},
            status_code=status.HTTP_200_OK,
        )

    logger.info("Received %d record(s) from Goldsky", len(records))

    # ── Process Records with Batch Upsert ─────────────────
    success_count = 0
    duplicate_count = 0
    error_count = 0
    errors_detail: List[str] = []

    # Prepare mapped records for batch insert
    mapped_records: List[Dict[str, Any]] = []
    
    for idx, record in enumerate(records):
        try:
            order_data = map_goldsky_record_to_order(record)
            mapped_records.append(order_data)
        except ValueError as e:
            error_count += 1
            errors_detail.append(f"Record {idx}: {e}")
            logger.warning("Skipping malformed record %d: %s", idx, e)
        except Exception as e:
            error_count += 1
            errors_detail.append(f"Record {idx}: unexpected error - {e}")
            logger.error("Unexpected error mapping record %d: %s", idx, e, exc_info=settings.DEBUG)

    # Batch upsert using PostgreSQL's ON CONFLICT
    if mapped_records:
        try:
            # Build the UPSERT statement
            stmt = pg_insert(Order).values(mapped_records)
            stmt = stmt.on_conflict_do_update(
                index_elements=["order_hash"],  # Unique constraint column
                set_={
                    "tx_hash": stmt.excluded.tx_hash,
                    "shares": stmt.excluded.shares,
                    "price": stmt.excluded.price,
                    "timestamp": stmt.excluded.timestamp,
                    "shares_normalized": stmt.excluded.shares_normalized,
                    # Add other fields you want to update on duplicate
                }
            )
            
            await db.execute(stmt)
            await db.commit()
            
            success_count = len(mapped_records)
            logger.debug("Batch upsert completed: %d records", success_count)
            
        except SQLAlchemyError as e:
            await db.rollback()
            error_count += len(mapped_records)
            logger.error("Database upsert failed: %s", e, exc_info=settings.DEBUG)
            errors_detail.append(f"Database error: {str(e)[:200]}")
        except Exception as e:
            await db.rollback()
            error_count += len(mapped_records)
            logger.error("Unexpected error during upsert: %s", e, exc_info=settings.DEBUG)
            errors_detail.append(f"Unexpected error: {str(e)[:200]}")

    # ── Log Summary & Return Response ─────────────────────
    elapsed_ms = int((time.time() - start_time) * 1000)
    
    logger.info(
        "Goldsky batch complete: %d saved/updated, %d duplicates, %d errors (%dms)",
        success_count,
        duplicate_count,
        error_count,
        elapsed_ms,
    )

    response_data = {
        "status": "success" if error_count == 0 else "partial_success",
        "processed": success_count,
        "duplicates": duplicate_count,
        "errors": error_count,
        "processing_time_ms": elapsed_ms,
    }
    
    # Include error details in debug mode only
    if settings.DEBUG and errors_detail:
        response_data["error_details"] = errors_detail[:10]  # Limit to first 10
    
    status_code = (
        status.HTTP_200_OK if error_count == 0 
        else status.HTTP_207_MULTI_STATUS if success_count > 0
        else status.HTTP_400_BAD_REQUEST
    )
    
    return JSONResponse(content=response_data, status_code=status_code)


@router.post("/trades", summary="Receive Goldsky trades webhook payloads")
async def receive_goldsky_trades(request: Request, db: AsyncSession = Depends(get_db)) -> JSONResponse:
    start_time = time.time()
    _check_webhook_auth(request)
    records = await _parse_goldsky_records(request)
    if not records:
        return JSONResponse(content={"status": "empty", "message": "No records to process"}, status_code=status.HTTP_200_OK)

    mapped: List[Dict[str, Any]] = []
    errors: List[str] = []
    for idx, record in enumerate(records):
        try:
            mapped.append(map_goldsky_record_to_trade(record))
        except Exception as e:
            errors.append(f"Record {idx}: {e}")

    if mapped:
        stmt = pg_insert(Trade).values(mapped)
        stmt = stmt.on_conflict_do_update(
            index_elements=["proxy_wallet", "transaction_hash", "timestamp", "asset"],
            set_={
                "side": stmt.excluded.side,
                "condition_id": stmt.excluded.condition_id,
                "size": stmt.excluded.size,
                "price": stmt.excluded.price,
                "title": stmt.excluded.title,
                "slug": stmt.excluded.slug,
                "icon": stmt.excluded.icon,
                "event_slug": stmt.excluded.event_slug,
                "outcome": stmt.excluded.outcome,
                "outcome_index": stmt.excluded.outcome_index,
                "name": stmt.excluded.name,
                "pseudonym": stmt.excluded.pseudonym,
                "bio": stmt.excluded.bio,
                "profile_image": stmt.excluded.profile_image,
                "profile_image_optimized": stmt.excluded.profile_image_optimized,
            },
        )
        try:
            await db.execute(stmt)
            await db.commit()
        except Exception as e:
            await db.rollback()
            raise HTTPException(status_code=500, detail=f"Database upsert failed: {str(e)[:200]}")

    elapsed_ms = int((time.time() - start_time) * 1000)
    response: Dict[str, Any] = {
        "status": "success" if not errors else "partial_success",
        "processed": len(mapped),
        "errors": len(errors),
        "processing_time_ms": elapsed_ms,
    }
    if settings.DEBUG and errors:
        response["error_details"] = errors[:10]
    return JSONResponse(content=response, status_code=status.HTTP_200_OK if not errors else status.HTTP_207_MULTI_STATUS)


@router.post("/positions", summary="Receive Goldsky active positions webhook payloads")
async def receive_goldsky_positions(request: Request, db: AsyncSession = Depends(get_db)) -> JSONResponse:
    start_time = time.time()
    _check_webhook_auth(request)
    records = await _parse_goldsky_records(request)
    if not records:
        return JSONResponse(content={"status": "empty", "message": "No records to process"}, status_code=status.HTTP_200_OK)

    mapped: List[Dict[str, Any]] = []
    errors: List[str] = []
    for idx, record in enumerate(records):
        try:
            mapped.append(map_goldsky_record_to_position(record))
        except Exception as e:
            errors.append(f"Record {idx}: {e}")

    if mapped:
        stmt = pg_insert(Position).values(mapped)
        stmt = stmt.on_conflict_do_update(
            index_elements=["proxy_wallet", "asset", "condition_id"],
            set_={
                "size": stmt.excluded.size,
                "avg_price": stmt.excluded.avg_price,
                "initial_value": stmt.excluded.initial_value,
                "current_value": stmt.excluded.current_value,
                "cash_pnl": stmt.excluded.cash_pnl,
                "percent_pnl": stmt.excluded.percent_pnl,
                "total_bought": stmt.excluded.total_bought,
                "realized_pnl": stmt.excluded.realized_pnl,
                "percent_realized_pnl": stmt.excluded.percent_realized_pnl,
                "cur_price": stmt.excluded.cur_price,
                "redeemable": stmt.excluded.redeemable,
                "mergeable": stmt.excluded.mergeable,
                "title": stmt.excluded.title,
                "slug": stmt.excluded.slug,
                "icon": stmt.excluded.icon,
                "event_id": stmt.excluded.event_id,
                "event_slug": stmt.excluded.event_slug,
                "outcome": stmt.excluded.outcome,
                "outcome_index": stmt.excluded.outcome_index,
                "opposite_outcome": stmt.excluded.opposite_outcome,
                "opposite_asset": stmt.excluded.opposite_asset,
                "end_date": stmt.excluded.end_date,
                "negative_risk": stmt.excluded.negative_risk,
            },
        )
        try:
            await db.execute(stmt)
            await db.commit()
        except Exception as e:
            await db.rollback()
            raise HTTPException(status_code=500, detail=f"Database upsert failed: {str(e)[:200]}")

    elapsed_ms = int((time.time() - start_time) * 1000)
    response: Dict[str, Any] = {
        "status": "success" if not errors else "partial_success",
        "processed": len(mapped),
        "errors": len(errors),
        "processing_time_ms": elapsed_ms,
    }
    if settings.DEBUG and errors:
        response["error_details"] = errors[:10]
    return JSONResponse(content=response, status_code=status.HTTP_200_OK if not errors else status.HTTP_207_MULTI_STATUS)


@router.post("/closed-positions", summary="Receive Goldsky closed positions webhook payloads")
async def receive_goldsky_closed_positions(request: Request, db: AsyncSession = Depends(get_db)) -> JSONResponse:
    start_time = time.time()
    _check_webhook_auth(request)
    records = await _parse_goldsky_records(request)
    if not records:
        return JSONResponse(content={"status": "empty", "message": "No records to process"}, status_code=status.HTTP_200_OK)

    mapped: List[Dict[str, Any]] = []
    errors: List[str] = []
    for idx, record in enumerate(records):
        try:
            mapped.append(map_goldsky_record_to_closed_position(record))
        except Exception as e:
            errors.append(f"Record {idx}: {e}")

    if mapped:
        stmt = pg_insert(ClosedPosition).values(mapped)
        stmt = stmt.on_conflict_do_update(
            index_elements=["proxy_wallet", "asset", "condition_id", "timestamp"],
            set_={
                "avg_price": stmt.excluded.avg_price,
                "total_bought": stmt.excluded.total_bought,
                "realized_pnl": stmt.excluded.realized_pnl,
                "cur_price": stmt.excluded.cur_price,
                "title": stmt.excluded.title,
                "slug": stmt.excluded.slug,
                "icon": stmt.excluded.icon,
                "event_slug": stmt.excluded.event_slug,
                "outcome": stmt.excluded.outcome,
                "outcome_index": stmt.excluded.outcome_index,
                "opposite_outcome": stmt.excluded.opposite_outcome,
                "opposite_asset": stmt.excluded.opposite_asset,
                "end_date": stmt.excluded.end_date,
            },
        )
        try:
            await db.execute(stmt)
            await db.commit()
        except Exception as e:
            await db.rollback()
            raise HTTPException(status_code=500, detail=f"Database upsert failed: {str(e)[:200]}")

    elapsed_ms = int((time.time() - start_time) * 1000)
    response: Dict[str, Any] = {
        "status": "success" if not errors else "partial_success",
        "processed": len(mapped),
        "errors": len(errors),
        "processing_time_ms": elapsed_ms,
    }
    if settings.DEBUG and errors:
        response["error_details"] = errors[:10]
    return JSONResponse(content=response, status_code=status.HTTP_200_OK if not errors else status.HTTP_207_MULTI_STATUS)


@router.get("/portfolio/{wallet_address}", summary="Get wallet portfolio from stored data")
async def get_wallet_portfolio(wallet_address: str, db: AsyncSession = Depends(get_db)) -> Dict[str, Any]:
    wallet = _validate_wallet_address(wallet_address)

    positions_result = await db.execute(select(Position).where(Position.proxy_wallet == wallet))
    closed_positions_result = await db.execute(select(ClosedPosition).where(ClosedPosition.proxy_wallet == wallet))
    trades_result = await db.execute(select(Trade).where(Trade.proxy_wallet == wallet))

    positions = positions_result.scalars().all()
    closed_positions = closed_positions_result.scalars().all()
    trades = trades_result.scalars().all()

    def _model_to_dict(obj: Any) -> Dict[str, Any]:
        return {c.name: getattr(obj, c.name) for c in obj.__table__.columns}

    return {
        "wallet_address": wallet,
        "active_positions": [_model_to_dict(p) for p in positions],
        "closed_positions": [_model_to_dict(p) for p in closed_positions],
        "trades": [_model_to_dict(t) for t in trades],
    }


@router.post("/debug", summary="Debug endpoint - logs full payload (DEBUG only)")
async def debug_goldsky_payload(request: Request) -> Dict[str, Any]:
    """
    Temporary endpoint to inspect actual Goldsky payload structure.
    Only enabled when `DEBUG=true` to avoid leaking sensitive data.
    """
    if not settings.DEBUG:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Debug endpoint disabled in production",
        )

    payload = await request.json()
    logger.info("🔍 Goldsky DEBUG payload received")
    
    # Extract useful metadata without logging sensitive data
    summary = {
        "payload_type": type(payload).__name__,
        "record_count": 0,
        "sample_keys": None,
        "first_record_sample": None,
    }
    
    if isinstance(payload, dict):
        summary["payload_keys"] = list(payload.keys())
        records = payload.get("data", [])
        if isinstance(records, list):
            summary["record_count"] = len(records)
            if records and isinstance(records[0], dict):
                summary["sample_keys"] = list(records[0].keys())[:10]  # First 10 keys
                summary["first_record_sample"] = {
                    k: str(v)[:50] + "..." if len(str(v)) > 50 else v
                    for k, v in list(records[0].items())[:5]
                }
    elif isinstance(payload, list):
        summary["record_count"] = len(payload)
        if payload and isinstance(payload[0], dict):
            summary["sample_keys"] = list(payload[0].keys())[:10]
    
    logger.info("Debug summary: %s", summary)
    
    return {
        "status": "logged",
        "summary": summary,
        "note": "Full payload logged to server logs (DEBUG mode only)",
    }