"""Database schema and connection helpers (SQLite)."""
import os
import sqlite3
from datetime import datetime

from flask import g

import config

DB_PATH = config.DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    name TEXT NOT NULL,
    phone TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'owner',          -- owner | vet | admin
    clinic_name TEXT,
    vet_reg_no TEXT,
    vet_approved INTEGER DEFAULT 0,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS pets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    public_id TEXT UNIQUE NOT NULL,
    user_id INTEGER NOT NULL REFERENCES users(id),
    kind TEXT NOT NULL DEFAULT 'owned',          -- owned | community
    name TEXT NOT NULL,
    species TEXT NOT NULL,
    breed TEXT, gender TEXT, color TEXT,
    birth_month INTEGER, birth_year INTEGER,
    photo TEXT,
    microchip TEXT,
    sterilized TEXT DEFAULT 'Unknown',
    sterilized_date TEXT,
    temperament TEXT,
    medical_notes TEXT,
    food_notes TEXT,
    vet_name TEXT, vet_phone TEXT,
    area TEXT NOT NULL,
    city TEXT NOT NULL,
    caretaker_note TEXT,
    backup_name TEXT, backup_phone TEXT,
    show_phone INTEGER DEFAULT 0,
    show_notes INTEGER DEFAULT 1,
    show_vacc INTEGER DEFAULT 1,
    show_microchip INTEGER DEFAULT 0,
    show_map INTEGER DEFAULT 1,
    lost INTEGER DEFAULT 0,
    adoption_status INTEGER DEFAULT 0,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS vaccinations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pet_id INTEGER NOT NULL REFERENCES pets(id) ON DELETE CASCADE,
    vaccine_name TEXT NOT NULL,
    given_date TEXT,
    next_due TEXT,
    verified_by TEXT,
    verified_at TEXT,
    verified_user_id INTEGER
);
CREATE TABLE IF NOT EXISTS scans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pet_id INTEGER NOT NULL REFERENCES pets(id) ON DELETE CASCADE,
    scanned_at TEXT NOT NULL,
    alerted INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pet_id INTEGER NOT NULL REFERENCES pets(id) ON DELETE CASCADE,
    finder_name TEXT, finder_phone TEXT, location TEXT, message TEXT,
    lat REAL, lng REAL,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS reminders_sent (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vaccination_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    due_date TEXT NOT NULL,
    sent_at TEXT,
    UNIQUE (vaccination_id, kind, due_date)
);
CREATE TABLE IF NOT EXISTS found_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reporter_user_id INTEGER REFERENCES users(id),
    reporter_name TEXT, reporter_phone TEXT,
    photo TEXT, description TEXT NOT NULL, species TEXT,
    location TEXT NOT NULL, lat REAL, lng REAL,
    status TEXT DEFAULT 'open', created_at TEXT
);
CREATE TABLE IF NOT EXISTS adoption_applications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pet_id INTEGER NOT NULL REFERENCES pets(id) ON DELETE CASCADE,
    applicant_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    message TEXT, status TEXT DEFAULT 'pending', created_at TEXT,
    UNIQUE(pet_id, applicant_id)
);
CREATE TABLE IF NOT EXISTS health_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pet_id INTEGER NOT NULL REFERENCES pets(id) ON DELETE CASCADE,
    log_type TEXT NOT NULL, value TEXT NOT NULL, notes TEXT, logged_at TEXT
);
CREATE TABLE IF NOT EXISTS community_points (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    action TEXT NOT NULL, points INTEGER NOT NULL DEFAULT 1,
    details TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS ownership_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pet_id INTEGER NOT NULL REFERENCES pets(id) ON DELETE CASCADE,
    previous_owner TEXT, new_owner TEXT, changed_at TEXT
);
CREATE TABLE IF NOT EXISTS transfers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pet_id INTEGER NOT NULL REFERENCES pets(id) ON DELETE CASCADE,
    token TEXT UNIQUE NOT NULL,
    to_email TEXT NOT NULL,
    created_at TEXT,
    expires_at TEXT,
    status TEXT DEFAULT 'pending'               -- pending | accepted | cancelled
);
CREATE TABLE IF NOT EXISTS service_providers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER UNIQUE NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    display_name TEXT NOT NULL,
    city TEXT NOT NULL, area TEXT,
    bio TEXT, experience_years INTEGER DEFAULT 0,
    pet_types TEXT DEFAULT 'Dog',
    approved INTEGER DEFAULT 0,                 -- admin must approve before the profile is listed
    active INTEGER DEFAULT 1,                   -- provider can pause new requests
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS provider_services (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider_id INTEGER NOT NULL REFERENCES service_providers(id) ON DELETE CASCADE,
    service_type TEXT NOT NULL,
    price INTEGER NOT NULL,                     -- rupees per session
    slots TEXT NOT NULL,                        -- comma list: morning,afternoon,evening
    capacity INTEGER DEFAULT 3,                 -- pets accepted per date and slot
    UNIQUE (provider_id, service_type)
);
CREATE TABLE IF NOT EXISTS service_bookings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider_id INTEGER NOT NULL REFERENCES service_providers(id) ON DELETE CASCADE,
    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    pet_id INTEGER NOT NULL REFERENCES pets(id) ON DELETE CASCADE,
    service_type TEXT NOT NULL,
    price INTEGER NOT NULL,
    booking_date TEXT NOT NULL, slot TEXT NOT NULL,
    notes TEXT,
    series_id TEXT,                             -- same value for a repeating booking
    status TEXT DEFAULT 'requested',            -- requested | accepted | declined | completed | cancelled
    provider_note TEXT,                         -- session log written by the provider
    created_at TEXT, completed_at TEXT
);
CREATE TABLE IF NOT EXISTS service_reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    booking_id INTEGER UNIQUE NOT NULL REFERENCES service_bookings(id) ON DELETE CASCADE,
    provider_id INTEGER NOT NULL REFERENCES service_providers(id) ON DELETE CASCADE,
    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    rating INTEGER NOT NULL, comment TEXT, created_at TEXT
);
"""


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


def close_db(_exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def connect_standalone():
    """Connection for background jobs that run outside a web request."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    # A database from the first two versions of PetID has a different layout: keep it as a
    # backup file and start fresh instead of crashing.
    if os.path.exists(DB_PATH):
        conn = sqlite3.connect(DB_PATH)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(pets)")]
        conn.close()
        if cols and "user_id" not in cols:
            backup = DB_PATH[:-3] + f"_old_{datetime.now():%Y%m%d_%H%M%S}.db"
            os.replace(DB_PATH, backup)
            print(f"[PetID] Old database moved to {backup}. Starting with a fresh one.")
    conn = sqlite3.connect(DB_PATH)
    conn.executescript(SCHEMA)
    # Safe additive migrations for existing v3 databases.
    pet_cols = {r[1] for r in conn.execute("PRAGMA table_info(pets)")}
    if "adoption_status" not in pet_cols:
        conn.execute("ALTER TABLE pets ADD COLUMN adoption_status INTEGER DEFAULT 0")
    app_cols = {r[1] for r in conn.execute("PRAGMA table_info(adoption_applications)")}
    for col, kind in (("address", "TEXT"), ("housing", "TEXT"), ("landlord_ok", "TEXT"), ("income_stable", "TEXT"),
                      ("had_pets", "TEXT"), ("past_pets", "TEXT"), ("hours_alone", "INTEGER"),
                      ("household_agrees", "TEXT"), ("decided_by", "INTEGER"), ("decided_at", "TEXT")):
        if col not in app_cols:
            conn.execute(f"ALTER TABLE adoption_applications ADD COLUMN {col} {kind}")
    conn.commit()
    conn.close()
