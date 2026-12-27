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
        f"INSERT INTO order_items ({col_sql}) VALUES ({placeholders})",
        tuple(insert_vals),
    )


def _fetch_order_with_items(cur, order_id: int):
    cur.execute("SELECT * FROM orders WHERE id = %s", (order_id,))
    order = cur.fetchone()
    if not order:
        return None

    cur.execute(
        """
        SELECT id, order_id, product_id, vendor_id, title_snapshot,
               unit_price_etb, quantity, line_total_etb
        FROM order_items
        WHERE order_id = %s
        ORDER BY id ASC
        """,
        (order_id,),
    )
    items = cur.fetchall()

    created_at = order.get("created_at")
    updated_at = order.get("updated_at")
    raw_total = order.get("total_etb")
    if raw_total is None:
        raw_total = order.get("total", 0)

    return {
        "id": str(order["id"]),
        "order_number": order.get("order_number"),
        "user_id": str(order.get("user_id") or order.get("buyer_id") or order.get("customer_id") or ""),
        "status": order.get("status", "pending"),
        "subtotal": float(order["subtotal"]) if order.get("subtotal") is not None else float(raw_total or 0),
        "total_etb": float(raw_total or 0),
        "shipping_address": order.get("shipping_address"),
        "notes": order.get("notes"),
        "created_at": created_at.isoformat() if isinstance(created_at, datetime) else str(created_at or ""),
        "updated_at": updated_at.isoformat() if isinstance(updated_at, datetime) else str(updated_at or ""),
        "items": [
            {
                "id": str(item["id"]),
                "product_id": str(item["product_id"]),
                "vendor_id": str(item["vendor_id"]),
                "title": item["title_snapshot"],
                "unit_price_etb": float(item["unit_price_etb"]),
                "quantity": item["quantity"],
                "line_total_etb": float(item["line_total_etb"]),
            }
            for item in items
        ],
    }


@router.post("/orders", status_code=201)
def create_order(payload: OrderCreate, current_user=Depends(get_current_user)):
    user_id, _role = _user_id_and_role(current_user)

    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                _ensure_order_tables(cur)

                resolved_items = []
                total_etb = 0.0

                for item in payload.items:
                    cur.execute(
                        """
                        SELECT id, vendor_id, title, price, stock_quantity, is_active
                        FROM products
                        WHERE id = %s
                        FOR UPDATE
                        """,
                        (item.product_id,),
                    )
                    product = cur.fetchone()
                    if not product or not product["is_active"]:
                        raise HTTPException(
                            status_code=404,
                            detail=f"Product {item.product_id} not found or inactive",
                        )

                    stock_qty = int(product["stock_quantity"])
                    if stock_qty < item.quantity:
                        raise HTTPException(
                            status_code=400,
                            detail=f"Insufficient stock for '{product['title']}' (available: {stock_qty})",
                        )

                    unit_price = float(product["price"])
                    line_total = round(unit_price * item.quantity, 2)
                    total_etb = round(total_etb + line_total, 2)

                    resolved_items.append(
                        {
                            "product_id": product["id"],
                            "vendor_id": product["vendor_id"],
                            "title": product["title"],
                            "unit_price": unit_price,
                            "quantity": item.quantity,
                            "line_total": line_total,
                        }
                    )

                order_number = f"ORD-{uuid.uuid4().hex[:10].upper()}"
                order_id = _insert_order_dynamically(
                    cur=cur,
                    user_id=user_id,
                    total_etb=total_etb,
                    shipping_address=payload.shipping_address,
                    notes=payload.notes,
                    order_number=order_number,
                )

                for r_item in resolved_items:
                    _insert_order_item_dynamically(cur, order_id, r_item)
                    cur.execute(
                        """
                        UPDATE products
                        SET stock_quantity = stock_quantity - %s
                        WHERE id = %s
                        """,
                        (r_item["quantity"], r_item["product_id"]),
                    )

                result = _fetch_order_with_items(cur, order_id)
            conn.commit()
        return result
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to create order: {exc}") from exc


@router.get("/orders")
def list_orders(
    status: Optional[str] = Query(default=None),
    current_user=Depends(get_current_user),
):
    user_id, role = _user_id_and_role(current_user)

    with get_conn() as conn:
        with conn.cursor() as cur:
            _ensure_order_tables(cur)

            if role == "admin":
                sql = "SELECT id FROM orders WHERE 1=1"
                params = []
            elif role == "vendor":
                sql = """
                    SELECT DISTINCT o.id
                    FROM orders o
                    JOIN order_items oi ON oi.order_id = o.id
                    JOIN vendors v ON v.id::text = oi.vendor_id::text
                    WHERE (o.user_id::text = %s OR v.user_id::text = %s)
                """
                params = [user_id, user_id]
            else:
                sql = "SELECT id FROM orders WHERE user_id::text = %s"
                params = [user_id]

            if status:
                sql += " AND status = %s"
                params.append(status.strip().lower())

            sql += " ORDER BY id DESC"
            cur.execute(sql, params)
            order_ids = [r["id"] for r in cur.fetchall()]

            orders = []
            for oid in order_ids:
                order_obj = _fetch_order_with_items(cur, oid)
                if order_obj:
                    orders.append(order_obj)

    return orders


@router.get("/orders/{order_id}")
def get_order(order_id: int, current_user=Depends(get_current_user)):
    user_id, role = _user_id_and_role(current_user)

    with get_conn() as conn:
        with conn.cursor() as cur:
            _ensure_order_tables(cur)
            order_obj = _fetch_order_with_items(cur, order_id)
            if not order_obj:
                raise HTTPException(status_code=404, detail="Order not found")

            is_owner = order_obj["user_id"] == user_id
            is_vendor_in_order = False
            if role == "vendor" and not is_owner:
                cur.execute(
                    """
                    SELECT 1
                    FROM order_items oi
                    JOIN vendors v ON v.id::text = oi.vendor_id::text
                    WHERE oi.order_id = %s AND v.user_id::text = %s
                    LIMIT 1
                    """,
                    (order_id, user_id),
                )
                is_vendor_in_order = cur.fetchone() is not None

            if role != "admin" and not is_owner and not is_vendor_in_order:
                raise HTTPException(status_code=403, detail="Not allowed to view this order")

    return order_obj


@router.patch("/orders/{order_id}/status")
def update_order_status(
    order_id: int,
    payload: OrderStatusUpdate,
    current_user=Depends(get_current_user),
):
    user_id, role = _user_id_and_role(current_user)
    new_status = payload.status.strip().lower()
    allowed_statuses = {"pending", "confirmed", "shipped", "delivered", "cancelled"}
    if new_status not in allowed_statuses:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid status. Allowed: {sorted(allowed_statuses)}",
        )

    with get_conn() as conn:
        with conn.cursor() as cur:
            _ensure_order_tables(cur)
            cur.execute("SELECT id, user_id, status FROM orders WHERE id = %s", (order_id,))
            order = cur.fetchone()
            if not order:
                raise HTTPException(status_code=404, detail="Order not found")

            is_owner = str(order["user_id"]) == user_id
            if role not in ("admin", "vendor") and not (is_owner and new_status == "cancelled"):
                raise HTTPException(status_code=403, detail="Not allowed to update order status")

            now_utc = datetime.now(timezone.utc)
            cur.execute(
                """
                UPDATE orders
                SET status = %s, updated_at = %s
                WHERE id = %s
                """,
                (new_status, now_utc, order_id),
            )
            updated = _fetch_order_with_items(cur, order_id)
        conn.commit()

    return updated
