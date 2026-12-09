import os
import io
import csv
import shutil
import zipfile
import base64
import uuid
import json
import secrets
import threading
import unicodedata
from calendar import monthrange
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo
from functools import wraps
from decimal import Decimal, InvalidOperation
from xml.sax.saxutils import escape as xml_escape

from flask import (
    Flask, render_template, request, redirect, url_for, flash,
    session, send_file, send_from_directory, jsonify, abort
)
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import func, or_, text as sql_text, inspect as sa_inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import contains_eager
from sqlalchemy.orm.exc import StaleDataError
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from apscheduler.schedulers.background import BackgroundScheduler
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives import serialization
from pywebpush import webpush, WebPushException
from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, KeepTogether, Image as RLImage

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
DATA_DIR = os.getenv("DATA_DIR", os.path.join(BASE_DIR, "data"))
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.getenv("DATABASE_PATH", os.path.join(DATA_DIR, "guilherme_eletrica.db"))

app = Flask(__name__)
app.config["SECRET_KEY"] = os.getenv("SECRET_KEY", "troque-esta-chave-em-producao")
app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///" + DB_PATH
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)
ALLOWED_IMAGE_EXTENSIONS = {"jpg", "jpeg", "png", "webp", "heic"}
SYSTEM_QUOTE_CLIENT_NAME = "[SISTEMA] ORÇAMENTO AVULSO"
GOOGLE_REVIEW_URL = "https://share.google/SRKAhj9WQKWmdtuWK"
VAPID_PRIVATE_PATH = os.path.join(DATA_DIR, "vapid_private.pem")
VAPID_PUBLIC_PATH = os.path.join(DATA_DIR, "vapid_public.txt")
APP_TZ = ZoneInfo(os.getenv("APP_TIMEZONE", "America/Sao_Paulo"))

db = SQLAlchemy(app)


# -------------------- Models --------------------
class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class AppSettings(db.Model):
    id = db.Column(db.Integer, primary_key=True, default=1)
    business_name = db.Column(db.String(120), default="Guilherme Elétrica e Climatização")
    owner_name = db.Column(db.String(120), default="Guilherme")
    phone = db.Column(db.String(40), default="")
    whatsapp = db.Column(db.String(40), default="")
    city = db.Column(db.String(120), default="")
    pix_key = db.Column(db.String(120), default="")
    hourly_rate = db.Column(db.Numeric(12, 2), default=0)
    footer_text = db.Column(db.String(255), default="Serviço elétrico com organização e segurança.")


class Client(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(140), nullable=False, index=True)
    phone = db.Column(db.String(40), default="")
    email = db.Column(db.String(140), default="")
    cpf_cnpj = db.Column(db.String(30), default="")
    address = db.Column(db.String(255), default="")
    city = db.Column(db.String(120), default="")
    reference = db.Column(db.String(255), default="")
    notes = db.Column(db.Text, default="")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    services = db.relationship("Service", backref="client", lazy=True)
    quotes = db.relationship("Quote", backref="client", lazy=True)
    air_installations = db.relationship("AirInstallation", back_populates="client",
                                        order_by="AirInstallation.next_review_on")


class AirInstallation(db.Model):
    id = db.Column(db.String(32), primary_key=True)
    client_id = db.Column(db.Integer, db.ForeignKey("client.id"), nullable=False, index=True)
    client = db.relationship("Client", back_populates="air_installations")
    equipment = db.Column(db.String(160), nullable=False, default="")
    phone_override = db.Column(db.String(40), nullable=False, default="")
    installed_on = db.Column(db.Date, nullable=False)
    last_review_on = db.Column(db.Date)
    next_review_on = db.Column(db.Date, nullable=False, index=True)
    version = db.Column(db.Integer, nullable=False, default=1)
    __mapper_args__ = {"version_id_col": version}

    @property
    def contact_phone(self):
        return self.phone_override or self.client.phone or ""

    @property
    def whatsapp_number(self):
        phone = self.contact_phone
        return air_phone_digits(phone) if 10 <= len(phone_digits(phone)) <= 15 else ""


class Service(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    client_id = db.Column(db.Integer, db.ForeignKey("client.id"), nullable=False, index=True)
    title = db.Column(db.String(180), nullable=False)
    service_date = db.Column(db.Date, nullable=False, index=True)
    service_time = db.Column(db.Time, nullable=True)
    all_day = db.Column(db.Boolean, default=True)
    description = db.Column(db.Text, default="")
    address = db.Column(db.String(255), default="")
    status = db.Column(db.String(30), default="scheduled", index=True)  # scheduled, in_progress, completed, cancelled
    charge_type = db.Column(db.String(20), default="fixed")  # fixed/hourly
    hourly_rate = db.Column(db.Numeric(12, 2), default=0)
    labor_value = db.Column(db.Numeric(12, 2), default=0)
    material_value = db.Column(db.Numeric(12, 2), default=0)
    discount = db.Column(db.Numeric(12, 2), default=0)
    total_value = db.Column(db.Numeric(12, 2), default=0)
    payment_status = db.Column(db.String(20), default="pending", index=True)  # pending/partial/paid
    amount_paid = db.Column(db.Numeric(12, 2), default=0)
    payment_method = db.Column(db.String(40), default="")
    notes = db.Column(db.Text, default="")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    timer_sessions = db.relationship("TimerSession", backref="service", cascade="all, delete-orphan", lazy=True)
    service_materials = db.relationship("ServiceMaterial", backref="service", cascade="all, delete-orphan", lazy=True)

    @property
    def timer_running(self):
        return any(x.ended_at is None for x in self.timer_sessions)

    def elapsed_seconds(self):
        total = 0
        now = datetime.utcnow()
        for s in self.timer_sessions:
            end = s.ended_at or now
            total += max(0, int((end - s.started_at).total_seconds()))
        return total

    def hourly_calculated_value(self):
        rate = Decimal(self.hourly_rate or 0)
        return (Decimal(self.elapsed_seconds()) / Decimal(3600) * rate).quantize(Decimal("0.01"))


class TimerSession(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    service_id = db.Column(db.Integer, db.ForeignKey("service.id"), nullable=False, index=True)
    started_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    ended_at = db.Column(db.DateTime, nullable=True)


class Quote(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    client_id = db.Column(db.Integer, db.ForeignKey("client.id"), nullable=False, index=True)
    guest_name = db.Column(db.String(140), default="")
    guest_phone = db.Column(db.String(40), default="")
    guest_address = db.Column(db.String(255), default="")
    guest_city = db.Column(db.String(120), default="")
    title = db.Column(db.String(180), nullable=False)
    quote_date = db.Column(db.Date, default=date.today)
    valid_until = db.Column(db.Date, nullable=True)
    status = db.Column(db.String(20), default="draft", index=True)  # draft/sent/approved/rejected
    description = db.Column(db.Text, default="")
    labor_value = db.Column(db.Numeric(12, 2), default=0)
    material_value = db.Column(db.Numeric(12, 2), default=0)
    discount = db.Column(db.Numeric(12, 2), default=0)
    total_value = db.Column(db.Numeric(12, 2), default=0)
    notes = db.Column(db.Text, default="")
    converted_service_id = db.Column(db.Integer, db.ForeignKey("service.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    items = db.relationship("QuoteItem", backref="quote", cascade="all, delete-orphan", lazy=True)

    @property
    def customer_name(self):
        return (self.guest_name or "").strip() or (self.client.name if self.client else "")

    @property
    def customer_phone(self):
        return (self.guest_phone or "").strip() or (self.client.phone if self.client else "")

    @property
    def customer_address(self):
        return (self.guest_address or "").strip() or (self.client.address if self.client else "")

    @property
    def customer_city(self):
        return (self.guest_city or "").strip() or (self.client.city if self.client else "")

    @property
    def is_guest(self):
        return bool((self.guest_name or "").strip())


class QuoteItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    quote_id = db.Column(db.Integer, db.ForeignKey("quote.id"), nullable=False, index=True)
    description = db.Column(db.String(255), nullable=False)
    category = db.Column(db.String(20), default="service")  # service/material
    qty = db.Column(db.Numeric(12, 3), default=1)
    unit = db.Column(db.String(20), default="un")
    unit_price = db.Column(db.Numeric(12, 2), default=0)

    @property
    def subtotal(self):
        return Decimal(self.qty or 0) * Decimal(self.unit_price or 0)


class FinanceEntry(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    type = db.Column(db.String(20), nullable=False, index=True)  # income/expense
    client_id = db.Column(db.Integer, db.ForeignKey("client.id"), nullable=True, index=True)
    service_id = db.Column(db.Integer, db.ForeignKey("service.id"), nullable=True, index=True)
    description = db.Column(db.String(255), nullable=False)
    category = db.Column(db.String(80), default="")
    amount = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    due_date = db.Column(db.Date, nullable=False, default=date.today, index=True)
    paid_date = db.Column(db.Date, nullable=True, index=True)
    status = db.Column(db.String(20), default="pending", index=True)  # pending/paid
    payment_method = db.Column(db.String(40), default="")
    notes = db.Column(db.Text, default="")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    client = db.relationship("Client", foreign_keys=[client_id])
    service = db.relationship("Service", foreign_keys=[service_id])


class Material(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(160), nullable=False, index=True)
    unit = db.Column(db.String(20), default="un")
    stock_qty = db.Column(db.Numeric(12, 3), default=0)
    min_stock = db.Column(db.Numeric(12, 3), default=0)
    unit_cost = db.Column(db.Numeric(12, 2), default=0)
    sale_price = db.Column(db.Numeric(12, 2), default=0)
    notes = db.Column(db.Text, default="")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    movements = db.relationship("MaterialMovement", backref="material", cascade="all, delete-orphan", lazy=True)


class MaterialMovement(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    material_id = db.Column(db.Integer, db.ForeignKey("material.id"), nullable=False, index=True)
    service_id = db.Column(db.Integer, db.ForeignKey("service.id"), nullable=True)
    type = db.Column(db.String(20), nullable=False)  # in/out/adjustment
    qty = db.Column(db.Numeric(12, 3), nullable=False)
    unit_cost = db.Column(db.Numeric(12, 2), default=0)
    notes = db.Column(db.String(255), default="")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class ServiceMaterial(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    service_id = db.Column(db.Integer, db.ForeignKey("service.id"), nullable=False, index=True)
    material_id = db.Column(db.Integer, db.ForeignKey("material.id"), nullable=True)
    description = db.Column(db.String(180), nullable=False)
    qty = db.Column(db.Numeric(12, 3), default=1)
    unit = db.Column(db.String(20), default="un")
    unit_price = db.Column(db.Numeric(12, 2), default=0)
    material = db.relationship("Material")

    @property
    def subtotal(self):
        return Decimal(self.qty or 0) * Decimal(self.unit_price or 0)


class ServiceMaterialCost(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    service_material_id = db.Column(db.Integer, db.ForeignKey("service_material.id"), nullable=False, unique=True, index=True)
    unit_cost = db.Column(db.Numeric(12, 2), default=0)
    service_material = db.relationship("ServiceMaterial", backref=db.backref("cost_snapshot", uselist=False, cascade="all, delete-orphan"))


class ServicePhoto(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    service_id = db.Column(db.Integer, db.ForeignKey("service.id"), nullable=False, index=True)
    kind = db.Column(db.String(20), default="before", index=True)  # before/after
    filename = db.Column(db.String(255), nullable=False)
    original_name = db.Column(db.String(255), default="")
    caption = db.Column(db.String(255), default="")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    service = db.relationship("Service", backref=db.backref("photos", cascade="all, delete-orphan", lazy=True))


class ServiceSignature(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    service_id = db.Column(db.Integer, db.ForeignKey("service.id"), nullable=False, unique=True, index=True)
    filename = db.Column(db.String(255), nullable=False)
    signer_name = db.Column(db.String(140), default="")
    signed_at = db.Column(db.DateTime, default=datetime.utcnow)
    service = db.relationship("Service", backref=db.backref("signature", uselist=False, cascade="all, delete-orphan"))


class Employee(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(140), nullable=False, index=True)
    phone = db.Column(db.String(40), default="")
    active = db.Column(db.Boolean, default=True, index=True)
    pay_type = db.Column(db.String(20), default="daily")  # daily/hourly/weekly/fixed
    rate = db.Column(db.Numeric(12, 2), default=0)
    username = db.Column(db.String(80), unique=True, nullable=True, index=True)
    password_hash = db.Column(db.String(255), default="")
    notes = db.Column(db.Text, default="")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    assignments = db.relationship("ServiceAssignment", backref="employee", cascade="all, delete-orphan", lazy=True)
    tasks = db.relationship("EmployeeTask", backref="employee", cascade="all, delete-orphan", lazy=True)
    expenses = db.relationship("EmployeeExpense", backref="employee", cascade="all, delete-orphan", lazy=True)
    time_sessions = db.relationship("EmployeeTimeSession", backref="employee", cascade="all, delete-orphan", lazy=True)


class ServiceAssignment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    service_id = db.Column(db.Integer, db.ForeignKey("service.id"), nullable=False, index=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employee.id"), nullable=False, index=True)
    helper_value = db.Column(db.Numeric(12, 2), default=0)
    helper_payment_status = db.Column(db.String(20), default="pending")  # pending/paid
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    __table_args__ = (db.UniqueConstraint("service_id", "employee_id", name="uq_service_employee"),)
    service = db.relationship("Service")


class EmployeeTask(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employee.id"), nullable=False, index=True)
    client_id = db.Column(db.Integer, db.ForeignKey("client.id"), nullable=True, index=True)
    service_id = db.Column(db.Integer, db.ForeignKey("service.id"), nullable=True, index=True)
    title = db.Column(db.String(180), nullable=False)
    task_date = db.Column(db.Date, nullable=False, default=date.today, index=True)
    task_time = db.Column(db.Time, nullable=True)
    description = db.Column(db.Text, default="")
    address = db.Column(db.String(255), default="")
    priority = db.Column(db.String(20), default="normal")  # low/normal/high
    status = db.Column(db.String(20), default="pending", index=True)  # pending/in_progress/done/cancelled
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    completed_at = db.Column(db.DateTime, nullable=True)
    client = db.relationship("Client")
    service = db.relationship("Service")


class EmployeeExpense(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employee.id"), nullable=False, index=True)
    service_id = db.Column(db.Integer, db.ForeignKey("service.id"), nullable=True, index=True)
    expense_date = db.Column(db.Date, nullable=False, default=date.today, index=True)
    category = db.Column(db.String(40), default="daily")  # daily/meal/fuel/advance/payment/other
    amount = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    status = db.Column(db.String(20), default="paid", index=True)  # pending/paid
    notes = db.Column(db.String(255), default="")
    finance_entry_id = db.Column(db.Integer, db.ForeignKey("finance_entry.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    service = db.relationship("Service")
    finance_entry = db.relationship("FinanceEntry", foreign_keys=[finance_entry_id])


class EmployeeTimeSession(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employee.id"), nullable=False, index=True)
    service_id = db.Column(db.Integer, db.ForeignKey("service.id"), nullable=True, index=True)
    task_id = db.Column(db.Integer, db.ForeignKey("employee_task.id"), nullable=True, index=True)
    started_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    ended_at = db.Column(db.DateTime, nullable=True)
    service = db.relationship("Service")
    task = db.relationship("EmployeeTask")


class EmployeeNotification(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employee.id"), nullable=False, index=True)
    service_id = db.Column(db.Integer, db.ForeignKey("service.id"), nullable=True, index=True)
    kind = db.Column(db.String(30), default="service")
    title = db.Column(db.String(180), nullable=False)
    message = db.Column(db.String(500), default="")
    notification_date = db.Column(db.Date, nullable=False, default=date.today, index=True)
    dedupe_key = db.Column(db.String(180), unique=True, nullable=True, index=True)
    read_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    employee = db.relationship("Employee")
    service = db.relationship("Service")


class PushSubscription(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employee.id"), nullable=False, index=True)
    endpoint = db.Column(db.Text, nullable=False, unique=True)
    p256dh = db.Column(db.Text, nullable=False)
    auth = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    employee = db.relationship("Employee")


# -------------------- Helpers --------------------
def money(v):
    try:
        val = Decimal(v or 0)
    except Exception:
        val = Decimal(0)
    s = f"{val:,.2f}"
    return "R$ " + s.replace(",", "X").replace(".", ",").replace("X", ".")


def decimal_or_zero(v):
    if v is None or v == "":
        return Decimal("0")
    if isinstance(v, (int, float, Decimal)):
        return Decimal(str(v))
    v = str(v).strip().replace("R$", "").replace(" ", "")
    if "," in v:
        v = v.replace(".", "").replace(",", ".")
    try:
        return Decimal(v)
    except InvalidOperation:
        return Decimal("0")


def service_value_from_form(form):
    """Read the agreed service value without one duplicated field zeroing the other."""
    raw_main = (form.get("service_value") or "").strip()
    raw_legacy = (form.get("labor_value") or "").strip()
    main_value = decimal_or_zero(raw_main) if raw_main else Decimal("0")
    legacy_value = decimal_or_zero(raw_legacy) if raw_legacy else Decimal("0")

    # The newer, visible field is the main source. For older cached forms that
    # still send both inputs, keep a non-zero legacy value instead of silently
    # replacing it with a default 0,00 from the top field.
    if raw_main and main_value != 0:
        return main_value
    if raw_legacy and legacy_value != 0:
        return legacy_value
    if raw_main:
        return main_value
    if raw_legacy:
        return legacy_value
    return Decimal("0")


def parse_date(v, default=None):
    if not v:
        return default
    value = str(v).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            pass
    return default


def parse_time(v):
    if not v:
        return None
    try:
        return datetime.strptime(v, "%H:%M").time()
    except ValueError:
        return None


def local_today():
    return datetime.now(APP_TZ).date()


def phone_digits(phone):
    return "".join(ch for ch in (phone or "") if ch.isdigit())


def get_quote_walkin_client():
    client = Client.query.filter_by(name=SYSTEM_QUOTE_CLIENT_NAME).first()
    if not client:
        client = Client(
            name=SYSTEM_QUOTE_CLIENT_NAME,
            notes="Registro interno usado apenas para orçamentos de clientes ainda não cadastrados."
        )
        db.session.add(client)
        db.session.flush()
    return client


def ensure_vapid_keys():
    if os.path.exists(VAPID_PRIVATE_PATH) and os.path.exists(VAPID_PUBLIC_PATH):
        return
    private_key = ec.generate_private_key(ec.SECP256R1())
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public_numbers = private_key.public_key().public_numbers()
    raw_public = b"\x04" + public_numbers.x.to_bytes(32, "big") + public_numbers.y.to_bytes(32, "big")
    public_b64 = base64.urlsafe_b64encode(raw_public).decode("ascii").rstrip("=")
    with open(VAPID_PRIVATE_PATH, "wb") as f:
        f.write(private_pem)
    with open(VAPID_PUBLIC_PATH, "w", encoding="utf-8") as f:
        f.write(public_b64)


def vapid_public_key():
    ensure_vapid_keys()
    try:
        return open(VAPID_PUBLIC_PATH, "r", encoding="utf-8").read().strip()
    except OSError:
        return ""


def send_push_to_employee(employee_id, title, message, url="/me"):
    """Envia push sem nunca derrubar a página se o serviço externo falhar."""
    try:
        ensure_vapid_keys()
    except Exception as exc:
        app.logger.warning("Não foi possível preparar as chaves de push: %s", exc)
        return False

    try:
        subs = PushSubscription.query.filter_by(employee_id=employee_id).all()
    except Exception as exc:
        app.logger.warning("Não foi possível carregar inscrições de push: %s", exc)
        return False

    if not subs:
        return False

    payload = json.dumps({"title": title, "body": message, "url": url})
    stale = []
    sent = False
    for sub in subs:
        try:
            webpush(
                subscription_info={
                    "endpoint": sub.endpoint,
                    "keys": {"p256dh": sub.p256dh, "auth": sub.auth},
                },
                data=payload,
                vapid_private_key=VAPID_PRIVATE_PATH,
                vapid_claims={"sub": "mailto:notificacoes@guilherme-eletrica.local"},
                timeout=4,
            )
            sent = True
        except WebPushException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status in {404, 410}:
                stale.append(sub)
            app.logger.warning("Push falhou para ajudante %s: %s", employee_id, exc)
        except Exception as exc:
            app.logger.warning("Push falhou para ajudante %s: %s", employee_id, exc)

    if stale:
        try:
            for sub in stale:
                db.session.delete(sub)
            db.session.commit()
        except Exception as exc:
            db.session.rollback()
            app.logger.warning("Falha ao limpar inscrições antigas de push: %s", exc)
    return sent


def send_push_async(employee_id, title, message, url="/me"):
    """Dispara o push fora da requisição para o celular não ficar esperando."""
    def _worker():
        with app.app_context():
            try:
                send_push_to_employee(employee_id, title, message, url=url)
            except Exception as exc:
                app.logger.warning("Falha no push em segundo plano: %s", exc)
    try:
        threading.Thread(target=_worker, daemon=True).start()
        return True
    except Exception as exc:
        app.logger.warning("Não foi possível iniciar o push em segundo plano: %s", exc)
        return False


def create_employee_notification(employee_id, service, kind, title, message, dedupe_key=None, push=True):
    if dedupe_key and EmployeeNotification.query.filter_by(dedupe_key=dedupe_key).first():
        return None
    item = EmployeeNotification(
        employee_id=employee_id,
        service_id=service.id if service else None,
        kind=kind,
        title=title,
        message=message,
        notification_date=(service.service_date if service else local_today()) or local_today(),
        dedupe_key=dedupe_key,
    )
    db.session.add(item)
    db.session.flush()
    if push:
        send_push_to_employee(employee_id, title, message, url=(f"/me/services/{service.id}" if service else "/me"))
    return item


def ensure_daily_service_notifications(target_date=None, push=True):
    target_date = target_date or local_today()
    assignments = (
        ServiceAssignment.query
        .join(Service, Service.id == ServiceAssignment.service_id)
        .join(Employee, Employee.id == ServiceAssignment.employee_id)
        .filter(
            Employee.active.is_(True),
            Service.service_date == target_date,
            Service.status.in_(["scheduled", "in_progress"]),
        )
        .all()
    )
    created = 0
    for assignment in assignments:
        service = assignment.service
        time_txt = service.service_time.strftime("%H:%M") if (not service.all_day and service.service_time) else "sem horário definido"
        key = f"daily:{target_date.isoformat()}:service:{service.id}:employee:{assignment.employee_id}"
        if EmployeeNotification.query.filter_by(dedupe_key=key).first():
            continue
        create_employee_notification(
            assignment.employee_id,
            service,
            "daily",
            "⚡ Serviço para hoje",
            f"{service.title} · {service.client.name} · {time_txt} · Seu valor: {money(assignment.helper_value)}",
            dedupe_key=key,
            push=push,
        )
        created += 1
    tasks = (
        EmployeeTask.query
        .join(Employee, Employee.id == EmployeeTask.employee_id)
        .filter(
            Employee.active.is_(True),
            EmployeeTask.task_date == target_date,
            EmployeeTask.status.in_(["pending", "in_progress"]),
        )
        .all()
    )
    for task in tasks:
        key = f"daily:{target_date.isoformat()}:task:{task.id}:employee:{task.employee_id}"
        if EmployeeNotification.query.filter_by(dedupe_key=key).first():
            continue
        title = "🧰 Tarefa para hoje"
        time_txt = task.task_time.strftime("%H:%M") if task.task_time else "sem horário definido"
        message = f"{task.title} · {time_txt}"
        item = EmployeeNotification(
            employee_id=task.employee_id,
            service_id=task.service_id,
            kind="task",
            title=title,
            message=message,
            notification_date=target_date,
            dedupe_key=key,
        )
        db.session.add(item)
        db.session.flush()
        if push:
            send_push_to_employee(task.employee_id, title, message, url="/me")
        created += 1

    if created:
        db.session.commit()
    return created


def allowed_image(filename):
    return "." in (filename or "") and filename.rsplit(".", 1)[1].lower() in ALLOWED_IMAGE_EXTENSIONS


def save_uploaded_image(file_storage, prefix):
    if not file_storage or not file_storage.filename or not allowed_image(file_storage.filename):
        return None
    original = secure_filename(file_storage.filename)
    ext = original.rsplit(".", 1)[1].lower()
    name = f"{prefix}_{uuid.uuid4().hex}.{ext}"
    file_storage.save(os.path.join(UPLOAD_DIR, name))
    return name, original


def delete_upload(filename):
    if not filename:
        return
    path = os.path.join(UPLOAD_DIR, os.path.basename(filename))
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


def service_material_cost_total(service):
    total = Decimal("0")
    for item in service.service_materials:
        if item.cost_snapshot:
            unit_cost = Decimal(item.cost_snapshot.unit_cost or 0)
        elif item.material:
            unit_cost = Decimal(item.material.unit_cost or 0)
        else:
            unit_cost = Decimal("0")
        total += Decimal(item.qty or 0) * unit_cost
    return total


def service_expense_total(service_id):
    return Decimal(db.session.query(func.coalesce(func.sum(FinanceEntry.amount), 0)).filter(
        FinanceEntry.service_id == service_id, FinanceEntry.type == "expense"
    ).scalar() or 0)


def service_profit(service):
    material_cost = service_material_cost_total(service)
    linked_expenses = service_expense_total(service.id)
    total_cost = material_cost + linked_expenses
    profit = Decimal(service.total_value or 0) - total_cost
    return material_cost, linked_expenses, total_cost, profit


def duration_text(seconds):
    seconds = int(seconds or 0)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m:02d}min"
    if m:
        return f"{m}min {s:02d}s"
    return f"{s}s"


@app.template_filter("money")
def money_filter(v):
    return money(v)


@app.template_filter("datebr")
def datebr_filter(v):
    if not v:
        return "—"
    if isinstance(v, str):
        v = parse_date(v)
    return v.strftime("%d/%m/%Y") if v else "—"


@app.template_filter("timebr")
def timebr_filter(v):
    if not v:
        return ""
    return v.strftime("%H:%M")


@app.template_filter("duration")
def duration_filter(v):
    return duration_text(v)

@app.template_filter("wa")
def wa_filter(v):
    digits = phone_digits(v)
    if not digits:
        return ""
    if digits.startswith("55") and len(digits) >= 12:
        return digits
    return "55" + digits


def migrate_schema():
    inspector = sa_inspect(db.engine)
    table_names = set(inspector.get_table_names())

    if "quote" in table_names:
        quote_cols = {c["name"] for c in inspector.get_columns("quote")}
        additions = {
            "guest_name": "VARCHAR(140) DEFAULT ''",
            "guest_phone": "VARCHAR(40) DEFAULT ''",
            "guest_address": "VARCHAR(255) DEFAULT ''",
            "guest_city": "VARCHAR(120) DEFAULT ''",
        }
        with db.engine.begin() as conn:
            for name, ddl in additions.items():
                if name not in quote_cols:
                    conn.execute(sql_text(f"ALTER TABLE quote ADD COLUMN {name} {ddl}"))

    if "service_assignment" in table_names:
        assignment_cols = {c["name"] for c in inspector.get_columns("service_assignment")}
        if "helper_value" not in assignment_cols:
            with db.engine.begin() as conn:
                conn.execute(sql_text("ALTER TABLE service_assignment ADD COLUMN helper_value NUMERIC(12,2) DEFAULT 0"))
        if "helper_payment_status" not in assignment_cols:
            with db.engine.begin() as conn:
                conn.execute(sql_text("ALTER TABLE service_assignment ADD COLUMN helper_payment_status VARCHAR(20) DEFAULT 'pending'"))
                # Nos dados antigos, o Guilherme vinha usando o valor do ajudante
                # como custo efetivamente pago quando o serviço já estava concluído.
                # Mantemos esse comportamento ao migrar para que o financeiro
                # histórico passe a fechar sem exigir relançamento manual.
                conn.execute(sql_text("""
                    UPDATE service_assignment
                    SET helper_payment_status = CASE
                        WHEN service_id IN (SELECT id FROM service WHERE status = 'completed') THEN 'paid'
                        ELSE 'pending'
                    END
                """))


_scheduler = None
_scheduler_lock = threading.Lock()


def start_daily_notification_scheduler():
    global _scheduler
    with _scheduler_lock:
        if _scheduler is not None:
            return
        scheduler = BackgroundScheduler(timezone="America/Sao_Paulo")

        def morning_job():
            with app.app_context():
                try:
                    ensure_daily_service_notifications(local_today(), push=True)
                except Exception as exc:
                    app.logger.warning("Falha ao gerar notificações diárias: %s", exc)

        scheduler.add_job(
            morning_job,
            "cron",
            hour=int(os.getenv("HELPER_NOTIFICATION_HOUR", "7")),
            minute=int(os.getenv("HELPER_NOTIFICATION_MINUTE", "0")),
            id="helper_daily_notifications",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        scheduler.start()
        _scheduler = scheduler


def get_settings():
    settings = db.session.get(AppSettings, 1)
    if not settings:
        settings = AppSettings(id=1, business_name="Guilherme Elétrica e Climatização")
        db.session.add(settings)
        db.session.commit()
    elif (settings.business_name or "").strip() in {"", "Guilherme Elétrica"}:
        # Atualiza instalações já existentes sem sobrescrever um nome personalizado.
        settings.business_name = "Guilherme Elétrica e Climatização"
        db.session.commit()
    return settings


def current_employee():
    employee_id = session.get("employee_id")
    return db.session.get(Employee, employee_id) if employee_id else None


def is_employee_session():
    return bool(session.get("employee_id"))


@app.context_processor
def inject_globals():
    return {
        "app_settings": get_settings(),
        "today": local_today(),
        "now": datetime.now(APP_TZ),
        "timedelta": timedelta,
        "current_employee": current_employee(),
        "is_employee": is_employee_session(),
        "status_labels": {
            "scheduled": "Agendado",
            "in_progress": "Em andamento",
            "completed": "Concluído",
            "cancelled": "Cancelado",
        },
        "task_status_labels": {"pending": "Pendente", "in_progress": "Em andamento", "done": "Concluída", "cancelled": "Cancelada"},
        "priority_labels": {"low": "Baixa", "normal": "Normal", "high": "Alta"},
        "pay_type_labels": {"daily": "Diária", "hourly": "Por hora", "weekly": "Semanal", "fixed": "Valor fixo"},
        "employee_expense_labels": {"daily": "Diária", "meal": "Alimentação", "fuel": "Combustível", "advance": "Adiantamento", "payment": "Pagamento", "other": "Outro"},
        "payment_labels": {"pending": "Pendente", "partial": "Parcial", "paid": "Pago"},
        "quote_status_labels": {"draft": "Rascunho", "sent": "Enviado", "approved": "Aprovado", "rejected": "Recusado"},
    }


def login_required(f):
    @wraps(f)
    def wrapped(*args, **kwargs):
        if not session.get("user_id") and not session.get("employee_id"):
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return wrapped


def admin_required(f):
    @wraps(f)
    def wrapped(*args, **kwargs):
        if not session.get("user_id"):
            if session.get("employee_id"):
                return redirect(url_for("helper_dashboard"))
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return wrapped


@app.before_request
def restrict_employee_access():
    if not session.get("employee_id"):
        return None
    endpoint = request.endpoint or ""
    allowed = {"static", "login", "logout", "health", "service_worker"}
    if endpoint in allowed or endpoint.startswith("helper_"):
        return None
    return redirect(url_for("helper_dashboard"))


def sync_service_total(service):
    material_total = sum((sm.subtotal for sm in service.service_materials), Decimal("0"))
    if material_total > 0:
        service.material_value = material_total
    # Em cobrança por hora, só substitui o valor manual quando já existe tempo
    # cronometrado. Isso evita o valor digitado voltar para R$ 0,00 antes de
    # iniciar o cronômetro.
    if service.charge_type == "hourly" and service.hourly_rate:
        try:
            tracked_seconds = service.elapsed_seconds()
        except Exception:
            tracked_seconds = 0
        if tracked_seconds > 0:
            service.labor_value = service.hourly_calculated_value()
    service.total_value = max(
        Decimal("0"),
        Decimal(service.labor_value or 0) + Decimal(service.material_value or 0) - Decimal(service.discount or 0),
    )
    paid = Decimal(service.amount_paid or 0)
    total = Decimal(service.total_value or 0)
    if paid <= 0:
        service.payment_status = "pending"
    elif paid >= total and total > 0:
        service.payment_status = "paid"
    else:
        service.payment_status = "partial"


AUTO_SERVICE_PAYMENT_NOTE = "__AUTO_SERVICE_PAYMENT__"
AUTO_SERVICE_RECEIVABLE_NOTE = "__AUTO_SERVICE_RECEIVABLE__"
AUTO_HELPER_SERVICE_NOTE = "__AUTO_HELPER_SERVICE__"


def normalize_helper_payment_status(value, default="pending"):
    value = (value or "").strip().lower()
    return value if value in {"pending", "paid"} else default


def ensure_income_entry(service, payment_date=None):
    """Sincroniza o financeiro do serviço sem perder recebimentos parciais."""
    total = max(Decimal("0"), Decimal(service.total_value or 0))
    target_paid = min(total, max(Decimal("0"), Decimal(service.amount_paid or 0)))
    service.amount_paid = target_paid

    if target_paid <= 0:
        service.payment_status = "pending"
    elif target_paid >= total and total > 0:
        service.payment_status = "paid"
    else:
        service.payment_status = "partial"

    entries = FinanceEntry.query.filter_by(service_id=service.id, type="income").order_by(FinanceEntry.id.asc()).all()
    legacy_entries = [e for e in entries if e.notes not in {AUTO_SERVICE_PAYMENT_NOTE, AUTO_SERVICE_RECEIVABLE_NOTE}]

    if legacy_entries:
        old_paid_date = next((e.paid_date or e.due_date for e in legacy_entries if e.status == "paid"), None)
        for e in legacy_entries:
            db.session.delete(e)
        db.session.flush()
        if target_paid > 0:
            paid_on = old_paid_date or payment_date or local_today()
            db.session.add(FinanceEntry(
                type="income", client_id=service.client_id, service_id=service.id,
                description=f"Recebimento serviço #{service.id} - {service.title}",
                category="Serviços", amount=target_paid, due_date=paid_on, paid_date=paid_on,
                status="paid", payment_method=service.payment_method or "", notes=AUTO_SERVICE_PAYMENT_NOTE,
            ))
        current_paid = target_paid
    else:
        paid_entries = [e for e in entries if e.notes == AUTO_SERVICE_PAYMENT_NOTE and e.status == "paid"]
        current_paid = sum((Decimal(e.amount or 0) for e in paid_entries), Decimal("0"))
        if target_paid > current_paid:
            difference = target_paid - current_paid
            paid_on = payment_date or local_today()
            db.session.add(FinanceEntry(
                type="income", client_id=service.client_id, service_id=service.id,
                description=f"Recebimento serviço #{service.id} - {service.title}",
                category="Serviços", amount=difference, due_date=paid_on, paid_date=paid_on,
                status="paid", payment_method=service.payment_method or "", notes=AUTO_SERVICE_PAYMENT_NOTE,
            ))
        elif target_paid < current_paid:
            reduction = current_paid - target_paid
            for e in sorted(paid_entries, key=lambda x: x.id or 0, reverse=True):
                amount = Decimal(e.amount or 0)
                if reduction <= 0:
                    break
                if amount <= reduction:
                    reduction -= amount
                    db.session.delete(e)
                else:
                    e.amount = amount - reduction
                    reduction = Decimal("0")

    db.session.flush()

    for e in FinanceEntry.query.filter_by(service_id=service.id, type="income").filter(FinanceEntry.notes == AUTO_SERVICE_PAYMENT_NOTE).all():
        e.client_id = service.client_id
        e.description = f"Recebimento serviço #{service.id} - {service.title}"
        e.category = "Serviços"
        if service.payment_method:
            e.payment_method = service.payment_method

    remaining = max(Decimal("0"), total - target_paid)
    pending_entries = FinanceEntry.query.filter_by(service_id=service.id, type="income").filter(FinanceEntry.notes == AUTO_SERVICE_RECEIVABLE_NOTE).order_by(FinanceEntry.id.asc()).all()
    pending = pending_entries[0] if pending_entries else None
    for extra in pending_entries[1:]:
        db.session.delete(extra)

    if remaining > 0:
        if pending is None:
            pending = FinanceEntry(type="income", service_id=service.id, notes=AUTO_SERVICE_RECEIVABLE_NOTE)
            db.session.add(pending)
        pending.client_id = service.client_id
        pending.description = f"A receber serviço #{service.id} - {service.title}"
        pending.category = "Serviços"
        pending.amount = remaining
        pending.due_date = service.service_date
        pending.paid_date = None
        pending.status = "pending"
        pending.payment_method = service.payment_method or ""
    elif pending is not None:
        db.session.delete(pending)


def repair_service_income_entries():
    """Compatibilidade: mantém a rotina antiga apontando para a nova reconciliação."""
    return repair_financial_history()


def repair_financial_history():
    """Reconcilia o financeiro a partir das fontes reais do sistema.

    Serviços são a fonte de verdade para faturamento/recebimento e os registros
    da equipe são a fonte de verdade para custos do ajudante. A rotina pode ser
    executada em todo redeploy sem duplicar lançamentos.
    """
    repaired_services = 0
    repaired_expenses = 0
    repaired_dates = 0

    # Primeiro recalcula o total de cada serviço. Versões antigas podiam ter o
    # valor combinado salvo em labor_value, mas total_value ainda desatualizado.
    for service in Service.query.order_by(Service.id.asc()).all():
        sync_service_total(service)
        total = Decimal(service.total_value or 0)
        paid = Decimal(service.amount_paid or 0)
        linked_entries = FinanceEntry.query.filter_by(service_id=service.id, type="income").all()
        if total <= 0 and paid <= 0 and not linked_entries:
            # Mesmo serviço sem valor de cliente pode ter valor de ajudante salvo.
            sync_service_helper_expenses(service)
            continue

        existing_paid_date = next(
            (e.paid_date or e.due_date for e in linked_entries if e.status == "paid" and Decimal(e.amount or 0) > 0),
            None,
        )
        # Em dados antigos sem data de recebimento registrada, usa a data do serviço
        # para não jogar todos os valores no mês do redeploy.
        historical_payment_date = existing_paid_date or service.service_date or local_today()
        ensure_income_entry(service, payment_date=historical_payment_date)
        # Também recupera valores de ajudantes que já estavam salvos em
        # serviços concluídos, mas nunca tinham virado lançamento financeiro.
        sync_service_helper_expenses(service)
        repaired_services += 1

    db.session.flush()
    deduped_helper_expenses = reconcile_duplicate_helper_expenses()
    db.session.flush()

    # Gastos antigos da equipe: religa ao Financeiro e evita criar duplicata quando
    # já existe uma saída equivalente, mas o finance_entry_id ficou perdido.
    for expense in EmployeeExpense.query.order_by(EmployeeExpense.id.asc()).all():
        linked = db.session.get(FinanceEntry, expense.finance_entry_id) if expense.finance_entry_id else None
        if linked is None:
            employee_name = expense.employee.name if expense.employee else ""
            candidates = FinanceEntry.query.filter(
                FinanceEntry.type == "expense",
                FinanceEntry.category == "Equipe / Ajudante",
                FinanceEntry.due_date == expense.expense_date,
                FinanceEntry.amount == expense.amount,
            ).all()
            for candidate in candidates:
                if expense.service_id is not None and candidate.service_id not in (None, expense.service_id):
                    continue
                if employee_name and employee_name.lower() not in (candidate.description or "").lower():
                    continue
                expense.finance_entry_id = candidate.id
                break
        sync_employee_expense_finance(expense)
        repaired_expenses += 1

    # Baixas antigas marcadas como pagas mas sem data não entram nos totais mensais.
    # Corrige usando a própria data de vencimento/lançamento.
    for entry in FinanceEntry.query.filter(FinanceEntry.status == "paid", FinanceEntry.paid_date.is_(None)).all():
        entry.paid_date = entry.due_date or local_today()
        repaired_dates += 1

    db.session.commit()
    app.logger.info(
        "Reconciliação financeira: %s serviços, %s gastos de equipe, %s duplicidades de ajudante removidas, %s datas corrigidas.",
        repaired_services, repaired_expenses, deduped_helper_expenses, repaired_dates,
    )
    return repaired_services, repaired_expenses, deduped_helper_expenses, repaired_dates


# -------------------- Auth / setup --------------------
@app.route("/setup", methods=["GET", "POST"])
def setup():
    if User.query.first():
        return redirect(url_for("login"))
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        business_name = request.form.get("business_name", "Guilherme Elétrica e Climatização").strip()
        owner_name = request.form.get("owner_name", "Guilherme").strip()
        if not username or len(password) < 4:
            flash("Informe um usuário e uma senha com pelo menos 4 caracteres.", "error")
            return render_template("setup.html")
        user = User(username=username, password_hash=generate_password_hash(password))
        db.session.add(user)
        settings = get_settings()
        settings.business_name = business_name or "Guilherme Elétrica e Climatização"
        settings.owner_name = owner_name or "Guilherme"
        db.session.commit()
        session.clear()
        session["user_id"] = user.id
        session["role"] = "admin"
        flash("Sistema configurado. Bem-vindo!", "success")
        return redirect(url_for("dashboard"))
    return render_template("setup.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if not User.query.first():
        return redirect(url_for("setup"))
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        user = User.query.filter_by(username=username).first()
        if user and check_password_hash(user.password_hash, password):
            session.clear()
            session["user_id"] = user.id
            session["role"] = "admin"
            return redirect(request.args.get("next") or url_for("dashboard"))
        employee = Employee.query.filter_by(username=username, active=True).first()
        if employee and employee.password_hash and check_password_hash(employee.password_hash, password):
            session.clear()
            session["employee_id"] = employee.id
            session["role"] = "employee"
            return redirect(url_for("helper_dashboard"))
        flash("Usuário ou senha inválidos.", "error")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


def get_busy_service_dates(exclude_service_id=None):
    """Retorna {YYYY-MM-DD: quantidade} para destacar dias já ocupados ao agendar."""
    query = db.session.query(Service.service_date, func.count(Service.id)).filter(
        Service.status != "cancelled"
    )
    if exclude_service_id:
        query = query.filter(Service.id != exclude_service_id)
    rows = query.group_by(Service.service_date).all()
    return {service_date.isoformat(): int(count or 0) for service_date, count in rows if service_date}


# -------------------- Dashboard --------------------
@app.route("/")
@login_required
def dashboard():
    today = local_today()
    month_start = today.replace(day=1)
    next_month = (month_start.replace(day=28) + timedelta(days=4)).replace(day=1)

    today_services = Service.query.filter(Service.service_date == today, Service.status != "cancelled").order_by(Service.service_time.asc().nullslast(), Service.id).all()
    upcoming = Service.query.filter(Service.service_date > today, Service.status.in_(["scheduled", "in_progress"])).order_by(Service.service_date, Service.service_time).limit(8).all()
    overdue_services = Service.query.filter(Service.service_date < today, Service.status.in_(["scheduled", "in_progress"])).order_by(Service.service_date).limit(8).all()
    overdue_count = Service.query.filter(Service.service_date < today, Service.status.in_(["scheduled", "in_progress"])).count()

    # O painel usa o mesmo fechamento por competência do Financeiro.
    summary = get_finance_month_summary(month_start.strftime("%Y-%m"))
    month_income = summary["received"]
    month_expense = summary["expenses"]
    month_balance = summary["profit"]
    week_start = today - timedelta(days=6)
    week_rows = db.session.query(Service.service_date, func.count(Service.id)).filter(
        Service.service_date >= week_start, Service.service_date <= today,
        Service.status != "cancelled",
    ).group_by(Service.service_date).all()
    week_counts = dict(week_rows)
    weekly_activity = [{"date": week_start + timedelta(days=i),
                        "count": int(week_counts.get(week_start + timedelta(days=i), 0))}
                       for i in range(7)]
    activity_max = max([x["count"] for x in weekly_activity] + [1])
    by_status = {key: sum(1 for s in summary["services"] if s.status == key)
                 for key in ["scheduled", "in_progress", "completed"]}
    received_percent = min(100, max(0, round(float(summary["received"] / summary["billed"] * 100)))) if summary["billed"] > 0 else 0
    receivable = db.session.query(func.coalesce(func.sum(FinanceEntry.amount), 0)).filter(
        FinanceEntry.type == "income", FinanceEntry.status == "pending"
    ).scalar() or 0
    pending_count = FinanceEntry.query.filter_by(type="income", status="pending").count()
    low_stock = Material.query.filter(Material.stock_qty <= Material.min_stock).order_by(Material.name).limit(8).all()
    low_stock_count = Material.query.filter(Material.stock_qty <= Material.min_stock).count()
    team_pending_tasks = EmployeeTask.query.join(Employee).filter(Employee.active.is_(True), EmployeeTask.status.in_(["pending", "in_progress"]), EmployeeTask.task_date <= today).count()
    helper_pending_amount = db.session.query(func.coalesce(func.sum(EmployeeExpense.amount), 0)).join(Employee).filter(Employee.active.is_(True), EmployeeExpense.status == "pending").scalar() or 0
    client_count = Client.query.filter(Client.name != SYSTEM_QUOTE_CLIENT_NAME).count()
    open_quote_count = Quote.query.filter(Quote.status.in_(["draft", "sent"])).count()
    recent_services = Service.query.filter(Service.status != "cancelled").order_by(Service.id.desc()).limit(5).all()

    return render_template(
        "dashboard.html",
        today_services=today_services,
        upcoming=upcoming,
        overdue_services=overdue_services,
        overdue_count=overdue_count,
        month_income=month_income,
        month_expense=month_expense,
        month_balance=month_balance,
        receivable=receivable,
        pending_count=pending_count,
        low_stock=low_stock,
        low_stock_count=low_stock_count,
        team_pending_tasks=team_pending_tasks,
        helper_pending_amount=helper_pending_amount,
        client_count=client_count,
        open_quote_count=open_quote_count,
        recent_services=recent_services,
        summary=summary,
        weekly_activity=weekly_activity,
        activity_max=activity_max,
        weekly_total=sum(x["count"] for x in weekly_activity),
        by_status=by_status,
        received_percent=received_percent,
    )


@app.route("/api/search")
@admin_required
def global_search():
    """Busca somente de leitura; valores privados permanecem na área do administrador."""
    q = request.args.get("q", "").strip()[:120]
    if len(q) < 2:
        return jsonify(results=[])
    like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    def contains(column):
        return column.ilike(like, escape="\\")
    results = []
    for c in Client.query.filter(Client.name != SYSTEM_QUOTE_CLIENT_NAME).filter(
        or_(contains(Client.name), contains(Client.phone), contains(Client.city))
    ).order_by(Client.name).limit(5).all():
        results.append({"kind": "Cliente", "title": c.name,
                        "detail": c.phone or c.city or "Cadastro do cliente",
                        "url": url_for("client_detail", client_id=c.id)})
    service_match = or_(contains(Service.title), contains(Client.name), contains(Service.description))
    if q.isdecimal() and len(q) <= 10:
        service_match = or_(service_match, Service.id == int(q))
    for s in Service.query.join(Client).filter(service_match).order_by(Service.service_date.desc(), Service.id.desc()).limit(5).all():
        results.append({"kind": "Serviço", "title": s.title,
                        "detail": f"#{s.id} · {s.client.name} · {s.service_date.strftime('%d/%m/%Y')}",
                        "url": url_for("service_detail", service_id=s.id)})
    quote_match = or_(contains(Quote.title), contains(Client.name), contains(Quote.guest_name))
    if q.isdecimal() and len(q) <= 10:
        quote_match = or_(quote_match, Quote.id == int(q))
    for quote in Quote.query.join(Client).filter(quote_match).order_by(Quote.id.desc()).limit(5).all():
        results.append({"kind": "Orçamento", "title": quote.title,
                        "detail": f"#{quote.id} · {quote.customer_name}",
                        "url": url_for("quote_detail", quote_id=quote.id)})
    return jsonify(results=results)


# -------------------- Clients --------------------
@app.route("/clients")
@login_required
def clients():
    q = request.args.get("q", "").strip()
    query = Client.query.filter(Client.name != SYSTEM_QUOTE_CLIENT_NAME)
    if q:
        like = f"%{q}%"
        query = query.filter(or_(Client.name.ilike(like), Client.phone.ilike(like), Client.cpf_cnpj.ilike(like), Client.city.ilike(like)))
    items = query.order_by(Client.name).all()
    return render_template("clients.html", clients=items, q=q)


@app.route("/clients/new", methods=["GET", "POST"])
@login_required
def client_new():
    if request.method == "POST":
        client = Client(
            name=request.form.get("name", "").strip(),
            phone=request.form.get("phone", "").strip(),
            email=request.form.get("email", "").strip(),
            cpf_cnpj=request.form.get("cpf_cnpj", "").strip(),
            address=request.form.get("address", "").strip(),
            city=request.form.get("city", "").strip(),
            reference=request.form.get("reference", "").strip(),
            notes=request.form.get("notes", "").strip(),
        )
        if not client.name:
            flash("O nome do cliente é obrigatório.", "error")
            return render_template("client_form.html", client=client)
        db.session.add(client)
        db.session.commit()
        flash("Cliente cadastrado. Agora você pode criar um serviço ou orçamento para ele.", "success")
        return redirect(url_for("client_detail", client_id=client.id, created=1))
    return render_template("client_form.html", client=None)


@app.route("/clients/<int:client_id>")
@login_required
def client_detail(client_id):
    client = Client.query.get_or_404(client_id)
    services = Service.query.filter_by(client_id=client.id).order_by(Service.service_date.desc()).all()
    quotes = Quote.query.filter_by(client_id=client.id).order_by(Quote.quote_date.desc()).all()
    finances = FinanceEntry.query.filter_by(client_id=client.id).order_by(FinanceEntry.due_date.desc()).all()
    total_billed = sum((Decimal(x.total_value or 0) for x in services), Decimal("0"))
    total_paid = sum((Decimal(x.amount_paid or 0) for x in services), Decimal("0"))
    return render_template("client_detail.html", client=client, services=services, quotes=quotes, finances=finances, total_billed=total_billed, total_paid=total_paid)


@app.route("/clients/<int:client_id>/edit", methods=["GET", "POST"])
@login_required
def client_edit(client_id):
    client = Client.query.get_or_404(client_id)
    if request.method == "POST":
        client.name = request.form.get("name", "").strip()
        client.phone = request.form.get("phone", "").strip()
        client.email = request.form.get("email", "").strip()
        client.cpf_cnpj = request.form.get("cpf_cnpj", "").strip()
        client.address = request.form.get("address", "").strip()
        client.city = request.form.get("city", "").strip()
        client.reference = request.form.get("reference", "").strip()
        client.notes = request.form.get("notes", "").strip()
        db.session.commit()
        flash("Cliente atualizado.", "success")
        return redirect(url_for("client_detail", client_id=client.id))
    return render_template("client_form.html", client=client)


@app.route("/clients/<int:client_id>/delete", methods=["POST"])
@admin_required
def client_delete(client_id):
    client = Client.query.get_or_404(client_id)
    if client.services or client.quotes or client.air_installations:
        flash("O cliente possui serviços, orçamentos ou instalações de ar-condicionado vinculados. Consulte os registros antes de excluí-lo.", "error")
        return redirect(url_for("client_detail", client_id=client.id))
    FinanceEntry.query.filter_by(client_id=client.id).update({FinanceEntry.client_id: None}, synchronize_session=False)
    EmployeeTask.query.filter_by(client_id=client.id).update({EmployeeTask.client_id: None}, synchronize_session=False)
    db.session.delete(client)
    db.session.commit()
    flash("Cliente excluído.", "success")
    return redirect(url_for("clients"))


# -------------------- Revisões de ar-condicionado --------------------
def air_phone_digits(phone):
    digits = phone_digits(phone)
    if len(digits) in (10, 11) and not (phone or "").lstrip().startswith("+"):
        return "55" + digits
    return digits


def six_months_after(day):
    month_index = day.month - 1 + 6
    year = day.year + month_index // 12
    if year > date.max.year:
        return None
    month = month_index % 12 + 1
    return date(year, month, min(day.day, monthrange(year, month)[1]))


def next_air_review_date(anchor, value):
    due = parse_date(value) if value else six_months_after(anchor)
    if not due:
        raise ValueError("Informe uma data válida para a próxima revisão.")
    if due <= anchor:
        raise ValueError("A próxima revisão deve ser posterior à instalação ou à última revisão realizada.")
    return due


def air_review_token():
    if "air_review_token" not in session:
        session["air_review_token"] = secrets.token_hex(24)
    return session["air_review_token"]


def review_conflict():
    db.session.rollback()
    flash("Esse registro já foi alterado. Confira as datas atuais antes de continuar.", "error")
    return redirect(url_for("air_reviews"))


def check_review_submission(installation=None):
    token = request.form.get("token", "").encode()
    expected = session.get("air_review_token", "").encode()
    if not expected or not secrets.compare_digest(token, expected):
        abort(400)
    if installation and request.form.get("version", type=int) != installation.version:
        return review_conflict()


def save_air_review(message, new_id=None):
    try:
        db.session.commit()
    except StaleDataError:
        return review_conflict()
    except IntegrityError:
        db.session.rollback()
        if not new_id or db.session.get(AirInstallation, new_id) is None:
            raise
        message = "Esta instalação já foi cadastrada."
    flash(message, "success")
    return redirect(url_for("air_reviews"))


def air_review_contact(values, clients):
    choice = values.get("client_id", "")
    phone = values.get("phone", "").strip()
    client = None
    if choice == "new":
        name = values.get("name", "").strip()
        if not name or len(name) > 140 or name.casefold() == SYSTEM_QUOTE_CLIENT_NAME.casefold():
            raise ValueError("Informe o nome do cliente para cadastrar a instalação.")
    else:
        client = next((c for c in clients if str(c.id) == choice), None)
        if not client:
            raise ValueError("Selecione um cliente ou escolha cadastrar um novo.")
        phone = phone or client.phone or ""

    digits = phone_digits(phone)
    if not 8 <= len(digits) <= 15 or len(phone) > 40 or any(c not in "0123456789()+-. " for c in phone):
        raise ValueError("Informe um telefone válido, por exemplo (32) 99999-1234.")
    if choice == "new":
        # Um novo envio com o mesmo nome e contato aproveita a ficha já existente.
        client = next((c for c in clients if c.name.casefold() == name.casefold()
                       and air_phone_digits(c.phone) == air_phone_digits(phone)), None)
        if client is None:
            client = Client(name=name, phone=phone)
            db.session.add(client)
    if not client.phone:
        client.phone = phone
    return client, "" if air_phone_digits(client.phone) == air_phone_digits(phone) else phone


@app.get("/revisoes")
@admin_required
def air_reviews():
    today = local_today()
    q = request.args.get("q", "").strip()[:160]
    period = request.args.get("period", "")
    query = AirInstallation.query.join(AirInstallation.client).options(contains_eager(AirInstallation.client))
    if period == "late":
        query = query.filter(AirInstallation.next_review_on < today)
    elif period == "today":
        query = query.filter(AirInstallation.next_review_on == today)
    elif period == "soon":
        query = query.filter(AirInstallation.next_review_on.between(today, today + timedelta(days=30)))
    else:
        period = ""
    if q:
        phone = func.coalesce(func.nullif(AirInstallation.phone_override, ""), Client.phone, "")
        match = or_(Client.name.contains(q, autoescape=True), AirInstallation.equipment.contains(q, autoescape=True))
        if all(ch.isdigit() or ch in "()+-. " for ch in q) and phone_digits(q):
            for separator in "()+-. ":
                phone = func.replace(phone, separator, "")
            match = or_(match, phone.contains(phone_digits(q)))
        query = query.filter(match)
    installations = query.order_by(AirInstallation.next_review_on, Client.name, AirInstallation.id).all()
    return render_template("air_reviews.html", installations=installations, q=q, period=period)


@app.route("/revisoes/nova", defaults={"installation_id": None}, methods=["GET", "POST"])
@app.route("/revisoes/<installation_id>/editar", methods=["GET", "POST"])
@admin_required
def air_review_form(installation_id):
    installation = db.get_or_404(AirInstallation, installation_id) if installation_id else None
    clients_list = Client.query.filter(Client.name != SYSTEM_QUOTE_CLIENT_NAME).order_by(Client.name, Client.id).all()
    if request.method == "POST":
        conflict = check_review_submission(installation)
        if conflict:
            return conflict
        values = request.form
        if not installation:
            try:
                new_id = uuid.UUID(values.get("installation_key", "")).hex
            except ValueError:
                abort(400)
            if db.session.get(AirInstallation, new_id):
                flash("Esta instalação já foi cadastrada.", "success")
                return redirect(url_for("air_reviews"))
        try:
            installed = parse_date(values.get("installed_on"))
            if not installed:
                raise ValueError("Informe a data da instalação.")
            last = installation.last_review_on if installation else None
            if last and installed > last:
                raise ValueError("A instalação deve ser anterior ou igual à última revisão realizada.")
            due = next_air_review_date(last or installed, values.get("next_review_on"))
            equipment = values.get("equipment", "").strip()
            if len(equipment) > 160:
                raise ValueError("Use até 160 caracteres para identificar o aparelho.")
            client, phone_override = air_review_contact(values, clients_list)
        except ValueError as exc:
            flash(str(exc), "error")
        else:
            creating = installation is None
            if creating:
                installation = AirInstallation(id=new_id)
                db.session.add(installation)
            installation.client = client
            installation.phone_override = phone_override
            installation.equipment = equipment
            installation.installed_on = installed
            installation.next_review_on = due
            return save_air_review("Instalação cadastrada." if creating else "Instalação atualizada.",
                                   new_id=installation.id if creating else None)
    else:
        selected_id = request.args.get("client_id", type=int)
        selected = installation.client if installation else next((c for c in clients_list if c.id == selected_id), None)
        values = {
            "installation_key": installation_id or uuid.uuid4().hex,
            "client_id": str(selected.id) if selected else ("" if clients_list else "new"),
            "phone": installation.contact_phone if installation else (selected.phone if selected else ""),
            "equipment": installation.equipment if installation else "",
            "installed_on": installation.installed_on if installation else local_today(),
            "next_review_on": "",
        }
        if installation and installation.next_review_on != six_months_after(installation.last_review_on or installation.installed_on):
            values["next_review_on"] = installation.next_review_on
    return render_template("air_review_form.html", installation=installation, clients=clients_list,
                           values=values, token=air_review_token()), 422 if request.method == "POST" else 200


@app.route("/revisoes/<installation_id>/realizar", methods=["GET", "POST"])
@admin_required
def air_review_complete(installation_id):
    installation = db.get_or_404(AirInstallation, installation_id)
    values = {"reviewed_on": local_today(), "next_review_on": ""}
    if request.method == "POST":
        conflict = check_review_submission(installation)
        if conflict:
            return conflict
        values = request.form
        try:
            reviewed = parse_date(values.get("reviewed_on"))
            if not reviewed or reviewed < installation.installed_on or reviewed > local_today():
                raise ValueError("Informe uma data de revisão entre a instalação e hoje.")
            if installation.last_review_on and reviewed <= installation.last_review_on:
                raise ValueError("A data precisa ser posterior à última revisão já registrada.")
            due = next_air_review_date(reviewed, values.get("next_review_on"))
        except ValueError as exc:
            flash(str(exc), "error")
        else:
            installation.last_review_on = reviewed
            installation.next_review_on = due
            return save_air_review(f"Revisão registrada. Próxima revisão em {due:%d/%m/%Y}.")
    return render_template("air_review_form.html", installation=installation, completing=True,
                           values=values, token=air_review_token()), 422 if request.method == "POST" else 200


@app.post("/revisoes/<installation_id>/excluir")
@admin_required
def air_review_delete(installation_id):
    installation = db.get_or_404(AirInstallation, installation_id)
    conflict = check_review_submission(installation)
    if conflict:
        return conflict
    db.session.delete(installation)
    return save_air_review("Instalação excluída.")


# -------------------- Agenda / Services --------------------
@app.route("/agenda")
@login_required
def agenda():
    view = request.args.get("view", "week")
    base = parse_date(request.args.get("date"), local_today())
    month_cells = []
    if view == "month":
        start = base.replace(day=1)
        end = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
    elif view == "day":
        start = base
        end = base + timedelta(days=1)
    else:
        # A agenda principal funciona como uma janela móvel de 7 dias.
        # Assim, ao abrir a Agenda hoje, o Guilherme já enxerga os próximos
        # serviços, inclusive os que caem no início da próxima semana.
        start = base
        end = start + timedelta(days=7)
        view = "week"
    services = Service.query.filter(Service.service_date >= start, Service.service_date < end).order_by(Service.service_date, Service.service_time.asc().nullslast(), Service.id).all()
    grouped = {}
    for s in services:
        grouped.setdefault(s.service_date, []).append(s)

    if view == "month":
        # Grade do calendário começando no domingo, com 6 semanas.
        start_offset = (start.weekday() + 1) % 7
        grid_start = start - timedelta(days=start_offset)
        month_cells = [grid_start + timedelta(days=i) for i in range(42)]

    if view == "month":
        prev_base = start - timedelta(days=1)
        next_base = end
        agenda_label = f"{MONTH_NAMES_PT[base.month - 1]} de {base.year}"
    else:
        step = 1 if view == "day" else 7
        prev_base, next_base = base - timedelta(days=step), base + timedelta(days=step)
        agenda_label = base.strftime("%d/%m/%Y") if view == "day" else f"{start.strftime('%d/%m')} — {(end - timedelta(days=1)).strftime('%d/%m/%Y')}"

    return render_template(
        "agenda.html",
        services=services,
        grouped=grouped,
        start=start,
        end=end,
        base=base,
        view=view,
        month_cells=month_cells,
        prev_base=prev_base,
        next_base=next_base,
        agenda_label=agenda_label,
    )


@app.route("/services")
@login_required
def services():
    q = request.args.get("q", "").strip()
    status = request.args.get("status", "")
    query = Service.query.join(Client)
    if request.args.get("overdue") == "1":
        query = query.filter(Service.service_date < local_today(), Service.status.in_(["scheduled", "in_progress"]))
    if request.args.get("month"):
        period_start, period_end, _, _ = parse_month_value(request.args.get("month"))
        query = query.filter(Service.service_date >= period_start, Service.service_date < period_end)
    if q:
        like = f"%{q}%"
        query = query.filter(or_(Service.title.ilike(like), Client.name.ilike(like), Service.description.ilike(like)))
    if status:
        query = query.filter(Service.status == status)
    items = query.order_by(Service.service_date.desc(), Service.id.desc()).all()
    return render_template("services.html", services=items, q=q, status=status)


@app.route("/services/new", methods=["GET", "POST"])
@login_required
def service_new():
    clients_list = Client.query.filter(Client.name != SYSTEM_QUOTE_CLIENT_NAME).order_by(Client.name).all()
    employees_list = Employee.query.filter_by(active=True).order_by(Employee.name).all()
    busy_dates = get_busy_service_dates()
    selected_client = request.args.get("client_id", type=int)
    selected_client_obj = db.session.get(Client, selected_client) if selected_client else None
    if selected_client_obj and selected_client_obj.name == SYSTEM_QUOTE_CLIENT_NAME:
        selected_client_obj = None
        selected_client = None
    selected_date = parse_date(request.args.get("date"), date.today())
    if request.method == "POST":
        client_id = request.form.get("client_id", type=int)
        quick_client_name = request.form.get("quick_client_name", "").strip()
        quick_client_phone = request.form.get("quick_client_phone", "").strip()
        client = Client.query.get(client_id) if client_id else None

        # O serviço pode ser criado sem cadastrar o cliente antes. Se nenhum
        # cadastro foi selecionado, reaproveitamos um cliente igual (nome ou
        # telefone) ou criamos um cadastro rápido automaticamente.
        if not client or client.name == SYSTEM_QUOTE_CLIENT_NAME:
            client = None
            quick_phone_digits = phone_digits(quick_client_phone)
            if quick_phone_digits:
                for candidate in clients_list:
                    if phone_digits(candidate.phone) == quick_phone_digits:
                        client = candidate
                        break
            if not client and quick_client_name:
                client = Client.query.filter(
                    Client.name != SYSTEM_QUOTE_CLIENT_NAME,
                    func.lower(Client.name) == quick_client_name.lower(),
                ).first()
            if not client and quick_client_name:
                client = Client(
                    name=quick_client_name,
                    phone=quick_client_phone,
                    address=request.form.get("address", "").strip(),
                )
                db.session.add(client)
                db.session.flush()

        if not client:
            flash("Digite o nome do cliente ou selecione um cliente da lista.", "error")
            return render_template(
                "service_form.html", service=None, clients=clients_list, employees=employees_list,
                selected_client=client_id, selected_date=parse_date(request.form.get("service_date"), selected_date),
                assigned_employee_id=request.form.get("employee_id", type=int),
                assigned_employee_value=decimal_or_zero(request.form.get("helper_value")),
                assigned_employee_payment_status=normalize_helper_payment_status(request.form.get("helper_payment_status"), "pending"),
                quick_client_name=quick_client_name, quick_client_phone=quick_client_phone,
                busy_dates=busy_dates,
            )
        all_day = request.form.get("all_day") == "1"
        service = Service(
            client_id=client.id,
            title=request.form.get("title", "").strip(),
            service_date=parse_date(request.form.get("service_date"), date.today()),
            service_time=None if all_day else parse_time(request.form.get("service_time")),
            all_day=all_day,
            description=request.form.get("description", "").strip(),
            address=request.form.get("address", "").strip() or client.address,
            status=request.form.get("status", "scheduled"),
            charge_type=request.form.get("charge_type", "fixed"),
            hourly_rate=decimal_or_zero(request.form.get("hourly_rate")),
            labor_value=service_value_from_form(request.form),
            material_value=decimal_or_zero(request.form.get("material_value")),
            discount=decimal_or_zero(request.form.get("discount")),
            amount_paid=decimal_or_zero(request.form.get("amount_paid")),
            payment_method=request.form.get("payment_method", "").strip(),
            notes=request.form.get("notes", "").strip(),
        )
        if not service.title:
            flash("Informe o serviço.", "error")
            return render_template(
                "service_form.html", service=service, clients=clients_list, employees=employees_list,
                selected_client=client.id if client else client_id, selected_date=parse_date(request.form.get("service_date"), selected_date),
                assigned_employee_id=request.form.get("employee_id", type=int),
                assigned_employee_value=decimal_or_zero(request.form.get("helper_value")),
                assigned_employee_payment_status=normalize_helper_payment_status(request.form.get("helper_payment_status"), "pending"),
                quick_client_name=quick_client_name, quick_client_phone=quick_client_phone,
                busy_dates=busy_dates,
            )
        sync_service_total(service)
        db.session.add(service)
        db.session.flush()
        ensure_income_entry(service)
        employee_id = request.form.get("employee_id", type=int)
        employee = db.session.get(Employee, employee_id) if employee_id else None
        assignment = None
        if employee and employee.active:
            helper_payment_status = normalize_helper_payment_status(
                request.form.get("helper_payment_status"),
                "paid" if service.status == "completed" else "pending",
            )
            assignment = ServiceAssignment(
                service_id=service.id,
                employee_id=employee.id,
                helper_value=decimal_or_zero(request.form.get("helper_value")),
                helper_payment_status=helper_payment_status,
            )
            db.session.add(assignment)
        db.session.flush()
        sync_service_helper_expenses(service)
        db.session.commit()

        if assignment:
            time_txt = service.service_time.strftime("%H:%M") if (not service.all_day and service.service_time) else "sem horário definido"
            create_employee_notification(
                employee.id,
                service,
                "assignment",
                "⚡ Novo serviço atribuído",
                f"{service.title} · {service.client.name} · {service.service_date.strftime('%d/%m/%Y')} · {time_txt} · Seu valor: {money(assignment.helper_value)}",
                dedupe_key=f"assigned:service:{service.id}:employee:{employee.id}",
                push=True,
            )
            db.session.commit()

        flash(f"Serviço salvo. Total: {money(service.total_value)}", "success")
        return redirect(url_for("service_detail", service_id=service.id))
    return render_template(
        "service_form.html", service=None, clients=clients_list, employees=employees_list,
        selected_client=selected_client, selected_client_obj=selected_client_obj, selected_date=selected_date,
        assigned_employee_id=None, assigned_employee_value=Decimal("0"),
        assigned_employee_payment_status="pending",
        quick_client_name=(selected_client_obj.name if selected_client_obj else ""),
        quick_client_phone=(selected_client_obj.phone if selected_client_obj else ""),
        busy_dates=busy_dates,
    )


@app.route("/services/<int:service_id>")
@login_required
def service_detail(service_id):
    service = Service.query.get_or_404(service_id)
    materials = Material.query.order_by(Material.name).all()
    employees = Employee.query.filter_by(active=True).order_by(Employee.name).all()
    elapsed = service.elapsed_seconds()
    assignments = ServiceAssignment.query.filter_by(service_id=service.id).all()
    helper_expenses = EmployeeExpense.query.filter_by(service_id=service.id).order_by(EmployeeExpense.expense_date.desc()).all()
    helper_cost = sum((Decimal(x.amount or 0) for x in helper_expenses), Decimal("0"))
    material_cost, linked_expenses, total_cost, profit = service_profit(service)
    other_expenses = FinanceEntry.query.filter(
        FinanceEntry.service_id == service.id,
        FinanceEntry.type == "expense",
        FinanceEntry.category != "Equipe / Ajudante"
    ).order_by(FinanceEntry.due_date.desc(), FinanceEntry.id.desc()).all()
    before_photos = ServicePhoto.query.filter_by(service_id=service.id, kind="before").order_by(ServicePhoto.created_at.desc()).all()
    after_photos = ServicePhoto.query.filter_by(service_id=service.id, kind="after").order_by(ServicePhoto.created_at.desc()).all()
    return render_template(
        "service_detail.html", service=service, materials=materials, employees=employees, elapsed=elapsed,
        assignments=assignments, helper_expenses=helper_expenses, helper_cost=helper_cost,
        material_cost=material_cost, linked_expenses=linked_expenses, total_cost=total_cost, profit=profit,
        other_expenses=other_expenses, before_photos=before_photos, after_photos=after_photos,
        google_review_url=GOOGLE_REVIEW_URL
    )


@app.route("/services/<int:service_id>/edit", methods=["GET", "POST"])
@login_required
def service_edit(service_id):
    service = Service.query.get_or_404(service_id)
    clients_list = Client.query.filter(Client.name != SYSTEM_QUOTE_CLIENT_NAME).order_by(Client.name).all()
    employees_list = Employee.query.filter_by(active=True).order_by(Employee.name).all()
    current_assignment = ServiceAssignment.query.filter_by(service_id=service.id).first()
    busy_dates = get_busy_service_dates(exclude_service_id=service.id)

    if request.method == "POST":
        client_id = request.form.get("client_id", type=int)
        client = db.session.get(Client, client_id) if client_id else None
        if not client or client.name == SYSTEM_QUOTE_CLIENT_NAME:
            flash("Selecione um cliente.", "error")
            return render_template(
                "service_form.html", service=service, clients=clients_list, employees=employees_list,
                selected_client=None, selected_date=service.service_date,
                assigned_employee_id=current_assignment.employee_id if current_assignment else None,
                assigned_employee_value=current_assignment.helper_value if current_assignment else Decimal("0"),
                assigned_employee_payment_status=(current_assignment.helper_payment_status if current_assignment else "pending"),
                busy_dates=busy_dates,
            )

        old_employee_id = current_assignment.employee_id if current_assignment else None
        old_helper_value = Decimal(current_assignment.helper_value or 0) if current_assignment else Decimal('0')
        old_date = service.service_date
        old_time = service.service_time
        old_all_day = service.all_day
        old_title = service.title
        old_client_id = service.client_id
        old_address = service.address

        service.client_id = client.id
        service.title = request.form.get("title", "").strip()
        service.service_date = parse_date(request.form.get("service_date"), service.service_date)
        service.all_day = request.form.get("all_day") == "1"
        service.service_time = None if service.all_day else parse_time(request.form.get("service_time"))
        service.description = request.form.get("description", "").strip()
        service.address = request.form.get("address", "").strip() or client.address
        service.status = request.form.get("status", service.status)
        service.charge_type = request.form.get("charge_type", service.charge_type)
        service.hourly_rate = decimal_or_zero(request.form.get("hourly_rate"))
        service.labor_value = service_value_from_form(request.form)
        service.material_value = decimal_or_zero(request.form.get("material_value"))
        service.discount = decimal_or_zero(request.form.get("discount"))
        service.amount_paid = decimal_or_zero(request.form.get("amount_paid"))
        service.payment_method = request.form.get("payment_method", "").strip()
        service.notes = request.form.get("notes", "").strip()
        sync_service_total(service)
        ensure_income_entry(service)

        ServiceAssignment.query.filter_by(service_id=service.id).delete(synchronize_session=False)
        employee_id = request.form.get("employee_id", type=int)
        employee = db.session.get(Employee, employee_id) if employee_id else None
        new_assignment = None
        if employee and employee.active:
            helper_payment_status = normalize_helper_payment_status(
                request.form.get("helper_payment_status"),
                current_assignment.helper_payment_status if current_assignment else ("paid" if service.status == "completed" else "pending"),
            )
            new_assignment = ServiceAssignment(
                service_id=service.id,
                employee_id=employee.id,
                helper_value=decimal_or_zero(request.form.get("helper_value")),
                helper_payment_status=helper_payment_status,
            )
            db.session.add(new_assignment)
        db.session.flush()
        sync_service_helper_expenses(service)
        db.session.commit()

        if new_assignment:
            schedule_changed = (
                old_date != service.service_date or old_time != service.service_time or
                old_all_day != service.all_day or old_title != service.title or
                old_client_id != service.client_id or old_address != service.address or
                old_helper_value != Decimal(new_assignment.helper_value or 0)
            )
            if old_employee_id != employee.id:
                notify_title = "⚡ Novo serviço atribuído"
                notify_msg = f"{service.title} · {service.client.name} · {service.service_date.strftime('%d/%m/%Y')} · Seu valor: {money(new_assignment.helper_value)}"
                notify_key = f"assigned:service:{service.id}:employee:{employee.id}"
            elif schedule_changed:
                notify_title = "🔄 Serviço atualizado"
                time_txt = service.service_time.strftime("%H:%M") if (not service.all_day and service.service_time) else "sem horário definido"
                notify_msg = f"{service.title} · {service.service_date.strftime('%d/%m/%Y')} · {time_txt} · Seu valor: {money(new_assignment.helper_value)}"
                notify_key = f"updated:service:{service.id}:employee:{employee.id}:{int(datetime.utcnow().timestamp())}"
            else:
                notify_title = notify_msg = notify_key = None

            if notify_title:
                create_employee_notification(
                    employee.id, service, "assignment",
                    notify_title, notify_msg, dedupe_key=notify_key, push=True,
                )
                db.session.commit()

        flash(f"Serviço atualizado. Total: {money(service.total_value)}", "success")
        return redirect(url_for("service_detail", service_id=service.id))

    return render_template(
        "service_form.html", service=service, clients=clients_list, employees=employees_list,
        selected_client=service.client_id, selected_date=service.service_date,
        assigned_employee_id=current_assignment.employee_id if current_assignment else None,
        assigned_employee_value=current_assignment.helper_value if current_assignment else Decimal("0"),
        assigned_employee_payment_status=(current_assignment.helper_payment_status if current_assignment else "pending"),
        busy_dates=busy_dates,
    )


@app.route("/services/<int:service_id>/value", methods=["POST"])
@login_required
def service_value_update(service_id):
    service = Service.query.get_or_404(service_id)
    raw_value = request.form.get("service_value", "").strip()
    if raw_value == "":
        flash("Informe o valor do serviço.", "error")
        return redirect(url_for("service_detail", service_id=service.id))

    value = decimal_or_zero(raw_value)
    if value < 0:
        flash("Informe um valor válido.", "error")
        return redirect(url_for("service_detail", service_id=service.id))

    # Ao definir um valor manual, tratamos o serviço como valor fechado.
    # Assim o cronômetro não substitui esse valor por R$ 0,00 depois.
    service.charge_type = "fixed"
    service.labor_value = value
    sync_service_total(service)
    ensure_income_entry(service)
    db.session.commit()
    flash(f"Valor do serviço salvo: {money(service.total_value)}", "success")
    return redirect(url_for("service_detail", service_id=service.id))


@app.route("/services/<int:service_id>/assign-helper", methods=["POST"])
@admin_required
def service_assign_helper(service_id):
    """Envia/atribui o serviço ao ajudante e registra um aviso no painel dele."""
    service = Service.query.get_or_404(service_id)
    employee_id = request.form.get("employee_id", type=int)
    employee = db.session.get(Employee, employee_id) if employee_id else None
    if not employee or not employee.active:
        flash("Selecione um ajudante ativo.", "error")
        return redirect(url_for("service_detail", service_id=service.id) + "#enviar-ajudante")

    helper_value = decimal_or_zero(request.form.get("helper_value"))
    helper_payment_status = normalize_helper_payment_status(
        request.form.get("helper_payment_status"),
        "paid" if service.status == "completed" else "pending",
    )
    assignment = ServiceAssignment.query.filter_by(service_id=service.id, employee_id=employee.id).first()
    if assignment:
        assignment.helper_value = helper_value
        assignment.helper_payment_status = helper_payment_status
    else:
        assignment = ServiceAssignment(
            service_id=service.id, employee_id=employee.id, helper_value=helper_value,
            helper_payment_status=helper_payment_status,
        )
        db.session.add(assignment)

    try:
        db.session.flush()
        sync_service_helper_expenses(service)
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        app.logger.exception("Falha ao atribuir serviço ao ajudante: %s", exc)
        flash("Não foi possível enviar o serviço ao ajudante. Tente novamente.", "error")
        return redirect(url_for("service_detail", service_id=service.id) + "#enviar-ajudante")

    time_txt = service.service_time.strftime("%H:%M") if (not service.all_day and service.service_time) else "sem horário definido"
    title = "⚡ Serviço enviado para você"
    message = f"{service.title} · {service.client.name} · {service.service_date.strftime('%d/%m/%Y')} · {time_txt} · Seu valor: {money(helper_value)}"
    try:
        notice = EmployeeNotification(
            employee_id=employee.id, service_id=service.id, kind="assignment", title=title,
            message=message, notification_date=service.service_date,
            dedupe_key=f"manual-send:service:{service.id}:employee:{employee.id}:{uuid.uuid4().hex[:10]}",
        )
        db.session.add(notice)
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        app.logger.warning("Serviço atribuído, mas não foi possível salvar o aviso: %s", exc)

    try:
        send_push_async(employee.id, title, message, url=f"/me/services/{service.id}")
    except Exception as exc:
        app.logger.warning("Serviço atribuído, mas o disparo do push falhou: %s", exc)

    flash(f"Serviço enviado para {employee.name}. Já aparece no celular dele.", "success")
    return redirect(url_for("service_detail", service_id=service.id) + "#enviar-ajudante")


@app.route("/services/<int:service_id>/mark-paid", methods=["POST"])
@login_required
def service_mark_paid(service_id):
    """Marca o valor total do serviço como recebido em um clique."""
    service = Service.query.get_or_404(service_id)
    total = Decimal(service.total_value or 0)
    if total <= 0:
        flash("Esse serviço está com valor R$ 0,00. Informe o valor antes de marcar como pago.", "error")
        return redirect(request.referrer or url_for("service_detail", service_id=service.id))
    service.amount_paid = total
    service.payment_status = "paid"
    method = request.form.get("payment_method", "").strip()
    if method:
        service.payment_method = method
    sync_service_total(service)
    ensure_income_entry(service)
    db.session.commit()
    flash("✓ Pagamento marcado como pago.", "success")
    return redirect(request.referrer or url_for("service_detail", service_id=service.id))


@app.route("/services/<int:service_id>/delete", methods=["POST"])
@admin_required
def service_delete(service_id):
    service = Service.query.get_or_404(service_id)
    # Pendências automáticas do ajudante só existem por causa deste serviço;
    # ao excluir o serviço elas também devem sair. Pagamentos já realizados
    # permanecem no histórico financeiro, apenas sem o vínculo com o serviço.
    auto_helper_expenses = EmployeeExpense.query.filter_by(
        service_id=service.id, notes=AUTO_HELPER_SERVICE_NOTE
    ).all()
    for expense in auto_helper_expenses:
        if expense.status == "pending":
            if expense.finance_entry_id:
                linked = db.session.get(FinanceEntry, expense.finance_entry_id)
                if linked:
                    db.session.delete(linked)
            db.session.delete(expense)
    db.session.flush()
    FinanceEntry.query.filter_by(service_id=service.id, type="income").delete(synchronize_session=False)
    FinanceEntry.query.filter_by(service_id=service.id, type="expense").update({FinanceEntry.service_id: None}, synchronize_session=False)
    EmployeeExpense.query.filter_by(service_id=service.id).update({EmployeeExpense.service_id: None}, synchronize_session=False)
    EmployeeTask.query.filter_by(service_id=service.id).update({EmployeeTask.service_id: None}, synchronize_session=False)
    EmployeeTimeSession.query.filter_by(service_id=service.id).delete(synchronize_session=False)
    ServiceAssignment.query.filter_by(service_id=service.id).delete(synchronize_session=False)
    EmployeeNotification.query.filter_by(service_id=service.id).delete(synchronize_session=False)
    # Remove uploaded photos/signature from disk.
    for photo in list(service.photos):
        delete_upload(photo.filename)
    if service.signature:
        delete_upload(service.signature.filename)
    # Return linked inventory usage to stock.
    for sm in service.service_materials:
        if sm.material:
            sm.material.stock_qty = Decimal(sm.material.stock_qty or 0) + Decimal(sm.qty or 0)
            db.session.add(MaterialMovement(material_id=sm.material.id, service_id=None, type="in", qty=sm.qty, unit_cost=sm.material.unit_cost, notes=f"Estorno por exclusão do serviço #{service.id}"))
    db.session.delete(service)
    db.session.commit()
    flash("Serviço excluído.", "success")
    return redirect(url_for("services"))


@app.route("/services/<int:service_id>/status", methods=["POST"])
@login_required
def service_status(service_id):
    service = Service.query.get_or_404(service_id)
    status = request.form.get("status")
    if status not in {"scheduled", "in_progress", "completed", "cancelled"}:
        abort(400)
    service.status = status
    if status == "completed":
        # close any running timer
        for t in service.timer_sessions:
            if t.ended_at is None:
                t.ended_at = datetime.utcnow()
        sync_service_total(service)
        ensure_income_entry(service)
    # O valor do ajudante vira "A pagar" no financeiro somente quando o
    # serviço está concluído. Se o status voltar atrás, remove apenas a
    # pendência automática ainda não paga.
    sync_service_helper_expenses(service)
    db.session.commit()
    flash("Status atualizado.", "success")
    return redirect(request.referrer or url_for("service_detail", service_id=service.id))


@app.route("/services/<int:service_id>/timer/start", methods=["POST"])
@login_required
def timer_start(service_id):
    service = Service.query.get_or_404(service_id)
    if not service.timer_running:
        db.session.add(TimerSession(service_id=service.id, started_at=datetime.utcnow()))
        if service.status == "scheduled":
            service.status = "in_progress"
        db.session.commit()
        flash("Cronômetro iniciado.", "success")
    return redirect(url_for("service_detail", service_id=service.id))


@app.route("/services/<int:service_id>/timer/pause", methods=["POST"])
@login_required
def timer_pause(service_id):
    service = Service.query.get_or_404(service_id)
    running = TimerSession.query.filter_by(service_id=service.id, ended_at=None).order_by(TimerSession.started_at.desc()).first()
    if running:
        running.ended_at = datetime.utcnow()
        sync_service_total(service)
        ensure_income_entry(service)
        db.session.commit()
        flash("Cronômetro pausado.", "success")
    return redirect(url_for("service_detail", service_id=service.id))


@app.route("/services/<int:service_id>/timer/reset", methods=["POST"])
@login_required
def timer_reset(service_id):
    service = Service.query.get_or_404(service_id)
    TimerSession.query.filter_by(service_id=service.id).delete()
    sync_service_total(service)
    ensure_income_entry(service)
    db.session.commit()
    flash("Cronômetro zerado.", "success")
    return redirect(url_for("service_detail", service_id=service.id))


@app.route("/services/<int:service_id>/payment", methods=["POST"])
@login_required
def service_payment(service_id):
    service = Service.query.get_or_404(service_id)
    amount = decimal_or_zero(request.form.get("amount"))
    method = request.form.get("payment_method", "").strip()
    if amount <= 0:
        flash("Informe um valor recebido maior que zero.", "error")
        return redirect(url_for("service_detail", service_id=service.id))
    service.amount_paid = min(Decimal(service.total_value or 0), Decimal(service.amount_paid or 0) + amount)
    if method:
        service.payment_method = method
    sync_service_total(service)
    ensure_income_entry(service)
    db.session.commit()
    flash(f"Recebimento de {money(amount)} registrado.", "success")
    return redirect(url_for("service_detail", service_id=service.id))


@app.route("/services/<int:service_id>/materials/add", methods=["POST"])
@login_required
def service_material_add(service_id):
    service = Service.query.get_or_404(service_id)
    material_id = request.form.get("material_id", type=int)
    material = Material.query.get(material_id) if material_id else None
    qty = decimal_or_zero(request.form.get("qty"))
    if qty <= 0:
        flash("Informe uma quantidade válida.", "error")
        return redirect(url_for("service_detail", service_id=service.id))
    description = request.form.get("description", "").strip() or (material.name if material else "Material")
    unit = request.form.get("unit", "").strip() or (material.unit if material else "un")
    unit_price = decimal_or_zero(request.form.get("unit_price"))
    if material and unit_price <= 0:
        unit_price = Decimal(material.sale_price or material.unit_cost or 0)
    if material and Decimal(material.stock_qty or 0) < qty:
        flash("Estoque insuficiente. Ajuste o estoque ou use um item avulso.", "error")
        return redirect(url_for("service_detail", service_id=service.id))
    unit_cost = decimal_or_zero(request.form.get("unit_cost"))
    if material and unit_cost <= 0:
        unit_cost = Decimal(material.unit_cost or 0)
    sm = ServiceMaterial(service_id=service.id, material_id=material.id if material else None, description=description, qty=qty, unit=unit, unit_price=unit_price)
    db.session.add(sm)
    db.session.flush()
    db.session.add(ServiceMaterialCost(service_material_id=sm.id, unit_cost=unit_cost))
    if material:
        material.stock_qty = Decimal(material.stock_qty or 0) - qty
        db.session.add(MaterialMovement(material_id=material.id, service_id=service.id, type="out", qty=qty, unit_cost=material.unit_cost, notes=f"Uso no serviço #{service.id}"))
    sync_service_total(service)
    ensure_income_entry(service)
    db.session.commit()
    flash("Material adicionado ao serviço.", "success")
    return redirect(url_for("service_detail", service_id=service.id))


@app.route("/services/<int:service_id>/materials/<int:item_id>/delete", methods=["POST"])
@login_required
def service_material_delete(service_id, item_id):
    service = Service.query.get_or_404(service_id)
    item = ServiceMaterial.query.filter_by(id=item_id, service_id=service.id).first_or_404()
    if item.material:
        item.material.stock_qty = Decimal(item.material.stock_qty or 0) + Decimal(item.qty or 0)
        db.session.add(MaterialMovement(material_id=item.material.id, service_id=service.id, type="in", qty=item.qty, unit_cost=item.material.unit_cost, notes=f"Estorno do serviço #{service.id}"))
    db.session.delete(item)
    db.session.flush()
    sync_service_total(service)
    ensure_income_entry(service)
    db.session.commit()
    flash("Material removido.", "success")
    return redirect(url_for("service_detail", service_id=service.id))


@app.route("/uploads/<path:filename>")
@login_required
def uploaded_media(filename):
    return send_from_directory(UPLOAD_DIR, os.path.basename(filename))


@app.route("/services/<int:service_id>/photos/add", methods=["POST"])
@login_required
def service_photo_add(service_id):
    service = Service.query.get_or_404(service_id)
    kind = request.form.get("kind", "before")
    if kind not in {"before", "after"}:
        kind = "before"
    files = request.files.getlist("photos")
    saved = 0
    for file_storage in files:
        result = save_uploaded_image(file_storage, f"service_{service.id}_{kind}")
        if not result:
            continue
        filename, original = result
        db.session.add(ServicePhoto(
            service_id=service.id, kind=kind, filename=filename, original_name=original,
            caption=request.form.get("caption", "").strip()
        ))
        saved += 1
    if saved:
        db.session.commit()
        flash(f"{saved} foto(s) adicionada(s).", "success")
    else:
        flash("Escolha uma foto JPG, PNG, WEBP ou HEIC.", "error")
    return redirect(url_for("service_detail", service_id=service.id) + "#fotos")


@app.route("/services/<int:service_id>/photos/<int:photo_id>/delete", methods=["POST"])
@admin_required
def service_photo_delete(service_id, photo_id):
    service = Service.query.get_or_404(service_id)
    photo = ServicePhoto.query.filter_by(id=photo_id, service_id=service.id).first_or_404()
    delete_upload(photo.filename)
    db.session.delete(photo)
    db.session.commit()
    flash("Foto removida.", "success")
    return redirect(url_for("service_detail", service_id=service.id) + "#fotos")


@app.route("/services/<int:service_id>/signature/save", methods=["POST"])
@login_required
def service_signature_save(service_id):
    service = Service.query.get_or_404(service_id)
    data_url = request.form.get("signature_data", "")
    signer_name = request.form.get("signer_name", "").strip() or service.client.name
    if not data_url.startswith("data:image/png;base64,"):
        flash("Faça a assinatura antes de salvar.", "error")
        return redirect(url_for("service_detail", service_id=service.id) + "#assinatura")
    try:
        raw = base64.b64decode(data_url.split(",", 1)[1], validate=True)
    except Exception:
        flash("Não foi possível salvar a assinatura.", "error")
        return redirect(url_for("service_detail", service_id=service.id) + "#assinatura")
    if len(raw) < 100:
        flash("A assinatura parece estar vazia.", "error")
        return redirect(url_for("service_detail", service_id=service.id) + "#assinatura")
    existing = ServiceSignature.query.filter_by(service_id=service.id).first()
    if existing:
        delete_upload(existing.filename)
        signature = existing
    else:
        signature = ServiceSignature(service_id=service.id)
        db.session.add(signature)
    filename = f"service_{service.id}_signature_{uuid.uuid4().hex}.png"
    with open(os.path.join(UPLOAD_DIR, filename), "wb") as f:
        f.write(raw)
    signature.filename = filename
    signature.signer_name = signer_name
    signature.signed_at = datetime.utcnow()
    db.session.commit()
    flash("Assinatura do cliente salva.", "success")
    return redirect(url_for("service_detail", service_id=service.id) + "#assinatura")


@app.route("/services/<int:service_id>/signature/delete", methods=["POST"])
@admin_required
def service_signature_delete(service_id):
    service = Service.query.get_or_404(service_id)
    signature = ServiceSignature.query.filter_by(service_id=service.id).first()
    if signature:
        delete_upload(signature.filename)
        db.session.delete(signature)
        db.session.commit()
        flash("Assinatura removida.", "success")
    return redirect(url_for("service_detail", service_id=service.id) + "#assinatura")


@app.route("/services/<int:service_id>/costs/add", methods=["POST"])
@admin_required
def service_cost_add(service_id):
    service = Service.query.get_or_404(service_id)
    amount = decimal_or_zero(request.form.get("amount"))
    if amount <= 0:
        flash("Informe um custo maior que zero.", "error")
        return redirect(url_for("service_detail", service_id=service.id) + "#lucro")
    category_name = request.form.get("cost_category", "Outro").strip() or "Outro"
    description = request.form.get("description", "").strip() or category_name
    status = request.form.get("status", "paid")
    cost_date = parse_date(request.form.get("cost_date"), date.today())
    entry = FinanceEntry(
        type="expense", service_id=service.id, client_id=service.client_id,
        description=f"Custo serviço #{service.id} - {description}",
        category=f"Custo do serviço / {category_name}", amount=amount, due_date=cost_date,
        status="paid" if status == "paid" else "pending",
        paid_date=cost_date if status == "paid" else None,
        payment_method=request.form.get("payment_method", "").strip(),
        notes=request.form.get("notes", "").strip()
    )
    db.session.add(entry)
    db.session.commit()
    flash("Custo lançado no serviço e no financeiro.", "success")
    return redirect(url_for("service_detail", service_id=service.id) + "#lucro")


@app.route("/services/<int:service_id>/costs/<int:entry_id>/delete", methods=["POST"])
@admin_required
def service_cost_delete(service_id, entry_id):
    service = Service.query.get_or_404(service_id)
    entry = FinanceEntry.query.filter_by(id=entry_id, service_id=service.id, type="expense").first_or_404()
    if EmployeeExpense.query.filter_by(finance_entry_id=entry.id).first():
        flash("Esse custo pertence ao ajudante. Exclua pela área da equipe.", "error")
        return redirect(url_for("service_detail", service_id=service.id) + "#lucro")
    db.session.delete(entry)
    db.session.commit()
    flash("Custo removido do serviço e do financeiro.", "success")
    return redirect(url_for("service_detail", service_id=service.id) + "#lucro")


@app.route("/services/<int:service_id>/print")
@login_required
def service_print(service_id):
    service = Service.query.get_or_404(service_id)
    return render_template("service_print.html", service=service)


def build_service_pdf(service):
    """Gera a OS/nota do serviço em PDF para compartilhamento no WhatsApp."""
    settings = get_settings()
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        rightMargin=15 * mm,
        leftMargin=15 * mm,
        topMargin=15 * mm,
        bottomMargin=15 * mm,
        title=f"OS #{service.id} - {service.client.name if service.client else 'Cliente'}",
        author=settings.business_name or "Guilherme Elétrica e Climatização",
    )

    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name="ServiceTitle", parent=styles["Title"], fontName="Helvetica-Bold", fontSize=18, leading=22, spaceAfter=5, textColor=colors.HexColor("#111827")))
    styles.add(ParagraphStyle(name="ServiceSmall", parent=styles["BodyText"], fontSize=9.5, leading=13, textColor=colors.HexColor("#4B5563")))
    styles.add(ParagraphStyle(name="ServiceRight", parent=styles["BodyText"], fontSize=9.5, leading=13, alignment=TA_RIGHT, textColor=colors.HexColor("#4B5563")))
    styles.add(ParagraphStyle(name="ServiceSection", parent=styles["Heading2"], fontName="Helvetica-Bold", fontSize=11, leading=14, spaceBefore=4, spaceAfter=5, textColor=colors.HexColor("#111827")))
    styles.add(ParagraphStyle(name="ServiceBody", parent=styles["BodyText"], fontSize=10, leading=14, textColor=colors.HexColor("#111827")))

    story = []
    business_meta = []
    if settings.phone:
        business_meta.append(str(settings.phone))
    if settings.city:
        business_meta.append(str(settings.city))
    logo_path = os.path.join(BASE_DIR, "static", "brand-logo-doc.png")
    if not os.path.exists(logo_path):
        logo_path = os.path.join(BASE_DIR, "static", "brand-logo.png")
    if os.path.exists(logo_path):
        logo = RLImage(logo_path, width=72 * mm, height=22 * mm)
        left = [logo, Paragraph(xml_escape(" · ".join(business_meta)), styles["ServiceSmall"]) if business_meta else Paragraph("", styles["ServiceSmall"])]
    else:
        left = [Paragraph(xml_escape(str(settings.business_name or "Guilherme Elétrica e Climatização")), styles["ServiceTitle"])]

    service_date = service.service_date.strftime("%d/%m/%Y") if service.service_date else ""
    status_text = {"scheduled":"Agendado","in_progress":"Em andamento","completed":"Concluído","cancelled":"Cancelado"}.get(service.status, service.status or "")
    right = Paragraph(f"<b>ORDEM DE SERVIÇO #{service.id}</b><br/>{service_date}<br/>{xml_escape(status_text)}", styles["ServiceRight"])
    header = Table([[left, right]], colWidths=[115 * mm, 65 * mm])
    header.setStyle(TableStyle([("VALIGN",(0,0),(-1,-1),"TOP"),("LINEBELOW",(0,0),(-1,-1),1.6,colors.HexColor("#111827")),("BOTTOMPADDING",(0,0),(-1,-1),8)]))
    story.extend([header, Spacer(1, 7 * mm)])

    client = service.client
    client_lines = [f"<b>{xml_escape(str(client.name if client else 'Cliente'))}</b>"]
    if client and client.phone:
        client_lines.append(xml_escape(str(client.phone)))
    address = (service.address or (client.address if client else "") or "").strip()
    if address:
        client_lines.append(xml_escape(address))
    client_box = Table([[Paragraph("<b>Cliente</b><br/>" + "<br/>".join(client_lines), styles["ServiceBody"])]], colWidths=[180 * mm])
    client_box.setStyle(TableStyle([("BOX",(0,0),(-1,-1),0.7,colors.HexColor("#D1D5DB")),("BACKGROUND",(0,0),(-1,-1),colors.HexColor("#F9FAFB")),("LEFTPADDING",(0,0),(-1,-1),10),("RIGHTPADDING",(0,0),(-1,-1),10),("TOPPADDING",(0,0),(-1,-1),9),("BOTTOMPADDING",(0,0),(-1,-1),9)]))
    story.extend([client_box, Spacer(1, 5 * mm)])

    story.append(Paragraph(xml_escape(str(service.title or "Serviço")), styles["ServiceSection"]))
    if service.description:
        story.extend([Paragraph(xml_escape(str(service.description)).replace("\n", "<br/>"), styles["ServiceBody"]), Spacer(1, 4 * mm)])

    if service.service_materials:
        data = [["Material", "Qtd.", "Unitário", "Subtotal"]]
        for item in service.service_materials:
            data.append([Paragraph(xml_escape(str(item.description or "Material")), styles["ServiceBody"]), f"{item.qty} {item.unit}", money(item.unit_price), money(item.subtotal)])
        tbl = Table(data, colWidths=[91 * mm,24 * mm,31 * mm,34 * mm], repeatRows=1)
        tbl.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#111827")),("TEXTCOLOR",(0,0),(-1,0),colors.white),("FONTNAME",(0,0),(-1,0),"Helvetica-Bold"),("FONTSIZE",(0,0),(-1,-1),9),("VALIGN",(0,0),(-1,-1),"TOP"),("ALIGN",(1,1),(-1,-1),"RIGHT"),("ALIGN",(1,0),(-1,0),"RIGHT"),("GRID",(0,0),(-1,-1),0.45,colors.HexColor("#D1D5DB")),("ROWBACKGROUNDS",(0,1),(-1,-1),[colors.white,colors.HexColor("#F9FAFB")]),("TOPPADDING",(0,0),(-1,-1),7),("BOTTOMPADDING",(0,0),(-1,-1),7)]))
        story.extend([tbl, Spacer(1, 5 * mm)])

    totals = [
        ["Mão de obra", money(service.labor_value)],
        ["Materiais", money(service.material_value)],
        ["Desconto", f"- {money(service.discount)}"],
        [Paragraph("<b>TOTAL</b>", styles["ServiceBody"]), Paragraph(f"<b>{money(service.total_value)}</b>", styles["ServiceRight"])],
        ["Recebido", money(service.amount_paid)],
    ]
    total_table = Table(totals, colWidths=[55 * mm, 40 * mm], hAlign="RIGHT")
    total_table.setStyle(TableStyle([("ALIGN",(1,0),(1,-1),"RIGHT"),("FONTNAME",(0,3),(-1,3),"Helvetica-Bold"),("LINEABOVE",(0,3),(-1,3),1,colors.HexColor("#111827")),("TOPPADDING",(0,0),(-1,-1),5),("BOTTOMPADDING",(0,0),(-1,-1),5)]))
    story.append(total_table)

    if service.notes:
        story.extend([Spacer(1, 6 * mm), Paragraph("Observações", styles["ServiceSection"]), Paragraph(xml_escape(str(service.notes)).replace("\n", "<br/>"), styles["ServiceBody"])])
    if settings.footer_text:
        story.extend([Spacer(1, 10 * mm), Paragraph(xml_escape(str(settings.footer_text)), styles["ServiceSmall"])])

    doc.build(story)
    buffer.seek(0)
    return buffer


@app.route("/services/<int:service_id>/pdf")
@login_required
def service_pdf(service_id):
    service = Service.query.get_or_404(service_id)
    pdf = build_service_pdf(service)
    customer = secure_filename(service.client.name if service.client else "cliente") or "cliente"
    filename = f"ordem-servico-{service.id}-{customer}.pdf"
    return send_file(pdf, mimetype="application/pdf", as_attachment=True, download_name=filename, max_age=0)


# API timer used by live clock
@app.route("/api/services/<int:service_id>/timer")
@login_required
def api_service_timer(service_id):
    service = Service.query.get_or_404(service_id)
    return jsonify({
        "seconds": service.elapsed_seconds(),
        "running": service.timer_running,
        "hourly_value": float(service.hourly_calculated_value()),
    })


# -------------------- Quotes --------------------
def parse_quote_items():
    descriptions = request.form.getlist("item_description[]")
    categories = request.form.getlist("item_category[]")
    qtys = request.form.getlist("item_qty[]")
    units = request.form.getlist("item_unit[]")
    prices = request.form.getlist("item_price[]")

    # Não dependa apenas do campo descrição para detectar uma linha preenchida.
    # No celular é comum o usuário informar só o valor, usando o título do
    # orçamento como descrição geral. Antes, uma linha assim era descartada e
    # o orçamento acabava salvo como R$ 0,00.
    row_count = max(len(descriptions), len(categories), len(qtys), len(units), len(prices))
    items = []
    for i in range(row_count):
        raw_desc = descriptions[i] if i < len(descriptions) else ""
        category = categories[i] if i < len(categories) else "service"
        raw_qty = qtys[i] if i < len(qtys) else "1"
        raw_unit = units[i] if i < len(units) else "un"
        raw_price = prices[i] if i < len(prices) else ""

        desc = (raw_desc or "").strip()
        qty = decimal_or_zero(raw_qty)
        price = decimal_or_zero(raw_price)

        # Linha completamente vazia: ignora. Se houver preço/quantidade, mantém.
        has_meaningful_value = bool(desc or (str(raw_price or "").strip()) or (str(raw_qty or "").strip() not in {"", "1", "1.0", "1,0"}))
        if not has_meaningful_value:
            continue

        if not desc:
            desc = "Material" if category == "material" else "Serviço"

        items.append({
            "description": desc,
            "category": category,
            "qty": qty if qty > 0 else Decimal("1"),
            "unit": (raw_unit or "un").strip() or "un",
            "unit_price": price,
        })
    return items


def sync_quote_totals(quote):
    labor = Decimal("0")
    material = Decimal("0")
    for item in quote.items:
        if item.category == "material":
            material += item.subtotal
        else:
            labor += item.subtotal
    quote.labor_value = labor
    quote.material_value = material
    quote.total_value = max(Decimal("0"), labor + material - Decimal(quote.discount or 0))


@app.route("/quotes")
@login_required
def quotes():
    q = request.args.get("q", "").strip()
    status = request.args.get("status", "")
    query = Quote.query.join(Client)
    if q:
        like = f"%{q}%"
        query = query.filter(or_(
            Quote.title.ilike(like),
            Client.name.ilike(like),
            Quote.guest_name.ilike(like),
            Quote.guest_phone.ilike(like),
        ))
    if status:
        query = query.filter(Quote.status == status)
    items = query.order_by(Quote.quote_date.desc(), Quote.id.desc()).all()
    return render_template("quotes.html", quotes=items, q=q, status=status)


def quote_customer_from_form(existing_quote=None):
    mode = request.form.get("customer_mode", "registered")
    client_id = request.form.get("client_id", type=int)
    guest_name = request.form.get("guest_name", "").strip()
    guest_phone = request.form.get("guest_phone", "").strip()
    guest_address = request.form.get("guest_address", "").strip()
    guest_city = request.form.get("guest_city", "").strip()

    if mode == "guest" or not client_id:
        if not guest_name:
            return None, {"error": "Informe o nome do cliente do orçamento."}
        walkin = get_quote_walkin_client()
        return walkin.id, {
            "guest_name": guest_name,
            "guest_phone": guest_phone,
            "guest_address": guest_address,
            "guest_city": guest_city,
        }

    client = db.session.get(Client, client_id)
    if not client or client.name == SYSTEM_QUOTE_CLIENT_NAME:
        return None, {"error": "Selecione um cliente cadastrado ou use Cliente não cadastrado."}
    return client.id, {
        "guest_name": "",
        "guest_phone": "",
        "guest_address": "",
        "guest_city": "",
    }


@app.route("/quotes/new", methods=["GET", "POST"])
@login_required
def quote_new():
    clients_list = Client.query.filter(Client.name != SYSTEM_QUOTE_CLIENT_NAME).order_by(Client.name).all()
    selected_client = request.args.get("client_id", type=int)
    selected_client_obj = db.session.get(Client, selected_client) if selected_client else None
    if selected_client_obj and selected_client_obj.name == SYSTEM_QUOTE_CLIENT_NAME:
        selected_client_obj = None
        selected_client = None
    if request.method == "POST":
        client_id, customer_data = quote_customer_from_form()
        if not client_id:
            flash(customer_data["error"], "error")
            draft = Quote(
                client_id=get_quote_walkin_client().id,
                guest_name=request.form.get("guest_name", "").strip(),
                guest_phone=request.form.get("guest_phone", "").strip(),
                guest_address=request.form.get("guest_address", "").strip(),
                guest_city=request.form.get("guest_city", "").strip(),
                title=request.form.get("title", "").strip(),
                quote_date=parse_date(request.form.get("quote_date"), date.today()),
                valid_until=parse_date(request.form.get("valid_until")),
                status=request.form.get("status", "draft"),
                description=request.form.get("description", "").strip(),
                discount=decimal_or_zero(request.form.get("discount")),
                notes=request.form.get("notes", "").strip(),
            )
            return render_template(
                "quote_form.html", quote=draft, clients=clients_list,
                selected_client=request.form.get("client_id", type=int),
                customer_mode=request.form.get("customer_mode", "guest"),
            )
        quote = Quote(
            client_id=client_id,
            **customer_data,
            title=request.form.get("title", "").strip(),
            quote_date=parse_date(request.form.get("quote_date"), date.today()),
            valid_until=parse_date(request.form.get("valid_until")),
            status=request.form.get("status", "draft"),
            description=request.form.get("description", "").strip(),
            discount=decimal_or_zero(request.form.get("discount")),
            notes=request.form.get("notes", "").strip(),
        )
        if not quote.title:
            flash("Informe o título do orçamento.", "error")
            return render_template(
                "quote_form.html", quote=quote, clients=clients_list,
                selected_client=request.form.get("client_id", type=int),
                customer_mode=request.form.get("customer_mode", "registered"),
            )
        db.session.add(quote)
        db.session.flush()
        for item in parse_quote_items():
            db.session.add(QuoteItem(quote_id=quote.id, **item))
        db.session.flush()
        sync_quote_totals(quote)
        db.session.commit()
        flash("Orçamento criado.", "success")
        return redirect(url_for("quote_detail", quote_id=quote.id))
    return render_template(
        "quote_form.html", quote=None, clients=clients_list,
        selected_client=selected_client, selected_client_obj=selected_client_obj,
        customer_mode="registered" if selected_client else "guest",
    )


@app.route("/quotes/<int:quote_id>")
@login_required
def quote_detail(quote_id):
    quote = Quote.query.get_or_404(quote_id)
    employees = Employee.query.filter_by(active=True).order_by(Employee.name).all()
    return render_template("quote_detail.html", quote=quote, employees=employees)


@app.route("/quotes/<int:quote_id>/edit", methods=["GET", "POST"])
@login_required
def quote_edit(quote_id):
    quote = Quote.query.get_or_404(quote_id)
    clients_list = Client.query.filter(Client.name != SYSTEM_QUOTE_CLIENT_NAME).order_by(Client.name).all()
    if request.method == "POST":
        client_id, customer_data = quote_customer_from_form(quote)
        if not client_id:
            flash(customer_data["error"], "error")
            return render_template(
                "quote_form.html", quote=quote, clients=clients_list,
                selected_client=request.form.get("client_id", type=int),
                customer_mode=request.form.get("customer_mode", "guest"),
            )
        quote.client_id = client_id
        quote.guest_name = customer_data["guest_name"]
        quote.guest_phone = customer_data["guest_phone"]
        quote.guest_address = customer_data["guest_address"]
        quote.guest_city = customer_data["guest_city"]
        quote.title = request.form.get("title", "").strip()
        quote.quote_date = parse_date(request.form.get("quote_date"), quote.quote_date)
        quote.valid_until = parse_date(request.form.get("valid_until"))
        quote.status = request.form.get("status", quote.status)
        quote.description = request.form.get("description", "").strip()
        quote.discount = decimal_or_zero(request.form.get("discount"))
        quote.notes = request.form.get("notes", "").strip()
        QuoteItem.query.filter_by(quote_id=quote.id).delete()
        for item in parse_quote_items():
            db.session.add(QuoteItem(quote_id=quote.id, **item))
        db.session.flush()
        sync_quote_totals(quote)
        db.session.commit()
        flash("Orçamento atualizado.", "success")
        return redirect(url_for("quote_detail", quote_id=quote.id))
    return render_template(
        "quote_form.html", quote=quote, clients=clients_list,
        selected_client=(None if quote.is_guest else quote.client_id),
        customer_mode=("guest" if quote.is_guest else "registered"),
    )


@app.route("/quotes/<int:quote_id>/status", methods=["POST"])
@login_required
def quote_status(quote_id):
    quote = Quote.query.get_or_404(quote_id)
    status = request.form.get("status")
    if status not in {"draft", "sent", "approved", "rejected"}:
        abort(400)
    quote.status = status
    db.session.commit()
    flash("Status do orçamento atualizado.", "success")
    return redirect(request.referrer or url_for("quote_detail", quote_id=quote.id))


@app.route("/quotes/<int:quote_id>/convert", methods=["POST"])
@login_required
def quote_convert(quote_id):
    quote = Quote.query.get_or_404(quote_id)
    if quote.converted_service_id:
        return redirect(url_for("service_detail", service_id=quote.converted_service_id))

    client = quote.client
    if quote.is_guest:
        client = Client(
            name=quote.guest_name,
            phone=quote.guest_phone,
            address=quote.guest_address,
            city=quote.guest_city,
            notes=f"Cadastrado automaticamente ao aprovar o orçamento #{quote.id}.",
        )
        db.session.add(client)
        db.session.flush()
        quote.client_id = client.id

    raw_service_date = (request.form.get("service_date") or request.form.get("service_date_iso") or "").strip()
    service_date = parse_date(raw_service_date)
    if not service_date:
        flash("Escolha a data do serviço antes de aprovar o orçamento. O serviço não foi criado.", "error")
        return redirect(url_for("quote_detail", quote_id=quote.id))

    service = Service(
        client_id=client.id,
        title=quote.title,
        service_date=service_date,
        all_day=True,
        description=quote.description,
        address=quote.customer_address or client.address,
        status="scheduled",
        charge_type="fixed",
        labor_value=quote.labor_value,
        material_value=quote.material_value,
        discount=quote.discount,
        total_value=quote.total_value,
        notes=(quote.notes or "") + f"\nConvertido do orçamento #{quote.id}.",
    )
    db.session.add(service)
    db.session.flush()
    quote.status = "approved"
    quote.converted_service_id = service.id
    ensure_income_entry(service)

    employee_id = request.form.get("employee_id", type=int)
    employee = db.session.get(Employee, employee_id) if employee_id else None
    assignment = None
    if employee and employee.active:
        assignment = ServiceAssignment(
            service_id=service.id, employee_id=employee.id,
            helper_value=decimal_or_zero(request.form.get("helper_value")),
            helper_payment_status="pending",
        )
        db.session.add(assignment)

    db.session.commit()

    if assignment:
        title = "⚡ Novo serviço aprovado"
        message = f"{service.title} · {service.client.name} · {service.service_date.strftime('%d/%m/%Y')} · Seu valor: {money(assignment.helper_value)}"
        try:
            notice = EmployeeNotification(
                employee_id=employee.id, service_id=service.id, kind="assignment", title=title,
                message=message, notification_date=service.service_date,
                dedupe_key=f"quote:{quote.id}:service:{service.id}:employee:{employee.id}",
            )
            db.session.add(notice)
            db.session.commit()
        except Exception as exc:
            db.session.rollback()
            app.logger.warning("Serviço criado, mas aviso ao ajudante falhou: %s", exc)
        try:
            send_push_async(employee.id, title, message, url=f"/me/services/{service.id}")
        except Exception as exc:
            app.logger.warning("Serviço criado, mas disparo do push ao ajudante falhou: %s", exc)

    base_msg = "Orçamento aprovado e transformado em serviço. O cliente foi cadastrado automaticamente." if quote.is_guest else "Orçamento aprovado e transformado em serviço."
    base_msg += f" Data do serviço: {service.service_date.strftime('%d/%m/%Y')}."
    if assignment:
        base_msg += f" Serviço enviado para {employee.name}."
    flash(base_msg, "success")
    return redirect(url_for("service_detail", service_id=service.id))


@app.route("/quotes/<int:quote_id>/delete", methods=["POST"])
@admin_required
def quote_delete(quote_id):
    quote = Quote.query.get_or_404(quote_id)
    db.session.delete(quote)
    db.session.commit()
    flash("Orçamento excluído.", "success")
    return redirect(url_for("quotes"))


@app.route("/quotes/<int:quote_id>/print")
@login_required
def quote_print(quote_id):
    quote = Quote.query.get_or_404(quote_id)
    return render_template("quote_print.html", quote=quote)


def build_quote_pdf(quote):
    """Gera o PDF do orçamento em memória, pronto para download/compartilhamento."""
    settings = get_settings()
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        rightMargin=15 * mm,
        leftMargin=15 * mm,
        topMargin=15 * mm,
        bottomMargin=15 * mm,
        title=f"Orçamento #{quote.id} - {quote.customer_name}",
        author=settings.business_name or "Guilherme Elétrica e Climatização",
    )

    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(
        name="QuoteTitle", parent=styles["Title"], fontName="Helvetica-Bold",
        fontSize=19, leading=23, spaceAfter=5, textColor=colors.HexColor("#111827")
    ))
    styles.add(ParagraphStyle(
        name="QuoteSmall", parent=styles["BodyText"], fontSize=9.5, leading=13,
        textColor=colors.HexColor("#4B5563")
    ))
    styles.add(ParagraphStyle(
        name="QuoteRight", parent=styles["BodyText"], fontSize=9.5, leading=13,
        alignment=TA_RIGHT, textColor=colors.HexColor("#4B5563")
    ))
    styles.add(ParagraphStyle(
        name="QuoteSection", parent=styles["Heading2"], fontName="Helvetica-Bold",
        fontSize=11, leading=14, spaceBefore=4, spaceAfter=5, textColor=colors.HexColor("#111827")
    ))
    styles.add(ParagraphStyle(
        name="QuoteBody", parent=styles["BodyText"], fontSize=10, leading=14,
        textColor=colors.HexColor("#111827")
    ))

    story = []
    business_meta = []
    if settings.phone:
        business_meta.append(str(settings.phone))
    if settings.city:
        business_meta.append(str(settings.city))
    logo_path = os.path.join(BASE_DIR, "static", "brand-logo.png")
    if os.path.exists(logo_path):
        logo = RLImage(logo_path, width=70 * mm, height=22.9 * mm)
        left = [
            logo,
            Paragraph(xml_escape(" · ".join(business_meta)), styles["QuoteSmall"]) if business_meta else Paragraph("", styles["QuoteSmall"]),
        ]
    else:
        left = [
            Paragraph(xml_escape(str(settings.business_name or "Guilherme Elétrica e Climatização")), styles["QuoteTitle"]),
            Paragraph(xml_escape(" · ".join(business_meta)), styles["QuoteSmall"]) if business_meta else Paragraph("", styles["QuoteSmall"]),
        ]
    validity = f"<br/>Válido até {quote.valid_until.strftime('%d/%m/%Y')}" if quote.valid_until else ""
    right = Paragraph(
        f"<b>ORÇAMENTO #{quote.id}</b><br/>{quote.quote_date.strftime('%d/%m/%Y') if quote.quote_date else ''}{validity}",
        styles["QuoteRight"],
    )
    header = Table([[left, right]], colWidths=[115 * mm, 65 * mm])
    header.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LINEBELOW", (0, 0), (-1, -1), 1.6, colors.HexColor("#111827")),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
    ]))
    story.extend([header, Spacer(1, 7 * mm)])

    client_lines = [f"<b>{xml_escape(str(quote.customer_name or 'Cliente'))}</b>"]
    if quote.customer_phone:
        client_lines.append(xml_escape(str(quote.customer_phone)))
    if quote.customer_address:
        client_lines.append(xml_escape(str(quote.customer_address)))
    if quote.customer_city:
        client_lines.append(xml_escape(str(quote.customer_city)))
    client_box = Table([[Paragraph("<b>Cliente</b><br/>" + "<br/>".join(client_lines), styles["QuoteBody"])]], colWidths=[180 * mm])
    client_box.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.7, colors.HexColor("#D1D5DB")),
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F9FAFB")),
        ("LEFTPADDING", (0, 0), (-1, -1), 10),
        ("RIGHTPADDING", (0, 0), (-1, -1), 10),
        ("TOPPADDING", (0, 0), (-1, -1), 9),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 9),
    ]))
    story.extend([client_box, Spacer(1, 5 * mm)])

    story.append(Paragraph(xml_escape(str(quote.title or "Orçamento")), styles["QuoteSection"]))
    if quote.description:
        story.extend([Paragraph(xml_escape(str(quote.description)).replace('\n', '<br/>'), styles["QuoteBody"]), Spacer(1, 4 * mm)])

    data = [["Descrição", "Qtd.", "Unitário", "Subtotal"]]
    for item in quote.items:
        data.append([
            Paragraph(xml_escape(str(item.description or "Item")), styles["QuoteBody"]),
            f"{item.qty} {item.unit}",
            money(item.unit_price),
            money(item.subtotal),
        ])
    if len(data) == 1:
        data.append(["Serviço", "1 un", money(quote.total_value), money(quote.total_value)])

    items_table = Table(data, colWidths=[91 * mm, 24 * mm, 31 * mm, 34 * mm], repeatRows=1)
    items_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#111827")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
        ("ALIGN", (1, 0), (-1, 0), "RIGHT"),
        ("GRID", (0, 0), (-1, -1), 0.45, colors.HexColor("#D1D5DB")),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F9FAFB")]),
        ("TOPPADDING", (0, 0), (-1, -1), 7),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
    ]))
    story.extend([items_table, Spacer(1, 5 * mm)])

    totals = [
        ["Serviços", money(quote.labor_value)],
        ["Materiais", money(quote.material_value)],
        ["Desconto", f"- {money(quote.discount)}"],
        [Paragraph("<b>TOTAL</b>", styles["QuoteBody"]), Paragraph(f"<b>{money(quote.total_value)}</b>", styles["QuoteRight"])],
    ]
    total_table = Table(totals, colWidths=[55 * mm, 40 * mm], hAlign="RIGHT")
    total_table.setStyle(TableStyle([
        ("ALIGN", (1, 0), (1, -1), "RIGHT"),
        ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
        ("LINEABOVE", (0, -1), (-1, -1), 1, colors.HexColor("#111827")),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    story.append(total_table)

    extras = []
    if quote.notes:
        extras.append(KeepTogether([Spacer(1, 6 * mm), Paragraph("Condições / observações", styles["QuoteSection"]), Paragraph(xml_escape(str(quote.notes)).replace('\n', '<br/>'), styles["QuoteBody"])]))
    if settings.pix_key:
        extras.append(KeepTogether([Spacer(1, 5 * mm), Paragraph("Pagamento", styles["QuoteSection"]), Paragraph(f"<b>Pix:</b> {xml_escape(str(settings.pix_key))}", styles["QuoteBody"])]))
    story.extend(extras)
    if settings.footer_text:
        story.extend([Spacer(1, 10 * mm), Paragraph(xml_escape(str(settings.footer_text)), styles["QuoteSmall"])])

    doc.build(story)
    buffer.seek(0)
    return buffer


@app.route("/quotes/<int:quote_id>/pdf")
@login_required
def quote_pdf(quote_id):
    quote = Quote.query.get_or_404(quote_id)
    pdf = build_quote_pdf(quote)
    customer = secure_filename(quote.customer_name or "cliente") or "cliente"
    filename = f"orcamento-{quote.id}-{customer}.pdf"
    return send_file(pdf, mimetype="application/pdf", as_attachment=True, download_name=filename, max_age=0)



MONTH_NAMES_PT = [
    "Janeiro", "Fevereiro", "Março", "Abril", "Maio", "Junho",
    "Julho", "Agosto", "Setembro", "Outubro", "Novembro", "Dezembro",
]


def parse_month_value(value):
    """Retorna (month_start, next_month, YYYY-MM, label) com fallback para o mês atual."""
    today = local_today()
    try:
        year, month = (value or "").split("-", 1)
        year = int(year)
        month = int(month)
        if month < 1 or month > 12:
            raise ValueError
        month_start = date(year, month, 1)
    except (ValueError, TypeError, AttributeError):
        month_start = today.replace(day=1)
    next_month = (month_start.replace(day=28) + timedelta(days=4)).replace(day=1)
    month_value = month_start.strftime("%Y-%m")
    month_label = f"{MONTH_NAMES_PT[month_start.month - 1]}/{month_start.year}"
    return month_start, next_month, month_value, month_label


def get_finance_month_summary(month_value=None):
    """Fechamento mensal por competência, usando o cadastro real como fonte.

    - Faturamento/recebimento vêm dos Serviços do mês (service_date).
    - Gastos vêm das despesas lançadas para o mês (due_date).
    - FinanceEntry deixa de ser a única fonte do faturamento, evitando sumiços
      quando uma sincronização antiga falhou.
    """
    month_start, next_month, month_value, month_label = parse_month_value(month_value)
    today = local_today()
    month_end = next_month - timedelta(days=1)
    is_current_month = month_start.year == today.year and month_start.month == today.month
    is_future_month = month_start > today.replace(day=1)

    services = Service.query.filter(
        Service.service_date >= month_start,
        Service.service_date < next_month,
        Service.status != "cancelled",
    ).order_by(Service.service_date.asc(), Service.id.asc()).all()

    service_rows = []
    billed = Decimal("0")
    received = Decimal("0")
    receivable = Decimal("0")
    for service in services:
        total = max(Decimal("0"), Decimal(service.total_value or 0))
        paid = min(total, max(Decimal("0"), Decimal(service.amount_paid or 0)))
        remaining = max(Decimal("0"), total - paid)
        service_rows.append({
            "service": service,
            "total": total,
            "received": paid,
            "receivable": remaining,
        })
        billed += total
        received += paid
        receivable += remaining

    # Custos são contabilizados pelo mês em que foram lançados/gerados. Inclui
    # pagos e pendentes para que o lucro do serviço não esconda uma conta a pagar.
    all_expense_entries = FinanceEntry.query.filter(
        FinanceEntry.type == "expense",
        FinanceEntry.due_date >= month_start,
        FinanceEntry.due_date < next_month,
    ).order_by(FinanceEntry.due_date.asc(), FinanceEntry.id.asc()).all()
    expense_entries = [x for x in all_expense_entries if x.status == "paid"]
    pending_expense_entries = [x for x in all_expense_entries if x.status == "pending"]

    expenses_paid = sum((Decimal(x.amount or 0) for x in expense_entries), Decimal("0"))
    payable = sum((Decimal(x.amount or 0) for x in pending_expense_entries), Decimal("0"))
    expenses = expenses_paid + payable
    profit = billed - expenses
    cash_balance = received - expenses_paid
    forecast_balance = received + receivable - expenses

    # Mantém as entradas avulsas visíveis para conferência, sem misturá-las ao
    # faturamento dos serviços. Assim o fechamento dos serviços sempre bate com
    # o que foi cadastrado no mês.
    manual_income_entries = FinanceEntry.query.filter(
        FinanceEntry.type == "income",
        FinanceEntry.service_id.is_(None),
        FinanceEntry.status == "paid",
        FinanceEntry.due_date >= month_start,
        FinanceEntry.due_date < next_month,
    ).order_by(FinanceEntry.due_date.asc(), FinanceEntry.id.asc()).all()
    manual_income = sum((Decimal(x.amount or 0) for x in manual_income_entries), Decimal("0"))

    def grouped_categories(entries, default_label):
        grouped = {}
        labels = {}
        for entry in entries:
            label = unicodedata.normalize("NFKC", " ".join((entry.category or default_label).split())).strip() or default_label
            key = label.casefold()
            labels.setdefault(key, label)
            grouped[key] = grouped.get(key, Decimal("0")) + Decimal(entry.amount or 0)
        return sorted(((labels[key], amount) for key, amount in grouped.items()), key=lambda item: item[1], reverse=True)

    expense_categories = grouped_categories(all_expense_entries, "Outros")

    return {
        "month_start": month_start,
        "next_month": next_month,
        "month_value": month_value,
        "month_label": month_label,
        "month_end": month_end,
        "today": today,
        "is_current_month": is_current_month,
        "is_future_month": is_future_month,
        "services": services,
        "service_rows": service_rows,
        "billed": billed,
        "received": received,
        "receivable": receivable,
        "expenses": expenses,
        "expenses_paid": expenses_paid,
        "payable": payable,
        "profit": profit,
        "balance": cash_balance,
        "forecast_balance": forecast_balance,
        "expense_entries": expense_entries,
        "all_expense_entries": all_expense_entries,
        "pending_expense_entries": pending_expense_entries,
        "manual_income_entries": manual_income_entries,
        "manual_income": manual_income,
        "expense_categories": expense_categories,
    }

def build_finance_month_pdf(summary):
    settings = get_settings()
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=A4, rightMargin=12 * mm, leftMargin=12 * mm,
        topMargin=12 * mm, bottomMargin=12 * mm,
        title=f"Resumo financeiro - {summary['month_label']}",
        author=settings.business_name or "Guilherme Elétrica e Climatização",
    )
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name="FinTitle", parent=styles["Title"], fontName="Helvetica-Bold", fontSize=18, leading=22, textColor=colors.HexColor("#0F172A")))
    styles.add(ParagraphStyle(name="FinSection", parent=styles["Heading2"], fontName="Helvetica-Bold", fontSize=11, leading=14, spaceBefore=6, spaceAfter=6, textColor=colors.HexColor("#0F172A")))
    styles.add(ParagraphStyle(name="FinBody", parent=styles["BodyText"], fontSize=8.5, leading=11, textColor=colors.HexColor("#1F2937")))
    styles.add(ParagraphStyle(name="FinSmall", parent=styles["BodyText"], fontSize=8, leading=10, textColor=colors.HexColor("#64748B")))
    styles.add(ParagraphStyle(name="FinRight", parent=styles["BodyText"], fontSize=9, leading=12, alignment=TA_RIGHT, textColor=colors.HexColor("#475569")))

    story = []
    logo_path = os.path.join(BASE_DIR, "static", "brand-logo-doc.png")
    if not os.path.exists(logo_path):
        logo_path = os.path.join(BASE_DIR, "static", "brand-logo.png")
    left = []
    if os.path.exists(logo_path):
        left.append(RLImage(logo_path, width=68 * mm, height=22 * mm))
    else:
        left.append(Paragraph(xml_escape(settings.business_name or "Guilherme Elétrica e Climatização"), styles["FinTitle"]))
    right = Paragraph(f"<b>FECHAMENTO FINANCEIRO</b><br/>{xml_escape(summary['month_label'])}", styles["FinRight"])
    header = Table([[left, right]], colWidths=[122 * mm, 62 * mm])
    header.setStyle(TableStyle([("VALIGN", (0,0), (-1,-1), "TOP"), ("LINEBELOW", (0,0), (-1,-1), 1.5, colors.HexColor("#0F172A")), ("BOTTOMPADDING", (0,0), (-1,-1), 8)]))
    story.extend([header, Spacer(1, 5 * mm)])

    main_metrics = [
        ["Faturado", "Gastos do mês", "Lucro do mês"],
        [money(summary["billed"]), money(summary["expenses"]), money(summary["profit"])],
    ]
    t = Table(main_metrics, colWidths=[61.3 * mm] * 3)
    t.setStyle(TableStyle([
        ("BACKGROUND", (0,0), (-1,0), colors.HexColor("#0F172A")), ("TEXTCOLOR", (0,0), (-1,0), colors.white),
        ("FONTNAME", (0,0), (-1,-1), "Helvetica-Bold"), ("FONTSIZE", (0,0), (-1,0), 8.5), ("FONTSIZE", (0,1), (-1,1), 13),
        ("ALIGN", (0,0), (-1,-1), "CENTER"), ("GRID", (0,0), (-1,-1), .5, colors.HexColor("#CBD5E1")),
        ("BACKGROUND", (0,1), (0,1), colors.HexColor("#EFF6FF")), ("BACKGROUND", (1,1), (1,1), colors.HexColor("#FFF1F2")),
        ("BACKGROUND", (2,1), (2,1), colors.HexColor("#ECFDF5")), ("TOPPADDING", (0,0), (-1,-1), 7), ("BOTTOMPADDING", (0,0), (-1,-1), 7),
    ]))
    story.extend([t, Spacer(1, 3 * mm)])

    cash_metrics = [
        ["Recebido", "A receber", "A pagar"],
        [money(summary["received"]), money(summary["receivable"]), money(summary["payable"])],
    ]
    t2 = Table(cash_metrics, colWidths=[61.3 * mm] * 3)
    t2.setStyle(TableStyle([
        ("BACKGROUND", (0,0), (-1,0), colors.HexColor("#334155")), ("TEXTCOLOR", (0,0), (-1,0), colors.white),
        ("FONTNAME", (0,0), (-1,-1), "Helvetica-Bold"), ("FONTSIZE", (0,0), (-1,0), 8), ("FONTSIZE", (0,1), (-1,1), 11),
        ("ALIGN", (0,0), (-1,-1), "CENTER"), ("GRID", (0,0), (-1,-1), .5, colors.HexColor("#CBD5E1")),
        ("TOPPADDING", (0,0), (-1,-1), 6), ("BOTTOMPADDING", (0,0), (-1,-1), 6),
    ]))
    story.extend([t2, Spacer(1, 6 * mm)])

    story.append(Paragraph("Serviços do mês", styles["FinSection"]))
    service_data = [["Data", "Cliente / serviço", "Total", "Recebido", "A receber"]]
    for row in summary["service_rows"]:
        service = row["service"]
        service_data.append([
            service.service_date.strftime("%d/%m/%Y"),
            Paragraph(xml_escape(f"{service.client.name} · #{service.id} {service.title}"), styles["FinBody"]),
            money(row["total"]), money(row["received"]), money(row["receivable"]),
        ])
    if len(service_data) == 1:
        service_data.append(["-", "Nenhum serviço no mês", "R$ 0,00", "R$ 0,00", "R$ 0,00"])
    st = Table(service_data, colWidths=[24*mm, 76*mm, 28*mm, 28*mm, 28*mm], repeatRows=1)
    st.setStyle(TableStyle([
        ("BACKGROUND", (0,0), (-1,0), colors.HexColor("#0F172A")), ("TEXTCOLOR", (0,0), (-1,0), colors.white),
        ("FONTNAME", (0,0), (-1,0), "Helvetica-Bold"), ("FONTSIZE", (0,0), (-1,-1), 8), ("VALIGN", (0,0), (-1,-1), "TOP"),
        ("ALIGN", (2,0), (-1,-1), "RIGHT"), ("GRID", (0,0), (-1,-1), .35, colors.HexColor("#CBD5E1")),
        ("ROWBACKGROUNDS", (0,1), (-1,-1), [colors.white, colors.HexColor("#F8FAFC")]), ("TOPPADDING", (0,0), (-1,-1), 5), ("BOTTOMPADDING", (0,0), (-1,-1), 5),
    ]))
    story.extend([st, Spacer(1, 6 * mm)])

    story.append(Paragraph("Gastos do mês", styles["FinSection"]))
    expense_data = [["Data", "Descrição", "Status", "Categoria", "Valor"]]
    for entry in summary["all_expense_entries"]:
        expense_data.append([
            entry.due_date.strftime("%d/%m/%Y"),
            Paragraph(xml_escape(entry.description or "Gasto"), styles["FinBody"]),
            "Pago" if entry.status == "paid" else "A pagar",
            Paragraph(xml_escape((entry.category or "Outros").strip() or "Outros"), styles["FinBody"]),
            money(entry.amount),
        ])
    if len(expense_data) == 1:
        expense_data.append(["-", "Nenhum gasto no mês", "-", "-", "R$ 0,00"])
    et = Table(expense_data, colWidths=[24*mm, 76*mm, 25*mm, 35*mm, 24*mm], repeatRows=1)
    et.setStyle(TableStyle([
        ("BACKGROUND", (0,0), (-1,0), colors.HexColor("#0F172A")), ("TEXTCOLOR", (0,0), (-1,0), colors.white),
        ("FONTNAME", (0,0), (-1,0), "Helvetica-Bold"), ("FONTSIZE", (0,0), (-1,-1), 8), ("VALIGN", (0,0), (-1,-1), "TOP"),
        ("ALIGN", (-1,0), (-1,-1), "RIGHT"), ("GRID", (0,0), (-1,-1), .35, colors.HexColor("#CBD5E1")),
        ("ROWBACKGROUNDS", (0,1), (-1,-1), [colors.white, colors.HexColor("#F8FAFC")]), ("TOPPADDING", (0,0), (-1,-1), 5), ("BOTTOMPADDING", (0,0), (-1,-1), 5),
    ]))
    story.extend([et, Spacer(1, 5 * mm)])

    formula = f"Faturado {money(summary['billed'])} − Gastos {money(summary['expenses'])} = Lucro {money(summary['profit'])}"
    story.append(Paragraph(f"<b>Conferência:</b> {xml_escape(formula)}", styles["FinBody"]))
    story.append(Spacer(1, 2 * mm))
    story.append(Paragraph(xml_escape(settings.footer_text or "Serviço elétrico com organização e segurança."), styles["FinSmall"]))

    doc.build(story)
    buffer.seek(0)
    return buffer


@app.route("/finance")
@login_required
def finance():
    type_filter = request.args.get("type", "")
    status_filter = request.args.get("status", "")
    focus = request.args.get("focus", "").strip().lower()
    if focus not in {"billed", "received", "expenses", "balance", "receivable", "payable", "profit"}:
        focus = ""

    today = local_today()
    default_start = today.replace(day=1)
    default_end = ((default_start.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1))
    start = parse_date(request.args.get("start"), default_start)
    end = parse_date(request.args.get("end"), default_end)
    query = FinanceEntry.query.filter(FinanceEntry.due_date >= start, FinanceEntry.due_date <= end)
    if type_filter:
        query = query.filter_by(type=type_filter)
    if status_filter:
        query = query.filter_by(status=status_filter)
    entries = query.order_by(FinanceEntry.due_date.desc(), FinanceEntry.id.desc()).all()

    summary = get_finance_month_summary(request.args.get("month"))
    focus_entries = []
    focus_service_rows = []
    focus_total = Decimal("0")
    focus_team_expenses = {}

    if focus == "billed":
        focus_service_rows = [{"service": r["service"], "amount": r["total"], "kind": "Faturado"} for r in summary["service_rows"] if r["total"] > 0]
        focus_total = summary["billed"]
    elif focus == "received":
        focus_service_rows = [{"service": r["service"], "amount": r["received"], "kind": "Recebido"} for r in summary["service_rows"] if r["received"] > 0]
        focus_total = summary["received"]
    elif focus == "receivable":
        focus_service_rows = [{"service": r["service"], "amount": r["receivable"], "kind": "A receber"} for r in summary["service_rows"] if r["receivable"] > 0]
        focus_total = summary["receivable"]
    elif focus == "expenses":
        focus_entries = summary["all_expense_entries"]
        focus_total = summary["expenses"]
    elif focus == "payable":
        focus_entries = summary["pending_expense_entries"]
        focus_total = summary["payable"]
    elif focus == "balance":
        focus_service_rows = [{"service": r["service"], "amount": r["received"], "kind": "Entrada recebida"} for r in summary["service_rows"] if r["received"] > 0]
        focus_entries = summary["expense_entries"]
        focus_total = summary["balance"]
    elif focus == "profit":
        focus_service_rows = [{"service": r["service"], "amount": r["total"], "kind": "Faturamento"} for r in summary["service_rows"] if r["total"] > 0]
        focus_entries = summary["all_expense_entries"]
        focus_total = summary["profit"]

    if focus_entries:
        entry_ids = [x.id for x in focus_entries if x.type == "expense"]
        if entry_ids:
            linked_expenses = EmployeeExpense.query.filter(EmployeeExpense.finance_entry_id.in_(entry_ids)).all()
            focus_team_expenses = {x.finance_entry_id: x for x in linked_expenses if x.finance_entry_id}

    # Totais da lista inferior continuam sendo apenas os lançamentos filtrados.
    paid_income = sum((Decimal(x.amount or 0) for x in entries if x.type == "income" and x.status == "paid"), Decimal("0"))
    pending_income = sum((Decimal(x.amount or 0) for x in entries if x.type == "income" and x.status == "pending"), Decimal("0"))
    paid_expense = sum((Decimal(x.amount or 0) for x in entries if x.type == "expense" and x.status == "paid"), Decimal("0"))
    pending_expense = sum((Decimal(x.amount or 0) for x in entries if x.type == "expense" and x.status == "pending"), Decimal("0"))

    return render_template(
        "finance.html", entries=entries, type_filter=type_filter, status_filter=status_filter,
        start=start, end=end, paid_income=paid_income, pending_income=pending_income,
        paid_expense=paid_expense, pending_expense=pending_expense, summary=summary,
        focus=focus, focus_entries=focus_entries, focus_service_rows=focus_service_rows,
        focus_total=focus_total, focus_team_expenses=focus_team_expenses,
    )


@app.route("/finance/reconcile", methods=["POST"])
@admin_required
def finance_reconcile():
    services_count, expenses_count, deduped_count, dates_count = repair_financial_history()
    msg = f"Financeiro conferido: {services_count} serviços e {expenses_count} gastos sincronizados"
    if deduped_count:
        msg += f", {deduped_count} duplicidade(s) de ajudante corrigida(s)"
    if dates_count:
        msg += f", {dates_count} data(s) ajustada(s)"
    flash(msg + ".", "success")
    month = request.form.get("month") or request.args.get("month")
    return redirect(url_for("finance", month=month) if month else url_for("finance"))


@app.route("/finance/monthly/pdf")
@login_required
def finance_monthly_pdf():
    summary = get_finance_month_summary(request.args.get("month"))
    pdf = build_finance_month_pdf(summary)
    filename = f"resumo-financeiro-{summary['month_value']}.pdf"
    return send_file(pdf, mimetype="application/pdf", as_attachment=True, download_name=filename, max_age=0)


@app.route("/finance/new", methods=["GET", "POST"])
@login_required
def finance_new():
    clients_list = Client.query.filter(Client.name != SYSTEM_QUOTE_CLIENT_NAME).order_by(Client.name).all()
    preset_type = request.args.get("type", "expense") if request.method == "GET" else request.form.get("type", "expense")
    preset_status = request.args.get("status", "paid") if request.method == "GET" else request.form.get("status", "paid")
    if preset_type not in ("income", "expense"):
        preset_type = "expense"
    if preset_status not in ("paid", "pending"):
        preset_status = "paid"
    if request.method == "POST":
        entry = FinanceEntry(
            type=preset_type,
            client_id=request.form.get("client_id", type=int),
            description=request.form.get("description", "").strip(),
            category=request.form.get("category", "").strip(),
            amount=decimal_or_zero(request.form.get("amount")),
            due_date=parse_date(request.form.get("due_date"), date.today()),
            paid_date=parse_date(request.form.get("paid_date")),
            status=preset_status,
            payment_method=request.form.get("payment_method", "").strip(),
            notes=request.form.get("notes", "").strip(),
        )
        if entry.status == "paid" and not entry.paid_date:
            entry.paid_date = date.today()
        if not entry.description or entry.amount <= 0:
            flash("Preencha a descrição e um valor maior que zero.", "error")
            return render_template("finance_form.html", entry=entry, clients=clients_list)
        db.session.add(entry)
        db.session.commit()
        flash("Lançamento financeiro criado.", "success")
        return redirect(url_for("finance"))
    return render_template("finance_form.html", entry=None, clients=clients_list, preset_type=preset_type, preset_status=preset_status)


@app.route("/finance/<int:entry_id>/edit", methods=["GET", "POST"])
@login_required
def finance_edit(entry_id):
    entry = FinanceEntry.query.get_or_404(entry_id)
    team_expense = EmployeeExpense.query.filter_by(finance_entry_id=entry.id).first()
    if team_expense:
        flash("Esse lançamento pertence ao controle da equipe. Edite pelo cadastro do ajudante para manter tudo sincronizado.", "error")
        return redirect(url_for("employee_detail", employee_id=team_expense.employee_id))
    if entry.type == "income" and entry.service_id:
        flash("Esse recebimento pertence a um serviço. Altere o valor recebido dentro do próprio serviço para manter o financeiro sincronizado.", "error")
        return redirect(url_for("service_detail", service_id=entry.service_id))
    clients_list = Client.query.filter(Client.name != SYSTEM_QUOTE_CLIENT_NAME).order_by(Client.name).all()
    if request.method == "POST":
        entry.type = request.form.get("type", entry.type)
        entry.client_id = request.form.get("client_id", type=int)
        entry.description = request.form.get("description", "").strip()
        entry.category = request.form.get("category", "").strip()
        entry.amount = decimal_or_zero(request.form.get("amount"))
        entry.due_date = parse_date(request.form.get("due_date"), entry.due_date)
        entry.paid_date = parse_date(request.form.get("paid_date"))
        entry.status = request.form.get("status", entry.status)
        entry.payment_method = request.form.get("payment_method", "").strip()
        entry.notes = request.form.get("notes", "").strip()
        if entry.status == "paid" and not entry.paid_date:
            entry.paid_date = date.today()
        if entry.status == "pending":
            entry.paid_date = None
        db.session.commit()
        flash("Lançamento atualizado.", "success")
        return redirect(url_for("finance"))
    return render_template("finance_form.html", entry=entry, clients=clients_list)


@app.route("/finance/<int:entry_id>/toggle", methods=["POST"])
@login_required
def finance_toggle(entry_id):
    entry = FinanceEntry.query.get_or_404(entry_id)

    if entry.type == "income" and entry.service_id:
        service = Service.query.get(entry.service_id)
        if service:
            if entry.status == "pending":
                service.amount_paid = Decimal(service.total_value or 0)
                sync_service_total(service)
                ensure_income_entry(service, payment_date=local_today())
                db.session.commit()
                flash("Recebimento do serviço marcado como pago.", "success")
                return redirect(request.referrer or url_for("finance"))

            paid_amount = Decimal(entry.amount or 0)
            service.amount_paid = max(Decimal("0"), Decimal(service.amount_paid or 0) - paid_amount)
            db.session.delete(entry)
            db.session.flush()
            sync_service_total(service)
            ensure_income_entry(service)
            db.session.commit()
            flash("Recebimento voltou para pendente.", "success")
            return redirect(request.referrer or url_for("finance"))

    if entry.status == "paid":
        entry.status = "pending"
        entry.paid_date = None
    else:
        entry.status = "paid"
        entry.paid_date = local_today()

    team_expense = EmployeeExpense.query.filter_by(finance_entry_id=entry.id).first()
    if team_expense:
        team_expense.status = entry.status
        if team_expense.notes == AUTO_HELPER_SERVICE_NOTE and team_expense.service_id:
            assignment = ServiceAssignment.query.filter_by(
                service_id=team_expense.service_id, employee_id=team_expense.employee_id
            ).first()
            if assignment:
                assignment.helper_payment_status = entry.status
    db.session.commit()
    flash("Situação financeira atualizada.", "success")
    return redirect(request.referrer or url_for("finance"))


@app.route("/finance/<int:entry_id>/delete", methods=["POST"])
@admin_required
def finance_delete(entry_id):
    entry = FinanceEntry.query.get_or_404(entry_id)
    team_expense = EmployeeExpense.query.filter_by(finance_entry_id=entry.id).first()
    if team_expense:
        flash("Esse lançamento pertence ao controle da equipe. Exclua pelo cadastro do ajudante.", "error")
        return redirect(url_for("employee_detail", employee_id=team_expense.employee_id))
    if entry.service_id:
        flash("Esse lançamento veio de um serviço. Altere o serviço para manter os dados sincronizados.", "error")
        return redirect(url_for("finance"))
    db.session.delete(entry)
    db.session.commit()
    flash("Lançamento excluído.", "success")
    return redirect(url_for("finance"))


# -------------------- Materials --------------------
@app.route("/materials")
@login_required
def materials():
    q = request.args.get("q", "").strip()
    query = Material.query
    if q:
        query = query.filter(Material.name.ilike(f"%{q}%"))
    items = query.order_by(Material.name).all()
    return render_template("materials.html", materials=items, q=q)


@app.route("/materials/new", methods=["GET", "POST"])
@login_required
def material_new():
    if request.method == "POST":
        material = Material(
            name=request.form.get("name", "").strip(),
            unit=request.form.get("unit", "un").strip() or "un",
            stock_qty=decimal_or_zero(request.form.get("stock_qty")),
            min_stock=decimal_or_zero(request.form.get("min_stock")),
            unit_cost=decimal_or_zero(request.form.get("unit_cost")),
            sale_price=decimal_or_zero(request.form.get("sale_price")),
            notes=request.form.get("notes", "").strip(),
        )
        if not material.name:
            flash("Informe o material.", "error")
            return render_template("material_form.html", material=material)
        db.session.add(material)
        db.session.flush()
        if material.stock_qty:
            db.session.add(MaterialMovement(material_id=material.id, type="in", qty=material.stock_qty, unit_cost=material.unit_cost, notes="Estoque inicial"))
        db.session.commit()
        flash("Material cadastrado.", "success")
        return redirect(url_for("materials"))
    return render_template("material_form.html", material=None)


@app.route("/materials/<int:material_id>/edit", methods=["GET", "POST"])
@login_required
def material_edit(material_id):
    material = Material.query.get_or_404(material_id)
    if request.method == "POST":
        material.name = request.form.get("name", "").strip()
        material.unit = request.form.get("unit", "un").strip() or "un"
        material.min_stock = decimal_or_zero(request.form.get("min_stock"))
        material.unit_cost = decimal_or_zero(request.form.get("unit_cost"))
        material.sale_price = decimal_or_zero(request.form.get("sale_price"))
        material.notes = request.form.get("notes", "").strip()
        db.session.commit()
        flash("Material atualizado.", "success")
        return redirect(url_for("materials"))
    return render_template("material_form.html", material=material)


@app.route("/materials/<int:material_id>/movement", methods=["POST"])
@login_required
def material_movement(material_id):
    material = Material.query.get_or_404(material_id)
    typ = request.form.get("type", "in")
    qty = decimal_or_zero(request.form.get("qty"))
    if qty <= 0:
        flash("Informe uma quantidade maior que zero.", "error")
        return redirect(url_for("materials"))
    if typ == "out":
        if Decimal(material.stock_qty or 0) < qty:
            flash("Saída maior que o estoque atual.", "error")
            return redirect(url_for("materials"))
        material.stock_qty = Decimal(material.stock_qty or 0) - qty
    else:
        material.stock_qty = Decimal(material.stock_qty or 0) + qty
        typ = "in"
    db.session.add(MaterialMovement(material_id=material.id, type=typ, qty=qty, unit_cost=material.unit_cost, notes=request.form.get("notes", "").strip()))
    db.session.commit()
    flash("Movimentação registrada.", "success")
    return redirect(url_for("materials"))


@app.route("/materials/<int:material_id>/delete", methods=["POST"])
@admin_required
def material_delete(material_id):
    material = Material.query.get_or_404(material_id)
    if ServiceMaterial.query.filter_by(material_id=material.id).first():
        flash("Esse material já foi usado em serviços e não pode ser excluído.", "error")
        return redirect(url_for("materials"))
    db.session.delete(material)
    db.session.commit()
    flash("Material excluído.", "success")
    return redirect(url_for("materials"))


# -------------------- Equipe / ajudantes --------------------
def employee_elapsed_seconds(employee_id, start=None, end=None):
    query = EmployeeTimeSession.query.filter_by(employee_id=employee_id)
    if start:
        query = query.filter(EmployeeTimeSession.started_at >= datetime.combine(start, datetime.min.time()))
    if end:
        query = query.filter(EmployeeTimeSession.started_at < datetime.combine(end + timedelta(days=1), datetime.min.time()))
    total = 0
    now_utc = datetime.utcnow()
    for item in query.all():
        finish = item.ended_at or now_utc
        total += max(0, int((finish - item.started_at).total_seconds()))
    return total


def employee_running_session(employee_id, task_id=None, service_id=None):
    query = EmployeeTimeSession.query.filter_by(employee_id=employee_id, ended_at=None)
    if task_id is not None:
        query = query.filter_by(task_id=task_id)
    if service_id is not None:
        query = query.filter_by(service_id=service_id)
    return query.order_by(EmployeeTimeSession.started_at.desc()).first()


def sync_employee_expense_finance(expense):
    label = dict(daily='Diária', meal='Alimentação', fuel='Combustível', advance='Adiantamento', payment='Pagamento', other='Outro').get(expense.category, expense.category)
    if expense.notes == AUTO_HELPER_SERVICE_NOTE and expense.service:
        description = f"Equipe - {expense.employee.name}: Pagamento serviço #{expense.service.id} - {expense.service.title}"
    else:
        description = f"Equipe - {expense.employee.name}: {label}"
        if expense.notes:
            description += f" - {expense.notes}"
    entry = db.session.get(FinanceEntry, expense.finance_entry_id) if expense.finance_entry_id else None
    if not entry:
        entry = FinanceEntry(type="expense", service_id=expense.service_id, description=description, category="Equipe / Ajudante", amount=expense.amount, due_date=expense.expense_date, status=expense.status)
        db.session.add(entry)
        db.session.flush()
        expense.finance_entry_id = entry.id
    entry.service_id = expense.service_id
    entry.description = description
    entry.category = "Equipe / Ajudante"
    entry.amount = expense.amount
    entry.due_date = expense.expense_date
    entry.status = expense.status
    if expense.status == "paid":
        # Para valores de ajudante ligados ao serviço, usa a data do serviço
        # quando ela já passou. Assim os históricos antigos entram no mês
        # correto em vez de cair todos no mês do redeploy. Para serviço futuro,
        # registra a baixa na data de hoje.
        if expense.notes == AUTO_HELPER_SERVICE_NOTE:
            historical_date = expense.expense_date or local_today()
            paid_on = historical_date if historical_date <= local_today() else local_today()
            entry.paid_date = entry.paid_date or paid_on
        else:
            entry.paid_date = expense.expense_date
    else:
        entry.paid_date = None


def find_reusable_helper_expense(service, employee_id, helper_value):
    """Reaproveita uma diária/pagamento manual equivalente ao valor do serviço.

    Isso evita contar duas vezes quando o Guilherme já lançou a diária do
    ajudante e depois também informou o mesmo valor dentro do serviço. Só
    reaproveitamos quando existe uma única correspondência inequívoca.
    """
    if not service or not service.service_date or helper_value <= 0:
        return None
    candidates = EmployeeExpense.query.filter(
        EmployeeExpense.employee_id == employee_id,
        EmployeeExpense.expense_date == service.service_date,
        EmployeeExpense.amount == helper_value,
        EmployeeExpense.category.in_(["daily", "payment"]),
        or_(EmployeeExpense.service_id.is_(None), EmployeeExpense.service_id == service.id),
        or_(EmployeeExpense.notes.is_(None), EmployeeExpense.notes != AUTO_HELPER_SERVICE_NOTE),
    ).order_by(EmployeeExpense.id.asc()).all()
    return candidates[0] if len(candidates) == 1 else None


def reconcile_duplicate_helper_expenses():
    """Remove duplicidade histórica entre diária manual e custo automático.

    Um caso comum nas versões anteriores era a mesma diária ser lançada em
    "Dias trabalhados" e, depois, criada novamente quando o valor do ajudante
    era informado no serviço. Quando há exatamente um manual e um automático
    com mesmo ajudante, data e valor, preservamos o manual (inclusive o status
    pago) e removemos apenas a cópia automática.
    """
    removed = 0
    autos = EmployeeExpense.query.filter_by(notes=AUTO_HELPER_SERVICE_NOTE).order_by(EmployeeExpense.id.asc()).all()
    groups = {}
    for auto in autos:
        key = (auto.employee_id, auto.expense_date, Decimal(auto.amount or 0))
        groups.setdefault(key, []).append(auto)

    for (employee_id, expense_date, amount), auto_group in groups.items():
        if len(auto_group) != 1:
            continue
        auto = auto_group[0]
        manuals = EmployeeExpense.query.filter(
            EmployeeExpense.employee_id == employee_id,
            EmployeeExpense.expense_date == expense_date,
            EmployeeExpense.amount == amount,
            EmployeeExpense.id != auto.id,
            EmployeeExpense.category.in_(["daily", "payment"]),
            or_(EmployeeExpense.service_id.is_(None), EmployeeExpense.service_id == auto.service_id),
            or_(EmployeeExpense.notes.is_(None), EmployeeExpense.notes != AUTO_HELPER_SERVICE_NOTE),
        ).order_by(EmployeeExpense.id.asc()).all()
        if len(manuals) != 1:
            continue

        manual = manuals[0]
        assignment = None
        if auto.service_id:
            assignment = ServiceAssignment.query.filter_by(
                service_id=auto.service_id, employee_id=employee_id
            ).first()

        final_status = "paid" if "paid" in {manual.status, auto.status} else "pending"
        manual.service_id = auto.service_id or manual.service_id
        manual.category = "payment"
        manual.notes = AUTO_HELPER_SERVICE_NOTE
        manual.status = final_status
        if assignment:
            assignment.helper_payment_status = final_status

        # Mantém um único lançamento financeiro. Se o manual já tem um, ele
        # prevalece; caso contrário reaproveita o lançamento da cópia automática.
        if manual.finance_entry_id:
            if auto.finance_entry_id and auto.finance_entry_id != manual.finance_entry_id:
                duplicate_entry = db.session.get(FinanceEntry, auto.finance_entry_id)
                if duplicate_entry:
                    db.session.delete(duplicate_entry)
        elif auto.finance_entry_id:
            manual.finance_entry_id = auto.finance_entry_id

        auto.finance_entry_id = None
        db.session.delete(auto)
        db.session.flush()
        sync_employee_expense_finance(manual)
        removed += 1

    return removed


def sync_service_helper_expenses(service):
    """Mantém o valor do ajudante 100% sincronizado com o Financeiro.

    Assim que existe um ajudante com valor definido, o financeiro recebe um
    lançamento ligado ao serviço. O status vem da própria atribuição:
    ``paid`` entra em Gastos; ``pending`` entra em A pagar. Isso evita o caso
    em que o valor aparece no serviço/lucro, mas some do Financeiro.

    A rotina é idempotente e pode rodar em todo redeploy sem duplicar.
    """
    if not service or not service.id:
        return

    auto_expenses = EmployeeExpense.query.filter_by(
        service_id=service.id, notes=AUTO_HELPER_SERVICE_NOTE
    ).order_by(EmployeeExpense.id.asc()).all()

    assignments = ServiceAssignment.query.filter_by(service_id=service.id).all()
    desired = {}
    for assignment in assignments:
        helper_value = max(Decimal("0"), Decimal(assignment.helper_value or 0))
        if helper_value <= 0:
            continue
        # Instalações antigas podem ter valor nulo até a migração/redeploy.
        # Serviço concluído segue o comportamento esperado pelo Guilherme:
        # custo pago. Serviços ainda em aberto ficam previstos como A pagar.
        fallback = "paid" if service.status == "completed" else "pending"
        payment_status = normalize_helper_payment_status(
            getattr(assignment, "helper_payment_status", None), fallback
        )
        assignment.helper_payment_status = payment_status
        desired[assignment.employee_id] = (assignment, helper_value, payment_status)

    by_employee = {}
    for expense in auto_expenses:
        if expense.employee_id not in by_employee:
            by_employee[expense.employee_id] = expense
        else:
            # Remove duplicata automática antiga, se existir.
            if expense.finance_entry_id:
                entry = db.session.get(FinanceEntry, expense.finance_entry_id)
                if entry:
                    db.session.delete(entry)
            db.session.delete(expense)

    # Cria/atualiza exatamente um lançamento por ajudante atribuído.
    for employee_id, (assignment, helper_value, payment_status) in desired.items():
        expense = by_employee.get(employee_id)
        if expense is None:
            reusable = find_reusable_helper_expense(service, employee_id, helper_value)
            if reusable is not None:
                expense = reusable
                expense.service_id = service.id
                expense.expense_date = service.service_date or expense.expense_date or local_today()
                expense.category = "payment"
                expense.amount = helper_value
                expense.notes = AUTO_HELPER_SERVICE_NOTE
                # Nunca transforma um pagamento manual já quitado em pendente.
                if expense.status == "paid":
                    payment_status = "paid"
                    assignment.helper_payment_status = "paid"
                else:
                    expense.status = payment_status
            else:
                expense = EmployeeExpense(
                    employee_id=employee_id,
                    service_id=service.id,
                    expense_date=service.service_date or local_today(),
                    category="payment",
                    amount=helper_value,
                    status=payment_status,
                    notes=AUTO_HELPER_SERVICE_NOTE,
                )
                db.session.add(expense)
                db.session.flush()
        else:
            expense.expense_date = service.service_date or expense.expense_date or local_today()
            expense.category = "payment"
            expense.amount = helper_value
            expense.status = payment_status
            expense.notes = AUTO_HELPER_SERVICE_NOTE
        sync_employee_expense_finance(expense)

    # Se trocou/removeu o ajudante, apaga apenas o lançamento automático que
    # ainda está pendente. Valor já pago permanece como histórico.
    for employee_id, expense in by_employee.items():
        if employee_id in desired or expense.status != "pending":
            continue
        if expense.finance_entry_id:
            entry = db.session.get(FinanceEntry, expense.finance_entry_id)
            if entry:
                db.session.delete(entry)
        db.session.delete(expense)


@app.route("/team")
@admin_required
def team():
    employees = Employee.query.order_by(Employee.active.desc(), Employee.name).all()
    month_start = date.today().replace(day=1)
    next_month = (month_start.replace(day=28) + timedelta(days=4)).replace(day=1)
    cards = []
    for employee in employees:
        pending_tasks = EmployeeTask.query.filter(EmployeeTask.employee_id == employee.id, EmployeeTask.status.in_(["pending", "in_progress"])).count()
        month_expenses = db.session.query(func.coalesce(func.sum(EmployeeExpense.amount), 0)).filter(EmployeeExpense.employee_id == employee.id, EmployeeExpense.expense_date >= month_start, EmployeeExpense.expense_date < next_month).scalar() or 0
        pending_pay = db.session.query(func.coalesce(func.sum(EmployeeExpense.amount), 0)).filter(EmployeeExpense.employee_id == employee.id, EmployeeExpense.status == "pending").scalar() or 0
        cards.append({"employee": employee, "pending_tasks": pending_tasks, "month_expenses": month_expenses, "pending_pay": pending_pay, "seconds": employee_elapsed_seconds(employee.id, month_start, date.today())})
    return render_template("team.html", cards=cards)


@app.route("/team/workdays", methods=["GET", "POST"])
@admin_required
def team_workdays():
    employees = Employee.query.filter_by(active=True).order_by(Employee.name).all()

    if request.method == "POST":
        employee_id = request.form.get("employee_id", type=int)
        employee = db.session.get(Employee, employee_id) if employee_id else None
        if not employee:
            flash("Selecione o ajudante.", "error")
            return redirect(url_for("team_workdays"))

        work_date = parse_date(request.form.get("work_date"), local_today())
        amount = decimal_or_zero(request.form.get("amount"))
        if amount <= 0:
            flash("Informe o valor que será pago por esse dia.", "error")
            return redirect(url_for("team_workdays", month=work_date.strftime("%Y-%m")))

        status = request.form.get("status", "pending")
        if status not in ("pending", "paid"):
            status = "pending"

        notes = request.form.get("notes", "").strip()
        expense = EmployeeExpense(
            employee_id=employee.id,
            expense_date=work_date,
            category="daily",
            amount=amount,
            status=status,
            notes=notes or "Dia trabalhado",
        )
        db.session.add(expense)
        db.session.flush()
        sync_employee_expense_finance(expense)
        db.session.commit()
        flash(f"Dia trabalhado de {employee.name} lançado. Valor: {money_filter(amount)}.", "success")
        return redirect(url_for("team_workdays", month=work_date.strftime("%Y-%m")))

    month_start, next_month, month_value, month_label = parse_month_value(request.args.get("month"))
    workdays = (
        EmployeeExpense.query
        .filter(
            EmployeeExpense.category == "daily",
            EmployeeExpense.expense_date >= month_start,
            EmployeeExpense.expense_date < next_month,
        )
        .join(Employee)
        .order_by(EmployeeExpense.expense_date.desc(), Employee.name.asc(), EmployeeExpense.id.desc())
        .all()
    )
    paid_total = sum((Decimal(x.amount or 0) for x in workdays if x.status == "paid"), Decimal("0"))
    pending_total = sum((Decimal(x.amount or 0) for x in workdays if x.status == "pending"), Decimal("0"))
    total = paid_total + pending_total

    return render_template(
        "team_workdays.html",
        employees=employees,
        workdays=workdays,
        month_start=month_start,
        next_month=next_month,
        month_value=month_value,
        month_label=month_label,
        paid_total=paid_total,
        pending_total=pending_total,
        total=total,
    )


@app.route("/team/new", methods=["GET", "POST"])
@admin_required
def employee_new():
    if request.method == "POST":
        employee = Employee(name=request.form.get("name", "").strip(), phone=request.form.get("phone", "").strip(), pay_type=request.form.get("pay_type", "daily"), rate=decimal_or_zero(request.form.get("rate")), notes=request.form.get("notes", "").strip(), active=True)
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        if not employee.name:
            flash("Informe o nome do ajudante.", "error")
            return render_template("employee_form.html", employee=employee)
        if username:
            if User.query.filter_by(username=username).first() or Employee.query.filter_by(username=username).first():
                flash("Esse usuário já está em uso.", "error")
                return render_template("employee_form.html", employee=employee)
            if len(password) < 4:
                flash("Para liberar o acesso do ajudante, informe uma senha com pelo menos 4 caracteres.", "error")
                return render_template("employee_form.html", employee=employee)
            employee.username = username
            employee.password_hash = generate_password_hash(password)
        db.session.add(employee)
        db.session.commit()
        flash("Ajudante cadastrado.", "success")
        return redirect(url_for("employee_detail", employee_id=employee.id))
    return render_template("employee_form.html", employee=None)


@app.route("/team/<int:employee_id>")
@admin_required
def employee_detail(employee_id):
    employee = Employee.query.get_or_404(employee_id)
    start = parse_date(request.args.get("start"), date.today().replace(day=1))
    end = parse_date(request.args.get("end"), date.today())
    tasks = EmployeeTask.query.filter_by(employee_id=employee.id).order_by(EmployeeTask.task_date.desc(), EmployeeTask.id.desc()).limit(50).all()
    assignments = ServiceAssignment.query.filter_by(employee_id=employee.id).join(Service, Service.id == ServiceAssignment.service_id).order_by(Service.service_date.desc()).limit(30).all()
    expenses = EmployeeExpense.query.filter(EmployeeExpense.employee_id == employee.id, EmployeeExpense.expense_date >= start, EmployeeExpense.expense_date <= end).order_by(EmployeeExpense.expense_date.desc(), EmployeeExpense.id.desc()).all()
    total_expenses = sum((Decimal(x.amount or 0) for x in expenses), Decimal("0"))
    paid_expenses = sum((Decimal(x.amount or 0) for x in expenses if x.status == "paid"), Decimal("0"))
    pending_expenses = sum((Decimal(x.amount or 0) for x in expenses if x.status == "pending"), Decimal("0"))
    elapsed = employee_elapsed_seconds(employee.id, start, end)
    return render_template("employee_detail.html", employee=employee, tasks=tasks, assignments=assignments, expenses=expenses, total_expenses=total_expenses, paid_expenses=paid_expenses, pending_expenses=pending_expenses, elapsed=elapsed, start=start, end=end, services=Service.query.order_by(Service.service_date.desc()).limit(80).all(), clients=Client.query.filter(Client.name != SYSTEM_QUOTE_CLIENT_NAME).order_by(Client.name).all())


@app.route("/team/<int:employee_id>/edit", methods=["GET", "POST"])
@admin_required
def employee_edit(employee_id):
    employee = Employee.query.get_or_404(employee_id)
    if request.method == "POST":
        employee.name = request.form.get("name", "").strip()
        employee.phone = request.form.get("phone", "").strip()
        employee.pay_type = request.form.get("pay_type", "daily")
        employee.rate = decimal_or_zero(request.form.get("rate"))
        employee.notes = request.form.get("notes", "").strip()
        employee.active = request.form.get("active") == "1"
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        if username != (employee.username or ""):
            if username and (User.query.filter_by(username=username).first() or Employee.query.filter(Employee.username == username, Employee.id != employee.id).first()):
                flash("Esse usuário já está em uso.", "error")
                return render_template("employee_form.html", employee=employee)
            employee.username = username or None
            if not username:
                employee.password_hash = ""
        if password:
            if len(password) < 4:
                flash("A senha precisa ter pelo menos 4 caracteres.", "error")
                return render_template("employee_form.html", employee=employee)
            employee.password_hash = generate_password_hash(password)
        db.session.commit()
        flash("Cadastro da equipe atualizado.", "success")
        return redirect(url_for("employee_detail", employee_id=employee.id))
    return render_template("employee_form.html", employee=employee)


@app.route("/team/<int:employee_id>/delete", methods=["POST"])
@admin_required
def employee_delete(employee_id):
    employee = Employee.query.get_or_404(employee_id)
    # Gastos da equipe geram lançamentos financeiros próprios. Ao excluir um
    # cadastro feito por engano, removemos também somente esses lançamentos.
    finance_ids = [x.finance_entry_id for x in employee.expenses if x.finance_entry_id]
    if finance_ids:
        FinanceEntry.query.filter(FinanceEntry.id.in_(finance_ids)).delete(synchronize_session=False)
    EmployeeNotification.query.filter_by(employee_id=employee.id).delete(synchronize_session=False)
    PushSubscription.query.filter_by(employee_id=employee.id).delete(synchronize_session=False)
    db.session.delete(employee)
    db.session.commit()
    flash("Ajudante e os registros vinculados a ele foram excluídos.", "success")
    return redirect(url_for("team"))


@app.route("/team/tasks/new", methods=["GET", "POST"])
@admin_required
def team_task_new():
    employee_id = request.args.get("employee_id", type=int) or request.form.get("employee_id", type=int)
    service_id = request.args.get("service_id", type=int) or request.form.get("service_id", type=int)
    selected_service = db.session.get(Service, service_id) if service_id else None

    if request.method == "POST":
        employee = db.session.get(Employee, employee_id) if employee_id else None
        if not employee or not employee.active:
            flash("Selecione um ajudante ativo.", "error")
        else:
            client_id = request.form.get("client_id", type=int) or (selected_service.client_id if selected_service else None)
            client = db.session.get(Client, client_id) if client_id else None
            task = EmployeeTask(
                employee_id=employee.id, client_id=client_id,
                service_id=selected_service.id if selected_service else None,
                title=request.form.get("title", "").strip(),
                task_date=parse_date(request.form.get("task_date"), date.today()),
                task_time=parse_time(request.form.get("task_time")),
                description=request.form.get("description", "").strip(),
                address=request.form.get("address", "").strip() or (selected_service.address if selected_service else (client.address if client else "")),
                priority=request.form.get("priority", "normal"), status="pending",
            )
            if not task.title:
                flash("Informe a tarefa.", "error")
            else:
                # Primeiro salva a tarefa. Falha de push/notificação nunca deve derrubar a página.
                try:
                    db.session.add(task)
                    db.session.commit()
                except Exception as exc:
                    db.session.rollback()
                    app.logger.exception("Falha ao salvar tarefa da equipe: %s", exc)
                    flash("Não foi possível salvar a tarefa. Tente novamente.", "error")
                    return redirect(url_for("team_task_new", employee_id=employee.id, service_id=(selected_service.id if selected_service else None)))

                title = "🧰 Nova tarefa"
                time_txt = task.task_time.strftime("%H:%M") if task.task_time else "sem horário definido"
                message = f"{task.title} · {task.task_date.strftime('%d/%m/%Y')} · {time_txt}"

                try:
                    notice = EmployeeNotification(
                        employee_id=employee.id, service_id=task.service_id, kind="task",
                        title=title, message=message, notification_date=task.task_date,
                        dedupe_key=f"assigned:task:{task.id}:employee:{employee.id}",
                    )
                    db.session.add(notice)
                    db.session.commit()
                except Exception as exc:
                    db.session.rollback()
                    app.logger.warning("Tarefa salva, mas aviso interno falhou: %s", exc)

                try:
                    send_push_async(employee.id, title, message, url="/me")
                except Exception as exc:
                    app.logger.warning("Tarefa salva, mas disparo do push falhou: %s", exc)

                flash("Tarefa enviada para o ajudante.", "success")
                return redirect(url_for("employee_detail", employee_id=employee.id))

    return render_template(
        "task_form.html",
        employees=Employee.query.filter_by(active=True).order_by(Employee.name).all(),
        clients=Client.query.filter(Client.name != SYSTEM_QUOTE_CLIENT_NAME).order_by(Client.name).all(),
        services=Service.query.order_by(Service.service_date.desc()).limit(100).all(),
        employee_id=employee_id, service_id=service_id, selected_service=selected_service,
    )


@app.route("/team/tasks/<int:task_id>/status", methods=["POST"])
@admin_required
def team_task_status(task_id):
    task = EmployeeTask.query.get_or_404(task_id)
    status = request.form.get("status", "pending")
    if status not in {"pending", "in_progress", "done", "cancelled"}:
        abort(400)
    task.status = status
    task.completed_at = datetime.utcnow() if status == "done" else None
    if status in {"done", "cancelled"}:
        for running in EmployeeTimeSession.query.filter_by(task_id=task.id, ended_at=None).all():
            running.ended_at = datetime.utcnow()
    db.session.commit()
    flash("Tarefa atualizada.", "success")
    return redirect(request.referrer or url_for("employee_detail", employee_id=task.employee_id))


@app.route("/team/tasks/<int:task_id>/delete", methods=["POST"])
@admin_required
def team_task_delete(task_id):
    task = EmployeeTask.query.get_or_404(task_id)
    employee_id = task.employee_id
    EmployeeTimeSession.query.filter_by(task_id=task.id).delete(synchronize_session=False)
    db.session.delete(task)
    db.session.commit()
    flash("Tarefa excluída.", "success")
    return redirect(url_for("employee_detail", employee_id=employee_id))


@app.route("/team/<int:employee_id>/expenses/new", methods=["POST"])
@admin_required
def employee_expense_new(employee_id):
    employee = Employee.query.get_or_404(employee_id)
    amount = decimal_or_zero(request.form.get("amount"))
    if amount <= 0:
        flash("Informe um valor maior que zero.", "error")
        return redirect(url_for("employee_detail", employee_id=employee.id))
    expense = EmployeeExpense(employee_id=employee.id, service_id=request.form.get("service_id", type=int), expense_date=parse_date(request.form.get("expense_date"), date.today()), category=request.form.get("category", "daily"), amount=amount, status=request.form.get("status", "paid"), notes=request.form.get("notes", "").strip())
    db.session.add(expense)
    db.session.flush()
    sync_employee_expense_finance(expense)
    db.session.commit()
    flash("Gasto da equipe lançado no financeiro.", "success")
    return redirect(url_for("employee_detail", employee_id=employee.id))


@app.route("/team/expenses/<int:expense_id>/toggle", methods=["POST"])
@admin_required
def employee_expense_toggle(expense_id):
    expense = EmployeeExpense.query.get_or_404(expense_id)
    expense.status = "paid" if expense.status == "pending" else "pending"
    if expense.notes == AUTO_HELPER_SERVICE_NOTE and expense.service_id:
        assignment = ServiceAssignment.query.filter_by(
            service_id=expense.service_id, employee_id=expense.employee_id
        ).first()
        if assignment:
            assignment.helper_payment_status = expense.status
    sync_employee_expense_finance(expense)
    db.session.commit()
    flash("Situação do gasto atualizada.", "success")
    return redirect(request.referrer or url_for("employee_detail", employee_id=expense.employee_id))


@app.route("/team/expenses/<int:expense_id>/delete", methods=["POST"])
@admin_required
def employee_expense_delete(expense_id):
    expense = EmployeeExpense.query.get_or_404(expense_id)
    employee_id = expense.employee_id
    if expense.finance_entry_id:
        entry = db.session.get(FinanceEntry, expense.finance_entry_id)
        if entry:
            db.session.delete(entry)
    db.session.delete(expense)
    db.session.commit()
    flash("Gasto excluído do controle da equipe e do financeiro.", "success")
    return redirect(request.referrer or url_for("employee_detail", employee_id=employee_id))


# -------------------- Área do ajudante --------------------
@app.route("/sw.js")
def service_worker():
    response = send_from_directory(os.path.join(BASE_DIR, "static"), "sw.js")
    response.headers["Service-Worker-Allowed"] = "/"
    response.headers["Cache-Control"] = "no-cache"
    return response


@app.route("/me")
@login_required
def helper_dashboard():
    employee = current_employee()
    if not employee:
        return redirect(url_for("dashboard"))
    today_ = local_today()

    # Garante o lembrete do dia mesmo que o agendador tenha sido reiniciado.
    try:
        ensure_daily_service_notifications(today_, push=True)
    except Exception as exc:
        app.logger.warning("Falha ao verificar notificações do ajudante: %s", exc)

    tasks = EmployeeTask.query.filter(
        EmployeeTask.employee_id == employee.id,
        EmployeeTask.status != "cancelled",
        EmployeeTask.task_date <= today_ + timedelta(days=7)
    ).order_by(EmployeeTask.task_date, EmployeeTask.task_time.asc().nullslast(), EmployeeTask.id).all()

    assignments = (
        ServiceAssignment.query.filter_by(employee_id=employee.id)
        .join(Service, Service.id == ServiceAssignment.service_id)
        .filter(
            Service.status != "cancelled",
            Service.service_date >= today_ - timedelta(days=1),
            Service.service_date <= today_ + timedelta(days=14)
        )
        .order_by(Service.service_date, Service.service_time.asc().nullslast())
        .all()
    )
    running = EmployeeTimeSession.query.filter_by(employee_id=employee.id, ended_at=None).order_by(EmployeeTimeSession.started_at.desc()).first()
    today_seconds = employee_elapsed_seconds(employee.id, today_, today_)

    month_start = today_.replace(day=1)
    next_month = (month_start.replace(day=28) + timedelta(days=4)).replace(day=1)
    month_done_value = db.session.query(func.coalesce(func.sum(ServiceAssignment.helper_value), 0)).join(
        Service, Service.id == ServiceAssignment.service_id
    ).filter(
        ServiceAssignment.employee_id == employee.id,
        Service.status == "completed",
        Service.service_date >= month_start,
        Service.service_date < next_month,
    ).scalar() or 0

    today_value = db.session.query(func.coalesce(func.sum(ServiceAssignment.helper_value), 0)).join(
        Service, Service.id == ServiceAssignment.service_id
    ).filter(
        ServiceAssignment.employee_id == employee.id,
        Service.status != "cancelled",
        Service.service_date == today_,
    ).scalar() or 0

    unread_notifications = EmployeeNotification.query.filter_by(
        employee_id=employee.id, read_at=None
    ).order_by(EmployeeNotification.created_at.desc()).limit(20).all()

    return render_template(
        "helper_dashboard.html",
        employee=employee,
        tasks=tasks,
        assignments=assignments,
        running=running,
        today_seconds=today_seconds,
        month_done_value=month_done_value,
        today_value=today_value,
        unread_notifications=unread_notifications,
        vapid_public_key=vapid_public_key(),
    )


@app.route("/me/push/subscribe", methods=["POST"])
@login_required
def helper_push_subscribe():
    employee = current_employee()
    if not employee:
        abort(403)
    data = request.get_json(silent=True) or {}
    endpoint = (data.get("endpoint") or "").strip()
    keys = data.get("keys") or {}
    p256dh = (keys.get("p256dh") or "").strip()
    auth = (keys.get("auth") or "").strip()
    if not endpoint or not p256dh or not auth:
        return jsonify({"ok": False, "error": "Assinatura inválida"}), 400
    sub = PushSubscription.query.filter_by(endpoint=endpoint).first()
    if not sub:
        sub = PushSubscription(employee_id=employee.id, endpoint=endpoint, p256dh=p256dh, auth=auth)
        db.session.add(sub)
    else:
        sub.employee_id = employee.id
        sub.p256dh = p256dh
        sub.auth = auth
        sub.updated_at = datetime.utcnow()
    db.session.commit()

    # Ao ativar no celular, entrega também os avisos de hoje que já existiam.
    todays = EmployeeNotification.query.filter(
        EmployeeNotification.employee_id == employee.id,
        EmployeeNotification.read_at.is_(None),
        EmployeeNotification.notification_date == local_today(),
    ).order_by(EmployeeNotification.created_at.asc()).limit(5).all()
    for notice in todays:
        try:
            webpush(
                subscription_info={
                    "endpoint": sub.endpoint,
                    "keys": {"p256dh": sub.p256dh, "auth": sub.auth},
                },
                data=json.dumps({
                    "title": notice.title,
                    "body": notice.message,
                    "url": f"/me/services/{notice.service_id}" if notice.service_id else "/me",
                }),
                vapid_private_key=VAPID_PRIVATE_PATH,
                vapid_claims={"sub": "mailto:notificacoes@guilherme-eletrica.local"},
                timeout=10,
            )
        except Exception:
            pass

    return jsonify({"ok": True})


@app.route("/me/notifications/read", methods=["POST"])
@login_required
def helper_notifications_read():
    employee = current_employee()
    if not employee:
        abort(403)
    data = request.get_json(silent=True) or {}
    ids = data.get("ids") or []
    query = EmployeeNotification.query.filter_by(employee_id=employee.id, read_at=None)
    if ids:
        query = query.filter(EmployeeNotification.id.in_([int(x) for x in ids if str(x).isdigit()]))
    for item in query.all():
        item.read_at = datetime.utcnow()
    db.session.commit()
    return jsonify({"ok": True})


@app.route("/me/tasks/<int:task_id>/status", methods=["POST"])
@login_required
def helper_task_status(task_id):
    employee = current_employee()
    task = EmployeeTask.query.filter_by(id=task_id, employee_id=employee.id if employee else -1).first_or_404()
    status = request.form.get("status", "pending")
    if status not in {"pending", "in_progress", "done"}:
        abort(400)
    task.status = status
    task.completed_at = datetime.utcnow() if status == "done" else None
    if status == "done":
        for running in EmployeeTimeSession.query.filter_by(employee_id=employee.id, task_id=task.id, ended_at=None).all():
            running.ended_at = datetime.utcnow()
    db.session.commit()
    flash("Tarefa atualizada.", "success")
    return redirect(url_for("helper_dashboard"))


@app.route("/me/tasks/<int:task_id>/timer/start", methods=["POST"])
@login_required
def helper_task_timer_start(task_id):
    employee = current_employee()
    task = EmployeeTask.query.filter_by(id=task_id, employee_id=employee.id if employee else -1).first_or_404()
    for running in EmployeeTimeSession.query.filter_by(employee_id=employee.id, ended_at=None).all():
        running.ended_at = datetime.utcnow()
    db.session.add(EmployeeTimeSession(employee_id=employee.id, task_id=task.id, service_id=task.service_id, started_at=datetime.utcnow()))
    task.status = "in_progress"
    db.session.commit()
    flash("Seu cronômetro foi iniciado.", "success")
    return redirect(url_for("helper_dashboard"))


@app.route("/me/tasks/<int:task_id>/timer/pause", methods=["POST"])
@login_required
def helper_task_timer_pause(task_id):
    employee = current_employee()
    task = EmployeeTask.query.filter_by(id=task_id, employee_id=employee.id if employee else -1).first_or_404()
    running = employee_running_session(employee.id, task_id=task.id)
    if running:
        running.ended_at = datetime.utcnow()
        db.session.commit()
        flash("Cronômetro pausado.", "success")
    return redirect(url_for("helper_dashboard"))


@app.route("/me/services/<int:service_id>")
@login_required
def helper_service(service_id):
    employee = current_employee()
    assignment = ServiceAssignment.query.filter_by(
        service_id=service_id,
        employee_id=employee.id if employee else -1
    ).first_or_404()
    service = assignment.service
    tasks = EmployeeTask.query.filter_by(employee_id=employee.id, service_id=service.id).order_by(EmployeeTask.task_date, EmployeeTask.id).all()
    running = employee_running_session(employee.id, service_id=service.id)
    elapsed = 0
    now_utc = datetime.utcnow()
    for item in EmployeeTimeSession.query.filter_by(employee_id=employee.id, service_id=service.id).all():
        elapsed += max(0, int(((item.ended_at or now_utc) - item.started_at).total_seconds()))
    return render_template(
        "helper_service.html",
        employee=employee,
        service=service,
        assignment=assignment,
        tasks=tasks,
        running=running,
        elapsed=elapsed,
    )


@app.route("/me/services/<int:service_id>/timer/start", methods=["POST"])
@login_required
def helper_service_timer_start(service_id):
    employee = current_employee()
    assignment = ServiceAssignment.query.filter_by(service_id=service_id, employee_id=employee.id if employee else -1).first_or_404()
    for running in EmployeeTimeSession.query.filter_by(employee_id=employee.id, ended_at=None).all():
        running.ended_at = datetime.utcnow()
    db.session.add(EmployeeTimeSession(employee_id=employee.id, service_id=service_id, started_at=datetime.utcnow()))
    if assignment.service.status == "scheduled":
        assignment.service.status = "in_progress"
    db.session.commit()
    flash("Seu cronômetro foi iniciado.", "success")
    return redirect(url_for("helper_service", service_id=service_id))


@app.route("/me/services/<int:service_id>/timer/pause", methods=["POST"])
@login_required
def helper_service_timer_pause(service_id):
    employee = current_employee()
    ServiceAssignment.query.filter_by(service_id=service_id, employee_id=employee.id if employee else -1).first_or_404()
    running = employee_running_session(employee.id, service_id=service_id)
    if running:
        running.ended_at = datetime.utcnow()
        db.session.commit()
        flash("Cronômetro pausado.", "success")
    return redirect(url_for("helper_service", service_id=service_id))


# -------------------- Reports --------------------
@app.route("/reports")
@login_required
def reports():
    start = parse_date(request.args.get("start"), date.today().replace(day=1))
    end = parse_date(request.args.get("end"), date.today())
    services_range = Service.query.filter(Service.service_date >= start, Service.service_date <= end, Service.status != "cancelled").all()
    finances = FinanceEntry.query.filter(FinanceEntry.due_date >= start, FinanceEntry.due_date <= end).all()

    billed = sum((Decimal(s.total_value or 0) for s in services_range), Decimal("0"))
    paid_income = sum((Decimal(f.amount or 0) for f in finances if f.type == "income" and f.status == "paid"), Decimal("0"))
    expenses = sum((Decimal(f.amount or 0) for f in finances if f.type == "expense" and f.status == "paid"), Decimal("0"))
    pending = sum((Decimal(f.amount or 0) for f in finances if f.type == "income" and f.status == "pending"), Decimal("0"))
    completed = sum(1 for s in services_range if s.status == "completed")
    by_status = {k: sum(1 for s in services_range if s.status == k) for k in ["scheduled", "in_progress", "completed", "cancelled"]}

    top_clients = db.session.query(Client.name, func.sum(Service.total_value).label("total")).join(Service).filter(
        Service.service_date >= start, Service.service_date <= end, Service.status != "cancelled"
    ).group_by(Client.id).order_by(func.sum(Service.total_value).desc()).limit(10).all()

    return render_template("reports.html", start=start, end=end, billed=billed, paid_income=paid_income, expenses=expenses, pending=pending, completed=completed, by_status=by_status, top_clients=top_clients, services=services_range)


@app.route("/reports/export.csv")
@login_required
def reports_export():
    start = parse_date(request.args.get("start"), date.today().replace(day=1))
    end = parse_date(request.args.get("end"), date.today())
    items = Service.query.filter(Service.service_date >= start, Service.service_date <= end).order_by(Service.service_date).all()
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";")
    writer.writerow(["Data", "Cliente", "Serviço", "Status", "Mão de obra", "Materiais", "Total", "Recebido", "Pagamento"])
    for s in items:
        writer.writerow([
            s.service_date.strftime("%d/%m/%Y"), s.client.name, s.title, s.status,
            str(s.labor_value or 0).replace(".", ","), str(s.material_value or 0).replace(".", ","),
            str(s.total_value or 0).replace(".", ","), str(s.amount_paid or 0).replace(".", ","), s.payment_status
        ])
    data = io.BytesIO(out.getvalue().encode("utf-8-sig"))
    return send_file(data, mimetype="text/csv", as_attachment=True, download_name=f"relatorio_{start}_{end}.csv")


# -------------------- Settings / backup --------------------
@app.route("/settings", methods=["GET", "POST"])
@admin_required
def settings():
    settings = get_settings()
    if request.method == "POST":
        settings.business_name = request.form.get("business_name", "").strip() or settings.business_name
        settings.owner_name = request.form.get("owner_name", "").strip()
        settings.phone = request.form.get("phone", "").strip()
        settings.whatsapp = request.form.get("whatsapp", "").strip()
        settings.city = request.form.get("city", "").strip()
        settings.pix_key = request.form.get("pix_key", "").strip()
        settings.hourly_rate = decimal_or_zero(request.form.get("hourly_rate"))
        settings.footer_text = request.form.get("footer_text", "").strip()
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        user = db.session.get(User, session["user_id"])
        if username:
            exists = User.query.filter(User.username == username, User.id != user.id).first() or Employee.query.filter_by(username=username).first()
            if exists:
                flash("Esse usuário já existe.", "error")
                return render_template("settings.html", settings=settings, user=user)
            user.username = username
        if password:
            if len(password) < 4:
                flash("A nova senha precisa ter pelo menos 4 caracteres.", "error")
                return render_template("settings.html", settings=settings, user=user)
            user.password_hash = generate_password_hash(password)
        db.session.commit()
        flash("Configurações salvas.", "success")
        return redirect(url_for("settings"))
    user = db.session.get(User, session["user_id"])
    return render_template("settings.html", settings=settings, user=user)


@app.route("/backup/download")
@admin_required
def backup_download():
    db.session.commit()
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    backup_path = os.path.join(DATA_DIR, f"backup_guilherme_eletrica_{stamp}.zip")
    with zipfile.ZipFile(backup_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(DB_PATH, arcname="guilherme_eletrica.db")
        if os.path.isdir(UPLOAD_DIR):
            for root, _, files in os.walk(UPLOAD_DIR):
                for filename in files:
                    full = os.path.join(root, filename)
                    rel = os.path.relpath(full, UPLOAD_DIR)
                    zf.write(full, arcname=os.path.join("uploads", rel))
    return send_file(backup_path, as_attachment=True, download_name=os.path.basename(backup_path))


@app.route("/health")
def health():
    return {"status": "ok", "time": datetime.utcnow().isoformat() + "Z"}


with app.app_context():
    db.create_all()
    migrate_schema()
    repair_financial_history()
    ensure_vapid_keys()

start_daily_notification_scheduler()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")), debug=os.getenv("FLASK_DEBUG") == "1")
