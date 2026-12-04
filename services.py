"""PetID Services: owners book trainers, walkers, groomers, sitters and pet taxis.

Flow:  provider signs up -> admin approves -> owner browses and books one pet
       -> provider accepts / declines -> provider completes with a session note -> owner reviews.

Privacy:  a provider sees only the pet's name, species and temperament until a booking is
          accepted.  Phone numbers and medical / food notes are shared only after acceptance.
"""
import secrets
from datetime import date, datetime, timedelta

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

import notify
from db import get_db
from security import admin_required, current_user, login_required

bp = Blueprint("services", __name__, url_prefix="/services")

SPECIES = ["Dog", "Cat", "Rabbit", "Bird", "Other"]
ALL_SLOTS = ("morning", "afternoon", "evening")
SLOT_LABELS = {"morning": "Morning (6-10 AM)", "afternoon": "Afternoon (12-4 PM)",
               "evening": "Evening (5-8 PM)"}
# type -> (label, icon, slots the provider may offer)
SERVICE_TYPES = {
    "trainer": ("Personal trainer", "🎓", ALL_SLOTS),
    "morning_walker": ("Morning walker", "🌅", ("morning",)),
    "evening_walker": ("Evening walker", "🌇", ("evening",)),
    "groomer": ("Groomer", "✂️", ALL_SLOTS),
    "sitter": ("Pet sitter", "🏠", ALL_SLOTS),
    "taxi": ("Pet taxi", "🚕", ALL_SLOTS),
}
REPEATABLE = {"morning_walker", "evening_walker", "sitter"}   # can be booked for several days in a row
MAX_ADVANCE_DAYS = 60
MAX_REPEAT_DAYS = 14
MAX_PRICE = 100000
CITIES = ["Jammu", "Srinagar", "Udhampur", "Kathua", "Samba", "Delhi", "Chandigarh", "Amritsar",
          "Ludhiana", "Jalandhar", "Mumbai", "Pune", "Bengaluru", "Hyderabad", "Chennai", "Kolkata"]
ACTIVE = ("requested", "accepted")


# ---------------------------------------------------------------- helpers
def now_iso():
    return datetime.now().isoformat(timespec="seconds")


def label(service_type):
    return SERVICE_TYPES.get(service_type, (service_type, "", ()))[0]


def icon(service_type):
    return SERVICE_TYPES.get(service_type, ("", "🐾", ()))[1]


def my_provider():
    return get_db().execute("SELECT * FROM service_providers WHERE user_id = ?",
                            (current_user()["id"],)).fetchone()


def to_int(value, low, high, default=None):
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return number if low <= number <= high else default


def send(email, subject, body):
    notify.notify_async(email, [], subject, body)


def provider_stats(provider_id):
    row = get_db().execute("SELECT AVG(rating), COUNT(*) FROM service_reviews WHERE provider_id = ?",
                           (provider_id,)).fetchone()
    return (round(row[0], 1) if row[0] else None), row[1]


@bp.app_context_processor
def inject_service_helpers():
    return dict(service_label=label, service_icon=icon, slot_labels=SLOT_LABELS)


# ---------------------------------------------------------------- browse
@bp.route("/")
def browse():
    db = get_db()
    stype = request.args.get("type", "")
    city = request.args.get("city", "").strip()
    max_price = to_int(request.args.get("max_price", ""), 0, MAX_PRICE)
    sort = request.args.get("sort", "rating")
    sql = ("SELECT ps.service_type, ps.price, ps.slots, p.id AS provider_id, p.display_name, p.city, "
           "p.area, p.bio, p.experience_years, "
           "(SELECT AVG(rating) FROM service_reviews r WHERE r.provider_id = p.id) AS avg_rating, "
           "(SELECT COUNT(*) FROM service_reviews r WHERE r.provider_id = p.id) AS review_count "
           "FROM provider_services ps JOIN service_providers p ON p.id = ps.provider_id "
           "WHERE p.approved = 1 AND p.active = 1")
    params = []
    if stype in SERVICE_TYPES:
        sql += " AND ps.service_type = ?"
        params.append(stype)
    else:
        stype = ""
    if city:
        sql += " AND lower(p.city) = lower(?)"
        params.append(city)
    if max_price is not None:
        sql += " AND ps.price <= ?"
        params.append(max_price)
    sql += " ORDER BY ps.price ASC" if sort == "price" else " ORDER BY avg_rating DESC, review_count DESC, ps.price ASC"
    rows = db.execute(sql + " LIMIT 100", params).fetchall()
    cities = [r[0] for r in db.execute("SELECT DISTINCT city FROM service_providers WHERE approved = 1 "
                                       "AND active = 1 ORDER BY city")]
    return render_template("services.html", rows=rows, types=SERVICE_TYPES, cities=cities,
                           sel_type=stype, sel_city=city, max_price=max_price or "", sort=sort,
                           provider=my_provider() if current_user() else None)


@bp.route("/provider/<int:provider_id>")
def provider_page(provider_id):
    db = get_db()
    provider = db.execute("SELECT p.*, u.name AS user_name FROM service_providers p "
                          "JOIN users u ON u.id = p.user_id WHERE p.id = ?", (provider_id,)).fetchone()
    if provider is None:
        abort(404)
    user = current_user()
    is_mine = bool(user and user["id"] == provider["user_id"])
    if not provider["approved"] and not is_mine and not (user and user["role"] == "admin"):
        abort(404)
    services = db.execute("SELECT * FROM provider_services WHERE provider_id = ? ORDER BY price",
                          (provider_id,)).fetchall()
    reviews = db.execute("SELECT r.*, u.name FROM service_reviews r JOIN users u ON u.id = r.owner_id "
                         "WHERE r.provider_id = ? ORDER BY r.id DESC LIMIT 20", (provider_id,)).fetchall()
    avg, count = provider_stats(provider_id)
    pets = []
    if user and not is_mine:
        pets = db.execute("SELECT id, name, species FROM pets WHERE user_id = ? AND kind = 'owned' "
                          "ORDER BY name", (user["id"],)).fetchall()
    return render_template("service_provider.html", provider=provider, services=services, reviews=reviews,
                           avg=avg, count=count, pets=pets, is_mine=is_mine, today=date.today().isoformat(),
                           max_date=(date.today() + timedelta(days=MAX_ADVANCE_DAYS)).isoformat(),
                           repeatable=REPEATABLE, max_repeat=MAX_REPEAT_DAYS)


# ---------------------------------------------------------------- become a provider
@bp.route("/become-provider", methods=["GET", "POST"])
@login_required
def become_provider():
    db = get_db()
    user = current_user()
    provider = my_provider()
    current = {}
    if provider:
        for row in db.execute("SELECT * FROM provider_services WHERE provider_id = ?", (provider["id"],)):
            current[row["service_type"]] = row
    if request.method == "POST":
        f = request.form
        name, city = f.get("display_name", "").strip()[:60], f.get("city", "").strip()[:60]
        area, bio = f.get("area", "").strip()[:80], f.get("bio", "").strip()[:600]
        years = to_int(f.get("experience_years", "0"), 0, 60, 0)
        pet_types = [s for s in f.getlist("pet_types") if s in SPECIES]
        chosen, error = {}, None
        for stype, (_, _, allowed) in SERVICE_TYPES.items():
            if f.get(f"svc_{stype}") != "on":
                continue
            price = to_int(f.get(f"price_{stype}", ""), 0, MAX_PRICE)
            slots = [s for s in f.getlist(f"slots_{stype}") if s in allowed] or (
                list(allowed) if len(allowed) == 1 else [])
            capacity = to_int(f.get(f"capacity_{stype}", "3"), 1, 20, 3)
            if price is None:
                error = f"Enter a price between 0 and {MAX_PRICE} for {label(stype)}."
            elif not slots:
                error = f"Choose at least one time slot for {label(stype)}."
            chosen[stype] = (price, ",".join(slots), capacity)
        if len(name) < 2 or len(city) < 2:
            error = "Enter your name or business name and your city."
        elif not chosen:
            error = "Choose at least one service to offer."
        elif not pet_types:
            error = "Choose at least one kind of pet you can work with."
        if error:
            flash(error, "error")
            return render_template("service_become.html", provider=provider, current=current, types=SERVICE_TYPES,
                                   species=SPECIES, cities=CITIES, form=f), 400
        if provider:
            db.execute("UPDATE service_providers SET display_name=?, city=?, area=?, bio=?, experience_years=?, "
                       "pet_types=? WHERE id=?", (name, city, area, bio, years, ",".join(pet_types), provider["id"]))
            provider_id = provider["id"]
        else:
            cur = db.execute("INSERT INTO service_providers (user_id, display_name, city, area, bio, "
                             "experience_years, pet_types, created_at) VALUES (?,?,?,?,?,?,?,?)",
                             (user["id"], name, city, area, bio, years, ",".join(pet_types), now_iso()))
            provider_id = cur.lastrowid
        for stype, (price, slots, capacity) in chosen.items():
            db.execute("INSERT INTO provider_services (provider_id, service_type, price, slots, capacity) "
                       "VALUES (?,?,?,?,?) ON CONFLICT(provider_id, service_type) DO UPDATE SET "
                       "price=excluded.price, slots=excluded.slots, capacity=excluded.capacity",
                       (provider_id, stype, price, slots, capacity))
        placeholders = ",".join("?" * len(chosen))
        db.execute(f"DELETE FROM provider_services WHERE provider_id = ? AND service_type NOT IN ({placeholders})",
                   (provider_id, *chosen))
        db.commit()
        if provider:
            flash("Your provider profile was updated.", "ok")
        else:
            flash("Profile submitted. It will appear in Services after an admin approves it.", "ok")
        return redirect(url_for("services.dashboard"))
    return render_template("service_become.html", provider=provider, current=current, types=SERVICE_TYPES,
                           species=SPECIES, cities=CITIES, form={})


@bp.route("/provider/toggle", methods=["POST"])
@login_required
def toggle_active():
    provider = my_provider()
    if provider is None:
        abort(404)
    get_db().execute("UPDATE service_providers SET active = ? WHERE id = ?",
                     (0 if provider["active"] else 1, provider["id"]))
    get_db().commit()
    flash("New requests are paused." if provider["active"] else "You are accepting new requests again.", "ok")
    return redirect(url_for("services.dashboard"))


# ---------------------------------------------------------------- booking (owner)
@bp.route("/book/<int:provider_id>/<service_type>", methods=["POST"])
@login_required
def book(provider_id, service_type):
    db = get_db()
    user = current_user()
    row = db.execute("SELECT ps.*, p.user_id AS provider_user_id, p.pet_types, p.display_name, p.approved, "
                     "p.active, u.email AS provider_email FROM provider_services ps "
                     "JOIN service_providers p ON p.id = ps.provider_id JOIN users u ON u.id = p.user_id "
                     "WHERE ps.provider_id = ? AND ps.service_type = ?", (provider_id, service_type)).fetchone()
    if row is None or not row["approved"] or not row["active"]:
        abort(404)
    back = redirect(url_for("services.provider_page", provider_id=provider_id))
    if row["provider_user_id"] == user["id"]:
        flash("You can't book your own service.", "error")
        return back
    f = request.form
    pet = db.execute("SELECT * FROM pets WHERE id = ? AND user_id = ? AND kind = 'owned'",
                     (to_int(f.get("pet_id", ""), 1, 10**9, 0), user["id"])).fetchone()
    if pet is None:
        flash("Choose one of your own pets.", "error")
        return back
    if pet["species"] not in row["pet_types"].split(","):
        flash(f"{row['display_name']} doesn't work with {pet['species'].lower()}s.", "error")
        return back
    try:
        start = date.fromisoformat(f.get("booking_date", ""))
    except ValueError:
        start = None
    if start is None or start < date.today() or start > date.today() + timedelta(days=MAX_ADVANCE_DAYS):
        flash(f"Choose a date from today up to {MAX_ADVANCE_DAYS} days ahead.", "error")
        return back
    slot = f.get("slot", "")
    if slot not in row["slots"].split(","):
        flash("Choose one of the time slots this provider offers.", "error")
        return back
    repeat = to_int(f.get("repeat_days", "1"), 1, MAX_REPEAT_DAYS, 1) if service_type in REPEATABLE else 1
    series = secrets.token_hex(4) if repeat > 1 else None
    notes = f.get("notes", "").strip()[:500]
    created = 0
    for i in range(repeat):
        day = (start + timedelta(days=i)).isoformat()
        clash = db.execute("SELECT 1 FROM service_bookings WHERE provider_id = ? AND pet_id = ? AND booking_date = ? "
                           "AND slot = ? AND status IN ('requested','accepted')",
                           (provider_id, pet["id"], day, slot)).fetchone()
        if clash:
            continue
        db.execute("INSERT INTO service_bookings (provider_id, owner_id, pet_id, service_type, price, booking_date, "
                   "slot, notes, series_id, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                   (provider_id, user["id"], pet["id"], service_type, row["price"], day, slot, notes, series,
                    now_iso()))
        created += 1
    db.commit()
    if not created:
        flash("You already have a request for that pet, date and time.", "error")
        return back
    when = start.isoformat() + (f" for {created} days" if created > 1 else "")
    send(row["provider_email"], f"PetID: new {label(service_type).lower()} request",
         f"{user['name']} requested {label(service_type).lower()} for {pet['name']} ({pet['species']}) "
         f"on {when}, {SLOT_LABELS[slot]}. Log in to PetID, open Services and accept or decline.")
    flash("Request sent. You'll get an email when the provider replies.", "ok")
    return redirect(url_for("services.my_bookings"))


@bp.route("/my-bookings")
@login_required
def my_bookings():
    rows = get_db().execute(
        "SELECT b.*, p.display_name, p.id AS pid, pu.phone AS provider_phone, pet.name AS pet_name, "
        "r.rating AS review_rating FROM service_bookings b "
        "JOIN service_providers p ON p.id = b.provider_id JOIN users pu ON pu.id = p.user_id "
        "JOIN pets pet ON pet.id = b.pet_id LEFT JOIN service_reviews r ON r.booking_id = b.id "
        "WHERE b.owner_id = ? ORDER BY b.booking_date DESC, b.id DESC LIMIT 200",
        (current_user()["id"],)).fetchall()
    return render_template("service_bookings.html", rows=rows, today=date.today().isoformat())


# ---------------------------------------------------------------- provider dashboard
@bp.route("/dashboard")
@login_required
def dashboard():
    provider = my_provider()
    if provider is None:
        flash("Create your provider profile first.", "error")
        return redirect(url_for("services.become_provider"))
    db = get_db()
    pid = provider["id"]
    # Pending requests: no phone numbers and no medical notes yet.
    pending = db.execute("SELECT b.*, pet.name AS pet_name, pet.species, pet.temperament, u.name AS owner_name "
                         "FROM service_bookings b JOIN pets pet ON pet.id = b.pet_id JOIN users u ON u.id = b.owner_id "
                         "WHERE b.provider_id = ? AND b.status = 'requested' ORDER BY b.booking_date, b.id",
                         (pid,)).fetchall()
    accepted = db.execute("SELECT b.*, pet.name AS pet_name, pet.species, pet.temperament, pet.medical_notes, "
                          "pet.food_notes, pet.area AS pet_area, u.name AS owner_name, u.phone AS owner_phone "
                          "FROM service_bookings b JOIN pets pet ON pet.id = b.pet_id JOIN users u ON u.id = b.owner_id "
                          "WHERE b.provider_id = ? AND b.status = 'accepted' ORDER BY b.booking_date, b.id",
                          (pid,)).fetchall()
    done = db.execute("SELECT b.*, pet.name AS pet_name FROM service_bookings b JOIN pets pet ON pet.id = b.pet_id "
                      "WHERE b.provider_id = ? AND b.status = 'completed' ORDER BY b.completed_at DESC LIMIT 20",
                      (pid,)).fetchall()
    month = date.today().strftime("%Y-%m")
    earn = lambda extra, *p: db.execute(                                  # noqa: E731
        "SELECT COALESCE(SUM(price), 0), COUNT(*) FROM service_bookings WHERE provider_id = ? "
        "AND status = 'completed'" + extra, (pid, *p)).fetchone()
    month_total, month_count = earn(" AND completed_at LIKE ?", month + "%")
    all_total, all_count = earn("")
    services = db.execute("SELECT * FROM provider_services WHERE provider_id = ? ORDER BY price", (pid,)).fetchall()
    avg, count = provider_stats(pid)
    return render_template("service_dashboard.html", provider=provider, pending=pending, accepted=accepted,
                           done=done, services=services, avg=avg, count=count, today=date.today().isoformat(),
                           month_total=month_total, month_count=month_count, all_total=all_total,
                           all_count=all_count)


@bp.route("/booking/<int:booking_id>/<action>", methods=["POST"])
@login_required
def booking_action(booking_id, action):
    if action not in ("accept", "decline", "complete", "cancel"):
        abort(404)
    db = get_db()
    user = current_user()
    b = db.execute("SELECT b.*, p.user_id AS provider_user_id, p.display_name, pu.email AS provider_email, "
                   "ou.email AS owner_email, ou.name AS owner_name, pet.name AS pet_name "
                   "FROM service_bookings b JOIN service_providers p ON p.id = b.provider_id "
                   "JOIN users pu ON pu.id = p.user_id JOIN users ou ON ou.id = b.owner_id "
                   "JOIN pets pet ON pet.id = b.pet_id WHERE b.id = ?", (booking_id,)).fetchone()
    if b is None:
        abort(404)
    is_provider, is_owner = user["id"] == b["provider_user_id"], user["id"] == b["owner_id"]
    if not (is_provider or is_owner):
        abort(403)
    to_dashboard = redirect(url_for("services.dashboard"))
    to_mine = redirect(url_for("services.my_bookings"))
    back = to_dashboard if is_provider else to_mine
    what = f"{label(b['service_type']).lower()} for {b['pet_name']} on {b['booking_date']}"

    if action in ("accept", "decline", "complete") and not is_provider:
        abort(403)
    if action in ("accept", "decline"):
        if b["status"] != "requested":
            flash("That request was already handled.", "error")
            return back
        if action == "accept":
            cap = db.execute("SELECT capacity FROM provider_services WHERE provider_id = ? AND service_type = ?",
                             (b["provider_id"], b["service_type"])).fetchone()
            taken = db.execute("SELECT COUNT(*) FROM service_bookings WHERE provider_id = ? AND service_type = ? "
                               "AND booking_date = ? AND slot = ? AND status = 'accepted'",
                               (b["provider_id"], b["service_type"], b["booking_date"], b["slot"])).fetchone()[0]
            if cap and taken >= cap["capacity"]:
                flash("That time slot is full. Decline this request or raise your capacity.", "error")
                return back
        status = "accepted" if action == "accept" else "declined"
        db.execute("UPDATE service_bookings SET status = ? WHERE id = ?", (status, booking_id))
        db.commit()
        send(b["owner_email"], f"PetID: your booking was {status}",
             f"{b['display_name']} {status} your request for {what}." +
             (" Their phone number is now visible under Services > My bookings." if status == "accepted" else ""))
        flash(f"Request {status}.", "ok")
        return back
    if action == "complete":
        if b["status"] != "accepted":
            flash("Only accepted bookings can be completed.", "error")
            return back
        if b["booking_date"] > date.today().isoformat():
            flash("You can complete a booking on or after its date.", "error")
            return back
        note = request.form.get("note", "").strip()[:500]
        db.execute("UPDATE service_bookings SET status = 'completed', provider_note = ?, completed_at = ? WHERE id = ?",
                   (note, now_iso(), booking_id))
        db.commit()
        send(b["owner_email"], f"PetID: {b['pet_name']}'s session is complete",
             f"{b['display_name']} marked {what} as completed." + (f" Note: {note}" if note else "") +
             " You can leave a review under Services > My bookings.")
        flash("Marked as completed.", "ok")
        return back
    # cancel (owner or provider)
    if b["status"] not in ACTIVE:
        flash("That booking can't be cancelled any more.", "error")
        return back
    if is_owner and b["booking_date"] < date.today().isoformat():
        flash("Past bookings can't be cancelled.", "error")
        return back
    db.execute("UPDATE service_bookings SET status = 'cancelled' WHERE id = ?", (booking_id,))
    db.commit()
    other_email = b["provider_email"] if is_owner else b["owner_email"]
    who = b["owner_name"] if is_owner else b["display_name"]
    send(other_email, "PetID: a booking was cancelled", f"{who} cancelled the {what}.")
    flash("Booking cancelled.", "ok")
    return to_mine if is_owner else to_dashboard


@bp.route("/booking/<int:booking_id>/review", methods=["POST"])
@login_required
def review(booking_id):
    db = get_db()
    b = db.execute("SELECT * FROM service_bookings WHERE id = ? AND owner_id = ?",
                   (booking_id, current_user()["id"])).fetchone()
    if b is None:
        abort(404)
    rating = to_int(request.form.get("rating", ""), 1, 5)
    if b["status"] != "completed":
        flash("You can review a booking after it is completed.", "error")
    elif rating is None:
        flash("Choose a rating from 1 to 5.", "error")
    elif db.execute("SELECT 1 FROM service_reviews WHERE booking_id = ?", (booking_id,)).fetchone():
        flash("You already reviewed this booking.", "error")
    else:
        db.execute("INSERT INTO service_reviews (booking_id, provider_id, owner_id, rating, comment, created_at) "
                   "VALUES (?,?,?,?,?,?)", (booking_id, b["provider_id"], b["owner_id"], rating,
                                            request.form.get("comment", "").strip()[:500], now_iso()))
        db.commit()
        flash("Thanks for your review.", "ok")
    return redirect(url_for("services.my_bookings"))


# ---------------------------------------------------------------- admin approval
@bp.route("/admin")
@admin_required
def admin_providers():
    db = get_db()
    providers = db.execute(
        "SELECT p.*, u.email, u.phone, (SELECT GROUP_CONCAT(service_type) FROM provider_services s "
        "WHERE s.provider_id = p.id) AS types FROM service_providers p JOIN users u ON u.id = p.user_id "
        "ORDER BY p.approved, p.id DESC").fetchall()
    return render_template("service_admin.html", providers=providers)


@bp.route("/admin/<int:provider_id>/<action>", methods=["POST"])
@admin_required
def admin_provider_action(provider_id, action):
    if action not in ("approve", "suspend"):
        abort(404)
    db = get_db()
    provider = db.execute("SELECT p.*, u.email FROM service_providers p JOIN users u ON u.id = p.user_id "
                          "WHERE p.id = ?", (provider_id,)).fetchone()
    if provider is None:
        abort(404)
    db.execute("UPDATE service_providers SET approved = ? WHERE id = ?", (1 if action == "approve" else 0, provider_id))
    db.commit()
    if action == "approve":
        send(provider["email"], "PetID: your provider profile is live",
             "An admin approved your profile. Pet owners can now find and book you under Services.")
    flash("Provider approved." if action == "approve" else "Provider hidden from Services.", "ok")
    return redirect(url_for("services.admin_providers"))
