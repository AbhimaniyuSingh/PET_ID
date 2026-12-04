"""
PetID - pet identity site with QR tags.   Run:  python app.py   ->   http://127.0.0.1:5000

Files:  config.py (paths) | db.py (tables) | security.py (login, CSRF, CAPTCHA, rate limits)
        notify.py (email/SMS/WhatsApp) | pdfs.py (tag, poster, health card)
        i18n.py (English/Hindi) | tasks.py (vaccination reminders) | helpers.py
"""
import calendar
import os
import re
import secrets
from datetime import date, datetime, timedelta
from urllib.parse import urlparse

from flask import (Flask, abort, flash, jsonify, redirect, render_template, request,
                   send_file, send_from_directory, session, url_for)
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash
from PIL import Image, ImageOps

import config
import notify
import pdfs
import tasks
from config import MAX_VACC, UPLOAD_DIR
from db import close_db, get_db, init_db
from helpers import (EMAIL_RE, age_text, base_url, delete_photo, digits_ok, form_vacc_rows,
                     load_vaccinations, map_query, next_due_summary, parse_coord,
                     parse_vaccinations, save_photo, save_vaccinations, valid_date,
                     vacc_rows_for_form)
from i18n import current_lang, t
from security import (admin_required, captcha_ok, captcha_question, check_csrf, csrf_token,
                      current_user, honeypot_tripped, ip, login_required, login_user,
                      rate_limited, safe_equal, safe_next)

app = Flask(__name__)
app.config.update(
    SECRET_KEY=os.environ.get("SECRET_KEY", "dev-change-me-in-production"),
    MAX_CONTENT_LENGTH=5 * 1024 * 1024,                      # 5 MB uploads
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("BASE_URL", "").startswith("https"),
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
)
if os.environ.get("TRUST_PROXY") == "1":   # set this on hosts like Render/Railway (they sit behind a proxy)
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
if app.config["SECRET_KEY"] == "dev-change-me-in-production":
    print("[PetID] WARNING: using the default SECRET_KEY. Set SECRET_KEY in .env before deploying.")

app.teardown_appcontext(close_db)
app.before_request(check_csrf)
app.jinja_env.globals.update(csrf_token=csrf_token, captcha_question=captcha_question, t=t,
                             current_user=current_user, current_lang=current_lang)

MONTHS = [(i, calendar.month_name[i]) for i in range(1, 13)]
SPECIES = ["Dog", "Cat", "Rabbit", "Bird", "Other"]
reset_serializer = URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="password-reset")


@app.after_request
def security_headers(resp):
    resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "SAMEORIGIN"
    if os.environ.get("BASE_URL", "").startswith("https"):
        resp.headers["Strict-Transport-Security"] = "max-age=31536000"
    return resp


@app.errorhandler(400)
@app.errorhandler(403)
@app.errorhandler(404)
@app.errorhandler(413)
def http_error(err):
    messages = {400: "Something was wrong with that request.", 403: "You don't have access to this page.",
                404: "We couldn't find that page.", 413: "That file is too large (max 5 MB)."}
    detail = err.description if err.code == 400 else messages.get(err.code, "")
    return render_template("error.html", code=err.code, message=detail), err.code


def now_iso():
    return datetime.now().isoformat(timespec="seconds")


# =====================================================================
#  Public pages
# =====================================================================
@app.route("/")
def index():
    return render_template("index.html")


@app.route("/lang/<code>")
def set_lang(code):
    if code in config.LANGS:
        session["lang"] = code
    ref = urlparse(request.referrer or "")
    target = safe_next(ref.path + ("?" + ref.query if ref.query else ""))
    return redirect(target or url_for("index"))


@app.route("/uploads/<path:filename>")
def uploaded_file(filename):
    return send_from_directory(UPLOAD_DIR, filename)


@app.route("/manifest.webmanifest")
def manifest():
    return send_from_directory(app.static_folder, "manifest.webmanifest",
                               mimetype="application/manifest+json")


@app.route("/sw.js")
def service_worker():
    resp = send_from_directory(app.static_folder, "sw.js", mimetype="application/javascript")
    resp.headers["Service-Worker-Allowed"] = "/"
    resp.headers["Cache-Control"] = "no-cache"
    return resp


def get_pet_public(public_id):
    pet = get_db().execute("SELECT * FROM pets WHERE public_id = ?", (public_id,)).fetchone()
    if pet is None:
        abort(404)
    return pet


def render_pet(pet):
    owner = get_db().execute("SELECT name, phone FROM users WHERE id = ?", (pet["user_id"],)).fetchone()
    vaccs = load_vaccinations(pet["id"])
    return render_template(
        "pet.html", pet=pet, owner=owner,
        age=age_text(pet["birth_month"], pet["birth_year"]),
        birth_month_name=calendar.month_name[pet["birth_month"]] if pet["birth_month"] else None,
        vaccs=vaccs, next_due=next_due_summary(vaccs), map_query=map_query(pet))


def should_alert(db, pet_id):
    try:
        cooldown = int(os.environ.get("SCAN_ALERT_COOLDOWN", "60"))
    except ValueError:
        cooldown = 60
    if cooldown <= 0:
        return True
    row = db.execute("SELECT scanned_at FROM scans WHERE pet_id = ? AND alerted = 1 "
                     "ORDER BY id DESC LIMIT 1", (pet_id,)).fetchone()
    if not row:
        return True
    return (datetime.now() - datetime.fromisoformat(row["scanned_at"])).total_seconds() >= cooldown


def log_scan_and_alert(pet):
    db = get_db()
    owner = db.execute("SELECT * FROM users WHERE id = ?", (pet["user_id"],)).fetchone()
    now = datetime.now()
    # alert unless the same pet was just alerted, or this visitor is scanning a flood of tags
    alert = should_alert(db, pet["id"]) and not rate_limited(f"scanalert:{ip()}", 20, 3600)
    db.execute("INSERT INTO scans (pet_id, scanned_at, alerted) VALUES (?,?,?)",
               (pet["id"], now.isoformat(timespec="seconds"), 1 if alert else 0))
    db.commit()
    if not alert:
        return
    link = base_url() + url_for("manage", pet_id=pet["id"])
    body = (f"Hi {owner['name']},\n\nSomeone just scanned the PetID tag of {pet['name']} on "
            f"{now.strftime('%d %b %Y at %I:%M %p')}.\n\n"
            f"If {pet['name']} is missing, log in to see messages from the finder:\n{link}\n\n"
            f"If you scanned the tag yourself, you can ignore this message.\n")
    sms = (f"PetID: {pet['name']}'s QR tag was scanned at {now.strftime('%I:%M %p, %d %b')}. "
           f"Check your email for details.")
    phones = [owner["phone"]] + ([pet["backup_phone"]] if pet["backup_phone"] else [])
    notify.notify_async(owner["email"], phones, f"PetID alert: {pet['name']}'s tag was just scanned",
                        body, sms)


@app.route("/p/<public_id>")
def pet_page(public_id):
    pet = get_pet_public(public_id)
    log_scan_and_alert(pet)              # every scan is logged; owner gets email + SMS
    return render_pet(pet)


@app.route("/p/<public_id>/report", methods=["POST"])
def report(public_id):
    pet = get_pet_public(public_id)
    f = request.form
    back = redirect(url_for("pet_page", public_id=public_id))
    if honeypot_tripped(f):
        return back                                      # silently drop bots
    if rate_limited(f"report:{ip()}:{pet['id']}", 5, 3600) or rate_limited(f"report:{ip()}", 15, 3600):
        flash("Too many messages from your network. Please try again later.", "error")
        return back
    if not captcha_ok(f):
        flash("The quick check answer was wrong. Please try again.", "error")
        return back
    message = f.get("message", "").strip()
    phone = f.get("finder_phone", "").strip()
    if not message and not phone:
        flash("Please add a message or your phone number so the owner can reach you.", "error")
        return back
    finder = f.get("finder_name", "").strip()[:100]
    location = f.get("location", "").strip()[:200]
    lat, lng = parse_coord(f.get("lat"), -90, 90), parse_coord(f.get("lng"), -180, 180)
    if lat is None or lng is None:
        lat = lng = None
    db = get_db()
    db.execute("INSERT INTO reports (pet_id, finder_name, finder_phone, location, message, lat, lng, "
               "created_at) VALUES (?,?,?,?,?,?,?,?)",
               (pet["id"], finder, phone[:30], location, message[:1000], lat, lng,
                datetime.now().strftime("%d %b %Y, %H:%M")))
    db.commit()
    owner = db.execute("SELECT * FROM users WHERE id = ?", (pet["user_id"],)).fetchone()
    gps = f"https://www.google.com/maps?q={lat},{lng}" if lat is not None else "not shared"
    body = (f"Hi {owner['name']},\n\nSomeone found {pet['name']} and left you a message:\n\n"
            f"Name: {finder or 'not given'}\nPhone: {phone or 'not given'}\n"
            f"Found at: {location or 'not given'}\nExact location: {gps}\nMessage: {message or '-'}\n")
    sms = (f"PetID: someone found {pet['name']}! Call {phone}." if phone
           else f"PetID: someone found {pet['name']} and left a message. Check your email.")
    phones = [owner["phone"]] + ([pet["backup_phone"]] if pet["backup_phone"] else [])
    notify.notify_async(owner["email"], phones, f"PetID: someone found {pet['name']}!", body, sms)
    flash("Thank you! The owner has been notified.", "ok")
    return back


@app.route("/community")
def community():
    db = get_db()
    city = request.args.get("city", "").strip()
    cities = [r[0] for r in db.execute(
        "SELECT DISTINCT city FROM pets WHERE kind = 'community' ORDER BY city")]
    sql, params = "SELECT * FROM pets WHERE kind = 'community'", []
    if city:
        sql += " AND city = ? COLLATE NOCASE"
        params.append(city)
    pets = db.execute(sql + " ORDER BY city, area, name LIMIT 300", params).fetchall()
    groups = {}
    for p in pets:
        groups.setdefault((p["city"], p["area"]), []).append(p)
    return render_template("community.html", groups=groups, cities=cities, city=city)


# =====================================================================
#  Accounts
# =====================================================================
@app.route("/signup", methods=["GET", "POST"])
def signup():
    if request.method == "GET":
        return render_template("signup.html", form={})
    f = request.form
    if honeypot_tripped(f):
        abort(400)
    errors = []
    if rate_limited(f"signup:{ip()}", 8, 3600):
        errors.append("Too many sign-ups from your network. Please try again later.")
    if not captcha_ok(f):
        errors.append("The quick check answer was wrong.")
    name, email = f.get("name", "").strip(), f.get("email", "").strip().lower()
    phone, password = f.get("phone", "").strip(), f.get("password", "")
    role = f.get("role", "owner")
    if role not in ("owner", "vet"):
        role = "owner"
    if not name:
        errors.append("Your name is required.")
    if not EMAIL_RE.match(email):
        errors.append("Enter a valid email address.")
    if not digits_ok(phone):
        errors.append("Enter a valid phone number (at least 10 digits).")
    if len(password) < 8:
        errors.append("Password must be at least 8 characters.")
    clinic, reg_no = f.get("clinic_name", "").strip(), f.get("vet_reg_no", "").strip()
    if role == "vet" and not (clinic and reg_no):
        errors.append("Vets must enter the clinic name and registration number.")
    db = get_db()
    if EMAIL_RE.match(email) and db.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
        errors.append("An account with this email already exists. Try logging in.")
    if errors:
        for e in errors:
            flash(e, "error")
        return render_template("signup.html", form=f), 400
    if email == os.environ.get("ADMIN_EMAIL", "").strip().lower():
        role = "admin"
    cur = db.execute(
        "INSERT INTO users (email, password_hash, name, phone, role, clinic_name, vet_reg_no, created_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (email, generate_password_hash(password), name[:100], phone[:30], role,
         clinic[:120] or None, reg_no[:60] or None, now_iso()))
    db.commit()
    login_user(cur.lastrowid)
    if role == "vet":
        flash("Account created. An admin must approve your vet account before you can verify records.", "ok")
        return redirect(url_for("vet_home"))
    flash("Welcome to PetID! Add your first pet below.", "ok")
    return redirect(url_for("dashboard"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        return render_template("login.html", next=request.args.get("next", ""))
    f = request.form
    if rate_limited(f"login:{ip()}", 10, 600):
        flash("Too many login attempts. Please wait a few minutes.", "error")
        return render_template("login.html", next=f.get("next", "")), 429
    user = get_db().execute("SELECT * FROM users WHERE email = ?",
                            (f.get("email", "").strip().lower(),)).fetchone()
    if not user or not check_password_hash(user["password_hash"], f.get("password", "")):
        flash("Wrong email or password.", "error")
        return render_template("login.html", next=f.get("next", "")), 401
    login_user(user["id"])
    return redirect(safe_next(f.get("next")) or url_for("dashboard"))


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    flash("You are logged out.", "ok")
    return redirect(url_for("index"))


@app.route("/forgot", methods=["GET", "POST"])
def forgot():
    if request.method == "GET":
        return render_template("forgot.html")
    if rate_limited(f"forgot:{ip()}", 5, 3600):
        flash("Too many requests. Please try again later.", "error")
        return render_template("forgot.html"), 429
    email = request.form.get("email", "").strip().lower()
    user = get_db().execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
    if user:
        token = reset_serializer.dumps({"uid": user["id"], "h": user["password_hash"][-12:]})
        link = base_url() + url_for("reset_password", token=token)
        notify.notify_async(user["email"], [], "Reset your PetID password",
                            f"Hi {user['name']},\n\nUse this link within 1 hour to choose a new password:\n"
                            f"{link}\n\nIf you didn't ask for this, ignore this email.\n")
    flash("If that email is registered, a reset link has been sent.", "ok")   # same message either way
    return redirect(url_for("login"))


@app.route("/reset/<token>", methods=["GET", "POST"])
def reset_password(token):
    try:
        data = reset_serializer.loads(token, max_age=3600)
    except (BadSignature, SignatureExpired):
        flash("That reset link is invalid or has expired.", "error")
        return redirect(url_for("forgot"))
    db = get_db()
    user = db.execute("SELECT * FROM users WHERE id = ?", (data["uid"],)).fetchone()
    if not user or user["password_hash"][-12:] != data["h"]:      # link already used
        flash("That reset link is invalid or has already been used.", "error")
        return redirect(url_for("forgot"))
    if request.method == "GET":
        return render_template("reset.html")
    password = request.form.get("password", "")
    if len(password) < 8:
        flash("Password must be at least 8 characters.", "error")
        return render_template("reset.html"), 400
    db.execute("UPDATE users SET password_hash = ? WHERE id = ?", (generate_password_hash(password), user["id"]))
    db.commit()
    flash("Password changed. You can log in now.", "ok")
    return redirect(url_for("login"))


@app.route("/account", methods=["GET", "POST"])
@login_required
def account():
    user, db = current_user(), get_db()
    if request.method == "POST":
        f = request.form
        if f.get("action") == "profile":
            name, phone = f.get("name", "").strip(), f.get("phone", "").strip()
            if not name or not digits_ok(phone):
                flash("Enter your name and a valid phone number.", "error")
            else:
                db.execute("UPDATE users SET name = ?, phone = ? WHERE id = ?", (name[:100], phone[:30], user["id"]))
                db.commit()
                flash("Profile updated. Alerts will go to the new number.", "ok")
        elif f.get("action") == "password":
            if not check_password_hash(user["password_hash"], f.get("current", "")):
                flash("Current password is wrong.", "error")
            elif len(f.get("new", "")) < 8:
                flash("New password must be at least 8 characters.", "error")
            else:
                db.execute("UPDATE users SET password_hash = ? WHERE id = ?",
                           (generate_password_hash(f["new"]), user["id"]))
                db.commit()
                flash("Password changed.", "ok")
        return redirect(url_for("account"))
    return render_template("account.html")


# =====================================================================
#  Owner area: dashboard, add/edit/delete pets
# =====================================================================
@app.route("/dashboard")
@login_required
def dashboard():
    user, db = current_user(), get_db()
    if user["role"] == "vet":
        return redirect(url_for("vet_home"))
    pets = db.execute("SELECT * FROM pets WHERE user_id = ? ORDER BY id DESC", (user["id"],)).fetchall()
    incoming = db.execute(
        "SELECT t.token, p.name AS pet_name, u.name AS from_name FROM transfers t "
        "JOIN pets p ON p.id = t.pet_id JOIN users u ON u.id = p.user_id "
        "WHERE lower(t.to_email) = lower(?) AND t.status = 'pending' AND t.expires_at > ?",
        (user["email"], now_iso())).fetchall()
    return render_template("dashboard.html", pets=pets, incoming=incoming)


TEXT_FIELDS = ["kind", "name", "species", "breed", "gender", "color", "birth_month", "birth_year",
               "microchip", "sterilized", "sterilized_date", "temperament", "medical_notes",
               "food_notes", "vet_name", "vet_phone", "area", "city", "caretaker_note",
               "backup_name", "backup_phone"]
PRIVACY_FIELDS = ["show_phone", "show_notes", "show_vacc", "show_microchip", "show_map"]
LONG_FIELDS = {"medical_notes": 1000, "food_notes": 600, "caretaker_note": 300, "temperament": 200}


def read_pet_form(f):
    errors = []
    vals = {k: (f.get(k, "").strip() or None) for k in TEXT_FIELDS}
    for k, cap in ((k, LONG_FIELDS.get(k, 120)) for k in TEXT_FIELDS):
        if vals[k]:
            vals[k] = vals[k][:cap]
    for k, label in (("name", "Pet name"), ("species", "Species"), ("area", "Area / locality"),
                     ("city", "City")):
        if not vals[k]:
            errors.append(f"{label} is required.")
    if vals["kind"] not in ("owned", "community"):
        vals["kind"] = "owned"
    if vals["sterilized"] not in ("Yes", "No", "Unknown"):
        vals["sterilized"] = "Unknown"
    if vals["backup_phone"] and not digits_ok(vals["backup_phone"]):
        errors.append("The backup contact's phone number is not valid.")
    if not valid_date(vals["sterilized_date"] or ""):
        errors.append("Sterilization date must be a valid date.")
    for k, lo, hi in (("birth_month", 1, 12), ("birth_year", 1990, 2100)):
        if vals[k] is not None:
            try:
                n = int(vals[k])
                vals[k] = n if lo <= n <= hi else None
            except ValueError:
                vals[k] = None
    for k in PRIVACY_FIELDS:
        vals[k] = 1 if f.get(k) else 0
    rows, verrs = parse_vaccinations(f)
    return vals, rows, errors + verrs


def pet_to_form(pet):
    form = {k: ("" if pet[k] is None else str(pet[k])) for k in TEXT_FIELDS}
    form.update({k: ("on" if pet[k] else "") for k in PRIVACY_FIELDS})
    return form


def get_my_pet(pet_id):
    pet = get_db().execute("SELECT * FROM pets WHERE id = ? AND user_id = ?",
                           (pet_id, current_user()["id"])).fetchone()
    if pet is None:
        abort(404)
    return pet


def new_public_id(db):
    while True:
        pid = secrets.token_urlsafe(6)
        if not db.execute("SELECT 1 FROM pets WHERE public_id = ?", (pid,)).fetchone():
            return pid


def render_pet_form(mode, form, vacc_rows, pet=None, status=200):
    return render_template("pet_form.html", mode=mode, form=form, vacc_rows=vacc_rows, pet=pet,
                           months=MONTHS, species_list=SPECIES), status


@app.route("/pets/new", methods=["GET", "POST"])
@login_required
def pet_new():
    if current_user()["role"] == "vet":
        abort(403)
    if request.method == "GET":
        kind = "community" if request.args.get("kind") == "community" else "owned"
        return render_pet_form("new", {"kind": kind, "show_notes": "on", "show_vacc": "on",
                                       "show_map": "on"}, [])
    f = request.form
    vals, rows, errors = read_pet_form(f)
    photo = None
    if not errors:
        photo, perr = save_photo(request.files.get("photo"))
        if perr:
            errors.append(perr)
    if errors:
        for e in errors:
            flash(e, "error")
        return render_pet_form("new", f, form_vacc_rows(f))
    db, user = get_db(), current_user()
    cols = ["public_id", "user_id", "photo", "created_at"] + TEXT_FIELDS + PRIVACY_FIELDS
    values = [new_public_id(db), user["id"], photo, now_iso()] + [vals[k] for k in TEXT_FIELDS + PRIVACY_FIELDS]
    cur = db.execute(f"INSERT INTO pets ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", values)
    save_vaccinations(db, cur.lastrowid, rows)
    db.commit()
    notify.notify_async(user["email"], [], f"PetID: {vals['name']} is registered",
                        f"Hi {user['name']},\n\n{vals['name']} is now registered on PetID.\n"
                        f"Manage the pet and download the QR tag here:\n"
                        f"{base_url()}{url_for('manage', pet_id=cur.lastrowid)}\n")
    flash("Pet registered! Download the QR tag below.", "ok")
    return redirect(url_for("manage", pet_id=cur.lastrowid))


@app.route("/pets/<int:pet_id>/edit", methods=["GET", "POST"])
@login_required
def pet_edit(pet_id):
    pet = get_my_pet(pet_id)
    if request.method == "GET":
        return render_pet_form("edit", pet_to_form(pet), vacc_rows_for_form(pet_id), pet)
    f = request.form
    vals, rows, errors = read_pet_form(f)
    photo = None
    if not errors:
        photo, perr = save_photo(request.files.get("photo"))
        if perr:
            errors.append(perr)
    if errors:
        for e in errors:
            flash(e, "error")
        return render_pet_form("edit", f, form_vacc_rows(f), pet, 200)
    db = get_db()
    sets = [f"{k} = ?" for k in TEXT_FIELDS + PRIVACY_FIELDS]
    params = [vals[k] for k in TEXT_FIELDS + PRIVACY_FIELDS]
    if photo:
        sets.append("photo = ?")
        params.append(photo)
    db.execute(f"UPDATE pets SET {', '.join(sets)} WHERE id = ?", params + [pet_id])
    save_vaccinations(db, pet_id, rows)
    db.commit()
    if photo:
        delete_photo(pet["photo"])
    flash("Saved. The QR tag did not change.", "ok")
    return redirect(url_for("manage", pet_id=pet_id))


@app.route("/pets/<int:pet_id>/delete", methods=["POST"])
@login_required
def pet_delete(pet_id):
    pet = get_my_pet(pet_id)
    db = get_db()
    db.execute("DELETE FROM pets WHERE id = ?", (pet_id,))      # children are removed automatically
    db.commit()
    delete_photo(pet["photo"])
    flash(f"{pet['name']} was deleted. Its QR tag no longer works.", "ok")
    return redirect(url_for("dashboard"))


@app.route("/pets/<int:pet_id>")
@login_required
def manage(pet_id):
    pet = get_my_pet(pet_id)
    db = get_db()
    reports = db.execute("SELECT * FROM reports WHERE pet_id = ? ORDER BY id DESC", (pet_id,)).fetchall()
    scans = db.execute("SELECT * FROM scans WHERE pet_id = ? ORDER BY id DESC LIMIT 20", (pet_id,)).fetchall()
    scan_count = db.execute("SELECT COUNT(*) FROM scans WHERE pet_id = ?", (pet_id,)).fetchone()[0]
    pending = db.execute("SELECT * FROM transfers WHERE pet_id = ? AND status = 'pending' AND expires_at > ?",
                         (pet_id, now_iso())).fetchone()
    return render_template("manage.html", pet=pet, reports=reports, scans=scans, scan_count=scan_count,
                           pending_transfer=pending, vaccs=load_vaccinations(pet_id),
                           public_link=base_url() + url_for("pet_page", public_id=pet["public_id"]))


@app.route("/pets/<int:pet_id>/preview")
@login_required
def preview(pet_id):
    """Owner's own view of the public page. Not counted as a scan, no alerts."""
    return render_pet(get_my_pet(pet_id))


@app.route("/pets/<int:pet_id>/lost", methods=["POST"])
@login_required
def toggle_lost(pet_id):
    pet = get_my_pet(pet_id)
    db = get_db()
    db.execute("UPDATE pets SET lost = ? WHERE id = ?", (0 if pet["lost"] else 1, pet_id))
    db.commit()
    flash("Lost mode is now " + ("OFF." if pet["lost"] else "ON."), "ok")
    return redirect(url_for("manage", pet_id=pet_id))


@app.route("/pets/<int:pet_id>/rotate", methods=["POST"])
@login_required
def rotate_qr(pet_id):
    get_my_pet(pet_id)
    db = get_db()
    db.execute("UPDATE pets SET public_id = ? WHERE id = ?", (new_public_id(db), pet_id))
    db.commit()
    flash("New QR code created. The OLD printed tag no longer works - download and print the new one.", "ok")
    return redirect(url_for("manage", pet_id=pet_id))


@app.route("/pets/<int:pet_id>/reports/<int:report_id>/delete", methods=["POST"])
@login_required
def report_delete(pet_id, report_id):
    get_my_pet(pet_id)
    db = get_db()
    db.execute("DELETE FROM reports WHERE id = ? AND pet_id = ?", (report_id, pet_id))
    db.commit()
    flash("Message deleted.", "ok")
    return redirect(url_for("manage", pet_id=pet_id))


@app.route("/pets/<int:pet_id>/reports/clear", methods=["POST"])
@login_required
def reports_clear(pet_id):
    get_my_pet(pet_id)
    db = get_db()
    db.execute("DELETE FROM reports WHERE pet_id = ?", (pet_id,))
    db.commit()
    flash("All finder messages deleted.", "ok")
    return redirect(url_for("manage", pet_id=pet_id))


@app.route("/pets/<int:pet_id>/scans/clear", methods=["POST"])
@login_required
def scans_clear(pet_id):
    get_my_pet(pet_id)
    db = get_db()
    db.execute("DELETE FROM scans WHERE pet_id = ?", (pet_id,))
    db.commit()
    flash("Scan history cleared.", "ok")
    return redirect(url_for("manage", pet_id=pet_id))


# ---------- PDFs ----------
def pet_url(pet):
    return base_url() + url_for("pet_page", public_id=pet["public_id"])


@app.route("/pets/<int:pet_id>/tag.pdf")
@login_required
def download_tag(pet_id):
    pet = get_my_pet(pet_id)
    return send_file(pdfs.build_tag_pdf(pet, pet_url(pet)), mimetype="application/pdf",
                     as_attachment=True, download_name=f"petid-tag-{pet['public_id']}.pdf")


@app.route("/pets/<int:pet_id>/poster.pdf")
@login_required
def download_poster(pet_id):
    pet = get_my_pet(pet_id)
    phone = current_user()["phone"] if request.args.get("phone") == "1" else None
    return send_file(pdfs.build_poster_pdf(pet, pet_url(pet), UPLOAD_DIR, phone),
                     mimetype="application/pdf", as_attachment=True,
                     download_name=f"lost-poster-{pet['public_id']}.pdf")


@app.route("/pets/<int:pet_id>/health-card.pdf")
@login_required
def download_health_card(pet_id):
    pet = get_my_pet(pet_id)
    return send_file(pdfs.build_health_card_pdf(pet, load_vaccinations(pet_id), current_user()),
                     mimetype="application/pdf", as_attachment=True,
                     download_name=f"health-card-{pet['public_id']}.pdf")


# ---------- ownership transfer ----------
@app.route("/pets/<int:pet_id>/transfer", methods=["POST"])
@login_required
def transfer_start(pet_id):
    pet, user, db = get_my_pet(pet_id), current_user(), get_db()
    to_email = request.form.get("to_email", "").strip().lower()
    if not EMAIL_RE.match(to_email) or to_email == user["email"]:
        flash("Enter the new owner's email address (different from yours).", "error")
        return redirect(url_for("manage", pet_id=pet_id))
    db.execute("UPDATE transfers SET status = 'cancelled' WHERE pet_id = ? AND status = 'pending'", (pet_id,))
    token = secrets.token_urlsafe(24)
    db.execute("INSERT INTO transfers (pet_id, token, to_email, created_at, expires_at) VALUES (?,?,?,?,?)",
               (pet_id, token, to_email, now_iso(), (datetime.now() + timedelta(days=7)).isoformat(timespec="seconds")))
    db.commit()
    link = base_url() + url_for("transfer_accept", token=token)
    notify.notify_async(to_email, [], f"{user['name']} wants to transfer {pet['name']} to you on PetID",
                        f"Hi,\n\n{user['name']} wants to transfer {pet['name']} to your PetID account.\n"
                        f"Log in (or sign up with this email) and accept here within 7 days:\n{link}\n")
    flash(f"Transfer request sent to {to_email}. It expires in 7 days.", "ok")
    return redirect(url_for("manage", pet_id=pet_id))


@app.route("/transfer/<token>", methods=["GET", "POST"])
@login_required
def transfer_accept(token):
    db, user = get_db(), current_user()
    tr = db.execute("SELECT t.*, p.name AS pet_name, u.name AS from_name FROM transfers t "
                    "JOIN pets p ON p.id = t.pet_id JOIN users u ON u.id = p.user_id "
                    "WHERE t.token = ?", (token,)).fetchone()
    if not tr or tr["status"] != "pending" or tr["expires_at"] <= now_iso():
        abort(404)
    if tr["to_email"].lower() != user["email"]:
        flash(f"This transfer was sent to a different email address. Log in as {tr['to_email']}.", "error")
        abort(403)
    if request.method == "GET":
        return render_template("transfer_accept.html", tr=tr)
    old_owner = db.execute("SELECT name FROM users WHERE id = (SELECT user_id FROM pets WHERE id = ?)",
                           (tr["pet_id"],)).fetchone()
    db.execute("INSERT INTO ownership_history (pet_id, previous_owner, new_owner, changed_at) VALUES (?,?,?,?)",
               (tr["pet_id"], old_owner["name"] if old_owner else "Previous owner", user["name"], now_iso()))
    db.execute("UPDATE pets SET user_id = ?, backup_name = NULL, backup_phone = NULL WHERE id = ?",
               (user["id"], tr["pet_id"]))
    db.execute("UPDATE transfers SET status = 'accepted' WHERE id = ?", (tr["id"],))
    db.commit()
    flash(f"{tr['pet_name']} is now in your account. The existing QR tag keeps working.", "ok")
    return redirect(url_for("manage", pet_id=tr["pet_id"]))


# =====================================================================
#  Vets
# =====================================================================
def vet_ok():
    u = current_user()
    return u is not None and u["role"] == "vet" and u["vet_approved"]


@app.route("/vet", methods=["GET", "POST"])
@login_required
def vet_home():
    user = current_user()
    if user["role"] != "vet":
        abort(403)
    if not user["vet_approved"]:
        return render_template("vet_pending.html")
    if request.method == "POST":
        code = request.form.get("code", "").strip().rstrip("/").split("/")[-1]
        pet = get_db().execute("SELECT public_id FROM pets WHERE public_id = ?", (code,)).fetchone()
        if not pet:
            flash("No pet found with that code. Use the code printed on the tag URL (the part after /p/).", "error")
        else:
            return redirect(url_for("vet_pet", public_id=pet["public_id"]))
    return render_template("vet_lookup.html")


@app.route("/vet/pet/<public_id>")
@login_required
def vet_pet(public_id):
    if not vet_ok():
        abort(403)
    pet = get_pet_public(public_id)
    return render_template("vet_pet.html", pet=pet, vaccs=load_vaccinations(pet["id"]),
                           age=age_text(pet["birth_month"], pet["birth_year"]))


@app.route("/vet/verify/<int:vacc_id>", methods=["POST"])
@login_required
def vet_verify(vacc_id):
    if not vet_ok():
        abort(403)
    db, vet = get_db(), current_user()
    row = db.execute("SELECT v.id, p.public_id FROM vaccinations v JOIN pets p ON p.id = v.pet_id "
                     "WHERE v.id = ?", (vacc_id,)).fetchone()
    if not row:
        abort(404)
    db.execute("UPDATE vaccinations SET verified_by = ?, verified_at = ?, verified_user_id = ? WHERE id = ?",
               (f"{vet['clinic_name']} (Dr. {vet['name']})", now_iso(), vet["id"], vacc_id))
    db.commit()
    flash("Vaccination marked as verified.", "ok")
    return redirect(url_for("vet_pet", public_id=row["public_id"]))


# =====================================================================
#  Admin
# =====================================================================
@app.route("/admin")
@admin_required
def admin():
    db = get_db()
    one = lambda sql, *p: db.execute(sql, p).fetchone()[0]          # noqa: E731
    week_ago = (datetime.now() - timedelta(days=7)).isoformat(timespec="seconds")
    today, soon = date.today().isoformat(), (date.today() + timedelta(days=14)).isoformat()
    stats = {
        "Owners": one("SELECT COUNT(*) FROM users WHERE role = 'owner'"),
        "Vets": one("SELECT COUNT(*) FROM users WHERE role = 'vet'"),
        "Pets": one("SELECT COUNT(*) FROM pets WHERE kind = 'owned'"),
        "Community animals": one("SELECT COUNT(*) FROM pets WHERE kind = 'community'"),
        "Scans (all time)": one("SELECT COUNT(*) FROM scans"),
        "Scans (last 7 days)": one("SELECT COUNT(*) FROM scans WHERE scanned_at >= ?", week_ago),
        "Finder messages": one("SELECT COUNT(*) FROM reports"),
        "Currently lost": one("SELECT COUNT(*) FROM pets WHERE lost = 1"),
        "Open found reports": one("SELECT COUNT(*) FROM found_reports WHERE status = 'open'"),
        "Adoption listings": one("SELECT COUNT(*) FROM pets WHERE adoption_status = 1"),
        "Service providers": one("SELECT COUNT(*) FROM service_providers WHERE approved = 1"),
        "Providers awaiting approval": one("SELECT COUNT(*) FROM service_providers WHERE approved = 0"),
        "Service bookings": one("SELECT COUNT(*) FROM service_bookings"),
    }
    lost = db.execute("SELECT p.name, p.city, u.email FROM pets p JOIN users u ON u.id = p.user_id "
                      "WHERE p.lost = 1 ORDER BY p.id DESC LIMIT 50").fetchall()
    due = db.execute("SELECT p.name, v.vaccine_name, v.next_due, u.email FROM vaccinations v "
                     "JOIN pets p ON p.id = v.pet_id JOIN users u ON u.id = p.user_id "
                     "WHERE v.next_due BETWEEN ? AND ? ORDER BY v.next_due LIMIT 50", (today, soon)).fetchall()
    vets = db.execute("SELECT * FROM users WHERE role = 'vet' ORDER BY vet_approved, id DESC").fetchall()
    recent = db.execute("SELECT name, email, role, created_at FROM users ORDER BY id DESC LIMIT 10").fetchall()
    return render_template("admin.html", stats=stats, links=ADMIN_TILE_LINKS, lost=lost, due=due, vets=vets, recent=recent)


# Each admin dashboard tile opens one of these lists: kind -> (title, note, column headings, SQL).
ADMIN_VIEWS = {
    "owners": ("Owners", "", ["Name", "Email", "Phone", "Joined", "Pets"],
               "SELECT u.name, u.email, u.phone, u.created_at, (SELECT COUNT(*) FROM pets p WHERE p.user_id = u.id "
               "AND p.kind = 'owned') FROM users u WHERE u.role = 'owner' ORDER BY u.id DESC"),
    "vets": ("Vets", "Approve or revoke vets from the admin dashboard.",
             ["Name", "Clinic", "Registration no.", "Email", "Phone", "Approved"],
             "SELECT name, clinic_name, vet_reg_no, email, phone, CASE vet_approved WHEN 1 THEN 'Yes' ELSE 'No' END "
             "FROM users WHERE role = 'vet' ORDER BY id DESC"),
    "pets": ("Pets", "", ["Pet", "Species", "Breed", "Area", "City", "Owner", "Owner email", "Owner phone", "Registered"],
             "SELECT p.name, p.species, p.breed, p.area, p.city, u.name, u.email, u.phone, p.created_at FROM pets p "
             "JOIN users u ON u.id = p.user_id WHERE p.kind = 'owned' ORDER BY p.id DESC"),
    "community": ("Community animals", "", ["Animal", "Species", "Area", "City", "Added by", "Email", "Added"],
                  "SELECT p.name, p.species, p.area, p.city, u.name, u.email, p.created_at FROM pets p "
                  "JOIN users u ON u.id = p.user_id WHERE p.kind = 'community' ORDER BY p.id DESC"),
    "scans": ("Scans (all time)",
              "Scans are anonymous. Anyone can open a pet's QR page without logging in, so PetID keeps only which pet "
              "was scanned and when. If a finder sends a message, their name and number appear under Finder messages.",
              ["When", "Pet", "Owner", "Owner email", "Owner alerted"],
              "SELECT s.scanned_at, p.name, u.name, u.email, CASE s.alerted WHEN 1 THEN 'Yes' ELSE 'No' END FROM scans s "
              "JOIN pets p ON p.id = s.pet_id JOIN users u ON u.id = p.user_id ORDER BY s.id DESC"),
    "scans7": ("Scans (last 7 days)",
               "Scans are anonymous. PetID keeps only which pet was scanned and when. Finder names and numbers appear "
               "under Finder messages, but only when the finder sent a message.",
               ["When", "Pet", "Owner", "Owner email", "Owner alerted"],
               "SELECT s.scanned_at, p.name, u.name, u.email, CASE s.alerted WHEN 1 THEN 'Yes' ELSE 'No' END FROM scans s "
               "JOIN pets p ON p.id = s.pet_id JOIN users u ON u.id = p.user_id WHERE s.scanned_at >= ? ORDER BY s.id DESC"),
    "messages": ("Finder messages", "Messages sent by people who scanned a QR tag and chose to write to the owner.",
                 ["When", "Pet", "Owner", "Finder name", "Finder phone", "Where found", "Message"],
                 "SELECT r.created_at, p.name, u.name, r.finder_name, r.finder_phone, r.location, r.message FROM reports r "
                 "JOIN pets p ON p.id = r.pet_id JOIN users u ON u.id = p.user_id ORDER BY r.id DESC"),
    "lost": ("Currently lost", "", ["Pet", "Species", "Area", "City", "Owner", "Owner email", "Owner phone"],
             "SELECT p.name, p.species, p.area, p.city, u.name, u.email, u.phone FROM pets p "
             "JOIN users u ON u.id = p.user_id WHERE p.lost = 1 ORDER BY p.id DESC"),
    "found": ("Open found reports", "", ["Reported", "Animal", "Where", "Reporter", "Reporter phone", "Description"],
              "SELECT created_at, species, location, reporter_name, reporter_phone, description FROM found_reports "
              "WHERE status = 'open' ORDER BY id DESC"),
    "adoption": ("Adoption listings", "", ["Pet", "Species", "City", "Listed by", "Email", "Applications"],
                 "SELECT p.name, p.species, p.city, u.name, u.email, (SELECT COUNT(*) FROM adoption_applications a "
                 "WHERE a.pet_id = p.id) FROM pets p JOIN users u ON u.id = p.user_id WHERE p.adoption_status = 1 "
                 "ORDER BY p.id DESC"),
    "providers": ("Service providers", "Approve or hide providers on the Review service providers page.",
                  ["Name", "City", "Email", "Phone", "Services", "Joined"],
                  "SELECT sp.display_name, sp.city, u.email, u.phone, (SELECT GROUP_CONCAT(service_type, ', ') "
                  "FROM provider_services s WHERE s.provider_id = sp.id), sp.created_at FROM service_providers sp "
                  "JOIN users u ON u.id = sp.user_id WHERE sp.approved = 1 ORDER BY sp.id DESC"),
    "pending": ("Providers awaiting approval", "Approve them on the Review service providers page.",
                ["Name", "City", "Email", "Phone", "Services", "Applied"],
                "SELECT sp.display_name, sp.city, u.email, u.phone, (SELECT GROUP_CONCAT(service_type, ', ') "
                "FROM provider_services s WHERE s.provider_id = sp.id), sp.created_at FROM service_providers sp "
                "JOIN users u ON u.id = sp.user_id WHERE sp.approved = 0 ORDER BY sp.id DESC"),
    "bookings": ("Service bookings", "", ["Date", "Time slot", "Service", "Provider", "Pet owner", "Pet", "Price", "Status"],
                 "SELECT b.booking_date, b.slot, b.service_type, sp.display_name, u.name, pet.name, b.price, b.status "
                 "FROM service_bookings b JOIN service_providers sp ON sp.id = b.provider_id "
                 "JOIN users u ON u.id = b.owner_id JOIN pets pet ON pet.id = b.pet_id ORDER BY b.id DESC"),
}
ADMIN_TILE_LINKS = {
    "Owners": "owners", "Vets": "vets", "Pets": "pets", "Community animals": "community",
    "Scans (all time)": "scans", "Scans (last 7 days)": "scans7", "Finder messages": "messages",
    "Currently lost": "lost", "Open found reports": "found", "Adoption listings": "adoption",
    "Service providers": "providers", "Providers awaiting approval": "pending", "Service bookings": "bookings",
}
_ISO_STAMP = re.compile(r"^(\d{4}-\d\d-\d\d)T(\d\d:\d\d)")


@app.route("/admin/view/<kind>")
@admin_required
def admin_view(kind):
    """Detail list behind one admin dashboard tile."""
    if kind not in ADMIN_VIEWS:
        abort(404)
    title, note, headings, sql = ADMIN_VIEWS[kind]
    params = ((datetime.now() - timedelta(days=7)).isoformat(timespec="seconds"),) if kind == "scans7" else ()
    rows = []
    for raw in get_db().execute(sql + " LIMIT 501", params).fetchall():
        row = []
        for cell in raw:
            if isinstance(cell, str):
                cell = _ISO_STAMP.sub(r"\1 \2", cell)
            row.append("-" if cell in (None, "") else cell)
        rows.append(row)
    return render_template("admin_list.html", title=title, note=note, headings=headings, rows=rows[:500],
                           truncated=len(rows) > 500)


@app.route("/admin/vet/<int:user_id>/<action>", methods=["POST"])
@admin_required
def admin_vet(user_id, action):
    if action not in ("approve", "revoke"):
        abort(404)
    db = get_db()
    db.execute("UPDATE users SET vet_approved = ? WHERE id = ? AND role = 'vet'",
               (1 if action == "approve" else 0, user_id))
    db.commit()
    flash("Vet " + ("approved." if action == "approve" else "access revoked."), "ok")
    return redirect(url_for("admin"))



# =====================================================================
#  PetID Plus: lost/found matching, adoption, health timeline, community
# =====================================================================
def _award(user_id, action, points, details=""):
    if user_id:
        get_db().execute("INSERT INTO community_points (user_id, action, points, details, created_at) VALUES (?,?,?,?,?)",
                         (user_id, action, points, details[:200], now_iso()))
        get_db().commit()


def _average_hash(path):
    """Lightweight visual fingerprint for demo matching; not a trained AI model."""
    try:
        with Image.open(path) as im:
            im = ImageOps.fit(im.convert("L"), (8, 8))
            px = list(im.getdata())
        avg = sum(px) / len(px)
        return sum((1 << i) for i, value in enumerate(px) if value >= avg)
    except Exception:
        return None


def _visual_matches(photo_name, limit=8):
    source = os.path.join(UPLOAD_DIR, photo_name)
    target_hash = _average_hash(source)
    if target_hash is None:
        return []
    rows = get_db().execute("SELECT p.*, u.name AS owner_name FROM pets p JOIN users u ON u.id=p.user_id "
                            "WHERE p.photo IS NOT NULL ORDER BY p.id DESC LIMIT 1000").fetchall()
    matches = []
    for pet in rows:
        candidate = _average_hash(os.path.join(UPLOAD_DIR, pet["photo"]))
        if candidate is None:
            continue
        distance = (target_hash ^ candidate).bit_count()
        similarity = round((64 - distance) * 100 / 64)
        matches.append({"pet": pet, "similarity": similarity})
    return sorted(matches, key=lambda x: x["similarity"], reverse=True)[:limit]


@app.route("/lost-found", methods=["GET", "POST"])
def lost_found():
    db = get_db()
    if request.method == "POST":
        f = request.form
        if honeypot_tripped(f) or rate_limited(f"found-report:{ip()}", 6, 3600):
            flash("Please wait before submitting another report.", "error")
            return redirect(url_for("lost_found"))
        if not captcha_ok(f):
            flash("The quick check answer was wrong. Please try again.", "error")
            return redirect(url_for("lost_found"))
        description = f.get("description", "").strip()[:1000]
        location = f.get("location", "").strip()[:200]
        species = f.get("species", "").strip()[:40]
        reporter = current_user()
        if not description or not location:
            flash("Add a description and the area where the animal was seen.", "error")
            return redirect(url_for("lost_found"))
        photo, err = save_photo(request.files.get("photo"))
        if err:
            flash(err, "error")
            return redirect(url_for("lost_found"))
        lat, lng = parse_coord(f.get("lat"), -90, 90), parse_coord(f.get("lng"), -180, 180)
        if lat is None or lng is None:
            lat = lng = None
        cur = db.execute("INSERT INTO found_reports (reporter_user_id, reporter_name, reporter_phone, photo, description, species, location, lat, lng, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                         (reporter["id"] if reporter else None, reporter["name"] if reporter else f.get("name", "")[:100],
                          f.get("phone", "")[:30], photo, description, species, location, lat, lng, now_iso()))
        db.commit()
        _award(reporter["id"] if reporter else None, "Animal sighting reported", 10, location)
        # Notify only strong visual candidates; wording deliberately says "possible match".
        if photo:
            for candidate in _visual_matches(photo, limit=5):
                if candidate["similarity"] < 68:
                    continue
                owner = db.execute("SELECT u.email, u.name FROM users u WHERE u.id=?",
                                   (candidate["pet"]["user_id"],)).fetchone()
                if owner:
                    notify.notify_async(owner["email"], [], f"PetID possible match for {candidate['pet']['name']}",
                        f"Hi {owner['name']},\n\nA newly reported animal photo has a visual similarity score of {candidate['similarity']}% with {candidate['pet']['name']}. This is only an unverified lead, not identity confirmation. Review the report here: {base_url() + url_for('lost_found_matches', report_id=cur.lastrowid)}\n")
        return redirect(url_for("lost_found_matches", report_id=cur.lastrowid))
    reports = db.execute("SELECT * FROM found_reports WHERE status='open' ORDER BY id DESC LIMIT 50").fetchall()
    return render_template("lost_found.html", reports=reports)


@app.route("/lost-found/<int:report_id>/matches")
def lost_found_matches(report_id):
    report = get_db().execute("SELECT * FROM found_reports WHERE id=?", (report_id,)).fetchone()
    if not report:
        abort(404)
    matches = _visual_matches(report["photo"]) if report["photo"] else []
    return render_template("matches.html", report=report, matches=matches)


@app.route("/lost-found/<int:report_id>/close", methods=["POST"])
@login_required
def close_found_report(report_id):
    db = get_db()
    row = db.execute("SELECT * FROM found_reports WHERE id=?", (report_id,)).fetchone()
    if not row:
        abort(404)
    if row["reporter_user_id"] != current_user()["id"] and current_user()["role"] != "admin":
        abort(403)
    db.execute("UPDATE found_reports SET status='resolved' WHERE id=?", (report_id,))
    db.commit()
    _award(current_user()["id"], "Resolved animal sighting", 15, row["location"])
    flash("Report marked as resolved.", "ok")
    return redirect(url_for("lost_found"))


@app.route("/adopt")
def adoption_list():
    pets = get_db().execute("SELECT p.*, u.name AS owner_name, u.phone AS owner_phone FROM pets p JOIN users u ON u.id=p.user_id WHERE p.adoption_status=1 ORDER BY p.id DESC LIMIT 100").fetchall()
    return render_template("adoption.html", pets=pets)


@app.route("/pets/<int:pet_id>/adoption", methods=["POST"])
@login_required
def toggle_adoption(pet_id):
    pet = get_my_pet(pet_id)
    enabled = 0 if pet["adoption_status"] else 1
    get_db().execute("UPDATE pets SET adoption_status=? WHERE id=?", (enabled, pet_id))
    get_db().commit()
    flash("Pet listed for adoption." if enabled else "Adoption listing removed.", "ok")
    return redirect(url_for("manage", pet_id=pet_id))


HOUSING = {"own": "I own my home", "rented": "I rent my home", "family": "I live with my family"}


def _adoption_form(form):
    """Validate the adopter questionnaire. Returns (values, error_message)."""
    def text(key, limit=200):
        return form.get(key, "").strip()[:limit]
    values = dict(address=text("address"), housing=text("housing"), landlord_ok=text("landlord_ok"),
                  income_stable=text("income_stable"), had_pets=text("had_pets"), past_pets=text("past_pets", 300),
                  household_agrees=text("household_agrees"), message=text("message", 1000))
    try:
        values["hours_alone"] = int(text("hours_alone", 3))
    except ValueError:
        values["hours_alone"] = None
    error = None
    if len(values["address"]) < 5:
        error = "Tell us where you live (area and city)."
    elif values["housing"] not in HOUSING:
        error = "Choose your housing situation."
    elif values["housing"] == "rented" and values["landlord_ok"] not in ("yes", "no"):
        error = "Tell us whether your landlord allows pets."
    elif values["income_stable"] not in ("yes", "no"):
        error = "Tell us whether you have a steady source of income."
    elif values["had_pets"] not in ("yes", "no"):
        error = "Tell us whether you have had pets before."
    elif values["had_pets"] == "yes" and len(values["past_pets"]) < 3:
        error = "Tell us briefly which pets you had and what happened to them."
    elif values["hours_alone"] is None or not 0 <= values["hours_alone"] <= 24:
        error = "Enter how many hours a day the pet would be alone (0 to 24)."
    elif values["household_agrees"] not in ("yes", "no"):
        error = "Tell us whether everyone at home agrees to the adoption."
    elif form.get("vet_commit") != "on":
        error = "Please confirm you will provide food, vaccinations and vet care."
    elif len(values["message"]) < 20:
        error = "Write a few sentences about why you want to adopt this pet."
    if values["housing"] != "rented":
        values["landlord_ok"] = ""
    if values["had_pets"] != "yes":
        values["past_pets"] = ""
    return values, error


def _adoption_concerns(a):
    """Points the caretaker may want to check before approving. A guide, not an automatic rule."""
    if not a["address"]:
        return ["This application was sent before the questionnaire existed. Ask the applicant for details."]
    notes = []
    if a["housing"] == "rented" and a["landlord_ok"] != "yes":
        notes.append("Rents their home and has not confirmed the landlord allows pets.")
    if a["income_stable"] != "yes":
        notes.append("No steady income reported. Ask how they will cover food and vet costs.")
    if a["had_pets"] != "yes":
        notes.append("First-time pet owner.")
    if (a["hours_alone"] or 0) > 8:
        notes.append(f"The pet would be alone about {a['hours_alone']} hours a day.")
    if a["household_agrees"] != "yes":
        notes.append("Not everyone at home has agreed to the adoption.")
    return notes


@app.route("/adopt/<int:pet_id>/apply", methods=["GET", "POST"])
@login_required
def adoption_apply(pet_id):
    db, user = get_db(), current_user()
    pet = db.execute("SELECT p.*, u.name AS owner_name, u.email AS owner_email FROM pets p "
                     "JOIN users u ON u.id = p.user_id WHERE p.id = ? AND p.adoption_status = 1", (pet_id,)).fetchone()
    if not pet:
        abort(404)
    if pet["user_id"] == user["id"]:
        flash("You cannot apply to adopt your own pet.", "error")
        return redirect(url_for("adoption_list"))
    if db.execute("SELECT 1 FROM adoption_applications WHERE pet_id = ? AND applicant_id = ?",
                  (pet_id, user["id"])).fetchone():
        flash("You have already applied for this pet.", "error")
        return redirect(url_for("adoption_list"))
    if request.method == "POST":
        v, error = _adoption_form(request.form)
        if error:
            flash(error, "error")
            return render_template("adopt_apply.html", pet=pet, housing=HOUSING, form=request.form), 400
        db.execute("INSERT INTO adoption_applications (pet_id, applicant_id, message, address, housing, landlord_ok, "
                   "income_stable, had_pets, past_pets, hours_alone, household_agrees, created_at) "
                   "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                   (pet_id, user["id"], v["message"], v["address"], v["housing"], v["landlord_ok"], v["income_stable"],
                    v["had_pets"], v["past_pets"], v["hours_alone"], v["household_agrees"], now_iso()))
        db.commit()
        _award(user["id"], "Adoption application", 5, pet["name"])
        notify.notify_async(pet["owner_email"], [], f"PetID: new adoption application for {pet['name']}",
                            f"{user['name']} applied to adopt {pet['name']}. Log in to PetID, open the pet and choose "
                            f"'View adoption applications' to read their answers.")
        flash("Your adoption application was sent to the caretaker.", "ok")
        return redirect(url_for("adoption_list"))
    return render_template("adopt_apply.html", pet=pet, housing=HOUSING, form={})


@app.route("/pets/<int:pet_id>/applications")
@login_required
def adoption_applications(pet_id):
    pet = get_my_pet(pet_id)
    rows = get_db().execute("SELECT a.*, u.name, u.email, u.phone FROM adoption_applications a "
                            "JOIN users u ON u.id = a.applicant_id WHERE a.pet_id = ? ORDER BY a.id DESC",
                            (pet_id,)).fetchall()
    return render_template("applications.html", pet=pet, applications=[(r, _adoption_concerns(r)) for r in rows],
                           housing=HOUSING)


@app.route("/adoption-application/<int:application_id>/<action>", methods=["POST"])
@login_required
def adoption_application_action(application_id, action):
    if action not in ("approve", "decline"):
        abort(404)
    db, me = get_db(), current_user()
    row = db.execute("SELECT a.*, p.user_id, p.name AS pet_name, au.name AS applicant_name, au.email AS applicant_email "
                     "FROM adoption_applications a JOIN pets p ON p.id = a.pet_id "
                     "JOIN users au ON au.id = a.applicant_id WHERE a.id = ?", (application_id,)).fetchone()
    if not row:
        abort(404)
    if row["user_id"] != me["id"] and me["role"] != "admin":
        abort(403)
    back = redirect(url_for("adoption_applications", pet_id=row["pet_id"]) if row["user_id"] == me["id"]
                    else url_for("admin"))
    if row["status"] != "pending":
        flash("This application was already handled.", "error")
        return back
    decided = (now_iso(), me["id"], application_id)
    if action == "decline":
        db.execute("UPDATE adoption_applications SET status = 'declined', decided_at = ?, decided_by = ? WHERE id = ?", decided)
        db.commit()
        notify.notify_async(row["applicant_email"], [], f"PetID: update on your application for {row['pet_name']}",
                            f"Thank you for applying to adopt {row['pet_name']}. The caretaker chose another option this time. "
                            f"There are more pets waiting under Adopt.")
        flash("Application declined.", "ok")
        return back
    db.execute("UPDATE adoption_applications SET status = 'approved', decided_at = ?, decided_by = ? WHERE id = ?", decided)
    db.execute("INSERT INTO ownership_history (pet_id, previous_owner, new_owner, changed_at) VALUES (?,?,?,?)",
               (row["pet_id"], me["name"], row["applicant_name"], now_iso()))
    db.execute("UPDATE pets SET user_id = ?, adoption_status = 0 WHERE id = ?", (row["applicant_id"], row["pet_id"]))
    db.execute("UPDATE adoption_applications SET status = 'closed' WHERE pet_id = ? AND id != ? AND status = 'pending'",
               (row["pet_id"], application_id))
    db.commit()
    _award(row["applicant_id"], "Adoption approved", 25, row["pet_name"])
    notify.notify_async(row["applicant_email"], [], f"PetID: congratulations, {row['pet_name']} is yours!",
                        f"{me['name']} approved your adoption application and {row['pet_name']} has been transferred to "
                        f"your PetID account. Log in and open your dashboard to see the pet, its health card and QR tag.")
    return redirect(url_for("adoption_transferred", application_id=application_id))


@app.route("/adopt/transferred/<int:application_id>")
@login_required
def adoption_transferred(application_id):
    """Congratulations page shown to the previous caretaker and the new owner after an approval."""
    me = current_user()
    row = get_db().execute(
        "SELECT a.*, p.name AS pet_name, p.species, p.photo, au.name AS adopter_name, au.phone AS adopter_phone, "
        "au.email AS adopter_email, du.name AS giver_name, du.phone AS giver_phone "
        "FROM adoption_applications a JOIN pets p ON p.id = a.pet_id JOIN users au ON au.id = a.applicant_id "
        "LEFT JOIN users du ON du.id = a.decided_by WHERE a.id = ? AND a.status = 'approved'",
        (application_id,)).fetchone()
    if not row:
        abort(404)
    if me["id"] not in (row["applicant_id"], row["decided_by"]) and me["role"] != "admin":
        abort(403)
    return render_template("adopt_done.html", a=row, is_new_owner=(me["id"] == row["applicant_id"]))


@app.route("/emergency/<public_id>")
def emergency_pet(public_id):
    pet = get_pet_public(public_id)
    owner = get_db().execute("SELECT name, phone FROM users WHERE id=?", (pet["user_id"],)).fetchone()
    return render_template("emergency.html", pet=pet, owner=owner,
                           vaccs=load_vaccinations(pet["id"]))


@app.route("/pets/<int:pet_id>/health", methods=["GET", "POST"])
@login_required
def pet_health(pet_id):
    pet = get_my_pet(pet_id)
    db = get_db()
    if request.method == "POST":
        kind = request.form.get("log_type", "").strip()[:40]
        value = request.form.get("value", "").strip()[:100]
        notes = request.form.get("notes", "").strip()[:500]
        if kind and value:
            db.execute("INSERT INTO health_logs (pet_id, log_type, value, notes, logged_at) VALUES (?,?,?,?,?)",
                       (pet_id, kind, value, notes, now_iso()))
            db.commit()
            flash("Health entry saved.", "ok")
        else:
            flash("Enter a health metric and value.", "error")
        return redirect(url_for("pet_health", pet_id=pet_id))
    logs = db.execute("SELECT * FROM health_logs WHERE pet_id=? ORDER BY logged_at DESC LIMIT 100", (pet_id,)).fetchall()
    return render_template("health.html", pet=pet, logs=logs)


@app.route("/pets/<int:pet_id>/health-report.pdf")
@login_required
def health_report_pdf(pet_id):
    pet = get_my_pet(pet_id)
    logs = get_db().execute("SELECT * FROM health_logs WHERE pet_id=? ORDER BY logged_at DESC", (pet_id,)).fetchall()
    output = pdfs.build_health_summary_pdf(pet, load_vaccinations(pet_id), logs, current_user())
    return send_file(output, mimetype="application/pdf", as_attachment=True,
                     download_name=f"petid-health-summary-{pet['public_id']}.pdf")


@app.route("/assistant", methods=["GET", "POST"])
def vet_assistant():
    question, answer = "", ""
    if request.method == "POST":
        question = request.form.get("question", "").strip()[:1000]
        q = question.lower()
        if any(w in q for w in ("breath", "bleed", "seizure", "poison", "unconscious", "hit by", "unable to stand")):
            answer = "This may be an emergency. Contact an emergency veterinarian immediately and travel to the nearest veterinary clinic. Do not give human medicines or induce vomiting unless a veterinarian instructs you."
        elif any(w in q for w in ("vaccine", "vaccination", "rabies")):
            answer = "Vaccination schedules depend on species, age, health and local disease risk. Ask a registered veterinarian to set the correct schedule and record each dose in PetID."
        elif any(w in q for w in ("eat", "food", "not eating", "appetite")):
            answer = "A change in appetite can have many causes. Keep fresh water available and contact a veterinarian if your pet refuses food, seems weak, vomits repeatedly, or the change persists."
        elif any(w in q for w in ("itch", "scratch", "skin", "hair")):
            answer = "Skin irritation has several possible causes, including parasites and allergies. Avoid applying human creams; arrange a veterinary check, especially if there are sores, swelling or worsening symptoms."
        else:
            answer = "I can share general pet-care information, but I cannot diagnose. Tell me the species, age, symptoms and how long they have been present, and contact a veterinarian for individual advice."
    return render_template("assistant.html", question=question, answer=answer)


@app.route("/rescue-map")
def rescue_map():
    rows = get_db().execute("SELECT id, description, species, location, lat, lng, photo, created_at FROM found_reports WHERE status='open' AND lat IS NOT NULL AND lng IS NOT NULL ORDER BY id DESC LIMIT 300").fetchall()
    points = [{"lat": r["lat"], "lng": r["lng"], "label": (r["species"] or "Animal") + " · " + r["location"],
               "description": r["description"], "photo": url_for("uploaded_file", filename=r["photo"]) if r["photo"] else ""}
              for r in rows]
    return render_template("rescue_map.html", points=points, reports=rows)


@app.route("/leaderboard")
def leaderboard():
    rows = get_db().execute("SELECT u.name, SUM(c.points) AS score, COUNT(*) AS actions FROM community_points c JOIN users u ON u.id=c.user_id GROUP BY c.user_id ORDER BY score DESC LIMIT 20").fetchall()
    return render_template("leaderboard.html", rows=rows)


@app.route("/passport/<public_id>")
def pet_passport(public_id):
    pet = get_pet_public(public_id)
    owner = get_db().execute("SELECT name FROM users WHERE id=?", (pet["user_id"],)).fetchone()
    history = get_db().execute("SELECT * FROM ownership_history WHERE pet_id=? ORDER BY id", (pet["id"],)).fetchall()
    return render_template("passport.html", pet=pet, owner=owner, history=history,
                           vaccs=load_vaccinations(pet["id"]))

# =====================================================================
#  Scheduled jobs
# =====================================================================
@app.route("/tasks/reminders")
def tasks_reminders():
    """Call this once a day from a free cron service: /tasks/reminders?token=<CRON_TOKEN>"""
    token = os.environ.get("CRON_TOKEN", "")
    if not token or not safe_equal(request.args.get("token", ""), token):
        abort(403)
    return jsonify(sent=tasks.run_reminders(get_db()))


from services import bp as services_bp          # noqa: E402  (pet services marketplace)
app.register_blueprint(services_bp)

init_db()
if os.environ.get("ENABLE_SCHEDULER") == "1":       # for hosts running a single worker
    tasks.start_scheduler()

if __name__ == "__main__":
    if os.environ.get("RUN_SCHEDULER", "1") == "1" and os.environ.get("ENABLE_SCHEDULER") != "1":
        tasks.start_scheduler()
    # host 0.0.0.0 lets a phone on the same Wi-Fi open the site (needed to test QR scanning)
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")),
            debug=os.environ.get("DEBUG") == "1")
