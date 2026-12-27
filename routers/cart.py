from datetime import datetime, timezone
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from database import get_conn
from deps import get_current_user
from routers.orders import (
    _ensure_order_tables,
    _fetch_order_with_items,
    _insert_order_dynamically,
    _user_id_and_role,
)

router = APIRouter(tags=["Cart"])


class CartItemAdd(BaseModel):
    product_id: str
    quantity: int = Field(default=1, gt=0)


class CartItemUpdate(BaseModel):
    quantity: int = Field(..., gt=0)


class CartCheckoutRequest(BaseModel):
    shipping_address: Optional[str] = None
    notes: Optional[str] = None


def _ensure_cart_table(cur):
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS cart_items (
            id BIGSERIAL PRIMARY KEY,
            user_id TEXT NOT NULL,
            product_id TEXT NOT NULL,
            quantity INTEGER NOT NULL CHECK (quantity > 0),
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE (user_id, product_id)
        );
        """
    )


def _insert_order_item_dynamically(cur, order_id, product_id, vendor_id, title, unit_price, quantity, line_total):
    cur.execute(
        """
        SELECT column_name, data_type, is_nullable, column_default, is_identity, is_generated
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'order_items'
        """
    )
    cols = {r["column_name"]: r for r in cur.fetchall()}
    candidates = {
        "order_id": order_id,
        "product_id": str(product_id),
        "vendor_id": str(vendor_id),
        "product_title": title,
        "title": title,
        "title_snapshot": title,
        "unit_price": unit_price,
        "unit_price_etb": unit_price,
        "price": unit_price,
        "quantity": quantity,
        "line_total": line_total,
        "line_total_etb": line_total,
        "total": line_total,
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
            fallback = 0 if any(t in dt for t in ("int", "numeric", "decimal", "double", "real")) else ""
            insert_cols.append(k)
            insert_vals.append(fallback)
    placeholders = ", ".join(["%s"] * len(insert_cols))
    cur.execute(f"INSERT INTO order_items ({', '.join(insert_cols)}) VALUES ({placeholders})", tuple(insert_vals))


def _build_cart_response(cur, user_id: str):
    cur.execute(
        """
        SELECT ci.id, ci.product_id, ci.quantity, ci.updated_at,
               p.title, p.price, p.stock_quantity, p.is_active, p.vendor_id
        FROM cart_items ci
        LEFT JOIN products p ON p.id::text = ci.product_id::text
        WHERE ci.user_id = %s
        ORDER BY ci.id ASC
        """,
        (user_id,),
    )
    rows = cur.fetchall()

    items = []
    subtotal = 0.0
    for r in rows:
        price = float(r["price"]) if r["price"] is not None else 0.0
        qty = int(r["quantity"])
        line_total = round(price * qty, 2)
        subtotal = round(subtotal + line_total, 2)
        items.append(
            {
                "id": str(r["id"]),
                "product_id": str(r["product_id"]),
                "title": r["title"],
                "unit_price_etb": price,
                "quantity": qty,
                "line_total_etb": line_total,
                "stock_quantity": int(r["stock_quantity"]) if r["stock_quantity"] is not None else 0,
                "is_active": bool(r["is_active"]) if r["is_active"] is not None else False,
            }
        )

    return {
        "user_id": user_id,
        "item_count": sum(i["quantity"] for i in items),
        "subtotal_etb": subtotal,
        "items": items,
    }


@router.get("/cart")
def get_cart(current_user=Depends(get_current_user)):
    user_id, _role = _user_id_and_role(current_user)
    with get_conn() as conn:
        with conn.cursor() as cur:
            _ensure_cart_table(cur)
            return _build_cart_response(cur, user_id)


@router.post("/cart/items", status_code=201)
def add_cart_item(payload: CartItemAdd, current_user=Depends(get_current_user)):
    user_id, _role = _user_id_and_role(current_user)
    with get_conn() as conn:
        with conn.cursor() as cur:
            _ensure_cart_table(cur)
            cur.execute(
                "SELECT id, stock_quantity, is_active FROM products WHERE id::text = %s",
                (payload.product_id,),
            )
            product = cur.fetchone()
            if not product or not product["is_active"]:
                raise HTTPException(status_code=404, detail="Product not found or inactive")

            cur.execute(
                "SELECT id, quantity FROM cart_items WHERE user_id = %s AND product_id = %s",
                (user_id, payload.product_id),
            )
            existing = cur.fetchone()
            new_qty = payload.quantity + (int(existing["quantity"]) if existing else 0)
            if int(product["stock_quantity"]) < new_qty:
                raise HTTPException(
                    status_code=400,
                    detail=f"Insufficient stock (available: {product['stock_quantity']})",
                )

            now_utc = datetime.now(timezone.utc)
            if existing:
                cur.execute(
                    "UPDATE cart_items SET quantity = %s, updated_at = %s WHERE id = %s",
                    (new_qty, now_utc, existing["id"]),
                )
            else:
                cur.execute(
                    """
                    INSERT INTO cart_items (user_id, product_id, quantity, created_at, updated_at)
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    (user_id, payload.product_id, payload.quantity, now_utc, now_utc),
                )
            result = _build_cart_response(cur, user_id)
        conn.commit()
    return result


@router.patch("/cart/items/{item_id}")
def update_cart_item(item_id: int, payload: CartItemUpdate, current_user=Depends(get_current_user)):
    user_id, _role = _user_id_and_role(current_user)
    with get_conn() as conn:
        with conn.cursor() as cur:
            _ensure_cart_table(cur)
            cur.execute(
                "SELECT id, product_id FROM cart_items WHERE id = %s AND user_id = %s",
                (item_id, user_id),
            )
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Cart item not found")

            cur.execute(
                "SELECT stock_quantity FROM products WHERE id::text = %s",
                (str(row["product_id"]),),
            )
            product = cur.fetchone()
            if product and int(product["stock_quantity"]) < payload.quantity:
                raise HTTPException(
                    status_code=400,
                    detail=f"Insufficient stock (available: {product['stock_quantity']})",
                )

            cur.execute(
                "UPDATE cart_items SET quantity = %s, updated_at = %s WHERE id = %s",
                (payload.quantity, datetime.now(timezone.utc), item_id),
            )
            result = _build_cart_response(cur, user_id)
        conn.commit()
    return result


@router.delete("/cart/items/{item_id}")
def delete_cart_item(item_id: int, current_user=Depends(get_current_user)):
    user_id, _role = _user_id_and_role(current_user)
    with get_conn() as conn:
        with conn.cursor() as cur:
            _ensure_cart_table(cur)
            cur.execute(
                "DELETE FROM cart_items WHERE id = %s AND user_id = %s RETURNING id",
                (item_id, user_id),
            )
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="Cart item not found")
            result = _build_cart_response(cur, user_id)
        conn.commit()
    return result


@router.post("/cart/checkout", status_code=201)
def checkout_cart(payload: CartCheckoutRequest, current_user=Depends(get_current_user)):
    user_id, _role = _user_id_and_role(current_user)
    with get_conn() as conn:
        with conn.cursor() as cur:
            _ensure_cart_table(cur)
            _ensure_order_tables(cur)

            cur.execute(
                "SELECT product_id, quantity FROM cart_items WHERE user_id = %s ORDER BY id ASC",
                (user_id,),
            )
            cart_rows = cur.fetchall()
            if not cart_rows:
                raise HTTPException(status_code=400, detail="Cart is empty")

            resolved_items = []
            total_etb = 0.0
            for c_row in cart_rows:
                cur.execute(
                    """
                    SELECT id, vendor_id, title, price, stock_quantity, is_active
                    FROM products
                    WHERE id::text = %s
                    FOR UPDATE
                    """,
                    (str(c_row["product_id"]),),
                )
                product = cur.fetchone()
                if not product or not product["is_active"]:
                    raise HTTPException(
                        status_code=404,
                        detail=f"Product {c_row['product_id']} not found or inactive",
                    )
                qty = int(c_row["quantity"])
                if int(product["stock_quantity"]) < qty:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Insufficient stock for '{product['title']}'",
                    )
                unit_price = float(product["price"])
                line_total = round(unit_price * qty, 2)
                total_etb = round(total_etb + line_total, 2)
                resolved_items.append(
                    {
                        "product_id": product["id"],
                        "vendor_id": product["vendor_id"],
                        "title": product["title"],
                        "unit_price": unit_price,
                        "quantity": qty,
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
                _insert_order_item_dynamically(
                    cur,
                    order_id,
                    r_item["product_id"],
                    r_item["vendor_id"],
                    r_item["title"],
                    r_item["unit_price"],
                    r_item["quantity"],
                    r_item["line_total"],
                )
                cur.execute(
                    "UPDATE products SET stock_quantity = stock_quantity - %s WHERE id = %s",
                    (r_item["quantity"], r_item["product_id"]),
                )

            cur.execute("DELETE FROM cart_items WHERE user_id = %s", (user_id,))
            order_obj = _fetch_order_with_items(cur, order_id)
        conn.commit()
    return order_obj
