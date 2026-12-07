import os
import hashlib
import hmac
import secrets
import smtplib
import urllib.parse
import urllib.request
import urllib.error
import base64
import csv
import io
import mimetypes
import json
from email.message import EmailMessage
from datetime import datetime, timedelta, date
from decimal import Decimal, InvalidOperation
from functools import wraps

from flask import Flask, abort, flash, redirect, render_template, request, url_for, send_file
from flask_login import (
    LoginManager, UserMixin, current_user, login_required, login_user, logout_user
)
from flask_sqlalchemy import SQLAlchemy
from flask_wtf.csrf import CSRFProtect
from werkzeug.security import check_password_hash, generate_password_hash

app = Flask(__name__)

# Vercel functions run from a read-only directory. Use Supabase/Postgres for
# persistent data; keep only the local-development fallback in writable /tmp.
database_url = os.environ.get("DATABASE_URL", "sqlite:////tmp/biashara.db").strip()
if database_url.startswith("postgres://"):
    database_url = database_url.replace("postgres://", "postgresql+psycopg://", 1)
elif database_url.startswith("postgresql://"):
    # requirements.txt installs psycopg v3, so select its SQLAlchemy driver.
    database_url = database_url.replace("postgresql://", "postgresql+psycopg://", 1)

app.config.update(
    SECRET_KEY=os.environ.get("SECRET_KEY") or "local-development-key-change-before-deploying",
    SQLALCHEMY_DATABASE_URI=database_url,
    SQLALCHEMY_TRACK_MODIFICATIONS=False,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "false").lower() == "true",
    REMEMBER_COOKIE_HTTPONLY=True,
    REMEMBER_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "false").lower() == "true",
)

db = SQLAlchemy(app)
csrf = CSRFProtect(app)
login_manager = LoginManager(app)
login_manager.login_view = "login"
login_manager.login_message = "Please sign in to continue."
login_manager.login_message_category = "info"


class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    business_name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(255), unique=True, nullable=False, index=True)
    phone = db.Column(db.String(32), unique=True, nullable=True, index=True)
    phone_verified = db.Column(db.Boolean, nullable=False, default=False)
    password_hash = db.Column(db.String(255), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)


class PasswordResetCode(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    code_hash = db.Column(db.String(64), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False)
    used_at = db.Column(db.DateTime, nullable=True)
    attempts = db.Column(db.Integer, nullable=False, default=0)
    user = db.relationship("User")


class Product(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    name = db.Column(db.String(120), nullable=False)
    sku = db.Column(db.String(60), nullable=True)
    quantity = db.Column(db.Integer, nullable=False, default=0)
    cost_price = db.Column(db.Numeric(12, 2), nullable=False)
    selling_price = db.Column(db.Numeric(12, 2), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class Sale(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    product_id = db.Column(db.Integer, db.ForeignKey("product.id"), nullable=False)
    product_name = db.Column(db.String(120), nullable=False)
    quantity = db.Column(db.Integer, nullable=False)
    unit_price = db.Column(db.Numeric(12, 2), nullable=False)
    unit_cost = db.Column(db.Numeric(12, 2), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    @property
    def revenue(self):
        return self.unit_price * self.quantity

    @property
    def cost_of_goods(self):
        return self.unit_cost * self.quantity

    @property
    def gross_profit(self):
        return self.revenue - self.cost_of_goods


class Expense(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    title = db.Column(db.String(120), nullable=False)
    category = db.Column(db.String(60), nullable=False)
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    notes = db.Column(db.String(500), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class BusinessContact(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    kind = db.Column(db.String(20), nullable=False)  # customer or supplier
    name = db.Column(db.String(120), nullable=False)
    phone = db.Column(db.String(32), nullable=True)
    email = db.Column(db.String(255), nullable=True)
    notes = db.Column(db.String(500), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class MonthlyBudget(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    month = db.Column(db.String(7), nullable=False)  # YYYY-MM
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    __table_args__ = (db.UniqueConstraint("user_id", "month", name="uq_budget_user_month"),)


class ProductPhoto(db.Model):
    """Persistent image URL for a product, stored separately to avoid altering existing tables."""
    id = db.Column(db.Integer, primary_key=True)
    product_id = db.Column(db.Integer, db.ForeignKey("product.id", ondelete="CASCADE"), nullable=False, unique=True, index=True)
    image_url = db.Column(db.String(1000), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    product = db.relationship("Product", backref=db.backref("photo", uselist=False, cascade="all, delete-orphan"))



class MpesaPayment(db.Model):
    """A single STK Push collection attempt; status changes only from Safaricom callback."""
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    phone = db.Column(db.String(16), nullable=False)
    amount = db.Column(db.Integer, nullable=False)
    account_reference = db.Column(db.String(32), nullable=False)
    merchant_request_id = db.Column(db.String(100), nullable=True, index=True)
    checkout_request_id = db.Column(db.String(100), nullable=True, unique=True, index=True)
    status = db.Column(db.String(20), nullable=False, default="pending")
    result_code = db.Column(db.String(20), nullable=True)
    result_description = db.Column(db.String(255), nullable=True)
    mpesa_receipt = db.Column(db.String(40), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    completed_at = db.Column(db.DateTime, nullable=True)


class CreditAccount(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    kind = db.Column(db.String(20), nullable=False)  # receivable or payable
    party_name = db.Column(db.String(120), nullable=False)
    description = db.Column(db.String(160), nullable=False)
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    paid_amount = db.Column(db.Numeric(12, 2), nullable=False, default=0)
    due_date = db.Column(db.Date, nullable=True)
    notes = db.Column(db.String(500), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    @property
    def balance(self):
        return self.amount - self.paid_amount

    @property
    def status(self):
        if self.balance <= 0:
            return "Paid"
        if self.due_date and self.due_date < date.today():
            return "Overdue"
        return "Open"


@app.after_request
def add_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault("Content-Security-Policy", "default-src 'self'; base-uri 'self'; object-src 'none'; frame-ancestors 'none'; form-action 'self';")
    if request.path in {"/login", "/register", "/forgot-password", "/reset-password"}:
        response.headers.setdefault("Cache-Control", "no-store")
    return response


@login_manager.user_loader
def load_user(user_id):
    return db.session.get(User, int(user_id))


def money(value):
    return Decimal(str(value or 0)).quantize(Decimal("0.01"))


def positive_amount(raw, field_name):
    try:
        value = Decimal(raw)
    except (InvalidOperation, TypeError):
        raise ValueError(f"Enter a valid {field_name}.")
    if not value.is_finite() or value <= 0:
        raise ValueError(f"{field_name.capitalize()} must be greater than zero.")
    return value.quantize(Decimal("0.01"))


@app.context_processor
def inject_helpers():
    return {"money": money, "now_year": datetime.utcnow().year}


@app.get("/")
def index():
    if current_user.is_authenticated:
        return redirect(url_for("dashboard"))
    return render_template("landing.html")


@app.route("/register", methods=["GET", "POST"])
def register():
    if current_user.is_authenticated:
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        business_name = request.form.get("business_name", "").strip()
        email = request.form.get("email", "").strip().lower()
        phone = request.form.get("phone", "").strip() or None
        password = request.form.get("password", "")
        if not business_name or len(business_name) > 120:
            flash("Enter a business name (up to 120 characters).", "error")
        elif not email or len(email) > 255 or "@" not in email:
            flash("Enter a valid email address.", "error")
        elif phone and (len(phone) > 32 or not phone.startswith("+") or not phone[1:].isdigit()):
            flash("Enter a phone number in international format, e.g. +254712345678.", "error")
        elif phone and User.query.filter_by(phone=phone).first():
            flash("That phone number is already linked to an account.", "error")
        elif len(password) < 10:
            flash("Use a password with at least 10 characters.", "error")
        elif User.query.filter_by(email=email).first():
            flash("An account with that email already exists. Please sign in.", "error")
        else:
            user = User(business_name=business_name, email=email, phone=phone)
            user.set_password(password)
            db.session.add(user)
            db.session.commit()
            login_user(user)
            flash("Your business workspace is ready. Let's get started!", "success")
            return redirect(url_for("dashboard"))
    return render_template("auth.html", mode="register")


@app.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        user = User.query.filter_by(email=email).first()
        if user and user.check_password(password):
            login_user(user)
            return redirect(request.args.get("next") if request.args.get("next", "").startswith("/") and not request.args.get("next", "").startswith("//") else url_for("dashboard"))
        flash("Email or password was incorrect.", "error")
    return render_template("auth.html", mode="login")



def deliver_reset_code(user, code, channel):
    """Send reset codes through configured SMTP or Twilio; never expose them in responses."""
    if channel == "phone" and user.phone:
        sid = os.environ.get("TWILIO_ACCOUNT_SID", "").strip()
        token = os.environ.get("TWILIO_AUTH_TOKEN", "").strip()
        from_number = os.environ.get("TWILIO_FROM_NUMBER", "").strip()
        if not (sid and token and from_number):
            app.logger.warning("Password reset SMS is not configured.")
            return False
        payload = urllib.parse.urlencode({"To": user.phone, "From": from_number,
                                          "Body": f"Your BiasharaSmart password reset code is {code}. It expires in 10 minutes."}).encode()
        auth = base64.b64encode(f"{sid}:{token}".encode()).decode()
        req = urllib.request.Request(
            f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json",
            data=payload, headers={"Authorization": f"Basic {auth}"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as response:
                return 200 <= response.status < 300
        except Exception:
            app.logger.exception("Password reset SMS delivery failed.")
            return False
    if channel != "email" or not user.email:
        return False
    host = os.environ.get("SMTP_HOST", "").strip()
    sender = os.environ.get("SMTP_FROM", os.environ.get("SMTP_USERNAME", "")).strip()
    if not (host and sender and user.email):
        app.logger.warning("Password reset email is not configured.")
        return False
    message = EmailMessage()
    message["Subject"] = "Your BiasharaSmart password reset code"
    message["From"] = sender
    message["To"] = user.email
    message.set_content(f"Your password reset code is {code}. It expires in 10 minutes. If you did not request this, ignore this email.")
    try:
        port = int(os.environ.get("SMTP_PORT", "587"))
        with smtplib.SMTP(host, port, timeout=10) as server:
            server.starttls()
            username = os.environ.get("SMTP_USERNAME", "").strip()
            password = os.environ.get("SMTP_PASSWORD", "")
            if username:
                server.login(username, password)
            server.send_message(message)
        return True
    except Exception:
        app.logger.exception("Password reset email delivery failed.")
        return False


@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "POST":
        identifier = request.form.get("identifier", "").strip()
        user = User.query.filter(
            db.or_(User.email == identifier.lower(), User.phone == identifier)
        ).first() if identifier else None
        channel = "email" if user and user.email == identifier.lower() else "phone"
        now = datetime.utcnow()
        # Keep responses identical for known and unknown accounts.
        if user and (channel != "phone" or user.phone_verified):
            recent_count = PasswordResetCode.query.filter(
                PasswordResetCode.user_id == user.id,
                PasswordResetCode.created_at >= now - timedelta(hours=1)
            ).count()
            recent_code = PasswordResetCode.query.filter_by(user_id=user.id, used_at=None).order_by(
                PasswordResetCode.created_at.desc()).first()
            if recent_count < 3 and not (recent_code and recent_code.created_at >= now - timedelta(seconds=60)):
                code = f"{secrets.randbelow(1_000_000):06d}"
                reset = PasswordResetCode(
                    user_id=user.id,
                    code_hash=hmac.new(app.config["SECRET_KEY"].encode(), code.encode(), hashlib.sha256).hexdigest(),
                    created_at=now,
                    expires_at=now + timedelta(minutes=10),
                )
                db.session.add(reset)
                db.session.commit()
                if not deliver_reset_code(user, code, channel):
                    # Do not pretend delivery succeeded; keep the public response generic.
                    app.logger.error("A password reset code could not be delivered for user id %s.", user.id)
        flash("If the account matches the details provided, a reset code will be sent using its registered contact. Check your inbox or messages.", "info")
        return redirect(url_for("reset_password"))
    return render_template("forgot_password.html")


@app.route("/reset-password", methods=["GET", "POST"])
def reset_password():
    if request.method == "POST":
        identifier = request.form.get("identifier", "").strip()
        code = request.form.get("code", "").strip()
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")
        user = User.query.filter(
            db.or_(User.email == identifier.lower(), User.phone == identifier)
        ).first() if identifier else None
        reset = PasswordResetCode.query.filter_by(user_id=user.id, used_at=None).order_by(
            PasswordResetCode.created_at.desc()).first() if user else None
        expected_hash = hmac.new(app.config["SECRET_KEY"].encode(), code.encode(), hashlib.sha256).hexdigest()
        valid_code = bool(reset and reset.expires_at >= datetime.utcnow() and reset.attempts < 5 and
                          secrets.compare_digest(reset.code_hash, expected_hash))
        if reset and not valid_code:
            reset.attempts += 1
            if reset.attempts >= 5:
                reset.used_at = datetime.utcnow()
            db.session.commit()
        if not valid_code:
            flash("The reset details are invalid or expired. Request a new code and try again.", "error")
        elif len(password) < 10 or password != confirm:
            flash("Use a password of at least 10 characters and make sure both password fields match.", "error")
        else:
            user.set_password(password)
            reset.used_at = datetime.utcnow()
            db.session.query(PasswordResetCode).filter(
                PasswordResetCode.user_id == user.id,
                PasswordResetCode.id != reset.id,
                PasswordResetCode.used_at.is_(None)
            ).update({PasswordResetCode.used_at: datetime.utcnow()})
            db.session.commit()
            flash("Your password has been reset. Please sign in with your new password.", "success")
            return redirect(url_for("login"))
    return render_template("reset_password.html")



@app.post("/logout")
@login_required
def logout():
    logout_user()
    flash("You have been signed out.", "success")
    return redirect(url_for("index"))


@app.get("/dashboard")
@login_required
def dashboard():
    products = Product.query.filter_by(user_id=current_user.id).all()
    sales = Sale.query.filter_by(user_id=current_user.id).order_by(Sale.created_at.desc()).limit(6).all()
    expenses = Expense.query.filter_by(user_id=current_user.id).order_by(Expense.created_at.desc()).limit(5).all()
    all_sales = Sale.query.filter_by(user_id=current_user.id).all()
    all_expenses = Expense.query.filter_by(user_id=current_user.id).all()
    revenue = sum((sale.revenue for sale in all_sales), Decimal("0.00"))
    cogs = sum((sale.cost_of_goods for sale in all_sales), Decimal("0.00"))
    expense_total = sum((item.amount for item in all_expenses), Decimal("0.00"))
    low_stock = sum(1 for product in products if product.quantity <= 5)
    return render_template(
        "dashboard.html", products=products, sales=sales, expenses=expenses,
        revenue=revenue, cogs=cogs, gross_profit=revenue-cogs,
        expense_total=expense_total, net_profit=revenue-cogs-expense_total,
        stock_value=sum((p.cost_price * p.quantity for p in products), Decimal("0.00")),
        low_stock=low_stock,
    )




PRODUCT_PHOTO_BUCKET = "product-photos"

def store_product_photo(product_id, file_bytes, content_type):
    """Upload an image to a public Supabase Storage bucket; credentials stay server-side."""
    supabase_url = os.environ.get("SUPABASE_URL", "").rstrip("/")
    service_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    if not supabase_url or not service_key:
        raise RuntimeError("Supabase Storage credentials are not configured.")
    extensions = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
    extension = extensions[content_type]
    object_path = f"{product_id}/{secrets.token_hex(12)}.{extension}"
    bucket_url = f"{supabase_url}/storage/v1/bucket"
    bucket_payload = b'{"id":"product-photos","name":"product-photos","public":true,"file_size_limit":5242880,"allowed_mime_types":["image/jpeg","image/png","image/webp"]}'
    bucket_request = urllib.request.Request(bucket_url, data=bucket_payload, method="POST", headers={
        "Authorization": f"Bearer {service_key}", "apikey": service_key, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(bucket_request, timeout=12):
            pass
    except urllib.error.HTTPError as exc:
        # 409 means the bucket already exists; any other error is a real setup problem.
        if exc.code != 409:
            raise RuntimeError(f"Could not prepare photo storage (HTTP {exc.code}).") from exc
    upload_url = f"{supabase_url}/storage/v1/object/{PRODUCT_PHOTO_BUCKET}/{urllib.parse.quote(object_path, safe='/')}"
    upload_request = urllib.request.Request(upload_url, data=file_bytes, method="POST", headers={
        "Authorization": f"Bearer {service_key}", "apikey": service_key,
        "Content-Type": content_type, "x-upsert": "false"})
    with urllib.request.urlopen(upload_request, timeout=25) as response:
        if response.status not in (200, 201):
            raise RuntimeError("Supabase Storage did not accept the product photo.")
    return f"{supabase_url}/storage/v1/object/public/{PRODUCT_PHOTO_BUCKET}/{urllib.parse.quote(object_path, safe='/')}"

@app.route("/products", methods=["GET", "POST"])
@login_required
def products():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        sku = request.form.get("sku", "").strip()[:60] or None
        photo = request.files.get("photo")
        try:
            quantity = int(request.form.get("quantity", "0"))
            cost_price = positive_amount(request.form.get("cost_price", ""), "cost price")
            selling_price = positive_amount(request.form.get("selling_price", ""), "selling price")
            if not name or len(name) > 120:
                raise ValueError("Enter a product name (up to 120 characters).")
            if quantity < 0 or quantity > 100000000:
                raise ValueError("Stock quantity cannot be negative.")
            if photo and photo.filename:
                if photo.mimetype not in {"image/jpeg", "image/png", "image/webp"}:
                    raise ValueError("Choose a JPG, PNG or WEBP product photo.")
                photo_bytes = photo.read(5 * 1024 * 1024 + 1)
                if len(photo_bytes) > 5 * 1024 * 1024:
                    raise ValueError("The product photo must be 5 MB or smaller.")
                signatures = {"image/jpeg": photo_bytes.startswith(b"\xff\xd8\xff"),
                              "image/png": photo_bytes.startswith(b"\x89PNG\r\n\x1a\n"),
                              "image/webp": len(photo_bytes) >= 12 and photo_bytes[:4] == b"RIFF" and photo_bytes[8:12] == b"WEBP"}
                if not signatures.get(photo.mimetype, False):
                    raise ValueError("The selected file is not a valid JPG, PNG or WEBP image.")
            else:
                photo_bytes = None
            product = Product(user_id=current_user.id, name=name, sku=sku, quantity=quantity,
                              cost_price=cost_price, selling_price=selling_price)
            db.session.add(product)
            db.session.commit()
            if photo_bytes:
                try:
                    image_url = store_product_photo(product.id, photo_bytes, photo.mimetype)
                    db.session.add(ProductPhoto(product_id=product.id, image_url=image_url))
                    db.session.commit()
                    flash("Product and photo added to your inventory.", "success")
                except Exception:
                    db.session.rollback()
                    app.logger.exception("Product photo upload failed for product id %s", product.id)
                    flash("Product added, but its photo could not be uploaded. Check the Supabase Storage setup and try again.", "warning")
            else:
                flash("Product added to your inventory.", "success")
            return redirect(url_for("products"))
        except (ValueError, TypeError) as exc:
            db.session.rollback()
            flash(str(exc), "error")
    items = Product.query.filter_by(user_id=current_user.id).order_by(Product.name.asc()).all()
    return render_template("products.html", products=items)


@app.route("/sales", methods=["GET", "POST"])
@login_required
def sales():
    if request.method == "POST":
        try:
            product_id = int(request.form.get("product_id", "0"))
            quantity = int(request.form.get("quantity", "0"))
            product = Product.query.filter_by(id=product_id, user_id=current_user.id).first()
            if not product:
                raise ValueError("Choose one of your own products.")
            if quantity <= 0:
                raise ValueError("Quantity must be at least 1.")
            if quantity > product.quantity:
                raise ValueError(f"Only {product.quantity} unit(s) are currently in stock.")
            sale = Sale(user_id=current_user.id, product_id=product.id, product_name=product.name,
                        quantity=quantity, unit_price=product.selling_price, unit_cost=product.cost_price)
            product.quantity -= quantity
            db.session.add(sale)
            db.session.commit()
            flash("Sale recorded and stock updated.", "success")
            return redirect(url_for("sales"))
        except (ValueError, TypeError):
            db.session.rollback()
            flash(str(__import__("sys").exc_info()[1]), "error")
    products_list = Product.query.filter_by(user_id=current_user.id).filter(Product.quantity > 0).order_by(Product.name.asc()).all()
    sales_list = Sale.query.filter_by(user_id=current_user.id).order_by(Sale.created_at.desc()).limit(100).all()
    return render_template("sales.html", products=products_list, sales=sales_list)


@app.route("/expenses", methods=["GET", "POST"])
@login_required
def expenses():
    if request.method == "POST":
        title = request.form.get("title", "").strip()
        category = request.form.get("category", "Other").strip()
        notes = request.form.get("notes", "").strip()[:500] or None
        try:
            amount = positive_amount(request.form.get("amount", ""), "amount")
            if not title or len(title) > 120:
                raise ValueError("Enter an expense description (up to 120 characters).")
            if category not in {"Rent", "Transport", "Utilities", "Wages", "Marketing", "Supplies", "Other"}:
                category = "Other"
            db.session.add(Expense(user_id=current_user.id, title=title, category=category,
                                   amount=amount, notes=notes))
            db.session.commit()
            flash("Expense saved.", "success")
            return redirect(url_for("expenses"))
        except (ValueError, TypeError):
            db.session.rollback()
            flash(str(__import__("sys").exc_info()[1]), "error")
    expenses_list = Expense.query.filter_by(user_id=current_user.id).order_by(Expense.created_at.desc()).limit(100).all()
    return render_template("expenses.html", expenses=expenses_list)


@app.get("/advisor")
@login_required
def advisor():
    products = Product.query.filter_by(user_id=current_user.id).all()
    sales = Sale.query.filter_by(user_id=current_user.id).all()
    expenses = Expense.query.filter_by(user_id=current_user.id).all()
    revenue = sum((x.revenue for x in sales), Decimal("0.00"))
    cogs = sum((x.cost_of_goods for x in sales), Decimal("0.00"))
    expense_total = sum((x.amount for x in expenses), Decimal("0.00"))
    insights = []
    if not sales:
        insights.append(("Start with sales records", "Record each sale so the platform can calculate real revenue, margins and product demand.", "info"))
    else:
        profit = revenue - cogs - expense_total
        insights.append(("Your recorded operating result", f"KSh {profit:,.2f} after recorded product costs and expenses. This estimate excludes taxes and costs you have not entered.", "good" if profit >= 0 else "warning"))
        if revenue > 0:
            margin = ((revenue-cogs)/revenue)*100
            insights.append(("Gross margin", f"{margin:.1f}% of recorded sales revenue remains after product costs, before operating expenses.", "good" if margin >= 25 else "warning"))
    low = [p for p in products if p.quantity <= 5]
    if low:
        names = ", ".join(p.name for p in low[:5])
        insights.append(("Review low stock", f"{len(low)} product(s) have 5 or fewer units: {names}. Check supplier lead times before restocking.", "warning"))
    else:
        insights.append(("Stock levels", "No products are currently at or below the 5-unit low-stock threshold.", "good"))
    ranked = {}
    for sale in sales:
        ranked[sale.product_name] = ranked.get(sale.product_name, 0) + sale.quantity
    if ranked:
        best = max(ranked, key=ranked.get)
        insights.append(("Top seller", f"{best} has the highest recorded unit sales ({ranked[best]} units). Check its margin before prioritising more stock.", "good"))
    if expenses:
        categories = {}
        for expense in expenses:
            categories[expense.category] = categories.get(expense.category, Decimal("0.00")) + expense.amount
        top_category = max(categories, key=categories.get)
        insights.append(("Largest recorded expense category", f"{top_category}: KSh {categories[top_category]:,.2f}. Review the entries to see whether any costs can be reduced.", "info"))
    return render_template("advisor.html", insights=insights, revenue=revenue, expense_total=expense_total,
                           profit=revenue-cogs-expense_total, sales_count=len(sales), product_count=len(products))


@app.get("/reports")
@login_required
def reports():
    sales = Sale.query.filter_by(user_id=current_user.id).order_by(Sale.created_at.desc()).limit(500).all()
    expenses = Expense.query.filter_by(user_id=current_user.id).order_by(Expense.created_at.desc()).limit(500).all()
    revenue = sum((x.revenue for x in sales), Decimal("0.00"))
    cogs = sum((x.cost_of_goods for x in sales), Decimal("0.00"))
    expense_total = sum((x.amount for x in expenses), Decimal("0.00"))
    return render_template("reports.html", sales=sales[:10], expenses=expenses[:10], revenue=revenue,
                           gross_profit=revenue-cogs, expense_total=expense_total,
                           net_profit=revenue-cogs-expense_total)


@app.get("/reports.csv")
@login_required
def reports_csv():
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Type", "Date", "Description", "Quantity", "Revenue/Amount KES", "Cost KES", "Gross profit KES"])
    for sale in Sale.query.filter_by(user_id=current_user.id).order_by(Sale.created_at.asc()).all():
        writer.writerow(["Sale", sale.created_at.isoformat(), sale.product_name, sale.quantity,
                         str(sale.revenue), str(sale.cost_of_goods), str(sale.gross_profit)])
    for expense in Expense.query.filter_by(user_id=current_user.id).order_by(Expense.created_at.asc()).all():
        writer.writerow(["Expense", expense.created_at.isoformat(), f"{expense.title} ({expense.category})", "",
                         str(expense.amount), "", ""])
    response = app.response_class(output.getvalue(), mimetype="text/csv")
    response.headers["Content-Disposition"] = "attachment; filename=biashara-business-report.csv"
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/contacts", methods=["GET", "POST"])
@login_required
def contacts():
    if request.method == "POST":
        kind = request.form.get("kind", "")
        name = request.form.get("name", "").strip()
        phone = request.form.get("phone", "").strip()[:32] or None
        email = request.form.get("email", "").strip()[:255] or None
        notes = request.form.get("notes", "").strip()[:500] or None
        if kind not in {"customer", "supplier"} or not name or len(name) > 120:
            flash("Choose customer or supplier and enter a valid name.", "error")
        else:
            db.session.add(BusinessContact(user_id=current_user.id, kind=kind, name=name,
                                           phone=phone, email=email, notes=notes))
            db.session.commit()
            flash(f"{kind.title()} saved.", "success")
            return redirect(url_for("contacts"))
    items = BusinessContact.query.filter_by(user_id=current_user.id).order_by(BusinessContact.name.asc()).all()
    return render_template("contacts.html", contacts=items)


@app.route("/finance", methods=["GET", "POST"])
@login_required
def finance():
    month = datetime.utcnow().strftime("%Y-%m")
    if request.method == "POST":
        raw_month = request.form.get("month", "")
        try:
            datetime.strptime(raw_month, "%Y-%m")
            amount = positive_amount(request.form.get("amount", ""), "monthly budget")
            budget = MonthlyBudget.query.filter_by(user_id=current_user.id, month=raw_month).first()
            if budget:
                budget.amount = amount
            else:
                db.session.add(MonthlyBudget(user_id=current_user.id, month=raw_month, amount=amount))
            db.session.commit()
            flash("Monthly expense budget saved.", "success")
            return redirect(url_for("finance"))
        except (ValueError, TypeError):
            db.session.rollback()
            flash("Enter a valid month and a budget greater than zero.", "error")
    budgets = MonthlyBudget.query.filter_by(user_id=current_user.id).order_by(MonthlyBudget.month.desc()).limit(12).all()
    current_budget = MonthlyBudget.query.filter_by(user_id=current_user.id, month=month).first()
    start = datetime.strptime(month + "-01", "%Y-%m-%d")
    next_month = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
    spent = sum((e.amount for e in Expense.query.filter(Expense.user_id == current_user.id,
                Expense.created_at >= start, Expense.created_at < next_month).all()), Decimal("0.00"))
    budget_amount = current_budget.amount if current_budget else Decimal("0.00")
    return render_template("finance.html", budgets=budgets, month=month, spent=spent,
                           budget_amount=budget_amount, remaining=budget_amount-spent)



@app.route("/credit", methods=["GET", "POST"])
@login_required
def credit():
    if request.method == "POST":
        kind = request.form.get("kind", "")
        party = request.form.get("party_name", "").strip()
        description = request.form.get("description", "").strip()
        due_raw = request.form.get("due_date", "").strip()
        notes = request.form.get("notes", "").strip()[:500] or None
        try:
            amount = positive_amount(request.form.get("amount", ""), "amount")
            due_date = datetime.strptime(due_raw, "%Y-%m-%d").date() if due_raw else None
            if kind not in {"receivable", "payable"}:
                raise ValueError("Choose money owed to you or money you owe.")
            if not party or len(party) > 120 or not description or len(description) > 160:
                raise ValueError("Enter a valid person/business and description.")
            db.session.add(CreditAccount(user_id=current_user.id, kind=kind, party_name=party,
                                         description=description, amount=amount,
                                         due_date=due_date, notes=notes))
            db.session.commit()
            flash("Credit record saved.", "success")
            return redirect(url_for("credit"))
        except (ValueError, TypeError):
            db.session.rollback()
            flash("Check the amount, date and required details, then try again.", "error")
    records = CreditAccount.query.filter_by(user_id=current_user.id).order_by(CreditAccount.created_at.desc()).all()
    receivable = sum((x.balance for x in records if x.kind == "receivable"), Decimal("0.00"))
    payable = sum((x.balance for x in records if x.kind == "payable"), Decimal("0.00"))
    return render_template("credit.html", records=records, receivable=receivable, payable=payable)


@app.post("/credit/<int:record_id>/payment")
@login_required
def credit_payment(record_id):
    record = CreditAccount.query.filter_by(id=record_id, user_id=current_user.id).first_or_404()
    try:
        amount = positive_amount(request.form.get("amount", ""), "payment")
        if amount > record.balance:
            raise ValueError("Payment cannot exceed the outstanding balance.")
        record.paid_amount = record.paid_amount + amount
        db.session.commit()
        flash("Payment recorded and outstanding balance updated.", "success")
    except (ValueError, TypeError):
        db.session.rollback()
        flash("Enter a valid payment no greater than the outstanding balance.", "error")
    return redirect(url_for("credit"))


@app.get("/reports.xlsx")
@login_required
def reports_xlsx():
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill
    except ImportError:
        abort(503)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Transactions"
    sheet.append(["Type", "Date", "Description", "Quantity", "Revenue / Amount (KES)", "Cost (KES)", "Gross Profit (KES)"])
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="064E3B")
    for sale in Sale.query.filter_by(user_id=current_user.id).order_by(Sale.created_at.asc()).all():
        sheet.append(["Sale", sale.created_at.strftime("%Y-%m-%d"), sale.product_name, sale.quantity,
                      float(sale.revenue), float(sale.cost_of_goods), float(sale.gross_profit)])
    for expense in Expense.query.filter_by(user_id=current_user.id).order_by(Expense.created_at.asc()).all():
        sheet.append(["Expense", expense.created_at.strftime("%Y-%m-%d"), f"{expense.title} ({expense.category})",
                      0, float(expense.amount), 0, 0])
    for column, width in {"A":14,"B":14,"C":34,"D":12,"E":24,"F":16,"G":22}.items():
        sheet.column_dimensions[column].width = width
    output=io.BytesIO()
    workbook.save(output)
    output.seek(0)
    return send_file(output, as_attachment=True, download_name="biashara-business-report.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.get("/reports.pdf")
@login_required
def reports_pdf():
    try:
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import getSampleStyleSheet
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
    except ImportError:
        abort(503)
    sales = Sale.query.filter_by(user_id=current_user.id).order_by(Sale.created_at.asc()).all()
    expenses = Expense.query.filter_by(user_id=current_user.id).order_by(Expense.created_at.asc()).all()
    revenue = sum((x.revenue for x in sales), Decimal("0.00"))
    cogs = sum((x.cost_of_goods for x in sales), Decimal("0.00"))
    expense_total = sum((x.amount for x in expenses), Decimal("0.00"))
    output = io.BytesIO()
    doc = SimpleDocTemplate(output, pagesize=A4, title="Biashara Smart AI Business Report")
    styles = getSampleStyleSheet()
    story = [Paragraph("Biashara Smart AI — Business Report", styles["Title"]),
             Paragraph(f"Business: {current_user.business_name}", styles["Normal"]),
             Paragraph(f"Generated: {datetime.utcnow():%d %b %Y %H:%M} UTC", styles["Normal"]), Spacer(1, 14)]
    summary = [["Metric", "Amount (KES)"], ["Recorded revenue", f"{revenue:,.2f}"],
               ["Cost of goods sold", f"{cogs:,.2f}"], ["Gross profit", f"{revenue-cogs:,.2f}"],
               ["Recorded expenses", f"{expense_total:,.2f}"],
               ["Estimated operating result", f"{revenue-cogs-expense_total:,.2f}"]]
    table = Table(summary, colWidths=[280,150])
    table.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#064E3B")),
                               ("TEXTCOLOR",(0,0),(-1,0),colors.white),("GRID",(0,0),(-1,-1),.4,colors.HexColor("#D7EADF")),
                               ("PADDING",(0,0),(-1,-1),7)]))
    story += [table, Spacer(1, 16), Paragraph("Recent recorded transactions", styles["Heading2"])]
    rows = [["Type","Date","Description","Amount (KES)"]]
    for x in sales[-30:]:
        rows.append(["Sale", x.created_at.strftime("%d %b %Y"), x.product_name[:28], f"{x.revenue:,.2f}"])
    for x in expenses[-30:]:
        rows.append(["Expense", x.created_at.strftime("%d %b %Y"), x.title[:28], f"{x.amount:,.2f}"])
    detail = Table(rows, repeatRows=1, colWidths=[55,80,205,90])
    detail.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#059669")),
                                ("TEXTCOLOR",(0,0),(-1,0),colors.white),("GRID",(0,0),(-1,-1),.3,colors.lightgrey),
                                ("FONTSIZE",(0,0),(-1,-1),8),("PADDING",(0,0),(-1,-1),5)]))
    story.append(detail)
    story.append(Spacer(1,10))
    story.append(Paragraph("This report reflects only transactions entered in this account. It is not an audited financial statement or tax filing.", styles["Italic"]))
    doc.build(story)
    output.seek(0)
    return send_file(output, as_attachment=True, download_name="biashara-business-report.pdf", mimetype="application/pdf")



def normalize_mpesa_phone(raw):
    digits = "".join(ch for ch in (raw or "") if ch.isdigit())
    if digits.startswith("0") and len(digits) == 10:
        digits = "254" + digits[1:]
    elif len(digits) == 9 and digits[0] in {"1", "7"}:
        digits = "254" + digits
    if len(digits) != 12 or not digits.startswith("254") or digits[3] not in {"1", "7"}:
        raise ValueError("Enter a valid Kenyan mobile number, e.g. 0712345678 or 254712345678.")
    return digits


def mpesa_access_token():
    consumer_key = os.environ.get("MPESA_CONSUMER_KEY", "").strip()
    consumer_secret = os.environ.get("MPESA_CONSUMER_SECRET", "").strip()
    if not consumer_key or not consumer_secret:
        raise RuntimeError("Daraja Sandbox Consumer Key and Consumer Secret are not configured in Vercel.")
    auth = base64.b64encode(f"{consumer_key}:{consumer_secret}".encode()).decode()
    req = urllib.request.Request(
        "https://sandbox.safaricom.co.ke/oauth/v1/generate?grant_type=client_credentials",
        headers={"Authorization": f"Basic {auth}", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as response:
        data = json.loads(response.read().decode())
    token = data.get("access_token")
    if not token:
        raise RuntimeError("Daraja did not return an access token.")
    return token


@app.route("/payments", methods=["GET", "POST"])
@login_required
def payments():
    if request.method == "POST":
        payment = None
        try:
            if os.environ.get("MPESA_ENV", "sandbox").strip().lower() != "sandbox":
                raise RuntimeError("This build is configured for Sandbox only. Set MPESA_ENV=sandbox.")
            phone = normalize_mpesa_phone(request.form.get("phone", ""))
            raw_amount = request.form.get("amount", "").strip()
            if not raw_amount.isdigit():
                raise ValueError("Enter a whole-number amount in KSh.")
            amount = int(raw_amount)
            if amount < 1 or amount > 150000:
                raise ValueError("Sandbox test amount must be between KSh 1 and KSh 150,000.")
            shortcode = os.environ.get("MPESA_SHORTCODE", "").strip()
            passkey = os.environ.get("MPESA_PASSKEY", "").strip()
            callback_url = os.environ.get("MPESA_CALLBACK_URL", "").strip()
            if not shortcode or not passkey:
                raise RuntimeError("Add MPESA_SHORTCODE and MPESA_PASSKEY to Vercel Environment Variables.")
            if not callback_url.startswith("https://"):
                raise RuntimeError("Set MPESA_CALLBACK_URL to your public HTTPS callback URL.")
            timestamp = datetime.utcnow().strftime("%Y%m%d%H%M%S")
            password = base64.b64encode(f"{shortcode}{passkey}{timestamp}".encode()).decode()
            reference = f"BS{current_user.id}{secrets.token_hex(3).upper()}"[:12]
            payment = MpesaPayment(user_id=current_user.id, phone=phone, amount=amount,
                                   account_reference=reference, status="initiating")
            db.session.add(payment)
            db.session.commit()
            payload = {
                "BusinessShortCode": shortcode, "Password": password, "Timestamp": timestamp,
                "TransactionType": "CustomerPayBillOnline", "Amount": amount,
                "PartyA": phone, "PartyB": shortcode, "PhoneNumber": phone,
                "CallBackURL": callback_url, "AccountReference": reference,
                "TransactionDesc": "Biashara Smart AI test payment"
            }
            req = urllib.request.Request(
                "https://sandbox.safaricom.co.ke/mpesa/stkpush/v1/processrequest",
                data=json.dumps(payload).encode(),
                headers={"Authorization": f"Bearer {mpesa_access_token()}",
                         "Content-Type": "application/json", "Accept": "application/json"},
                method="POST")
            with urllib.request.urlopen(req, timeout=25) as response:
                result = json.loads(response.read().decode())
            if str(result.get("ResponseCode")) != "0" or not result.get("CheckoutRequestID"):
                payment.status = "failed"
                payment.result_description = str(result.get("ResponseDescription") or result.get("errorMessage") or "Safaricom did not accept the request.")[:255]
                db.session.commit()
                flash("Safaricom did not accept the STK Push request. Check the details and try again.", "error")
            else:
                payment.status = "pending"
                payment.merchant_request_id = str(result.get("MerchantRequestID") or "")[:100] or None
                payment.checkout_request_id = str(result["CheckoutRequestID"])[:100]
                db.session.commit()
                flash("STK Push sent. Check the phone and complete the Sandbox prompt. Status updates after Safaricom's callback.", "success")
            return redirect(url_for("payments"))
        except urllib.error.HTTPError as exc:
            # Safaricom may return useful JSON explaining a 401/403/4xx response.
            try:
                provider_body = exc.read().decode("utf-8", errors="replace")[:800]
            except Exception:
                provider_body = ""
            db.session.rollback()
            if payment is not None and payment.id is not None:
                saved_payment = db.session.get(MpesaPayment, payment.id)
                if saved_payment and saved_payment.status == "initiating":
                    saved_payment.status = "failed"
                    saved_payment.result_description = f"Safaricom HTTP {exc.code}"[:255]
                    db.session.commit()
            app.logger.warning("Daraja Sandbox HTTP %s response: %s", exc.code, provider_body)
            if exc.code in (401, 403):
                flash("Safaricom refused the Sandbox credentials or API access (HTTP %s). Confirm the Consumer Key and Secret are from the same Sandbox app and that the app has the M-Pesa Express product enabled." % exc.code, "error")
            else:
                flash("Safaricom Sandbox returned HTTP %s. Check the Daraja app settings and try again." % exc.code, "error")
        except (ValueError, RuntimeError, urllib.error.URLError, TimeoutError) as exc:
            db.session.rollback()
            if payment is not None and payment.id is not None:
                saved_payment = db.session.get(MpesaPayment, payment.id)
                if saved_payment and saved_payment.status == "initiating":
                    saved_payment.status = "failed"
                    saved_payment.result_description = str(exc)[:255]
                    db.session.commit()
            app.logger.warning("M-Pesa Sandbox request could not be started: %s", str(exc)[:200])
            flash(str(exc) if isinstance(exc, (ValueError, RuntimeError)) else "Could not reach Safaricom Sandbox. Please try again.", "error")
        except Exception:
            db.session.rollback()
            if payment is not None and payment.id is not None:
                saved_payment = db.session.get(MpesaPayment, payment.id)
                if saved_payment and saved_payment.status == "initiating":
                    saved_payment.status = "failed"
                    saved_payment.result_description = "Unexpected error while starting the STK Push request."
                    db.session.commit()
            app.logger.exception("Unexpected M-Pesa Sandbox error.")
            flash("The payment request could not be started. Check the Daraja settings and try again.", "error")
    history = MpesaPayment.query.filter_by(user_id=current_user.id).order_by(MpesaPayment.created_at.desc()).limit(50).all()
    return render_template("payments.html", payments=history)


@app.post("/mpesa/callback")
def mpesa_callback():
    data = request.get_json(silent=True) or {}
    callback = (data.get("Body") or {}).get("stkCallback") or {}
    checkout_id = str(callback.get("CheckoutRequestID") or "")
    if not checkout_id:
        return {"ResultCode": 0, "ResultDesc": "Callback received"}, 200
    payment = MpesaPayment.query.filter_by(checkout_request_id=checkout_id).first()
    if not payment:
        app.logger.warning("M-Pesa callback received for an unknown checkout request.")
        return {"ResultCode": 0, "ResultDesc": "Callback received"}, 200
    if payment.status in {"success", "cancelled", "failed"}:
        return {"ResultCode": 0, "ResultDesc": "Already processed"}, 200
    result_code = str(callback.get("ResultCode", ""))
    payment.result_code = result_code[:20]
    payment.result_description = str(callback.get("ResultDesc") or "")[:255]
    if result_code == "0":
        metadata = (callback.get("CallbackMetadata") or {}).get("Item") or []
        values = {item.get("Name"): item.get("Value") for item in metadata if isinstance(item, dict)}
        try:
            paid_amount = int(values.get("Amount"))
        except (TypeError, ValueError):
            paid_amount = -1
        receipt = str(values.get("MpesaReceiptNumber") or "")[:40]
        callback_phone = str(values.get("PhoneNumber") or "")
        if paid_amount == payment.amount and callback_phone == payment.phone and receipt:
            payment.status = "success"
            payment.mpesa_receipt = receipt
            payment.completed_at = datetime.utcnow()
        else:
            payment.status = "review"
            payment.result_description = "Callback details did not match the saved payment request; manual review required."
            app.logger.error("M-Pesa callback mismatch for payment id %s", payment.id)
    else:
        payment.status = "cancelled" if result_code in {"1032", "1037"} else "failed"
        payment.completed_at = datetime.utcnow()
    db.session.commit()
    return {"ResultCode": 0, "ResultDesc": "Callback processed"}, 200


csrf.exempt(mpesa_callback)


@app.get("/health")
def health():
    return {"status": "ok"}


with app.app_context():
    db.create_all()
    # Add the optional phone column for existing SQLite installations without requiring a data reset.
    inspector = __import__("sqlalchemy").inspect(db.engine)
    if "user" in inspector.get_table_names() and "phone" not in {column["name"] for column in inspector.get_columns("user")}:
        with db.engine.begin() as connection:
            connection.exec_driver_sql('ALTER TABLE "user" ADD COLUMN phone VARCHAR(32)')
    if "user" in inspector.get_table_names() and "phone_verified" not in {column["name"] for column in inspector.get_columns("user")}:
        with db.engine.begin() as connection:
            connection.exec_driver_sql('ALTER TABLE "user" ADD COLUMN phone_verified BOOLEAN NOT NULL DEFAULT FALSE')
    if "password_reset_code" in inspector.get_table_names() and "attempts" not in {column["name"] for column in inspector.get_columns("password_reset_code")}:
        with db.engine.begin() as connection:
            connection.exec_driver_sql("ALTER TABLE password_reset_code ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")


if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG", "false").lower() == "true")
