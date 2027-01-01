from datetime import datetime, timedelta
import csv
import hashlib
import hmac
import io
import os
import secrets
import smtplib
from email.message import EmailMessage
from typing import Any, Dict, Literal, Optional

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
import pytz
import razorpay
from pathlib import Path
from fastapi.staticfiles import StaticFiles

BASE_DIR = Path(__file__).resolve().parent.parent


IST = pytz.timezone("Asia/Kolkata")
ADMIN_USER = os.getenv("TEMPLE_ADMIN_USER", "admin")
ADMIN_PASS = os.getenv("TEMPLE_ADMIN_PASS", "temple123")
REPORT_EMAIL = os.getenv("TEMPLE_REPORT_EMAIL", "arindam1984@gmail.com")

SMTP_HOST = os.getenv("SMTP_HOST", "")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASS = os.getenv("SMTP_PASS", "")
SMTP_FROM = os.getenv("SMTP_FROM", REPORT_EMAIL)

RAZORPAY_KEY_ID = os.getenv("RAZORPAY_KEY_ID", "")
RAZORPAY_KEY_SECRET = os.getenv("RAZORPAY_KEY_SECRET", "")

rzp_client = (
    razorpay.Client(auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET))
    if RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET
    else None
)

app = FastAPI(title="Maa Bargabhima Temple API")

# ... tomar sob /api/... routes ekhane thakbe ...

if BASE_DIR.exists():
    app.mount("/", StaticFiles(directory=BASE_DIR, html=True), name="frontend")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Lock this down to your domain in production
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Swap these in-memory dicts for SQLite/PostgreSQL in production
STORE: Dict[str, list] = {
    "bhog": [],
    "puja": [],
    "donations": [],
}
PENDING_ORDERS: Dict[str, Dict[str, Any]] = {}
ACTIVE_TOKENS: set[str] = set()


class LoginRequest(BaseModel):
    username: str
    password: str


class BhogBookingIn(BaseModel):
    name: str = Field(..., min_length=2, max_length=120)
    mobile: str = Field(..., pattern=r"^[0-9]{10}$")
    mode: Literal["Takeaway", "Dine-in"]
    date: str = Field(..., pattern=r"^\d{4}-\d{2}-\d{2}$")


class PujaBookingIn(BaseModel):
    name: str = Field(..., min_length=2, max_length=120)
    gotra: str = Field(..., min_length=1, max_length=80)
    mobile: str = Field(..., pattern=r"^[0-9]{10}$")
    date: str = Field(..., pattern=r"^\d{4}-\d{2}-\d{2}$")
    offering: int = Field(..., ge=0, le=1000000)
    mode: Literal["Puja Only", "Puja with Prasad Delivery"]
    address: Optional[str] = None


class DonationIn(BaseModel):
    name: str = Field(..., min_length=2, max_length=120)
    mobile: str = Field(..., pattern=r"^[0-9]{10}$")
    address: str = Field(..., min_length=2, max_length=240)
    amount: int = Field(..., ge=1, le=10000000)
    date: Optional[str] = None


class CreateOrderIn(BaseModel):
    purpose: Literal["bhog", "puja", "donation"]
    payload: Dict[str, Any]


class DemoPaymentIn(BaseModel):
    purpose: Literal["bhog", "puja", "donation"]
    payload: Dict[str, Any]


class VerifyPaymentIn(BaseModel):
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str


def require_admin(authorization: Optional[str] = Header(default=None)) -> str:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing bearer token")
    token = authorization.removeprefix("Bearer ").strip()
    if token not in ACTIVE_TOKENS:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    return token


def is_bhog_closed_ist(date_str: str) -> bool:
    now_ist = datetime.now(IST)
    target_day = datetime.strptime(date_str, "%Y-%m-%d").date()
    cutoff_ist = IST.localize(
        datetime.combine(target_day - timedelta(days=1), datetime.min.time()).replace(hour=20, minute=0)
    )
    return now_ist >= cutoff_ist


def compute_amount_paise(purpose: str, payload: Dict[str, Any]) -> int:
    if purpose == "bhog":
        date_str = str(payload.get("date", ""))
        if not date_str or is_bhog_closed_ist(date_str):
            raise HTTPException(status_code=400, detail="Bhog booking closed at 8:00 PM IST previous day")
        BhogBookingIn(**payload)
        return 20 * 100

    if purpose == "puja":
        model = PujaBookingIn(**payload)
        delivery = 60 if model.mode == "Puja with Prasad Delivery" else 0
        if delivery and not (model.address and model.address.strip()):
            raise HTTPException(status_code=400, detail="Address is required for Prasad Delivery")
        return (10 + model.offering + delivery) * 100

    if purpose == "donation":
        model = DonationIn(**payload)
        return model.amount * 100

    raise HTTPException(status_code=400, detail="Invalid payment purpose")


def build_summary(date_str: str) -> dict:
    bhog_rows = [r for r in STORE["bhog"] if r["date"] == date_str]
    puja_rows = [r for r in STORE["puja"] if r["date"] == date_str]
    don_rows = [r for r in STORE["donations"] if r["date"] == date_str]
    return {
        "date": date_str,
        "bhog_count": len(bhog_rows),
        "bhog_total": sum(r["fee"] for r in bhog_rows),
        "puja_count": len(puja_rows),
        "puja_total": sum(r["total"] for r in puja_rows),
        "donations_count": len(don_rows),
        "donations_total": sum(r["amount"] for r in don_rows),
        "bhog": bhog_rows,
        "puja": puja_rows,
        "donations": don_rows,
    }


def send_report_email(date_str: str) -> dict:
    summary = build_summary(date_str)
    body = (
        f"Shri Shri Maa Bargabhima Temple — Daily 8:00 PM IST Report\n"
        f"Date: {date_str}\n"
        f"Bhog Prasad Bookings: {summary['bhog_count']} (₹{summary['bhog_total']})\n"
        f"Normal Puja Bookings: {summary['puja_count']} (₹{summary['puja_total']})\n"
        f"Donations: {summary['donations_count']} (₹{summary['donations_total']})\n"
    )

    if not SMTP_HOST or not SMTP_USER or not SMTP_PASS:
        return {"sent": False, "reason": "SMTP env vars not configured", "preview": body}

    msg = EmailMessage()
    msg["Subject"] = f"Bargabhima Temple 8 PM Report ({date_str})"
    msg["From"] = SMTP_FROM
    msg["To"] = REPORT_EMAIL
    msg.set_content(body)

    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as server:
        server.starttls()
        server.login(SMTP_USER, SMTP_PASS)
        server.send_message(msg)

    return {"sent": True, "to": REPORT_EMAIL, "date": date_str}


@app.post("/api/admin/login")
def admin_login(payload: LoginRequest):
    if payload.username != ADMIN_USER or payload.password != ADMIN_PASS:
        raise HTTPException(status_code=401, detail="Invalid credentials")
    token = secrets.token_hex(24)
    ACTIVE_TOKENS.add(token)
    return {"token": token, "expires_in_note": "In-memory demo session"}


@app.post("/api/payments/create-order")
def create_razorpay_order(req: CreateOrderIn):
    amount_paise = compute_amount_paise(req.purpose, req.payload)

    if not rzp_client:
        return {
            "mode": "demo",
            "key_id": None,
            "order_id": f"order_demo_{secrets.token_hex(4)}",
            "amount": amount_paise,
            "currency": "INR",
        }

    try:
        order = rzp_client.order.create({
            "amount": amount_paise,
            "currency": "INR",
            "receipt": f"bargabhima_{req.purpose}_{secrets.token_hex(3)}",
            "payment_capture": 1,
        })
    except Exception:
        return {
            "mode": "demo",
            "key_id": None,
            "order_id": f"order_demo_{secrets.token_hex(4)}",
            "amount": amount_paise,
            "currency": "INR",
        }

    PENDING_ORDERS[order["id"]] = {
        "purpose": req.purpose,
        "payload": req.payload,
        "amount_paise": amount_paise,
    }

    return {
        "mode": "razorpay",
        "key_id": RAZORPAY_KEY_ID,
        "order_id": order["id"],
        "amount": amount_paise,
        "currency": "INR",
    }


@app.post("/api/payments/demo-confirm")
def demo_confirm_payment(req: DemoPaymentIn):
    compute_amount_paise(req.purpose, req.payload)
    now_ist = datetime.now(IST).isoformat()
    demo_ref = f"DEMO-UNPAID-{secrets.token_hex(3).upper()}"

    if req.purpose == "bhog":
        model = BhogBookingIn(**req.payload)
        record = {
            "id": f"BHG-{secrets.token_hex(3).upper()}",
            "name": model.name.strip(),
            "mobile": model.mobile,
            "mode": model.mode,
            "date": model.date,
            "fee": 20,
            "payment_id": demo_ref,
            "payment_status": "demo_unpaid",
            "created_at": now_ist,
        }
        STORE["bhog"].insert(0, record)
    elif req.purpose == "puja":
        model = PujaBookingIn(**req.payload)
        delivery = 60 if model.mode == "Puja with Prasad Delivery" else 0
        record = {
            "id": f"PJA-{secrets.token_hex(3).upper()}",
            "name": model.name.strip(),
            "gotra": model.gotra.strip(),
            "mobile": model.mobile,
            "date": model.date,
            "mode": model.mode,
            "address": model.address.strip() if delivery else "N/A",
            "offering": model.offering,
            "total": 10 + model.offering + delivery,
            "payment_id": demo_ref,
            "payment_status": "demo_unpaid",
            "created_at": now_ist,
        }
        STORE["puja"].insert(0, record)
    else:
        model = DonationIn(**req.payload)
        record = {
            "id": f"DON-{secrets.token_hex(3).upper()}",
            "name": model.name.strip(),
            "mobile": model.mobile,
            "address": model.address.strip(),
            "amount": model.amount,
            "date": model.date or datetime.now(IST).strftime("%Y-%m-%d"),
            "payment_id": demo_ref,
            "payment_status": "demo_unpaid",
            "created_at": now_ist,
        }
        STORE["donations"].insert(0, record)

    return {"status": "demo_recorded", "record": record}


@app.post("/api/payments/verify-and-record")
def verify_and_record_payment(req: VerifyPaymentIn):
    if not RAZORPAY_KEY_SECRET:
        raise HTTPException(status_code=503, detail="Razorpay secret missing")

    pending = PENDING_ORDERS.get(req.razorpay_order_id)
    if not pending:
        raise HTTPException(status_code=404, detail="Order not found or already recorded")

    msg = f"{req.razorpay_order_id}|{req.razorpay_payment_id}".encode("utf-8")
    expected_sig = hmac.new(RAZORPAY_KEY_SECRET.encode("utf-8"), msg, hashlib.sha256).hexdigest()

    if not hmac.compare_digest(expected_sig, req.razorpay_signature):
        raise HTTPException(status_code=400, detail="Invalid payment signature")

    purpose = pending["purpose"]
    payload = pending["payload"]
    now_ist = datetime.now(IST).isoformat()

    if purpose == "bhog":
        model = BhogBookingIn(**payload)
        record = {
            "id": f"BHG-{secrets.token_hex(3).upper()}",
            "name": model.name.strip(),
            "mobile": model.mobile,
            "mode": model.mode,
            "date": model.date,
            "fee": 20,
            "payment_id": req.razorpay_payment_id,
            "created_at": now_ist,
        }
        STORE["bhog"].insert(0, record)
    elif purpose == "puja":
        model = PujaBookingIn(**payload)
        delivery = 60 if model.mode == "Puja with Prasad Delivery" else 0
        record = {
            "id": f"PJA-{secrets.token_hex(3).upper()}",
            "name": model.name.strip(),
            "gotra": model.gotra.strip(),
            "mobile": model.mobile,
            "date": model.date,
            "mode": model.mode,
            "address": model.address.strip() if delivery else "N/A",
            "offering": model.offering,
            "total": 10 + model.offering + delivery,
            "payment_id": req.razorpay_payment_id,
            "created_at": now_ist,
        }
        STORE["puja"].insert(0, record)
    else:
        model = DonationIn(**payload)
        record = {
            "id": f"DON-{secrets.token_hex(3).upper()}",
            "name": model.name.strip(),
            "mobile": model.mobile,
            "address": model.address.strip(),
            "amount": model.amount,
            "date": model.date or datetime.now(IST).strftime("%Y-%m-%d"),
            "payment_id": req.razorpay_payment_id,
            "created_at": now_ist,
        }
        STORE["donations"].insert(0, record)

    del PENDING_ORDERS[req.razorpay_order_id]
    return {"status": "paid_and_confirmed", "record": record}


@app.post("/api/bookings/bhog")
def create_bhog(payload: BhogBookingIn):
    if is_bhog_closed_ist(payload.date):
        raise HTTPException(status_code=400, detail="Bhog booking closed at 8:00 PM IST previous day")
    record = {
        "id": f"BHG-{secrets.token_hex(3).upper()}",
        "name": payload.name.strip(),
        "mobile": payload.mobile,
        "mode": payload.mode,
        "date": payload.date,
        "fee": 20,
        "created_at": datetime.now(IST).isoformat(),
    }
    STORE["bhog"].insert(0, record)
    return {"status": "confirmed", "record": record}


@app.post("/api/bookings/puja")
def create_puja(payload: PujaBookingIn):
    delivery = 60 if payload.mode == "Puja with Prasad Delivery" else 0
    if delivery and not (payload.address and payload.address.strip()):
        raise HTTPException(status_code=400, detail="Address is required for Prasad Delivery")
    record = {
        "id": f"PJA-{secrets.token_hex(3).upper()}",
        "name": payload.name.strip(),
        "gotra": payload.gotra.strip(),
        "mobile": payload.mobile,
        "date": payload.date,
        "mode": payload.mode,
        "address": model_address if (model_address := payload.address.strip() if delivery else "N/A") else "N/A",
        "offering": payload.offering,
        "total": 10 + payload.offering + delivery,
        "created_at": datetime.now(IST).isoformat(),
    }
    STORE["puja"].insert(0, record)
    return {"status": "confirmed", "record": record}


@app.post("/api/donations")
def create_donation(payload: DonationIn):
    date_str = payload.date or datetime.now(IST).strftime("%Y-%m-%d")
    record = {
        "id": f"DON-{secrets.token_hex(3).upper()}",
        "name": payload.name.strip(),
        "mobile": payload.mobile,
        "address": payload.address.strip(),
        "amount": payload.amount,
        "date": date_str,
        "created_at": datetime.now(IST).isoformat(),
    }
    STORE["donations"].insert(0, record)
    return {"status": "confirmed", "record": record}


@app.get("/api/admin/report", dependencies=[Depends(require_admin)])
def admin_report(date: Optional[str] = Query(default=None)):
    target = date or datetime.now(IST).strftime("%Y-%m-%d")
    return build_summary(target)


@app.get("/api/admin/report.csv", dependencies=[Depends(require_admin)])
def admin_report_csv(
    category: Literal["bhog", "puja", "donations"] = "bhog",
    date: Optional[str] = Query(default=None),
):
    rows = STORE[category]
    if date:
        rows = [r for r in rows if r["date"] == date]

    buf = io.StringIO()
    fieldnames = list(rows[0].keys()) if rows else ["id", "name", "date"]
    writer = csv.DictWriter(buf, fieldnames=fieldnames)
    writer.writeheader()
    writer.writerows(rows)
    buf.seek(0)

    filename = f"bargabhima-{category}-{date or 'all'}.csv"
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/api/admin/send-report", dependencies=[Depends(require_admin)])
def trigger_report(date: Optional[str] = Query(default=None)):
    target = date or datetime.now(IST).strftime("%Y-%m-%d")
    return send_report_email(target)


scheduler = BackgroundScheduler(timezone=IST)


def scheduled_8pm_job():
    today_ist = datetime.now(IST).strftime("%Y-%m-%d")
    send_report_email(today_ist)


@app.on_event("startup")
def start_scheduler():
    if not scheduler.running:
        scheduler.add_job(
            scheduled_8pm_job,
            CronTrigger(hour=20, minute=0, timezone=IST),
            id="daily_8pm_ist",
            replace_existing=True,
        )
        scheduler.start()


@app.on_event("shutdown")
def stop_scheduler():
    if scheduler.running:
        scheduler.shutdown(wait=False)