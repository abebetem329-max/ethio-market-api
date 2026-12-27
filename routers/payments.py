from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from typing import Optional
import urllib.error
import urllib.request
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field

from database import get_conn
from deps import get_current_user
from routers.orders import _ensure_order_tables, _user_id_and_role

router = APIRouter(tags=["Payments"])

CHAPA_SECRET_KEY = os.getenv("CHAPA_SECRET_KEY", "").strip()
CHAPA_WEBHOOK_SECRET = os.getenv("CHAPA_WEBHOOK_SECRET", "").strip()
CHAPA_CALLBACK_URL = os.getenv("CHAPA_CALLBACK_URL", "").strip()
CHAPA_RETURN_URL = os.getenv("CHAPA_RETURN_URL", "").strip()
CHAPA_INIT_URL = "https://api.chapa.co/v1/transaction/initialize"
CHAPA_VERIFY_URL = "https://api.chapa.co/v1/transaction/verify"

SUPPORTED_METHODS = {
    "chapa": {
        "name": "Chapa Checkout",
        "supports_redirect": True,
        "instructions": "Redirect buyer to checkout_url to complete card, Telebirr, or mobile banking payment.",
    },
    "telebirr": {
        "name": "Telebirr",
        "supports_redirect": True,
        "instructions": "Pay via Telebirr app/USSD using tx_ref as reference, then verify payment.",
    },
    "cbe_birr": {
        "name": "CBE Birr",
        "supports_redirect": False,
        "instructions": "Transfer via CBE Birr using tx_ref in remarks, then confirm with admin/webhook.",
    },
    "cod": {
        "name": "Cash on Delivery",
        "supports_redirect": False,
        "instructions": "Pay cash in ETB to the courier upon delivery.",
    },
    "manual": {
        "name": "Manual / Bank Transfer",
        "supports_redirect": False,
        "instructions": "Submit bank transfer reference and wait for admin verification.",
    },
}


class PaymentInitRequest(BaseModel):
    order_id: int
    provider: str = Field(default="chapa", description="chapa, telebirr, cbe_birr, cod, or manual")
    reference: Optional[str] = None
    return_url: Optional[str] = None
    email: Optional[str] = None
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    phone_number: Optional[str] = None


class PaymentVerifyRequest(BaseModel):
    status: str = Field(default="paid", description="paid or failed")
    reference: Optional[str] = None


def _ensure_payments_table(cur):
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS payments (
            id BIGSERIAL PRIMARY KEY,
            order_id BIGINT NOT NULL,
            user_id TEXT NOT NULL,
            provider TEXT NOT NULL DEFAULT 'chapa',
            tx_ref TEXT UNIQUE NOT NULL,
            amount_etb NUMERIC(12, 2) NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending',
            reference TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """
    )


def _chapa_initialize_checkout(payload, tx_ref, amount, user_email):
    if not CHAPA_SECRET_KEY:
        return None
    body = {
        "amount": f"{amount:.2f}",
        "currency": "ETB",
        "email": (payload.email or user_email or "buyer@ethiomarket.et").strip(),
        "first_name": (payload.first_name or "Ethio").strip(),
        "last_name": (payload.last_name or "Buyer").strip(),
        "tx_ref": tx_ref,
        "customization": {
            "title": "Ethio Market",
            "description": f"Order #{payload.order_id} payment",
        },
    }
    if payload.phone_number:
        body["phone_number"] = payload.phone_number.strip()
    if CHAPA_CALLBACK_URL:
        body["callback_url"] = CHAPA_CALLBACK_URL
    return_url = (payload.return_url or CHAPA_RETURN_URL).strip()
    if return_url:
        body["return_url"] = return_url
    req = urllib.request.Request(
        CHAPA_INIT_URL,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {CHAPA_SECRET_KEY}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            checkout_url = (data.get("data") or {}).get("checkout_url")
            return str(checkout_url) if checkout_url else None
    except (urllib.error.URLError, TimeoutError, ValueError, KeyError):
        return None


def _chapa_verify_tx(tx_ref):
    if not CHAPA_SECRET_KEY or not tx_ref:
        return None
    req = urllib.request.Request(
        f"{CHAPA_VERIFY_URL}/{tx_ref}",
        headers={"Authorization": f"Bearer {CHAPA_SECRET_KEY}"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            status = str((data.get("data") or {}).get("status") or "").lower()
            if status == "success":
                return True
            if status in {"failed", "cancelled", "expired"}:
                return False
    except (urllib.error.URLError, TimeoutError, ValueError, KeyError):
        return None
    return None


def _verify_chapa_signature(raw_body, chapa_signature, x_signature):
    if not CHAPA_WEBHOOK_SECRET:
        return True
    provided = (chapa_signature or x_signature or "").strip()
    if not provided:
        return False
    expected_hex = hmac.new(
        CHAPA_WEBHOOK_SECRET.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(provided.lower(), expected_hex.lower())


def _format_payment(row, override_checkout_url=None):
    provider = row["provider"]
    tx_ref = row["tx_ref"]
    meta = SUPPORTED_METHODS.get(provider, SUPPORTED_METHODS["manual"])
    checkout_url = override_checkout_url or (
        f"https://checkout.chapa.co/checkout/payment/{tx_ref}"
        if provider == "chapa"
        else None
    )
    return {
        "id": str(row["id"]),
        "order_id": str(row["order_id"]),
        "user_id": str(row["user_id"]),
        "provider": provider,
        "provider_name": meta["name"],
        "tx_ref": tx_ref,
        "checkout_url": checkout_url,
        "instructions": meta["instructions"],
        "amount_etb": float(row["amount_etb"]),
        "status": row["status"],
        "reference": row["reference"],
        "created_at": row["created_at"].isoformat() if isinstance(row["created_at"], datetime) else str(row["created_at"] or ""),
        "updated_at": row["updated_at"].isoformat() if isinstance(row["updated_at"], datetime) else str(row["updated_at"] or ""),
    }


@router.get("/payments/methods")
def list_payment_methods():
    return [
        {
            "id": key,
            "name": info["name"],
            "supports_redirect": info["supports_redirect"],
            "instructions": info["instructions"],
        }
        for key, info in SUPPORTED_METHODS.items()
    ]


@router.post("/payments/init", status_code=201)
def init_payment(payload: PaymentInitRequest, current_user=Depends(get_current_user)):
    user_id, role = _user_id_and_role(current_user)
    provider = payload.provider.strip().lower()
    if provider not in SUPPORTED_METHODS:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid provider. Allowed: {sorted(SUPPORTED_METHODS.keys())}",
        )

    with get_conn() as conn:
        with conn.cursor() as cur:
            _ensure_order_tables(cur)
            _ensure_payments_table(cur)

            cur.execute("SELECT * FROM orders WHERE id = %s", (payload.order_id,))
            order = cur.fetchone()
            if not order:
                raise HTTPException(status_code=404, detail="Order not found")

            owner_id = str(order.get("user_id") or order.get("buyer_id") or order.get("customer_id") or "")
            if role != "admin" and owner_id != user_id:
                raise HTTPException(status_code=403, detail="Not allowed to pay for this order")

            amount = float(order.get("total_etb") or order.get("total_amount") or order.get("total") or 0)
            tx_ref = f"PAY-{uuid.uuid4().hex[:12].upper()}"
            now_utc = datetime.now(timezone.utc)

            if isinstance(current_user, dict):
                user_email = str(current_user.get("email") or "")
            else:
                user_email = str(getattr(current_user, "email", "") or "")

            live_checkout_url = None
            if provider == "chapa":
                live_checkout_url = _chapa_initialize_checkout(payload, tx_ref, amount, user_email)

            cur.execute(
                """
                INSERT INTO payments (
                    order_id, user_id, provider, tx_ref, amount_etb,
                    status, reference, created_at, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, 'pending', %s, %s, %s)
                RETURNING *
                """,
                (payload.order_id, user_id, provider, tx_ref, amount, payload.reference, now_utc, now_utc),
            )
            payment = cur.fetchone()
        conn.commit()
    return _format_payment(payment, override_checkout_url=live_checkout_url)


@router.post("/payments/chapa/webhook")
async def chapa_webhook(
    request: Request,
    chapa_signature: Optional[str] = Header(default=None, alias="Chapa-Signature"),
    x_chapa_signature: Optional[str] = Header(default=None, alias="x-chapa-signature"),
):
    raw_body = await request.body()
    if not _verify_chapa_signature(raw_body, chapa_signature, x_chapa_signature):
        raise HTTPException(status_code=401, detail="Invalid Chapa webhook signature")

    try:
        payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON webhook payload") from exc

    tx_ref = str(payload.get("tx_ref") or (payload.get("data") or {}).get("tx_ref") or "").strip()
    if not tx_ref:
        raise HTTPException(status_code=400, detail="Missing tx_ref in webhook payload")

    event_status = str(payload.get("status") or payload.get("event") or "").lower()
    verified = _chapa_verify_tx(tx_ref)
    if verified is True:
        new_status = "paid"
    elif verified is False:
        new_status = "failed"
    elif "success" in event_status or "paid" in event_status:
        new_status = "paid"
    else:
        new_status = "failed"

    reference = str(
        payload.get("reference")
        or (payload.get("data") or {}).get("reference")
        or tx_ref
    )

    with get_conn() as conn:
        with conn.cursor() as cur:
            _ensure_order_tables(cur)
            _ensure_payments_table(cur)

            cur.execute("SELECT * FROM payments WHERE tx_ref = %s", (tx_ref,))
            payment = cur.fetchone()
            if not payment:
                raise HTTPException(status_code=404, detail="Payment not found for tx_ref")

            now_utc = datetime.now(timezone.utc)
            if payment["status"] != "paid":
                cur.execute(
                    """
                    UPDATE payments
                    SET status = %s, reference = COALESCE(%s, reference), updated_at = %s
                    WHERE tx_ref = %s
                    RETURNING *
                    """,
                    (new_status, reference, now_utc, tx_ref),
                )
                payment = cur.fetchone()

                if new_status == "paid":
                    cur.execute(
                        "UPDATE orders SET status = 'confirmed', updated_at = %s WHERE id = %s AND status = 'pending'",
                        (now_utc, payment["order_id"]),
                    )
        conn.commit()

    return {"received": True, "tx_ref": tx_ref, "status": payment["status"]}


@router.get("/payments/{order_id}")
def get_order_payments(order_id: int, current_user=Depends(get_current_user)):
    user_id, role = _user_id_and_role(current_user)

    with get_conn() as conn:
        with conn.cursor() as cur:
            _ensure_payments_table(cur)
            cur.execute(
                "SELECT * FROM payments WHERE order_id = %s ORDER BY id DESC",
                (order_id,),
            )
            rows = cur.fetchall()
            if role != "admin":
                rows = [r for r in rows if str(r["user_id"]) == user_id]
            return [_format_payment(r) for r in rows]


@router.patch("/payments/{tx_ref}/verify")
def verify_payment(
    tx_ref: str,
    payload: PaymentVerifyRequest,
    current_user=Depends(get_current_user),
):
    _user_id, role = _user_id_and_role(current_user)
    if role != "admin":
        raise HTTPException(status_code=403, detail="Only admin can verify payments")

    new_status = payload.status.strip().lower()
    if new_status not in {"paid", "failed"}:
        raise HTTPException(status_code=400, detail="Invalid status. Allowed: paid, failed")

    with get_conn() as conn:
        with conn.cursor() as cur:
            _ensure_payments_table(cur)
            cur.execute("SELECT * FROM payments WHERE tx_ref = %s", (tx_ref,))
            payment = cur.fetchone()
            if not payment:
                raise HTTPException(status_code=404, detail="Payment not found")

            now_utc = datetime.now(timezone.utc)
            cur.execute(
                """
                UPDATE payments
                SET status = %s, reference = COALESCE(%s, reference), updated_at = %s
                WHERE tx_ref = %s
                RETURNING *
                """,
                (new_status, payload.reference, now_utc, tx_ref),
            )
            updated = cur.fetchone()

            if new_status == "paid":
                cur.execute(
                    "UPDATE orders SET status = 'confirmed', updated_at = %s WHERE id = %s AND status = 'pending'",
                    (now_utc, updated["order_id"]),
                )
        conn.commit()
    return _format_payment(updated)
