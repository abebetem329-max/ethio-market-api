from datetime import datetime, timezone
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from database import get_conn
from deps import get_current_user
from routers.orders import _ensure_order_tables, _user_id_and_role

router = APIRouter(tags=["Delivery"])


class DeliveryAssignRequest(BaseModel):
    order_id: int
    courier_name: Optional[str] = None
    courier_phone: Optional[str] = None
    pickup_address: Optional[str] = None
    dropoff_address: Optional[str] = None
    notes: Optional[str] = None


class DeliveryStatusUpdate(BaseModel):
    status: str = Field(..., description="assigned, picked_up, in_transit, delivered, failed")
    notes: Optional[str] = None


def _ensure_deliveries_table(cur):
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS deliveries (
            id BIGSERIAL PRIMARY KEY,
            order_id BIGINT UNIQUE NOT NULL,
            tracking_code TEXT UNIQUE NOT NULL,
            courier_name TEXT,
            courier_phone TEXT,
            pickup_address TEXT,
            dropoff_address TEXT,
            status TEXT NOT NULL DEFAULT 'assigned',
            notes TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """
    )
    cur.execute("ALTER TABLE deliveries ADD COLUMN IF NOT EXISTS tracking_code TEXT;")
    cur.execute("ALTER TABLE deliveries ADD COLUMN IF NOT EXISTS courier_name TEXT;")
    cur.execute("ALTER TABLE deliveries ADD COLUMN IF NOT EXISTS courier_phone TEXT;")
    cur.execute("ALTER TABLE deliveries ADD COLUMN IF NOT EXISTS pickup_address TEXT;")
    cur.execute("ALTER TABLE deliveries ADD COLUMN IF NOT EXISTS dropoff_address TEXT;")
    cur.execute("ALTER TABLE deliveries ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'assigned';")
    cur.execute("ALTER TABLE deliveries ADD COLUMN IF NOT EXISTS notes TEXT;")
    cur.execute("ALTER TABLE deliveries ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT NOW();")
    cur.execute("ALTER TABLE deliveries ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();")
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_deliveries_tracking_code ON deliveries (tracking_code);")



def _format_delivery(row):
    return {
        "id": str(row["id"]),
        "order_id": str(row["order_id"]),
        "tracking_code": row["tracking_code"],
        "courier_name": row.get("courier_name"),
        "courier_phone": row.get("courier_phone"),
        "pickup_address": row.get("pickup_address"),
        "dropoff_address": row.get("dropoff_address"),
        "status": row["status"],
        "notes": row.get("notes"),
        "created_at": row["created_at"].isoformat() if isinstance(row.get("created_at"), datetime) else str(row.get("created_at") or ""),
        "updated_at": row["updated_at"].isoformat() if isinstance(row.get("updated_at"), datetime) else str(row.get("updated_at") or ""),
    }


@router.post("/delivery/assign", status_code=201)
def assign_delivery(payload: DeliveryAssignRequest, current_user=Depends(get_current_user)):
    _user_id, role = _user_id_and_role(current_user)
    if role not in ("admin", "vendor"):
        raise HTTPException(status_code=403, detail="Only admin or vendor can assign deliveries")

    with get_conn() as conn:
        with conn.cursor() as cur:
            _ensure_order_tables(cur)
            _ensure_deliveries_table(cur)

            cur.execute("SELECT * FROM orders WHERE id = %s", (payload.order_id,))
            order = cur.fetchone()
            if not order:
                raise HTTPException(status_code=404, detail="Order not found")

            tracking_code = f"TRK-{uuid.uuid4().hex[:10].upper()}"
            dropoff = payload.dropoff_address or order.get("shipping_address")
            now_utc = datetime.now(timezone.utc)

            cur.execute(
                """
                INSERT INTO deliveries (
                    order_id, tracking_code, courier_name, courier_phone,
                    pickup_address, dropoff_address, status, notes, created_at, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, 'assigned', %s, %s, %s)
                ON CONFLICT (order_id) DO UPDATE SET
                    courier_name = COALESCE(EXCLUDED.courier_name, deliveries.courier_name),
                    courier_phone = COALESCE(EXCLUDED.courier_phone, deliveries.courier_phone),
                    pickup_address = COALESCE(EXCLUDED.pickup_address, deliveries.pickup_address),
                    dropoff_address = COALESCE(EXCLUDED.dropoff_address, deliveries.dropoff_address),
                    notes = COALESCE(EXCLUDED.notes, deliveries.notes),
                    updated_at = EXCLUDED.updated_at
                RETURNING *
                """,
                (
                    payload.order_id,
                    tracking_code,
                    payload.courier_name,
                    payload.courier_phone,
                    payload.pickup_address,
                    dropoff,
                    payload.notes,
                    now_utc,
                    now_utc,
                ),
            )
            delivery = cur.fetchone()
        conn.commit()
    return _format_delivery(delivery)


@router.get("/delivery/{order_id}")
def get_delivery_by_order(order_id: int, current_user=Depends(get_current_user)):
    user_id, role = _user_id_and_role(current_user)
    with get_conn() as conn:
        with conn.cursor() as cur:
            _ensure_order_tables(cur)
            _ensure_deliveries_table(cur)

            cur.execute("SELECT id, user_id FROM orders WHERE id = %s", (order_id,))
            order = cur.fetchone()
            if not order:
                raise HTTPException(status_code=404, detail="Order not found")

            if role not in ("admin", "vendor") and str(order.get("user_id") or "") != user_id:
                raise HTTPException(status_code=403, detail="Not allowed to view this delivery")

            cur.execute("SELECT * FROM deliveries WHERE order_id = %s", (order_id,))
            delivery = cur.fetchone()
            if not delivery:
                raise HTTPException(status_code=404, detail="Delivery not assigned yet for this order")
    return _format_delivery(delivery)


@router.patch("/delivery/{order_id}/status")
def update_delivery_status(
    order_id: int,
    payload: DeliveryStatusUpdate,
    current_user=Depends(get_current_user),
):
    _user_id, role = _user_id_and_role(current_user)
    if role not in ("admin", "vendor"):
        raise HTTPException(status_code=403, detail="Only admin or vendor can update delivery status")

    new_status = payload.status.strip().lower()
    allowed = {"assigned", "picked_up", "in_transit", "delivered", "failed"}
    if new_status not in allowed:
        raise HTTPException(status_code=400, detail=f"Invalid status. Allowed: {sorted(allowed)}")

    with get_conn() as conn:
        with conn.cursor() as cur:
            _ensure_deliveries_table(cur)
            now_utc = datetime.now(timezone.utc)
            cur.execute(
                """
                UPDATE deliveries
                SET status = %s, notes = COALESCE(%s, notes), updated_at = %s
                WHERE order_id = %s
                RETURNING *
                """,
                (new_status, payload.notes, now_utc, order_id),
            )
            delivery = cur.fetchone()
            if not delivery:
                raise HTTPException(status_code=404, detail="Delivery not found for this order")

            if new_status in ("picked_up", "in_transit"):
                cur.execute(
                    "UPDATE orders SET status = 'shipped', updated_at = %s WHERE id = %s",
                    (now_utc, order_id),
                )
            elif new_status == "delivered":
                cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();")
                cur.execute(
                    "UPDATE orders SET status = 'delivered', updated_at = %s WHERE id = %s",
                    (now_utc, order_id),
                )
        conn.commit()
    return _format_delivery(delivery)
