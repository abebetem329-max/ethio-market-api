from datetime import datetime, timezone
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from database import get_conn
from deps import get_current_user
from routers.orders import _ensure_order_tables, _user_id_and_role

router = APIRouter(tags=["Payments"])


class PaymentInitRequest(BaseModel):
    order_id: int
    provider: str = Field(default="chapa", description="chapa, telebirr, or manual")
    reference: Optional[str] = None


class PaymentVerifyRequest(BaseModel):
    status: str = Field(default="paid", description="paid or failed")
    reference: Optional[str] = None


def _ensure_payments_table(cur):
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS payments (
            id BIGSERIAL PRIMARY KEY,
            order_id BIGINT NOT NULL,
            user_id TEXT NOT NULL,
            provider TEXT NOT NULL DEFAULT 'chapa',
            tx_ref TEXT UNIQUE NOT NULL,
            amount_etb NUMERIC(12, 2) NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending',
            reference TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """
    )

    for stmt in (
        "ALTER TABLE payments DROP CONSTRAINT IF EXISTS payments_status_check;",
        "ALTER TABLE payments ADD CONSTRAINT payments_status_check CHECK (status IN ('pending', 'initiated', 'processing', 'held', 'paid', 'completed', 'failed', 'cancelled', 'refunded'));",
    ):
        try:
            cur.execute(stmt)
        except Exception:
            pass


def _insert_payment_dynamically(cur, order_id: int, user_id: str, provider: str, tx_ref: str, amount: float, reference: Optional[str], now_utc):
    cur.execute(
        """
        SELECT column_name, data_type, is_nullable, column_default, is_identity, is_generated
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'payments'
        """
    )
    cols = {r["column_name"]: r for r in cur.fetchall()}

    candidates = {
        "order_id": order_id,
        "user_id": user_id,
        "buyer_id": user_id,
        "customer_id": user_id,
        "provider": provider,
        "method": provider,
        "tx_ref": tx_ref,
        "amount_etb": amount,
        "amount": amount,
        "status": "pending",
        "reference": reference,
        "created_at": now_utc,
        "updated_at": now_utc,
    }

    insert_cols, insert_vals = [], []
    for k, v in candidates.items():
        if k in cols and cols[k].get("is_generated") != "ALWAYS":
            insert_cols.append(k)
            insert_vals.append(v)

    for k, meta in cols.items():
        if k in insert_cols or k == "id":
            continue
        if meta.get("is_identity") == "YES" or meta.get("is_generated") == "ALWAYS":
            continue
        if meta["is_nullable"] == "NO" and meta["column_default"] is None:
            dt = (meta["data_type"] or "").lower()
            if any(t in dt for t in ("int", "numeric", "decimal", "double", "real")):
                fallback = 0
            elif "bool" in dt:
                fallback = False
            elif "timestamp" in dt or "date" in dt:
                fallback = now_utc
            else:
                fallback = tx_ref if "ref" in k else ""
            insert_cols.append(k)
            insert_vals.append(fallback)

    placeholders = ", ".join(["%s"] * len(insert_cols))
    cur.execute(
        f"INSERT INTO payments ({', '.join(insert_cols)}) VALUES ({placeholders}) RETURNING *",
        tuple(insert_vals),
    )
    return cur.fetchone()


def _format_payment(row):
    return {
        "id": str(row["id"]),
        "order_id": str(row["order_id"]),
        "user_id": str(row.get("user_id") or row.get("buyer_id") or row.get("customer_id") or ""),
        "provider": row.get("provider") or row.get("method") or "chapa",
        "tx_ref": row["tx_ref"],
        "amount_etb": float(row.get("amount_etb") if row.get("amount_etb") is not None else (row.get("amount") or 0)),
        "status": row["status"],
        "reference": row.get("reference"),
        "created_at": row["created_at"].isoformat() if isinstance(row.get("created_at"), datetime) else str(row.get("created_at") or ""),
        "updated_at": row["updated_at"].isoformat() if isinstance(row.get("updated_at"), datetime) else str(row.get("updated_at") or ""),
    }


@router.post("/payments/init", status_code=201)
def init_payment(payload: PaymentInitRequest, current_user=Depends(get_current_user)):
    user_id, role = _user_id_and_role(current_user)
    provider = payload.provider.strip().lower()
    if provider not in {"chapa", "telebirr", "manual"}:
        raise HTTPException(status_code=400, detail="Invalid provider. Allowed: chapa, telebirr, manual")

    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                _ensure_order_tables(cur)
                _ensure_payments_table(cur)

                cur.execute("SELECT * FROM orders WHERE id = %s", (payload.order_id,))
                order = cur.fetchone()
                if not order:
                    raise HTTPException(status_code=404, detail="Order not found")

                owner_id = str(order.get("user_id") or order.get("buyer_id") or order.get("customer_id") or "")
                if role != "admin" and owner_id != user_id:
                    raise HTTPException(status_code=403, detail="Not allowed to pay for this order")

                amount = float(order.get("total_etb") or order.get("total_amount") or order.get("total") or 0)
                tx_ref = f"PAY-{uuid.uuid4().hex[:12].upper()}"
                now_utc = datetime.now(timezone.utc)

                payment = _insert_payment_dynamically(
                    cur, payload.order_id, user_id, provider, tx_ref, amount, payload.reference, now_utc
                )
            conn.commit()
        return _format_payment(payment)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to init payment: {exc}") from exc


@router.get("/payments/{order_id}")
def get_order_payments(order_id: int, current_user=Depends(get_current_user)):
    user_id, role = _user_id_and_role(current_user)

    with get_conn() as conn:
        with conn.cursor() as cur:
            _ensure_payments_table(cur)
            cur.execute(
                "SELECT * FROM payments WHERE order_id = %s ORDER BY id DESC",
                (order_id,),
            )
            rows = cur.fetchall()
            if role != "admin":
                rows = [r for r in rows if str(r.get("user_id") or r.get("buyer_id") or "") == user_id]
            return [_format_payment(r) for r in rows]


@router.patch("/payments/{tx_ref}/verify")
def verify_payment(
    tx_ref: str,
    payload: PaymentVerifyRequest,
    current_user=Depends(get_current_user),
):
    _user_id, role = _user_id_and_role(current_user)
    if role != "admin":
        raise HTTPException(status_code=403, detail="Only admin can verify payments")

    new_status = payload.status.strip().lower()
    if new_status not in {"paid", "failed"}:
        raise HTTPException(status_code=400, detail="Invalid status. Allowed: paid, failed")

    with get_conn() as conn:
        with conn.cursor() as cur:
            _ensure_payments_table(cur)
            cur.execute("SELECT * FROM payments WHERE tx_ref = %s", (tx_ref,))
            payment = cur.fetchone()
            if not payment:
                raise HTTPException(status_code=404, detail="Payment not found")

            now_utc = datetime.now(timezone.utc)
            cur.execute(
                """
                UPDATE payments
                SET status = %s, reference = COALESCE(%s, reference), updated_at = %s
                WHERE tx_ref = %s
                RETURNING *
                """,
                (new_status, payload.reference, now_utc, tx_ref),
            )
            updated = cur.fetchone()

            if new_status == "paid":
                cur.execute(
                    "UPDATE orders SET status = 'confirmed', updated_at = %s WHERE id = %s AND status = 'pending'",
                    (now_utc, updated["order_id"]),
                )
        conn.commit()
    return _format_payment(updated)
