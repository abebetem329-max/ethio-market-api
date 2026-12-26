import uuid
from datetime import datetime, timezone
from typing import List, Optional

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
            user_id TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            total_etb NUMERIC(12, 2) NOT NULL DEFAULT 0,
            shipping_address TEXT,
            notes TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """
    )
    cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS user_id TEXT;")
    cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS shipping_address TEXT;")
    cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS notes TEXT;")
    cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS total_etb NUMERIC(12, 2) NOT NULL DEFAULT 0;");
    cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS subtotal NUMERIC(12, 2) NOT NULL DEFAULT 0;");
    cur.execute("ALTER TABLE orders ALTER COLUMN subtotal SET DEFAULT 0;")
    cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();")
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


def _fetch_order_with_items(cur, order_id: int):
    cur.execute(
        """
        SELECT id, user_id, status, total_etb, created_at, updated_at
        FROM orders
        WHERE id = %s
        """,
        (order_id,),
    )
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

    return {
        "id": str(order["id"]),
        "user_id": str(order["user_id"]),
        "status": order["status"],
        "total_etb": float(order["total_etb"]),
        "created_at": order["created_at"].isoformat()
        if isinstance(order["created_at"], datetime)
        else str(order["created_at"]),
        "updated_at": order["updated_at"].isoformat()
        if isinstance(order["updated_at"], datetime)
        else str(order["updated_at"]),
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
                    line_total = unit_price * item.quantity
                    total_etb += line_total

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
                cur.execute(
                    """
                    INSERT INTO orders (order_number, user_id, status, subtotal, total_etb, shipping_address, notes)
                    VALUES (%s, %s, 'pending', %s, %s, %s, %s)
                    RETURNING id
                    """
                    ,
                    (order_number, user_id, total_etb, total_etb, payload.shipping_address, payload.notes),
                )
                order_id = cur.fetchone()["id"]

                for r_item in resolved_items:
                    cur.execute(
                        """
                        INSERT INTO order_items (
                            order_id, product_id, vendor_id, title_snapshot,
                            unit_price_etb, quantity, line_total_etb
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            order_id,
                            r_item["product_id"],
                            r_item["vendor_id"],
                            r_item["title"],
                            r_item["unit_price"],
                            r_item["quantity"],
                            r_item["line_total"],
                        ),
                    )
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
                    JOIN vendors v ON v.id = oi.vendor_id
                    WHERE (o.user_id = %s OR v.user_id = %s)
                """
                params = [user_id, user_id]
            else:
                sql = "SELECT id FROM orders WHERE user_id = %s"
                params = [user_id]

            if status:
                sql += " AND status = %s"
                params.append(status.strip().lower())

            sql += " ORDER BY created_at DESC"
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
                    JOIN vendors v ON v.id = oi.vendor_id
                    WHERE oi.order_id = %s AND v.user_id = %s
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
