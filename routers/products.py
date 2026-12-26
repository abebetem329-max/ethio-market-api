from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from typing import Optional
from database import get_conn
from deps import get_current_user

router = APIRouter(tags=["Products"])

class ProductCreate(BaseModel):
    category_id: Optional[str] = None
    title: str
    description: Optional[str] = None
    price_etb: float
    stock_qty: int = 0
    image_url: Optional[str] = None

class ProductUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    price_etb: Optional[float] = None
    stock_qty: Optional[int] = None
    is_active: Optional[bool] = None

def _user_id_and_role(current_user):
    if isinstance(current_user, dict):
        return str(current_user["id"]), current_user["role"]
    return str(current_user.id), current_user.role

@router.get("/products")
def list_products(
    category_id: Optional[str] = Query(default=None),
    vendor_id: Optional[str] = Query(default=None),
    q: Optional[str] = Query(default=None),
):
    sql = """
        SELECT id, vendor_id, category_id, title, description, price AS price_etb, stock_quantity AS stock_qty, is_active
        FROM products
        WHERE is_active = true
    """
    params = []
    if category_id:
        sql += " AND category_id = %s"
        params.append(category_id)
    if vendor_id:
        sql += " AND vendor_id = %s"
        params.append(vendor_id)
    if q:
        sql += " AND (title ILIKE %s OR description ILIKE %s)"
        like = f"%{q.strip()}%"
        params.extend([like, like])
    sql += " ORDER BY created_at DESC"

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
    return [
        {
            "id": str(r["id"]),
            "vendor_id": str(r["vendor_id"]),
            "category_id": str(r["category_id"]) if r["category_id"] else None,
            "title": r["title"],
            "description": r["description"],
            "price_etb": float(r["price_etb"]),
            "stock_qty": r["stock_qty"],
            "image_url": r.get("image_url"),
            "is_active": r["is_active"],
        }
        for r in rows
    ]

@router.post("/products", status_code=201)
def create_product(payload: ProductCreate, current_user=Depends(get_current_user)):
    user_id, role = _user_id_and_role(current_user)
    if role not in ("vendor", "admin"):
        raise HTTPException(status_code=403, detail="Vendor or admin access required")

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM vendors WHERE user_id = %s", (user_id,))
            vendor = cur.fetchone()
            if not vendor:
                raise HTTPException(status_code=400, detail="Create a vendor profile first")
            vendor_id = vendor["id"]

            cur.execute(
                """
                INSERT INTO products (vendor_id, category_id, sku, slug, title, description, price, currency, stock_quantity)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id, vendor_id, category_id, title, description, price AS price_etb, stock_quantity AS stock_qty, is_active
                """,
                (
                    vendor_id,
                    payload.category_id,
                    f"SKU-{payload.title.strip().upper().replace(' ', '-')[:20]}",
                    f"{payload.title.strip().lower().replace(' ', '-')}",
                    payload.title.strip(),
                    payload.description,
                    payload.price_etb,
                    "ETB",
                    payload.stock_qty,
                ),
            )
            row = cur.fetchone()
        conn.commit()
    return {
        "id": str(row["id"]),
        "vendor_id": str(row["vendor_id"]),
        "category_id": str(row["category_id"]) if row["category_id"] else None,
        "title": row["title"],
        "price_etb": float(row["price_etb"]),
        "stock_qty": row["stock_qty"],
        "is_active": row["is_active"],
    }


@router.get("/products/{product_id}")
def get_product(product_id: str):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, vendor_id, category_id, title, description,
                       price AS price_etb, stock_quantity AS stock_qty, is_active
                FROM products
                WHERE id = %s
                """,
                (product_id,),
            )
            r = cur.fetchone()
    if not r:
        raise HTTPException(status_code=404, detail="Product not found")
    return {
        "id": str(r["id"]),
        "vendor_id": str(r["vendor_id"]),
        "category_id": str(r["category_id"]) if r["category_id"] else None,
        "title": r["title"],
        "description": r["description"],
        "price_etb": float(r["price_etb"]),
        "stock_qty": r["stock_qty"],
        "image_url": r.get("image_url"),
        "is_active": r["is_active"],
    }


@router.patch("/products/{product_id}")
def update_product(
    product_id: str,
    payload: ProductUpdate,
    current_user=Depends(get_current_user),
):
    user_id, role = _user_id_and_role(current_user)
    if role not in ("vendor", "admin"):
        raise HTTPException(status_code=403, detail="Vendor or admin access required")

    updates = []
    params = []
    if payload.title is not None:
        updates.append("title = %s")
        params.append(payload.title.strip())
    if payload.description is not None:
        updates.append("description = %s")
        params.append(payload.description)
    if payload.price_etb is not None:
        updates.append("price = %s")
        params.append(payload.price_etb)
    if payload.stock_qty is not None:
        updates.append("stock_quantity = %s")
        params.append(payload.stock_qty)
    if payload.is_active is not None:
        updates.append("is_active = %s")
        params.append(payload.is_active)

    if not updates:
        raise HTTPException(status_code=400, detail="No fields to update")

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT p.id, v.user_id AS owner_user_id
                FROM products p
                JOIN vendors v ON v.id = p.vendor_id
                WHERE p.id = %s
                """,
                (product_id,),
            )
            existing = cur.fetchone()
            if not existing:
                raise HTTPException(status_code=404, detail="Product not found")
            if role != "admin" and str(existing["owner_user_id"]) != user_id:
                raise HTTPException(status_code=403, detail="Not allowed to update this product")

            params.append(product_id)
            cur.execute(
                f"""
                UPDATE products
                SET {", ".join(updates)}
                WHERE id = %s
                RETURNING id, vendor_id, category_id, title, description,
                          price AS price_etb, stock_quantity AS stock_qty, is_active
                """,
                params,
            )
            r = cur.fetchone()
        conn.commit()

    return {
        "id": str(r["id"]),
        "vendor_id": str(r["vendor_id"]),
        "category_id": str(r["category_id"]) if r["category_id"] else None,
        "title": r["title"],
        "description": r["description"],
        "price_etb": float(r["price_etb"]),
        "stock_qty": r["stock_qty"],
        "image_url": r.get("image_url"),
        "is_active": r["is_active"],
    }


@router.delete("/products/{product_id}")
def delete_product(product_id: str, current_user=Depends(get_current_user)):
    user_id, role = _user_id_and_role(current_user)
    if role not in ("vendor", "admin"):
        raise HTTPException(status_code=403, detail="Vendor or admin access required")

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT p.id, v.user_id AS owner_user_id
                FROM products p
                JOIN vendors v ON v.id = p.vendor_id
                WHERE p.id = %s
                """,
                (product_id,),
            )
            existing = cur.fetchone()
            if not existing:
                raise HTTPException(status_code=404, detail="Product not found")
            if role != "admin" and str(existing["owner_user_id"]) != user_id:
                raise HTTPException(status_code=403, detail="Not allowed to delete this product")

            cur.execute("DELETE FROM products WHERE id = %s", (product_id,))
        conn.commit()

    return {"detail": "Product deleted", "id": product_id}
