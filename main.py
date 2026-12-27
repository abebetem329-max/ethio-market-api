from fastapi import FastAPI, HTTPException
from routers.auth import router as auth_router
from routers import cart, payments, vendor
from routers.vendors import router as vendors_router
from routers.products import router as products_router
from database import get_conn
from routers import orders

app = FastAPI(title="Ethio Market API")

@app.get("/")
def read_root():
    return {"message": "Ethio Market API በትክክል እየሰራ ነው!"}

@app.get("/health/db")
def check_db():
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT table_name
                    FROM information_schema.tables
                    WHERE table_schema = 'public'
                    ORDER BY table_name;
                """)
                tables = [row["table_name"] for row in cur.fetchall()]
        return {"status": "connected", "table_count": len(tables), "tables": tables}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

app.include_router(auth_router)
app.include_router(vendors_router)
app.include_router(products_router)

app.include_router(orders.router)
app.include_router(cart.router)
app.include_router(payments.router)
app.include_router(vendor.router)

from routers import affiliate, delivery
app.include_router(affiliate.router)
app.include_router(delivery.router)
