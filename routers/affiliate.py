from datetime import datetime, timezone
from typing import Optional
import secrets

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from database import get_conn
from deps import get_current_user
from routers.orders import _ensure_order_tables, _user_id_and_role

router = APIRouter(tags=["Affiliate"])


class AffiliateJoinRequest(BaseModel):
    commission_rate: Optional[float] = Field(default=5.0, ge=0.0, le=50.0)


class AffiliateClickRequest(BaseModel):
    code: str
    product_id: Optional[str] = None


class AffiliateCommissionRequest(BaseModel):
    code: str
    order_id: int
    commission_rate: Optional[float] = Field(default=None, ge=0.0, le=50.0)


def _ensure_affiliate_tables(cur):
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS affiliates (
            id BIGSERIAL PRIMARY KEY,
            user_id TEXT UNIQUE NOT NULL,
            code TEXT UNIQUE NOT NULL,
            commission_rate NUMERIC(5, 2) NOT NULL DEFAULT 5.00,
            total_clicks BIGINT NOT NULL DEFAULT 0,
            total_earnings_etb NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS affiliate_clicks (
            id BIGSERIAL PRIMARY KEY,
            affiliate_id BIGINT NOT NULL REFERENCES affiliates(id) ON DELETE CASCADE,
            product_id TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS affiliate_commissions (
            id BIGSERIAL PRIMARY KEY,
            affiliate_id BIGINT NOT NULL REFERENCES affiliates(id) ON DELETE CASCADE,
            order_id BIGINT NOT NULL,
            order_total_etb NUMERIC(12, 2) NOT NULL DEFAULT 0,
            commission_rate NUMERIC(5, 2) NOT NULL DEFAULT 5.00,
            commission_etb NUMERIC(12, 2) NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE (affiliate_id, order_id)
        );
        """
    )


def _format_affiliate(row):
    return {
        "id": str(row["id"]),
        "user_id": str(row["user_id"]),
        "code": row["code"],
        "commission_rate": float(row["commission_rate"]),
        "total_clicks": int(row["total_clicks"]),
        "total_earnings_etb": float(row["total_earnings_etb"]),
        "is_active": bool(row["is_active"]),
        "created_at": row["created_at"].isoformat() if isinstance(row.get("created_at"), datetime) else str(row.get("created_at") or ""),
    }


@router.post("/affiliate/join", status_code=201)
def join_affiliate(payload: AffiliateJoinRequest, current_user=Depends(get_current_user)):
    user_id, _role = _user_id_and_role(current_user)
    with get_conn() as conn:
        with conn.cursor() as cur:
            _ensure_affiliate_tables(cur)
            cur.execute("SELECT * FROM affiliates WHERE user_id = %s", (user_id,))
            existing = cur.fetchone()
            if existing:
                return _format_affiliate(existing)

            code = f"EM-{secrets.token_hex(3).upper()}"
            now_utc = datetime.now(timezone.utc)
            cur.execute(
                """
                INSERT INTO affiliates (user_id, code, commission_rate, created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s)
                RETURNING *
                """,
                (user_id, code, payload.commission_rate or 5.0, now_utc, now_utc),
            )
            created = cur.fetchone()
        conn.commit()
    return _format_affiliate(created)


@router.get("/affiliate/me")
def get_my_affiliate(current_user=Depends(get_current_user)):
    user_id, _role = _user_id_and_role(current_user)
    with get_conn() as conn:
        with conn.cursor() as cur:
            _ensure_affiliate_tables(cur)
            cur.execute("SELECT * FROM affiliates WHERE user_id = %s", (user_id,))
            aff = cur.fetchone()
            if not aff:
                raise HTTPException(status_code=404, detail="Affiliate profile not found. Call POST /affiliate/join first")

            cur.execute(
                """
                SELECT id, order_id, order_total_etb, commission_rate, commission_etb, status, created_at
                FROM affiliate_commissions
                WHERE affiliate_id = %s
                ORDER BY id DESC
                """,
                (aff["id"],),
            )
            commissions = [
                {
                    "id": str(r["id"]),
                    "order_id": str(r["order_id"]),
                    "order_total_etb": float(r["order_total_etb"]),
                    "commission_rate": float(r["commission_rate"]),
                    "commission_etb": float(r["commission_etb"]),
                    "status": r["status"],
                    "created_at": r["created_at"].isoformat() if isinstance(r.get("created_at"), datetime) else str(r.get("created_at") or ""),
                }
                for r in cur.fetchall()
            ]
    data = _format_affiliate(aff)
    data["commissions"] = commissions
    return data


@router.post("/affiliate/click")
def track_affiliate_click(payload: AffiliateClickRequest):
    code = payload.code.strip().upper()
    with get_conn() as conn:
        with conn.cursor() as cur:
            _ensure_affiliate_tables(cur)
            cur.execute("SELECT id, is_active FROM affiliates WHERE UPPER(code) = %s", (code,))
            aff = cur.fetchone()
            if not aff or not aff["is_active"]:
                raise HTTPException(status_code=404, detail="Invalid or inactive affiliate code")

            cur.execute(
                "INSERT INTO affiliate_clicks (affiliate_id, product_id) VALUES (%s, %s)",
                (aff["id"], payload.product_id),
            )
            cur.execute(
                "UPDATE affiliates SET total_clicks = total_clicks + 1, updated_at = %s WHERE id = %s RETURNING total_clicks",
                (datetime.now(timezone.utc), aff["id"]),
            )
            total_clicks = cur.fetchone()["total_clicks"]
        conn.commit()
    return {"code": code, "total_clicks": int(total_clicks)}


@router.post("/affiliate/commissions", status_code=201)
def record_affiliate_commission(payload: AffiliateCommissionRequest, current_user=Depends(get_current_user)):
    _user_id, role = _user_id_and_role(current_user)
    if role not in ("admin", "vendor"):
        raise HTTPException(status_code=403, detail="Only admin or vendor can record commissions")

    code = payload.code.strip().upper()
    with get_conn() as conn:
        with conn.cursor() as cur:
            _ensure_order_tables(cur)
            _ensure_affiliate_tables(cur)

            cur.execute("SELECT * FROM affiliates WHERE UPPER(code) = %s", (code,))
            aff = cur.fetchone()
            if not aff:
                raise HTTPException(status_code=404, detail="Affiliate code not found")

            cur.execute("SELECT id, total_etb FROM orders WHERE id = %s", (payload.order_id,))
            order = cur.fetchone()
            if not order:
                raise HTTPException(status_code=404, detail="Order not found")

            order_total = float(order["total_etb"] or 0)
            rate = float(payload.commission_rate if payload.commission_rate is not None else aff["commission_rate"])
            commission_etb = round(order_total * (rate / 100.0), 2)

            cur.execute(
                """
                INSERT INTO affiliate_commissions (
                    affiliate_id, order_id, order_total_etb, commission_rate, commission_etb, status
                )
                VALUES (%s, %s, %s, %s, %s, 'pending')
                ON CONFLICT (affiliate_id, order_id) DO NOTHING
                RETURNING *
                """,
                (aff["id"], payload.order_id, order_total, rate, commission_etb),
            )
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=409, detail="Commission already recorded for this order and affiliate")

            cur.execute(
                """
                UPDATE affiliates
                SET total_earnings_etb = total_earnings_etb + %s, updated_at = %s
                WHERE id = %s
                """,
                (commission_etb, datetime.now(timezone.utc), aff["id"]),
            )
        conn.commit()
    return {
        "id": str(row["id"]),
        "code": aff["code"],
        "order_id": str(row["order_id"]),
        "order_total_etb": float(row["order_total_etb"]),
        "commission_rate": float(row["commission_rate"]),
        "commission_etb": float(row["commission_etb"]),
        "status": row["status"],
    }
