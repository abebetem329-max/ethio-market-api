from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from typing import Optional
from database import get_conn
from deps import get_current_user

router = APIRouter(tags=["Vendors & Categories"])

class CategoryCreate(BaseModel):
    name: str
    slug: str

class VendorCreate(BaseModel):
    store_name: str
    description: Optional[str] = None
    city: str = "Addis Ababa"

@router.get("/categories")
def list_categories():
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, name, slug FROM categories ORDER BY name")
            rows = cur.fetchall()
    return [{"id": str(r["id"]), "name": r["name"], "slug": r["slug"]} for r in rows]

@router.post("/categories", status_code=201)
def create_category(payload: CategoryCreate, current_user=Depends(get_current_user)):
    role = current_user["role"] if isinstance(current_user, dict) else current_user.role
    if role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO categories (name, slug)
                VALUES (%s, %s)
                ON CONFLICT (slug) DO NOTHING
                RETURNING id, name, slug
                """,
                (payload.name.strip(), payload.slug.strip().lower()),
            )
            row = cur.fetchone()
        conn.commit()
    if not row:
        raise HTTPException(status_code=409, detail="Category already exists")
    return {"id": str(row["id"]), "name": row["name"], "slug": row["slug"]}
