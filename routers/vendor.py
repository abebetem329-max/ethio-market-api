from fastapi import APIRouter, Depends, HTTPException

from database import get_conn
from deps import get_current_user
from routers.orders import _ensure_order_tables, _user_id_and_role

router = APIRouter(tags=["Vendor"])


@router.get("/vendor/dashboard")
def vendor_dashboard(current_user=Depends(get_current_user)):
    user_id, role = _user_id_and_role(current_user)
    if role not in ("vendor", "admin"):
        raise HTTPException(status_code=403, detail="Vendor or admin role required")
    with get_conn() as conn:
        with conn.cursor() as cur:
            _ensure_order_tables(cur)
            if role == "admin":
                cur.execute("SELECT COUNT(DISTINCT id) AS total_orders, COALESCE(SUM(total_etb), 0) AS total_revenue_etb FROM orders")
                stats = cur.fetchone()
                cur.execute("SELECT COUNT(*) AS product_count FROM products")
                prod_stats = cur.fetchone()
            else:
                cur.execute(
                    """
                    SELECT COUNT(DISTINCT oi.order_id) AS total_orders, COALESCE(SUM(oi.line_total_etb), 0) AS total_revenue_etb
                    FROM order_items oi JOIN vendors v ON v.id::text = oi.vendor_id::text
                    WHERE v.user_id::text = %s
                    """,
                    (user_id,),
                )
                stats = cur.fetchone()
                cur.execute(
                    """
                    SELECT COUNT(*) AS product_count
                    FROM products p JOIN vendors v ON v.id::text = p.vendor_id::text
                    WHERE v.user_id::text = %s
                    """,
                    (user_id,),
                )
                prod_stats = cur.fetchone()
    return {
        "total_orders": int(stats["total_orders"] or 0),
        "total_revenue_etb": float(stats["total_revenue_etb"] or 0),
        "product_count": int(prod_stats["product_count"] or 0),
    }


@router.get("/vendor/orders")
def vendor_orders(current_user=Depends(get_current_user)):
    user_id, role = _user_id_and_role(current_user)
    if role not in ("vendor", "admin"):
        raise HTTPException(status_code=403, detail="Vendor or admin role required")
    with get_conn() as conn:
        with conn.cursor() as cur:
            _ensure_order_tables(cur)
            if role == "admin":
                cur.execute("SELECT id, order_number, status, total_etb, created_at FROM orders ORDER BY id DESC")
            else:
                cur.execute(
                    """
                    SELECT DISTINCT o.id, o.order_number, o.status, o.total_etb, o.created_at
                    FROM orders o
                    JOIN order_items oi ON oi.order_id = o.id
                    JOIN vendors v ON v.id::text = oi.vendor_id::text
                    WHERE v.user_id::text = %s
                    ORDER BY o.id DESC
                    """,
                    (user_id,),
                )
            rows = cur.fetchall()
    return [
        {
            "id": str(r["id"]),
            "order_number": r["order_number"],
            "status": r["status"],
            "total_etb": float(r["total_etb"] or 0),
            "created_at": str(r["created_at"] or ""),
        }
        for r in rows
    ]
