from datetime import datetime, timezone
from typing import List, Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from database import get_conn
from deps import get_current_user

router = APIRouter(tags=["Orders"])


class OrderItemCreate(BaseModel):
    product_id: str
    quantity: int = Field(..., gt=0)


class OrderCreate(BaseModel):
    items: List[OrderItemCreate] = Field(..., min_length=1)
    shipping_address: Optional[str] = None
    notes: Optional[str] = None


class OrderStatusUpdate(BaseModel):
    status: str = Field(..., min_length=2, max_length=32)


def _user_id_and_role(current_user):
    if isinstance(current_user, dict):
        return str(current_user["id"]), str(current_user.get("role", "customer"))
    return str(current_user.id), str(getattr(current_user, "role", "customer"))


def _ensure_order_tables(cur):
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS orders (
            id BIGSERIAL PRIMARY KEY,
            order_number TEXT,
            user_id TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            subtotal NUMERIC(12, 2) NOT NULL DEFAULT 0,
            total_etb NUMERIC(12, 2) NOT NULL DEFAULT 0,
            shipping_address TEXT,
            notes TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """
    )

    migrations = [
        "ALTER TABLE orders ADD COLUMN IF NOT EXISTS order_number TEXT;",
        "ALTER TABLE orders ADD COLUMN IF NOT EXISTS user_id TEXT;",
        "ALTER TABLE orders ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'pending';",
        "ALTER TABLE orders ADD COLUMN IF NOT EXISTS subtotal NUMERIC(12, 2) NOT NULL DEFAULT 0;",
        "ALTER TABLE orders ADD COLUMN IF NOT EXISTS total_etb NUMERIC(12, 2) NOT NULL DEFAULT 0;",
        "ALTER TABLE orders ADD COLUMN IF NOT EXISTS shipping_address TEXT;",
        "ALTER TABLE orders ADD COLUMN IF NOT EXISTS notes TEXT;",
        "ALTER TABLE orders ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT NOW();",
        "ALTER TABLE orders ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();",
        "ALTER TABLE orders ALTER COLUMN subtotal SET DEFAULT 0;",
        "ALTER TABLE orders ALTER COLUMN total_etb SET DEFAULT 0;",
    ]
    for stmt in migrations:
        try:
            cur.execute(stmt)
        except Exception:
            pass

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS order_items (
            id BIGSERIAL PRIMARY KEY,
            order_id BIGINT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
            product_id TEXT NOT NULL,
            vendor_id TEXT NOT NULL,
            title_snapshot TEXT NOT NULL,
            unit_price_etb NUMERIC(12, 2) NOT NULL,
            quantity INTEGER NOT NULL CHECK (quantity > 0),
            line_total_etb NUMERIC(12, 2) NOT NULL
        );
        """
    )

    for stmt in [
        "ALTER TABLE order_items ADD COLUMN IF NOT EXISTS title_snapshot TEXT NOT NULL DEFAULT '';",
        "ALTER TABLE order_items ADD COLUMN IF NOT EXISTS unit_price_etb NUMERIC(12, 2) NOT NULL DEFAULT 0;",
        "ALTER TABLE order_items ADD COLUMN IF NOT EXISTS line_total_etb NUMERIC(12, 2) NOT NULL DEFAULT 0;",
        "ALTER TABLE order_items ALTER COLUMN title_snapshot SET DEFAULT '';",
        "ALTER TABLE order_items ALTER COLUMN unit_price_etb SET DEFAULT 0;",
        "ALTER TABLE order_items ALTER COLUMN line_total_etb SET DEFAULT 0;",
    ]:
        try:
            cur.execute(stmt)
        except Exception:
            pass


def _insert_order_dynamically(cur, user_id: str, total_etb: float, shipping_address: Optional[str], notes: Optional[str], order_number: str) -> int:
    cur.execute(
        """
        SELECT column_name, data_type, is_nullable, column_default, is_identity, is_generated
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'orders'
        """
    )
    cols = {r["column_name"]: r for r in cur.fetchall()}

    candidate_values = {
        "order_number": order_number,
        "user_id": user_id,
        "buyer_id": user_id,
        "customer_id": user_id,
        "status": "pending",
        "subtotal": total_etb,
        "subtotal_etb": total_etb,
        "total_etb": total_etb,
        "total": total_etb,
        "shipping_address": shipping_address,
        "notes": notes,
        "channel": "web",
        "source": "web",
    }

    insert_cols = []
    insert_vals = []

    for col_name, val in candidate_values.items():
        if col_name in cols:
            meta = cols[col_name]
            if meta.get("is_generated") == "ALWAYS":
                continue
            insert_cols.append(col_name)
            insert_vals.append(val)

    for col_name, meta in cols.items():
        if col_name in insert_cols or col_name == "id":
            continue
        if meta.get("is_identity") == "YES" or meta.get("is_generated") == "ALWAYS":
            continue
        if meta["is_nullable"] == "NO" and meta["column_default"] is None:
            dt = (meta["data_type"] or "").lower()
            if any(t in dt for t in ("int", "numeric", "decimal", "double", "real")):
                fallback = 0
            elif "bool" in dt:
                fallback = False
            elif "uuid" in dt:
                fallback = user_id
            elif "timestamp" in dt or "date" in dt:
                fallback = datetime.now(timezone.utc)
            else:
                fallback = ""
            insert_cols.append(col_name)
            insert_vals.append(fallback)

    placeholders = ", ".join(["%s"] * len(insert_cols))
    col_sql = ", ".join(insert_cols)
    cur.execute(
        f"INSERT INTO orders ({col_sql}) VALUES ({placeholders}) RETURNING id",
        tuple(insert_vals),
    )
    row = cur.fetchone()
    return int(row["id"]) if isinstance(row, dict) else int(row[0])



def _insert_order_item_dynamically(cur, order_id: int, r_item: dict):
    cur.execute(
        """
        SELECT column_name, data_type, is_nullable, column_default, is_identity, is_generated
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'order_items'
        """
    )
    cols = {r["column_name"]: r for r in cur.fetchall()}

    candidate_values = {
        "order_id": order_id,
        "product_id": str(r_item["product_id"]),
        "vendor_id": str(r_item["vendor_id"]),
        "title_snapshot": r_item["title"],
        "product_title": r_item["title"],
        "title": r_item["title"],
        "name": r_item["title"],
        "unit_price_etb": r_item["unit_price"],
        "unit_price": r_item["unit_price"],
        "price": r_item["unit_price"],
        "quantity": r_item["quantity"],
        "qty": r_item["quantity"],
        "line_total_etb": r_item["line_total"],
        "line_total": r_item["line_total"],
        "subtotal": r_item["line_total"],
        "total": r_item["line_total"],
    }

    insert_cols = []
    insert_vals = []

    for col_name, val in candidate_values.items():
        if col_name in cols:
            meta = cols[col_name]
            if meta.get("is_generated") == "ALWAYS":
                continue
            insert_cols.append(col_name)
            insert_vals.append(val)

    for col_name, meta in cols.items():
        if col_name in insert_cols or col_name == "id":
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
                fallback = datetime.now(timezone.utc)
            else:
                fallback = ""
            insert_cols.append(col_name)
            insert_vals.append(fallback)

    placeholders = ", ".join(["%s"] * len(insert_cols))
    col_sql = ", ".join(insert_cols)
    cur.execute(
        _insert_order_item_dynamically(cur, order_id, r_item["product_id"], r_item["vendor_id"], r_item["title"], r_item["unit_price"], r_item["quantity"], r_item["line_total"])
