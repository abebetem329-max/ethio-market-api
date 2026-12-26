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
