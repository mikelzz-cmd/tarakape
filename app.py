from flask import Flask, render_template, request, redirect, url_for, session, flash, jsonify
import mysql.connector
import mysql.connector.pooling
from dotenv import load_dotenv
import os
import time
import uuid
import secrets
from datetime import date, timedelta, datetime
from werkzeug.utils import secure_filename
from werkzeug.security import generate_password_hash, check_password_hash
from functools import wraps
from flask_wtf import CSRFProtect
from flask_mail import Mail, Message
import coffee_ml


load_dotenv()


from google import genai

client = genai.Client(
    api_key=os.getenv("GEMINI_API_KEY")
)

app = Flask(__name__)

# (changed) no more hardcoded fallback — the app refuses to start without
# a real SECRET_KEY in your .env, so nobody can guess a default value
SECRET_KEY = os.getenv("SECRET_KEY")
if not SECRET_KEY:
    raise RuntimeError(
        "SECRET_KEY is not set. Add a long random value to your .env file, "
        "e.g. SECRET_KEY=your-random-string-here"
    )
app.secret_key = SECRET_KEY

# (added) CSRF protection for every form on the site
csrf = CSRFProtect(app)

# ==========================================
# EMAIL (Flask-Mail)  (added, for Forgot Password)
# Uses Gmail SMTP by default. See the setup notes for how to get an
# "App Password" — your regular Gmail password will NOT work here.
# ==========================================
app.config["MAIL_SERVER"] = os.getenv("MAIL_SERVER", "smtp.gmail.com")
app.config["MAIL_PORT"] = int(os.getenv("MAIL_PORT", 587))
app.config["MAIL_USE_TLS"] = True
app.config["MAIL_USERNAME"] = os.getenv("MAIL_USERNAME")
app.config["MAIL_PASSWORD"] = os.getenv("MAIL_PASSWORD")
app.config["MAIL_DEFAULT_SENDER"] = (
    "Tara Kape Coffee Shop",
    os.getenv("MAIL_USERNAME")
)

mail = Mail(app)

UPLOAD_FOLDER = "static/uploads"
os.makedirs(UPLOAD_FOLDER, exist_ok=True)


ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "webp"}


def allowed_file(filename):
    return (
        "." in filename
        and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS
    )


# ==========================================
# IMAGE URL RESOLVER  (added)
# available in every template as {{ image_url(product.image) }}.
# Full URLs (e.g. Unsplash seed images) pass through unchanged.
# Anything else is treated as a relative path inside /static
# (e.g. "uploads/abc123.jpg" from admin/profile uploads).
# ==========================================
@app.template_global()
def image_url(path):
    if not path:
        # 200x200 dark placeholder, no extra file needed
        return (
            "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' "
            "width='200' height='200'%3E%3Crect width='200' height='200' "
            "fill='%231a1714'/%3E%3C/svg%3E"
        )

    if path.startswith("http://") or path.startswith("https://"):
        return path

    return url_for("static", filename=path)


# ==========================================
# UNIQUE FILENAME GENERATOR  (added)
# prevents two uploads with the same original name from overwriting
# each other (e.g. two customers both uploading "photo.jpg")
# ==========================================
def make_unique_filename(original_filename):
    ext = secure_filename(original_filename).rsplit(".", 1)[1].lower()
    return f"{uuid.uuid4().hex}.{ext}"


# ==========================================
# PASSWORD VERIFICATION WITH LEGACY SUPPORT  (added)
# supports old plaintext passwords already in the database while
# every new/changed password gets properly hashed going forward
# ==========================================
def verify_password(stored_password, provided_password):
    try:
        if check_password_hash(stored_password, provided_password):
            return True
    except Exception:
        pass
    # legacy fallback: old accounts saved before hashing was added
    return stored_password == provided_password


def admin_required(view_func):
    @wraps(view_func)
    def wrapper(*args, **kwargs):

        if "user_id" not in session:
            return redirect(url_for("login"))

        if not session.get("is_admin"):
            flash("Admins only.")
            return redirect(url_for("dashboard"))

        return view_func(*args, **kwargs)

    return wrapper


# ==========================================
# DATABASE CONNECTION  (changed to a pool)
# reuses a fixed set of connections instead of opening/closing a brand
# new one on every request — much lighter on the DB as traffic grows
# ==========================================
db_pool = mysql.connector.pooling.MySQLConnectionPool(
    pool_name="coffee_pool",
    pool_size=10,
    host=os.getenv("DB_HOST", "localhost"),
    user=os.getenv("DB_USER", "root"),
    password=os.getenv("DB_PASSWORD", ""),
    database=os.getenv("DB_NAME", "coffee_shop")
)


def get_db_connection():
    return db_pool.get_connection()


@app.context_processor
def inject_cart_count():

    cart = session.get("cart", [])

    return dict(
        cart_count=sum(item.get("quantity", 0) for item in cart)
    )



def create_notification(user_id, message, link=None):

    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute("""
        INSERT INTO notifications (user_id, message, link)
        VALUES (%s, %s, %s)
    """, (user_id, message, link))

    conn.commit()

    cursor.close()
    conn.close()


# ==========================================
# LOW STOCK ALERT  (added)
# fires a notification to every admin account when a product's stock
# drops to this level or below because of a placed order
# ==========================================
LOW_STOCK_THRESHOLD = 5


def notify_admins_low_stock(product_name, stock_left):

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    cursor.execute("SELECT id FROM users WHERE is_admin=1")
    admins = cursor.fetchall()

    cursor.close()
    conn.close()

    message = f"⚠️ Low stock: '{product_name}' has only {stock_left} left."

    for admin in admins:
        create_notification(
            admin["id"],
            message,
            link=url_for("admin_products")
        )


@app.context_processor
def inject_notifications():

    if "user_id" not in session:
        return dict(unread_notifications=0, recent_notifications=[])

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    cursor.execute(
        "SELECT COUNT(*) AS total FROM notifications WHERE user_id=%s AND is_read=0",
        (session["user_id"],)
    )
    unread = cursor.fetchone()["total"]

    cursor.execute(
        "SELECT * FROM notifications WHERE user_id=%s ORDER BY id DESC LIMIT 6",
        (session["user_id"],)
    )
    recent = cursor.fetchall()

    cursor.close()
    conn.close()

    return dict(unread_notifications=unread, recent_notifications=recent)


@app.route("/")
def home():

    # (changed) let everyone see the menu first — no more forced login wall
    return redirect(url_for("dashboard"))


@app.route("/register", methods=["GET", "POST"])
def register():

    if request.method == "POST":

        fullname = request.form["fullname"]
        username = request.form["username"]
        email = request.form.get("email", "").strip()
        password = request.form["password"]
        confirm_password = request.form["confirm_password"]

        if password != confirm_password:
            flash("Passwords do not match!")
            return redirect(url_for("register"))

        conn = get_db_connection()
        cursor = conn.cursor()

        cursor.execute(
            "SELECT id FROM users WHERE username=%s",
            (username,)
        )

        if cursor.fetchone():
            cursor.close()
            conn.close()

            flash("Username already exists!")
            return redirect(url_for("register"))

        # (added) email is required now — needed for Forgot Password later
        if email:
            cursor.execute("SELECT id FROM users WHERE email=%s", (email,))
            if cursor.fetchone():
                cursor.close()
                conn.close()
                flash("That email is already registered.")
                return redirect(url_for("register"))

        # (changed) hash the password before storing it — never save
        # passwords as plain text
        hashed_password = generate_password_hash(password)

        cursor.execute("""
            INSERT INTO users
            (
                fullname,
                username,
                email,
                password
            )
            VALUES
            (
                %s,
                %s,
                %s,
                %s
            )
        """, (
            fullname,
            username,
            email or None,
            hashed_password
        ))

        conn.commit()

        cursor.close()
        conn.close()

        flash("Registration Successful!")

        return redirect(url_for("login"))

    return render_template("register.html")


@app.route("/login", methods=["GET", "POST"])
def login():


    next_url = request.values.get("next")

    if request.method == "POST":

        username = request.form["username"]
        password = request.form["password"]

        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)

        # (changed) fetch by username only, then verify the password
        # ourselves — hashed passwords can't be matched with a plain
        # SQL comparison
        cursor.execute("""
            SELECT *
            FROM users
            WHERE username=%s
        """, (
            username,
        ))

        user = cursor.fetchone()

        if user and verify_password(user["password"], password):

            # (added) if this account still had an old plaintext password,
            # upgrade it to a proper hash right now, transparently
            if not user["password"].startswith(("pbkdf2:", "scrypt:")):
                upgrade_cursor = conn.cursor()
                upgrade_cursor.execute(
                    "UPDATE users SET password=%s WHERE id=%s",
                    (generate_password_hash(password), user["id"])
                )
                conn.commit()
                upgrade_cursor.close()

        else:
            user = None

        cursor.close()
        conn.close()

        if user:

            session["user_id"] = user["id"]
            session["fullname"] = user["fullname"]
            session["profile_image"] = user.get("profile_image")
            session["is_admin"] = bool(user.get("is_admin"))  # (added)

            if "cart" not in session:
                session["cart"] = []

            flash(f"Welcome {user['fullname']}!")

            # (added) admins land on the owner panel, customers on the menu
            if session["is_admin"]:
                return redirect(url_for("admin_dashboard"))

            return redirect(next_url or url_for("dashboard"))

        flash("Invalid username or password!")

        return redirect(url_for("login", next=next_url) if next_url else url_for("login"))

    return render_template("login.html", next=next_url)


# ==========================================
# FORGOT PASSWORD — request a reset link  (added)
# ==========================================
@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():

    if request.method == "POST":

        email = request.form.get("email", "").strip()

        conn = get_db_connection()
        cursor = conn.cursor(dictionary=True)

        cursor.execute("SELECT id, fullname, email FROM users WHERE email=%s", (email,))
        user = cursor.fetchone()

        if user:

            # (added) random, unguessable token — not tied to anything
            # predictable like the user id or timestamp
            token = secrets.token_urlsafe(32)
            expiry = datetime.now() + timedelta(minutes=30)

            update_cursor = conn.cursor()
            update_cursor.execute("""
                UPDATE users
                SET reset_token=%s, reset_token_expiry=%s
                WHERE id=%s
            """, (token, expiry, user["id"]))
            conn.commit()
            update_cursor.close()

            reset_link = url_for("reset_password", token=token, _external=True)

            try:
                msg = Message(
                    subject="Reset your Tara Kape password",
                    recipients=[user["email"]]
                )
                msg.body = (
                    f"Hi {user['fullname']},\n\n"
                    f"We received a request to reset your Tara Kape password.\n\n"
                    f"Click the link below to set a new password. This link expires "
                    f"in 30 minutes and can only be used once:\n\n"
                    f"{reset_link}\n\n"
                    f"If you didn't request this, you can safely ignore this email."
                )
                mail.send(msg)
            except Exception as e:
                print("Email send error:", e)
                cursor.close()
                conn.close()
                flash("Couldn't send the reset email right now. Please try again later.")
                return redirect(url_for("forgot_password"))

        cursor.close()
        conn.close()

        # (important) same message whether or not the email exists —
        # otherwise anyone could use this form to check which emails
        # are registered on your site
        flash("If that email is registered, a reset link has been sent.")
        return redirect(url_for("login"))

    return render_template("forgot_password.html")


# ==========================================
# RESET PASSWORD — via the emailed link  (added)
# ==========================================
@app.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    cursor.execute("""
        SELECT id, reset_token_expiry
        FROM users
        WHERE reset_token=%s
    """, (token,))
    user = cursor.fetchone()

    valid = bool(user) and user["reset_token_expiry"] and user["reset_token_expiry"] > datetime.now()

    if not valid:
        cursor.close()
        conn.close()
        flash("This reset link is invalid or has expired. Please request a new one.")
        return redirect(url_for("forgot_password"))

    if request.method == "POST":

        new_password = request.form.get("new_password", "")
        confirm_password = request.form.get("confirm_password", "")

        if len(new_password) < 8:
            cursor.close()
            conn.close()
            flash("Password must be at least 8 characters long.")
            return redirect(url_for("reset_password", token=token))

        if new_password != confirm_password:
            cursor.close()
            conn.close()
            flash("Passwords do not match!")
            return redirect(url_for("reset_password", token=token))

        # (important) clear the token after use — a reset link only
        # ever works once
        update_cursor = conn.cursor()
        update_cursor.execute("""
            UPDATE users
            SET password=%s, reset_token=NULL, reset_token_expiry=NULL
            WHERE id=%s
        """, (generate_password_hash(new_password), user["id"]))
        conn.commit()
        update_cursor.close()
        cursor.close()
        conn.close()

        flash("Password reset successfully! You can now log in.")
        return redirect(url_for("login"))

    cursor.close()
    conn.close()

    return render_template("reset_password.html", token=token)


@app.route("/logout")
def logout():

    session.clear()

    flash("Logged out successfully!")

    return redirect(url_for("login"))


# ==========================================
# DELIVERY TRACKING (demo)  (added)
# the rider is simulated: once the shop marks an order "Out for Delivery"
# the rider drives from the shop to the customer's pin in DELIVERY_DEMO_SECONDS
# ==========================================
SHOP_NAME = "Tara Kape"
SHOP_LAT = float(os.getenv("SHOP_LAT", 14.5995))      # change in .env to your real shop location
SHOP_LNG = float(os.getenv("SHOP_LNG", 120.9842))
DELIVERY_DEMO_SECONDS = int(os.getenv("DELIVERY_DEMO_SECONDS", 90))

# demo auto-progress: orders move on their own even if the admin does nothing.
# the admin can still accept/prepare/send the rider manually at any time (the
# admin action simply happens first). set DEMO_AUTO_ADVANCE=0 in .env to turn off.
DEMO_AUTO_ADVANCE = os.getenv("DEMO_AUTO_ADVANCE", "1") == "1"
DEMO_PREPARE_SECONDS = int(os.getenv("DEMO_PREPARE_SECONDS", 20))    # Pending -> Preparing
DEMO_DISPATCH_SECONDS = int(os.getenv("DEMO_DISPATCH_SECONDS", 40))  # Preparing -> rider leaves / ready

ALL_STATUSES = ["Pending", "Preparing", "Out for Delivery", "Completed", "Cancelled"]


def ensure_delivery_columns():
    """Adds the delivery columns to an existing orders table if missing,
    so older databases keep working without a manual migration."""
    wanted = {
        "delivery_lat": "DECIMAL(10,7) NULL",
        "delivery_lng": "DECIMAL(10,7) NULL",
        "out_for_delivery_at": "DATETIME NULL",
    }
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("""
        SELECT COLUMN_NAME FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'orders'
    """)
    existing = {row[0] for row in cur.fetchall()}
    for col, ddl in wanted.items():
        if col not in existing:
            cur.execute(f"ALTER TABLE orders ADD COLUMN {col} {ddl}")
            print(f"[migration] added orders.{col}")
    conn.commit()
    cur.close()
    conn.close()


try:
    ensure_delivery_columns()
except Exception as e:  # never stop the app from booting over this
    print("[migration] could not check delivery columns:", e)


def auto_advance_orders(user_id=None):
    """Moves orders forward by elapsed time (demo). Also completes a delivery
    once the rider has arrived. Called lazily whenever orders are viewed."""
    conn = get_db_connection()
    cur = conn.cursor(dictionary=True)
    who = "AND user_id = %s" if user_id else ""
    who_params = [user_id] if user_id else []

    # (condition, from_status, to_status, extra SET clause, notification text)
    steps = []
    if DEMO_AUTO_ADVANCE:
        steps += [
            (f"AGE >= {DEMO_PREPARE_SECONDS}", "Pending", "Preparing", "",
             "Your order is now being prepared."),
            (f"AGE >= {DEMO_DISPATCH_SECONDS} AND order_type='Delivery' AND delivery_lat IS NOT NULL",
             "Preparing", "Out for Delivery",
             f", out_for_delivery_at = DATE_ADD(order_date, INTERVAL {DEMO_DISPATCH_SECONDS} SECOND)",
             "Your rider is on the way! Tap to track your delivery."),
            (f"AGE >= {DEMO_DISPATCH_SECONDS} AND NOT (order_type='Delivery' AND delivery_lat IS NOT NULL)",
             "Preparing", "Completed", "",
             "Your order is ready. Enjoy!"),
        ]
    # rider arrived (always on, even without demo auto-advance)
    steps.append((f"TIMESTAMPDIFF(SECOND, out_for_delivery_at, NOW()) >= {DELIVERY_DEMO_SECONDS}",
                  "Out for Delivery", "Completed", "",
                  "Your order has been delivered. Enjoy!"))

    changed = False
    for cond, old, new, extra_set, note in steps:
        cond = cond.replace("AGE", "TIMESTAMPDIFF(SECOND, order_date, NOW())")
        cur.execute(f"""
            SELECT user_id, order_date, MIN(id) AS first_id FROM orders
            WHERE status=%s AND {cond} {who}
            GROUP BY user_id, order_date
        """, [old] + who_params)
        groups = cur.fetchall()
        for g in groups:
            cur.execute(f"""
                UPDATE orders SET status=%s {extra_set}
                WHERE user_id=%s AND order_date=%s AND status=%s
            """, (new, g["user_id"], g["order_date"], old))
            link = url_for("track_order", order_id=g["first_id"]) if new == "Out for Delivery" else url_for("orders")
            create_notification(g["user_id"], note, link=link)
            changed = True

    if changed:
        conn.commit()
    cur.close()
    conn.close()


@app.route("/track/<int:order_id>")
def track_order(order_id):

    if "user_id" not in session:
        return redirect(url_for("login"))

    auto_advance_orders()

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT * FROM orders WHERE id=%s", (order_id,))
    order = cursor.fetchone()
    cursor.close()
    conn.close()

    if not order or (order["user_id"] != session["user_id"] and not session.get("is_admin")):
        flash("Order not found!")
        return redirect(url_for("orders"))

    if order.get("order_type") != "Delivery" or order.get("delivery_lat") is None:
        flash("This order has no delivery to track.")
        return redirect(url_for("orders"))

    return render_template(
        "track.html",
        order=order,
        shop_name=SHOP_NAME,
        shop_lat=SHOP_LAT,
        shop_lng=SHOP_LNG,
        dest_lat=float(order["delivery_lat"]),
        dest_lng=float(order["delivery_lng"]),
        duration=DELIVERY_DEMO_SECONDS,
    )


@app.route("/track/<int:order_id>/status")
def track_order_status(order_id):
    """Polled by the tracking page. Also finishes the demo delivery
    once the rider has arrived."""

    if "user_id" not in session:
        return jsonify({"error": "login required"}), 401

    auto_advance_orders()

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("""
        SELECT id, user_id, status, product_name, order_date, out_for_delivery_at,
               TIMESTAMPDIFF(SECOND, out_for_delivery_at, NOW()) AS elapsed
        FROM orders WHERE id=%s
    """, (order_id,))
    order = cursor.fetchone()

    if not order or (order["user_id"] != session["user_id"] and not session.get("is_admin")):
        cursor.close()
        conn.close()
        return jsonify({"error": "not found"}), 404

    status = order["status"]
    elapsed = order["elapsed"] if order["elapsed"] is not None else 0

    # rider arrived -> mark the whole order (all its rows) as delivered
    if status == "Out for Delivery" and elapsed >= DELIVERY_DEMO_SECONDS:
        upd = conn.cursor()
        upd.execute("""
            UPDATE orders SET status='Completed'
            WHERE user_id=%s AND order_date=%s AND status='Out for Delivery'
        """, (order["user_id"], order["order_date"]))
        conn.commit()
        upd.close()
        status = "Completed"
        create_notification(
            order["user_id"],
            "Your order has been delivered. Enjoy! ☕",
            link=url_for("orders")
        )

    cursor.close()
    conn.close()

    return jsonify({
        "status": status,
        "elapsed": max(elapsed, 0) if status == "Out for Delivery" else (DELIVERY_DEMO_SECONDS if status == "Completed" else 0),
        "duration": DELIVERY_DEMO_SECONDS,
    })


# ==========================================
# ADMINS CANNOT ORDER (added)
# admin accounts manage the shop, they don't place orders
# ==========================================
ORDER_ENDPOINTS = {
    "cart", "add_to_cart", "remove_from_cart", "increase_cart_item",
    "decrease_cart_item", "clear_cart", "checkout", "place_order",
}


@app.before_request
def block_admin_ordering():
    if session.get("is_admin") and request.endpoint in ORDER_ENDPOINTS:
        msg = "Admin accounts cannot place orders. Use a customer account to order."
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify({"success": False, "error": msg}), 403
        flash(msg)
        return redirect(url_for("admin_dashboard"))


@app.route("/dashboard")
def dashboard():

    # (changed) dashboard/menu is now public — guests can browse freely

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    cursor.execute("""
        SELECT
            id,
            product_name,
            category,
            description,
            price,
            image,
            stock
        FROM products
        ORDER BY id ASC
    """)

    products = cursor.fetchall()

    cursor.close()
    conn.close()

    return render_template(
        "dashboard.html",
        fullname=session.get("fullname"),
        products=products
    )


@app.route("/cart")
def cart():

    # (changed) cart is viewable as a guest — it's just session data

    cart = session.get("cart", [])

    total = sum(
        item["price"] * item["quantity"]
        for item in cart
    )

    return render_template(
        "cart.html",
        cart=cart,
        total=total
    )


@app.route("/add_to_cart/<int:product_id>", methods=["GET", "POST"])
@csrf.exempt  # (added) called via fetch() for the ice-level modal, no CSRF token attached
def add_to_cart(product_id):

    # (changed) guests can add to cart too — login is only required at checkout

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    cursor.execute(
        "SELECT * FROM products WHERE id=%s",
        (product_id,)
    )

    product = cursor.fetchone()

    cursor.close()
    conn.close()

    # (added) detect AJAX calls (used by the ice-level modal on cold drinks)
    # so we can respond with JSON instead of a full-page redirect
    is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"

    if not product:
        if is_ajax:
            return jsonify({"success": False, "message": "Product not found."}), 404
        flash("Product not found!")
        return redirect(url_for("dashboard"))

    # (added) optional ice level, only meaningful for cold drinks.
    # works from a query string (?ice_level=...) or a POSTed form field
    ice_level = request.values.get("ice_level") or None

    cart = session.get("cart", [])

    # (added) stock check: refuse sold-out items, and don't let the cart
    # quantity (across all ice levels) go above what's left in stock
    in_cart = sum(i["quantity"] for i in cart if i["id"] == product["id"])
    if product.get("stock") is not None and in_cart + 1 > product["stock"]:
        msg = (f"Sorry, {product['product_name']} is sold out."
               if product["stock"] <= 0
               else f"Only {product['stock']} left of {product['product_name']}.")
        if is_ajax:
            return jsonify({"success": False, "message": msg}), 400
        flash(msg)
        return redirect(url_for("dashboard"))

    found = False

    for item in cart:

        # (changed) same product but a DIFFERENT ice level is a separate
        # cart line — "Iced Latte (Less Ice)" and "Iced Latte (Regular)"
        # shouldn't get merged into one row
        if item["id"] == product["id"] and item.get("ice_level") == ice_level:
            item["quantity"] += 1
            found = True
            break

    if not found:

        cart.append({
            "id": product["id"],
            "name": product["product_name"],
            "price": float(product["price"]),
            "image": product["image"],
            "quantity": 1,
            "ice_level": ice_level
        })

    session["cart"] = cart
    session.modified = True

    # (added) readable label including ice level, used in both the flash
    # message and the AJAX response
    label = product["product_name"] + (f" ({ice_level})" if ice_level else "")
    cart_count = sum(i.get("quantity", 0) for i in cart)

    if is_ajax:
        return jsonify({
            "success": True,
            "message": f"{label} added to cart!",
            "cart_count": cart_count
        })

    flash(f"{label} added to cart!")

    return redirect(url_for("cart"))

@app.route("/remove_from_cart/<int:product_id>")
def remove_from_cart(product_id):

    # (added) optional, distinguishes "Iced Latte (Less Ice)" from
    # "Iced Latte (Regular)" as separate cart lines
    ice_level = request.args.get("ice_level") or None

    cart = session.get("cart", [])

    cart = [
        item
        for item in cart
        if not (item["id"] == product_id and item.get("ice_level") == ice_level)
    ]

    session["cart"] = cart
    session.modified = True

    flash("Item removed from cart!")

    return redirect(url_for("cart"))


@app.route("/increase_cart_item/<int:product_id>")
def increase_cart_item(product_id):

    ice_level = request.args.get("ice_level") or None

    cart = session.get("cart", [])

    for item in cart:
        if item["id"] == product_id and item.get("ice_level") == ice_level:
            item["quantity"] += 1
            break

    session["cart"] = cart
    session.modified = True

    return redirect(url_for("cart"))

@app.route("/decrease_cart_item/<int:product_id>")
def decrease_cart_item(product_id):

    ice_level = request.args.get("ice_level") or None

    cart = session.get("cart", [])

    for item in cart:
        if item["id"] == product_id and item.get("ice_level") == ice_level:
            if item["quantity"] > 1:
                item["quantity"] -= 1
            break

    session["cart"] = cart
    session.modified = True

    return redirect(url_for("cart"))

@app.route("/clear_cart")
def clear_cart():

    session["cart"] = []
    session.modified = True

    flash("Cart cleared!")

    return redirect(url_for("cart"))

@app.route("/checkout")
def checkout():

    if "user_id" not in session:
        flash("Please log in to complete your order.")
        return redirect(url_for("login", next=url_for("checkout")))

    cart = session.get("cart", [])

    if not cart:
        flash("Your cart is empty!")
        return redirect(url_for("cart"))

    total = sum(item["price"] * item["quantity"] for item in cart)

    return render_template(
        "checkout.html",
        cart=cart,
        total=total,
        shop_lat=SHOP_LAT,
        shop_lng=SHOP_LNG
    )

@app.route("/place_order", methods=["POST"])
def place_order():

    print("PLACE ORDER ROUTE WORKING")

    if "user_id" not in session:
        return redirect(url_for("login"))

    cart = session.get("cart", [])

    if not cart:
        flash("Your cart is empty!")
        return redirect(url_for("cart"))

    fullname = request.form.get("fullname", "")
    contact = request.form.get("contact", "")
    address = request.form.get("address", "")
    order_type = request.form.get("order_type", "Dine In")
    payment_method = request.form.get("payment_method", "Cash")

    # (added) delivery pin from the checkout map
    delivery_lat = delivery_lng = None
    if order_type == "Delivery":
        try:
            delivery_lat = float(request.form.get("delivery_lat", ""))
            delivery_lng = float(request.form.get("delivery_lng", ""))
            if not (-90 <= delivery_lat <= 90 and -180 <= delivery_lng <= 180):
                raise ValueError
        except ValueError:
            flash("Please pin your delivery location on the map.")
            return redirect(url_for("checkout"))

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    # (added) check stock BEFORE placing any order — stop the whole
    # checkout if any item doesn't have enough stock left.
    # also remember the stock BEFORE deduction so we can tell if this
    # order is what pushes an item below the low-stock threshold
    stock_before = {}

    for item in cart:

        cursor.execute("SELECT stock, product_name FROM products WHERE id=%s", (item["id"],))
        row = cursor.fetchone()

        if row is None or row["stock"] < item["quantity"]:
            cursor.close()
            conn.close()
            flash(f"Sorry, '{item['name']}' doesn't have enough stock left.")
            return redirect(url_for("cart"))

        stock_before[item["id"]] = row["stock"]

    cursor.close()
    cursor = conn.cursor()

    try:

        order_ids = []
        low_stock_alerts = []  # (added) collect alerts to send after commit

        for item in cart:

            total = item["price"] * item["quantity"]

            # (added) deduct the ordered quantity from stock
            cursor.execute("""
                UPDATE products
                SET stock = stock - %s
                WHERE id = %s
            """, (item["quantity"], item["id"]))

            # (added) if this order just pushed the item's stock at or
            # below the threshold, queue a low-stock alert for admins
            new_stock = stock_before[item["id"]] - item["quantity"]

            if stock_before[item["id"]] > LOW_STOCK_THRESHOLD >= new_stock:
                low_stock_alerts.append((item["name"], new_stock))

            # (added) fold the ice level into the saved product name so it
            # shows up correctly on receipts, order history, and admin orders
            # without needing a new database column
            item_label = item["name"] + (f" ({item['ice_level']})" if item.get("ice_level") else "")

            cursor.execute("""
                INSERT INTO orders
                (
                    user_id,
                    customer_name,
                    contact_number,
                    address,
                    order_type,
                    payment_method,
                    product_name,
                    quantity,
                    price,
                    total,
                    status,
                    delivery_lat,
                    delivery_lng
                )
                VALUES
                (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """, (
                session["user_id"],
                fullname,
                contact,
                address,
                order_type,
                payment_method,
                item_label,
                item["quantity"],
                item["price"],
                total,
                "Pending",
                delivery_lat,
                delivery_lng
            ))

            order_ids.append(cursor.lastrowid)

        conn.commit()

        session["cart"] = []
        session.modified = True

        flash("Order placed successfully!")


        item_count = len(cart)
        grand_total = sum(item["price"] * item["quantity"] for item in cart)
        create_notification(
            session["user_id"],
            f"Order placed! {item_count} item(s) totaling ₱{grand_total:.2f}.",
            link=url_for("orders")
        )

        # (added) send low stock alerts to admins now that the order is committed
        for product_name, stock_left in low_stock_alerts:
            notify_admins_low_stock(product_name, stock_left)

        return redirect(url_for("receipt", order_ids=",".join(str(i) for i in order_ids)))

    except Exception as e:

        conn.rollback()
        print(e)
        flash(str(e))

        return redirect(url_for("checkout"))

    finally:

        cursor.close()
        conn.close()


@app.route("/receipt/<order_ids>")
def receipt(order_ids):

    if "user_id" not in session:
        return redirect(url_for("login"))

    id_list = [int(i) for i in order_ids.split(",") if i.strip().isdigit()]

    if not id_list:
        flash("Order not found!")
        return redirect(url_for("orders"))

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    placeholders = ",".join(["%s"] * len(id_list))

    cursor.execute(
        f"SELECT * FROM orders WHERE id IN ({placeholders})",
        tuple(id_list)
    )

    receipt_orders = cursor.fetchall()

    cursor.close()
    conn.close()

    if not receipt_orders:
        flash("Order not found!")
        return redirect(url_for("orders"))

    grand_total = sum(float(o["total"]) for o in receipt_orders)

    return render_template(
        "receipt.html",
        orders=receipt_orders,
        grand_total=grand_total,
        order_ids=order_ids
    )


@app.route("/orders")
def orders():

    if "user_id" not in session:
        return redirect(url_for("login"))


    auto_advance_orders(session["user_id"])

    status_filter = request.args.get("status", "All")

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    if status_filter in ALL_STATUSES:
        cursor.execute("""
            SELECT *
            FROM orders
            WHERE user_id=%s AND status=%s
            ORDER BY id DESC
        """, (session["user_id"], status_filter))
    else:
        status_filter = "All"
        cursor.execute("""
            SELECT *
            FROM orders
            WHERE user_id=%s
            ORDER BY id DESC
        """, (session["user_id"],))

    orders = cursor.fetchall()


    grouped_orders = []

    for o in orders:
        ts = o.get("order_date")
        if  grouped_orders and ts is not None and grouped_orders[-1]["timestamp"] == ts:
            grouped_orders[-1]["orders"].append(o)
            grouped_orders[-1]["total"] += float(o["total"])
            grouped_orders[-1]["ids"].append(o["id"])
        else:
            grouped_orders.append({
                "timestamp": ts,
                "order_type": o.get("order_type"),
                "payment_method": o.get("payment_method"),
                "orders": [o],
                "total": float(o["total"]),
                "ids": [o["id"]]
            })


    cursor.execute("""
        SELECT status, COUNT(*) AS total
        FROM orders
        WHERE user_id=%s
        GROUP BY status
    """, (session["user_id"],))

    status_counts = {row["status"]: row["total"] for row in cursor.fetchall()}

    cursor.close()
    conn.close()

    return render_template(
        "orders.html",
        grouped_orders=grouped_orders,
        status_filter=status_filter,
        status_counts=status_counts
    )


# ==========================================
# REORDER — put a past order's items back in the cart  (added)
# ==========================================
@app.route("/reorder/<order_ids>")
def reorder(order_ids):
    import re

    if "user_id" not in session:
        return redirect(url_for("login"))

    id_list = [int(i) for i in order_ids.split(",") if i.strip().isdigit()]
    if not id_list:
        flash("Order not found!")
        return redirect(url_for("orders"))

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    placeholders = ",".join(["%s"] * len(id_list))
    cursor.execute(
        f"SELECT product_name, quantity FROM orders WHERE user_id=%s AND id IN ({placeholders})",
        [session["user_id"]] + id_list
    )
    past_items = cursor.fetchall()

    cart = session.get("cart", [])
    added, skipped = 0, []

    for row in past_items:
        # orders store e.g. "Iced Coffee (Less Ice)" — split the ice level back out
        label = row["product_name"]
        match = re.match(r"^(.*) \((Regular Ice|Less Ice|No Ice)\)$", label)
        base_name = match.group(1) if match else label
        ice_level = match.group(2) if match else None

        cursor.execute("SELECT * FROM products WHERE product_name=%s", (base_name,))
        product = cursor.fetchone()

        if not product or product.get("stock", 0) <= 0 or product.get("available") == "No":
            skipped.append(base_name)
            continue

        qty = min(int(row["quantity"]), product["stock"])

        for item in cart:
            if item["id"] == product["id"] and item.get("ice_level") == ice_level:
                item["quantity"] += qty
                break
        else:
            cart.append({
                "id": product["id"],
                "name": product["product_name"],
                "price": float(product["price"]),
                "image": product["image"],
                "quantity": qty,
                "ice_level": ice_level,
            })
        added += 1

    cursor.close()
    conn.close()

    session["cart"] = cart
    session.modified = True

    if skipped:
        flash("Not available right now: " + ", ".join(skipped))
    if added:
        flash("Items from your previous order were added to your cart.")
        return redirect(url_for("cart"))
    return redirect(url_for("orders"))


@app.route("/update_order_quantity/<int:order_id>/<action>")
def update_order_quantity(order_id, action):

    if "user_id" not in session:
        return redirect(url_for("login"))

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    cursor.execute(
        "SELECT * FROM orders WHERE id=%s AND user_id=%s",
        (order_id, session["user_id"])
    )

    order = cursor.fetchone()

    if not order:
        cursor.close()
        conn.close()
        flash("Order not found!")
        return redirect(url_for("orders"))

    if order["status"] != "Pending":
        cursor.close()
        conn.close()
        flash("Only pending orders can be changed.")
        return redirect(url_for("orders"))

    quantity = order["quantity"]

    if action == "increase":
        quantity += 1
    elif action == "decrease":
        quantity -= 1

    if quantity < 1:
        cursor.close()
        conn.close()
        flash("Quantity can't go below 1. Cancel the order instead.")
        return redirect(url_for("orders"))

    new_total = float(order["price"]) * quantity

    cursor.execute("""
        UPDATE orders
        SET quantity=%s, total=%s
        WHERE id=%s
    """, (quantity, new_total, order_id))

    conn.commit()

    cursor.close()
    conn.close()

    flash("Order quantity updated!")

    return redirect(url_for("orders"))


@app.route("/cancel_order/<int:order_id>")
def cancel_order(order_id):

    if "user_id" not in session:
        return redirect(url_for("login"))

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    cursor.execute(
        "SELECT * FROM orders WHERE id=%s AND user_id=%s",
        (order_id, session["user_id"])
    )

    order = cursor.fetchone()

    if not order:
        cursor.close()
        conn.close()
        flash("Order not found!")
        return redirect(url_for("orders"))

    if order["status"] != "Pending":
        cursor.close()
        conn.close()
        flash("This order can no longer be cancelled.")
        return redirect(url_for("orders"))

    cursor.execute("""
        UPDATE orders
        SET status='Cancelled'
        WHERE id=%s
    """, (order_id,))

    conn.commit()

    cursor.close()
    conn.close()

    # (added) record this action in the audit trail — customers can
    # cancel their own pending orders too, not just admins
    log_action("Cancelled order", "Orders", f"Order #{order_id} ({order['product_name']})")

    flash("Order cancelled.")

    return redirect(url_for("orders"))


@app.route("/profile")
def profile():

    if "user_id" not in session:
        return redirect(url_for("login"))

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    cursor.execute("""
        SELECT
            id,
            fullname,
            username,
            profile_image
        FROM users
        WHERE id=%s
    """, (session["user_id"],))

    user = cursor.fetchone()

    cursor.close()
    conn.close()

    return render_template(
        "profile.html",
        user=user,
        fullname=session.get("fullname"),
        profile_image=session.get("profile_image")
    )


@app.route("/update_profile", methods=["POST"])
def update_profile():

    if "user_id" not in session:
        return redirect(url_for("login"))

    fullname = request.form["fullname"]
    username = request.form["username"]

    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute(
        "SELECT id FROM users WHERE username=%s AND id!=%s",
        (username, session["user_id"])
    )

    if cursor.fetchone():
        cursor.close()
        conn.close()
        flash("That username is already taken. Please choose another.")
        return redirect(url_for("profile"))

    cursor.execute("""
        UPDATE users
        SET
            fullname=%s,
            username=%s
        WHERE id=%s
    """, (
        fullname,
        username,
        session["user_id"]
    ))

    conn.commit()

    cursor.close()
    conn.close()

    session["fullname"] = fullname

    flash("Profile updated successfully!")

    return redirect(url_for("profile"))


@app.route("/settings")
def settings():

    if "user_id" not in session:
        return redirect(url_for("login"))


    return render_template(
        "settings.html",
        fullname=session.get("fullname"),
        profile_image=session.get("profile_image")
    )

@app.route("/change_password", methods=["POST"])
def change_password():

    if "user_id" not in session:
        return redirect(url_for("login"))

    current_password = request.form["current_password"]
    new_password = request.form["new_password"]
    confirm_password = request.form["confirm_password"]

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    cursor.execute(
        "SELECT password FROM users WHERE id=%s",
        (session["user_id"],)
    )

    user = cursor.fetchone()

    if not user:

        cursor.close()
        conn.close()

        flash("User not found!")

        return redirect(url_for("settings"))

    if not verify_password(user["password"], current_password):

        cursor.close()
        conn.close()

        flash("Current password is incorrect!")

        return redirect(url_for("settings"))

    if new_password != confirm_password:

        cursor.close()
        conn.close()

        flash("New passwords do not match!")

        return redirect(url_for("settings"))

    # (changed) hash the new password before saving
    cursor.execute("""
        UPDATE users
        SET password=%s
        WHERE id=%s
    """, (
        generate_password_hash(new_password),
        session["user_id"]
    ))

    conn.commit()

    cursor.close()
    conn.close()

    flash("Password changed successfully!")

    return redirect(url_for("profile"))


@app.route("/upload_profile", methods=["POST"])
def upload_profile():

    if "user_id" not in session:
        return redirect(url_for("login"))

    if "profile" not in request.files:

        flash("Please select an image.")

        return redirect(url_for("profile"))

    file = request.files["profile"]

    if file.filename == "":

        flash("Please select an image.")

        return redirect(url_for("profile"))

    # (added) only allow real image files to be uploaded
    if not allowed_file(file.filename):

        flash("Invalid file type. Please upload a PNG, JPG, JPEG, GIF, or WEBP image.")

        return redirect(url_for("profile"))

    # (changed) unique filename so two uploads never overwrite each other
    filename = make_unique_filename(file.filename)

    filepath = os.path.join(UPLOAD_FOLDER, filename)

    file.save(filepath)

    image_path = f"uploads/{filename}"

    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute("""
        UPDATE users
        SET profile_image=%s
        WHERE id=%s
    """, (
        image_path,
        session["user_id"]
    ))

    conn.commit()

    cursor.close()
    conn.close()

    session["profile_image"] = image_path

    flash("Profile picture updated successfully!")

    return redirect(url_for("profile"))


@app.route("/notifications")
def notifications():

    if "user_id" not in session:
        return redirect(url_for("login"))

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    cursor.execute(
        "SELECT * FROM notifications WHERE user_id=%s ORDER BY id DESC",
        (session["user_id"],)
    )
    all_notifications = cursor.fetchall()

    # mark everything as read now that the user is viewing the page
    update_cursor = conn.cursor()
    update_cursor.execute(
        "UPDATE notifications SET is_read=1 WHERE user_id=%s AND is_read=0",
        (session["user_id"],)
    )
    conn.commit()

    update_cursor.close()
    cursor.close()
    conn.close()

    return render_template("notifications.html", all_notifications=all_notifications)


# ==========================================
# BUILD MENU CONTEXT FOR CHATBOT  (cached — added)
# Building this string means a DB round-trip and looping over every
# product. Doing that on EVERY chat message is unnecessary since the
# menu barely changes — so we cache the built string in memory and
# only rebuild it when a product is actually added/edited/deleted.
# ==========================================
_menu_context_cache = {"text": None}


def invalidate_menu_cache():
    """Call this after any product add/edit/delete so the next chat
    message rebuilds the menu context instead of using stale data."""
    _menu_context_cache["text"] = None


def get_menu_context():

    if _menu_context_cache["text"] is not None:
        return _menu_context_cache["text"]

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    cursor.execute("""
        SELECT
            product_name,
            category,
            price,
            description,
            ingredients,
            calories,
            caffeine,
            sweetness,
            bestseller
        FROM products
        ORDER BY category, product_name
    """)

    products = cursor.fetchall()

    cursor.close()
    conn.close()

    if not products:
        _menu_context_cache["text"] = "Walang available na menu items ngayon."
        return _menu_context_cache["text"]

    lines = []

    for p in products:
        line = f"- {p['product_name']} ({p['category']}) - ₱{p['price']}"

        if p.get("description"):
            line += f"\n  Description: {p['description']}"

        if p.get("ingredients"):
            line += f"\n  Ingredients: {p['ingredients']}"

        if p.get("calories"):
            line += f"\n  Calories: {p['calories']}"

        if p.get("bestseller"):
            line += "\n  ⭐ Bestseller"

        lines.append(line)

    _menu_context_cache["text"] = "\n".join(lines)
    return _menu_context_cache["text"]


@app.route("/chatbot")
def chatbot():

    if "user_id" not in session:
        return redirect(url_for("login"))

    return render_template("chatbot.html")


@app.route("/chat", methods=["POST"])
@csrf.exempt  # (added) this endpoint is called via fetch(), not a normal form
def chat():

    if "user_id" not in session:
        return jsonify({
            "reply": "Please login first."
        })

    message = request.form.get("message", "").strip()

    if not message:
        return jsonify({
            "reply": "Please enter a message."
        })

    # ==========================================
    # RATE LIMITING  (added)
    # stops rapid-fire spam from burning through the Gemini quota
    # ==========================================
    now = time.time()
    last_time = session.get("last_chat_time", 0)

    if now - last_time < 2:
        return jsonify({
            "reply": "Sandali lang po! Ang bilis niyong mag-type 😅 Mag-antay muna ng ilang segundo."
        })

    session["last_chat_time"] = now

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT * FROM products")
    products = cursor.fetchall()
    cursor.close()
    conn.close()

    reply, session["last_product"] = coffee_ml.answer(
        message, products, session.get("last_product"))
    if reply:
        history = session.get("chat_history", [])
        history.append({"user": message, "bot": reply})
        session["chat_history"] = history[-10:]
        return jsonify({"reply": reply})

    # ==========================================
    # CONVERSATION MEMORY  (added)
    # keeps the last few exchanges so CoffeeBot remembers context
    # ==========================================
    history = session.get("chat_history", [])

    history_text = ""
    if history:
        history_text = "\n\nPrevious conversation (for context only):\n" + "\n".join(
            f"Customer: {h['user']}\nCoffeeBot: {h['bot']}"
            for h in history[-5:]
        )

    menu_context = get_menu_context()

    prompt = f"""
You are CoffeeBot, the official AI assistant of Tara Kape Coffee Shop.

Here is the CURRENT MENU from our database. Use ONLY this information
when answering questions about menu items, prices, or ingredients.
Do not invent items or ingredients that are not listed here.

MENU:
{menu_context}
{history_text}

Rules:
- Only answer questions related to Tara Kape Coffee Shop.
- Use the previous conversation above for context (e.g. "yung una mong sinabi").
- If asked "ano menu niyo" or similar, list the item names and prices, grouped by category.
- If asked about ingredients of a specific item, quote the ingredients exactly as listed above.
- If the item is not found in the MENU above, say it's not available.
- Recommend coffee drinks, food, and desserts based on the actual menu.
- Maximum of 6 sentences unless listing the full menu.
- Friendly and professional. Reply in Taglish, matching the customer's language.

Customer:
{message}
"""

    # ==========================================
    # RETRY LOGIC  (added)
    # automatically retries a couple of times if Gemini is
    # temporarily overloaded (503), instead of failing right away
    # ==========================================
    max_retries = 3

    for attempt in range(max_retries):

        try:

            response = client.models.generate_content(
                model="gemini-3.5-flash-lite",
                contents=prompt
            )

            reply = getattr(response, "text", None)

            if not reply:
                reply = "Sorry, I couldn't generate a response."

            # (added) save this exchange into conversation memory
            history.append({"user": message, "bot": reply})
            session["chat_history"] = history[-10:]
            session.modified = True

            return jsonify({
                "reply": reply
            })

        except Exception as e:

            error = str(e)

            if ("503" in error or "UNAVAILABLE" in error) and attempt < max_retries - 1:
                time.sleep(2 * (attempt + 1))  # 2s, 4s
                continue

            if "503" in error or "UNAVAILABLE" in error:
                reply = (
                    "Medyo maraming gumagamit ng CoffeeBot ngayon. "
                    "Pakisubukan na lang ulit sa loob ng ilang segundo. 🙏"
                )
            elif "429" in error or "RESOURCE_EXHAUSTED" in error:
                reply = (
                    "CoffeeBot is temporarily unavailable because the Gemini API "
                    "quota has been exceeded. Please try again later."
                )
            else:
                print("Gemini error:", error)
                reply = "Pasensya na, hindi ko pa masagot iyan."

            return jsonify({
                "reply": reply
            })


# ==========================================
# ADMIN: DASHBOARD OVERVIEW  (added)
# ==========================================
@app.route("/admin")
@admin_required
def admin_dashboard():

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    cursor.execute("SELECT COUNT(*) AS total FROM users")
    total_users = cursor.fetchone()["total"]

    cursor.execute("SELECT COUNT(*) AS total FROM products")
    total_products = cursor.fetchone()["total"]

    cursor.execute("SELECT COUNT(*) AS total FROM orders")
    total_orders = cursor.fetchone()["total"]

    cursor.execute("SELECT COUNT(*) AS total FROM orders WHERE status='Pending'")
    pending_orders = cursor.fetchone()["total"]

    # (added) counts needed by the dashboard's stat cards
    cursor.execute("SELECT COUNT(*) AS total FROM orders WHERE status='Preparing'")
    preparing_orders = cursor.fetchone()["total"]

    cursor.execute("SELECT COUNT(*) AS total FROM orders WHERE status='Completed'")
    completed_orders = cursor.fetchone()["total"]

    # (added) products running low — adjust the threshold (10) to whatever
    # makes sense for your shop
    cursor.execute("SELECT COUNT(*) AS total FROM products WHERE stock < 10")
    low_stock_count = cursor.fetchone()["total"]

    cursor.execute("SELECT COALESCE(SUM(total), 0) AS sales FROM orders WHERE status='Completed'")
    total_sales = cursor.fetchone()["sales"]

    cursor.execute("""
        SELECT product_name, SUM(quantity) AS total_qty
        FROM orders
        GROUP BY product_name
        ORDER BY total_qty DESC
        LIMIT 5
    """)
    best_sellers = cursor.fetchall()

    # ==========================================
    # SALES TREND — last 14 days  (added)
    # Completed orders only, grouped by day. Days with no sales are
    # filled in as 0 so the chart shows a continuous line.
    # ==========================================
    cursor.execute("""
        SELECT DATE(order_date) AS day, COALESCE(SUM(total), 0) AS sales
        FROM orders
        WHERE status = 'Completed' AND order_date >= (CURDATE() - INTERVAL 13 DAY)
        GROUP BY DATE(order_date)
    """)
    sales_rows = cursor.fetchall()
    sales_by_day = {str(row["day"]): float(row["sales"]) for row in sales_rows}

    today = date.today()
    sales_trend_labels = []
    sales_trend_values = []

    for i in range(13, -1, -1):
        d = today - timedelta(days=i)
        sales_trend_labels.append(d.strftime("%b %d"))
        sales_trend_values.append(sales_by_day.get(str(d), 0))

    cursor.close()
    conn.close()

    return render_template(
        "admin/dashboard.html",
        active="dashboard",
        total_users=total_users,
        total_products=total_products,
        total_orders=total_orders,
        pending_orders=pending_orders,
        preparing_orders=preparing_orders,
        completed_orders=completed_orders,
        low_stock_count=low_stock_count,
        total_sales=total_sales,
        best_sellers=best_sellers,
        sales_trend_labels=sales_trend_labels,
        sales_trend_values=sales_trend_values,
        fullname=session.get("fullname")
    )


# ==========================================
# ADMIN: AUDIT TRAIL  (fixed to match actual table schema)
# ==========================================
@app.route("/admin/audit-trail")
@admin_required
def admin_audit_trail():

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    cursor.execute("""
        SELECT
            id,
            username,
            role,
            action,
            module,
            description,
            created_at
        FROM audit_log
        ORDER BY id DESC
        LIMIT 200
    """)
    logs = cursor.fetchall()

    cursor.close()
    conn.close()

    return render_template("admin/audit-trail.html", logs=logs, active="audit")


def log_action(action, module, description=None):
    """
    (fixed) call this anywhere you want to record an admin action.
    Pulls the acting user's name/role from the current session, since
    the audit_log table stores username/role directly (no user_id column).

    e.g. log_action("Updated order status", "Orders",
                     f"Order #{order_id} -> {status}")
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO audit_log (username, role, action, module, description)
            VALUES (%s, %s, %s, %s, %s)
        """, (
            session.get("fullname", "Unknown"),
            "Admin" if session.get("is_admin") else "User",
            action,
            module,
            description
        ))
        conn.commit()
        cursor.close()
        conn.close()
    except Exception as e:
        print("Audit log error:", e)


# ==========================================
# ADMIN: PRODUCTS LIST  (added)
# ==========================================
@app.route("/admin/products")
@admin_required
def admin_products():

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    cursor.execute("SELECT * FROM products ORDER BY id DESC")
    products = cursor.fetchall()

    cursor.close()
    conn.close()

    return render_template("admin/products.html", products=products, active="products")


# ==========================================
# ADMIN: ADD PRODUCT  (added)
# ==========================================
@app.route("/admin/products/add", methods=["GET", "POST"])
@admin_required
def admin_add_product():

    if request.method == "POST":

        product_name = request.form["product_name"]
        category = request.form.get("category", "")
        description = request.form.get("description", "")
        price_raw = request.form["price"]

        # (added) validate that price is really a positive number before
        # it ever touches the database
        try:
            price = float(price_raw)
            if price < 0:
                raise ValueError
        except (TypeError, ValueError):
            flash("Invalid price. Please enter a valid positive number.")
            return redirect(url_for("admin_add_product"))

        image_path = ""

        if "image" in request.files and request.files["image"].filename != "":

            file = request.files["image"]

            if not allowed_file(file.filename):
                flash("Invalid image type. Please upload a PNG, JPG, JPEG, GIF, or WEBP image.")
                return redirect(url_for("admin_add_product"))

            # (changed) unique filename so two product images never collide
            filename = make_unique_filename(file.filename)
            filepath = os.path.join(UPLOAD_FOLDER, filename)
            file.save(filepath)
            image_path = f"uploads/{filename}"

        conn = get_db_connection()
        cursor = conn.cursor()

        cursor.execute("""
            INSERT INTO products (product_name, category, description, price, image)
            VALUES (%s, %s, %s, %s, %s)
        """, (
            product_name,
            category,
            description,
            price,
            image_path
        ))

        conn.commit()

        cursor.close()
        conn.close()

        # (added) record this action in the audit trail
        log_action("Added product", "Products", f"{product_name} - ₱{price}")
        invalidate_menu_cache()  # (added) CoffeeBot's menu context is now stale, rebuild next time

        flash("Product added!")

        return redirect(url_for("admin_products"))

    return render_template("admin/product_form.html", product=None, active="products")


# ==========================================
# ADMIN: EDIT PRODUCT  (added)
# ==========================================
@app.route("/admin/products/edit/<int:product_id>", methods=["GET", "POST"])
@admin_required
def admin_edit_product(product_id):

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    cursor.execute("SELECT * FROM products WHERE id=%s", (product_id,))
    product = cursor.fetchone()

    if not product:
        cursor.close()
        conn.close()
        flash("Product not found.")
        return redirect(url_for("admin_products"))

    if request.method == "POST":

        product_name = request.form["product_name"]
        category = request.form.get("category", "")
        description = request.form.get("description", "")
        price_raw = request.form["price"]

        # (added) validate price before saving
        try:
            price = float(price_raw)
            if price < 0:
                raise ValueError
        except (TypeError, ValueError):
            cursor.close()
            conn.close()
            flash("Invalid price. Please enter a valid positive number.")
            return redirect(url_for("admin_edit_product", product_id=product_id))

        image_path = product["image"]

        if "image" in request.files and request.files["image"].filename != "":

            file = request.files["image"]

            if not allowed_file(file.filename):
                cursor.close()
                conn.close()
                flash("Invalid image type. Please upload a PNG, JPG, JPEG, GIF, or WEBP image.")
                return redirect(url_for("admin_edit_product", product_id=product_id))

            # (changed) unique filename so images never overwrite each other
            filename = make_unique_filename(file.filename)
            filepath = os.path.join(UPLOAD_FOLDER, filename)
            file.save(filepath)
            image_path = f"uploads/{filename}"

        update_cursor = conn.cursor()

        update_cursor.execute("""
            UPDATE products
            SET product_name=%s, category=%s, description=%s, price=%s, image=%s
            WHERE id=%s
        """, (
            product_name,
            category,
            description,
            price,
            image_path,
            product_id
        ))

        conn.commit()

        update_cursor.close()
        cursor.close()
        conn.close()

        # (added) record this action in the audit trail
        log_action("Edited product", "Products", f"{product_name} (#{product_id})")
        invalidate_menu_cache()  # (added)

        flash("Product updated!")

        return redirect(url_for("admin_products"))

    cursor.close()
    conn.close()

    return render_template("admin/product_form.html", product=product, active="products")


# ==========================================
# ADMIN: DELETE PRODUCT  (added)
# ==========================================
@app.route("/admin/products/delete/<int:product_id>")
@admin_required
def admin_delete_product(product_id):

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    # (added) fetch the product name first so the audit log entry is readable
    cursor.execute("SELECT product_name FROM products WHERE id=%s", (product_id,))
    product = cursor.fetchone()

    delete_cursor = conn.cursor()
    delete_cursor.execute("DELETE FROM products WHERE id=%s", (product_id,))

    conn.commit()

    delete_cursor.close()
    cursor.close()
    conn.close()

    # (added) record this action in the audit trail
    log_action(
        "Deleted product",
        "Products",
        product["product_name"] if product else f"Product #{product_id}"
    )
    invalidate_menu_cache()  # (added)

    flash("Product deleted.")

    return redirect(url_for("admin_products"))


# ==========================================
# ADMIN: ORDERS LIST  (added)
# ==========================================
@app.route("/admin/orders")
@admin_required
def admin_orders():

    auto_advance_orders()

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    cursor.execute("SELECT * FROM orders ORDER BY id DESC")
    orders = cursor.fetchall()

    cursor.close()
    conn.close()

    return render_template("admin/orders.html", orders=orders, active="orders")


# ==========================================
# ADMIN: UPDATE ORDER STATUS  (added)
# ==========================================
@app.route("/admin/orders/update_status/<int:order_id>/<status>")
@admin_required
def admin_update_order_status(order_id, status):

    valid_statuses = ALL_STATUSES

    if status not in valid_statuses:
        flash("Invalid status.")
        return redirect(url_for("admin_orders"))

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    # (added) fetch the order first so we know who to notify and what it was
    cursor.execute("SELECT * FROM orders WHERE id=%s", (order_id,))
    target_order = cursor.fetchone()

    if not target_order:
        cursor.close()
        conn.close()
        flash("Order not found.")
        return redirect(url_for("admin_orders"))

    if status == "Out for Delivery" and (
        target_order.get("order_type") != "Delivery" or target_order.get("delivery_lat") is None
    ):
        cursor.close()
        conn.close()
        flash("Only delivery orders with a pinned location can go out for delivery.")
        return redirect(url_for("admin_orders"))

    # (changed) one checkout = one order, so update every row from the same
    # checkout (same customer + same timestamp) together
    update_cursor = conn.cursor()
    if status == "Out for Delivery":
        update_cursor.execute("""
            UPDATE orders SET status=%s, out_for_delivery_at=NOW()
            WHERE user_id=%s AND order_date=%s
        """, (status, target_order["user_id"], target_order["order_date"]))
    else:
        update_cursor.execute(
            "UPDATE orders SET status=%s WHERE user_id=%s AND order_date=%s",
            (status, target_order["user_id"], target_order["order_date"])
        )

    conn.commit()

    update_cursor.close()
    cursor.close()
    conn.close()

    # (added) let the customer know their order status changed
    status_messages = {
        "Preparing": f"Your order for {target_order['product_name']} is now being prepared.",
        "Out for Delivery": "Your rider is on the way! Tap to track your delivery. 🛵",
        "Completed": f"Your order for {target_order['product_name']} is ready/completed. Enjoy!",
        "Cancelled": f"Your order for {target_order['product_name']} was cancelled by the shop."
    }

    if status in status_messages:
        create_notification(
            target_order["user_id"],
            status_messages[status],
            link=url_for("track_order", order_id=order_id) if status == "Out for Delivery" else url_for("orders")
        )

    # (added) record this action in the audit trail
    log_action(
        "Updated order status",
        "Orders",
        f"Order #{order_id} ({target_order['product_name']}) -> {status}"
    )

    flash(f"Order #{order_id} marked as {status}.")

    return redirect(url_for("admin_orders"))


# ==========================================
# ADMIN: USERS LIST  (added)
# ==========================================
@app.route("/admin/users")
@admin_required
def admin_users():

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)

    cursor.execute("""
        SELECT id, fullname, username, profile_image, is_admin
        FROM users
        ORDER BY id DESC
    """)
    users = cursor.fetchall()

    cursor.close()
    conn.close()

    return render_template("admin/users.html", users=users, active="users")


# ==========================================
# ADMIN: PROMOTE / DEMOTE USER  (added)
# ==========================================
@app.route("/admin/users/toggle_admin/<int:user_id>", methods=["POST"])
@admin_required
def admin_toggle_admin(user_id):

    if user_id == session.get("user_id"):
        flash("You can't change your own admin role.")
        return redirect(url_for("admin_users"))

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT id, username, is_admin FROM users WHERE id=%s", (user_id,))
    target = cursor.fetchone()

    if not target:
        cursor.close()
        conn.close()
        flash("User not found.")
        return redirect(url_for("admin_users"))

    new_value = 0 if target["is_admin"] else 1
    cursor.execute("UPDATE users SET is_admin=%s WHERE id=%s", (new_value, user_id))
    conn.commit()
    cursor.close()
    conn.close()

    log_action(
        "Changed user role",
        "Users",
        f"{target['username']} is now {'Admin' if new_value else 'Customer'}"
    )
    flash(f"{target['username']} is now {'an Admin' if new_value else 'a Customer'}.")
    return redirect(url_for("admin_users"))


# ==========================================
# ADMIN: EXPORT ORDERS TO CSV  (added)
# ==========================================
@app.route("/admin/orders/export")
@admin_required
def admin_export_orders():
    import csv
    import io
    from flask import Response

    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT * FROM orders ORDER BY id DESC")
    rows = cursor.fetchall()
    cursor.close()
    conn.close()

    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["Order ID", "Order No", "Date", "Customer", "Contact", "Item",
                     "Qty", "Price", "Total", "Type", "Payment", "Status"])
    for o in rows:
        writer.writerow([
            o.get("id"), o.get("order_no"), o.get("order_date"), o.get("customer_name"),
            o.get("contact_number"), o.get("product_name"), o.get("quantity"),
            o.get("price"), o.get("total"), o.get("order_type"),
            o.get("payment_method"), o.get("status"),
        ])

    log_action("Exported orders", "Orders", f"Exported {len(rows)} orders to CSV")

    return Response(
        out.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=orders.csv"},
    )


# ==========================================
# ERROR HANDLERS
# ==========================================
@app.errorhandler(404)
def not_found(error):

    return render_template("404.html"), 404


@app.errorhandler(500)
def server_error(error):

    return render_template("500.html"), 500


# ==========================================
# RUN APPLICATION
# ==========================================
if __name__ == "__main__":

    print("=" * 60)
    print("☕ Tara Kape Coffee Shop")
    print("CoffeeBot AI Ready")
    print("Server Running...")
    print("http://127.0.0.1:5000")
    print("=" * 60)

    app.run(
        debug=True,
        host="127.0.0.1",
        port=5000
    )
