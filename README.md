# 🐾 PetID — an ID card for pets

Owners (and caretakers of street animals) register an animal, print a **QR tag** for the collar,
and anyone who finds the animal can scan it to see its details and contact the owner.
**Every scan sends the owner an email + SMS.**

## Features
| Area | What it does |
|---|---|
| Accounts | Sign up / log in, password reset by email, multiple pets per account, profile page |
| Pet records | Photo, breed, age, microchip, sterilization, vet, food & medical notes, backup contact |
| Vaccinations | Choose how many, enter each one; due-date badges (OK / due soon / overdue) |
| QR tag | Printable PDF (large + small tag); **regenerate** the QR if a tag is lost |
| Scan alerts | Email + SMS (+ optional WhatsApp) to owner and backup contact on every scan |
| Finder tools | Message form with optional **exact GPS location**; owner is alerted instantly |
| Lost pets | Lost mode banner, printable **lost-pet poster** PDF |
| Reminders | Email + SMS a week before a vaccination is due, and once if overdue |
| Health card | Downloadable vaccination record PDF for vets and boarding |
| Vet verification | Approved vets can mark a vaccination as verified (shown with a ✔ on the public page) |
| Community mode | Register street animals; public list grouped by neighbourhood |
| Privacy controls | Owner chooses what finders see (phone, notes, vaccinations, map, microchip) |
| Transfer | Hand a pet to a new owner by email; the printed tag keeps working |
| Admin | Stats, lost pets, vaccinations due, vet approvals |
| Languages | English / हिन्दी on the finder-facing pages |
| Installable | Works as an installable web app (PWA) on phones |

## PetID Plus modules (v3 upgrade)

| Module | What it does |
|---|---|
| Lost & Found Network | Submit animal sightings with photo, description, area and optional GPS; compare the photo against registered pet photos for possible matches |
| Rescue Map | Map only sightings whose reporters explicitly shared GPS coordinates |
| Adoption portal | List a pet for adoption, accept applications, approve/decline, and transfer the pet to an approved adopter |
| Emergency profile | QR-accessible quick-care page with privacy settings respected for contact and vaccination visibility |
| Digital passport | Pet identity, vaccination record and recorded ownership changes |
| Health timeline | Add weight, temperature, vet visit, medication, symptom and activity entries |
| Pet Care Assistant | Rule-based educational guidance with emergency signposting; not a diagnosis or a live AI veterinarian |
| Rescue Heroes | Community points for reporting sightings and applying to adopt; public leaderboard |
| Admin analytics | Includes open found reports and adoption listings in addition to existing stats |

### Important prototype notes
- Photo matching currently uses a lightweight image average-hash comparison. The percentage is a visual similarity lead, **not AI recognition or proof that two photos show the same animal**. A trained animal re-identification model and a validated dataset would be needed for production-grade AI matching.
- The Pet Care Assistant is rule-based, not connected to an LLM or veterinary database. It must not be used for diagnosis or treatment decisions.
- The Rescue Map uses GPS coordinates only when a reporter explicitly shares them; it does not guess exact locations from neighbourhood names.
- Health timeline entries are caretaker-entered records and are not independently verified.
- Adoption approval transfers the pet record to the applicant. The caretaker should verify identity and suitability before approving.

## How it works
```mermaid
flowchart LR
    Owner([Owner]) -->|register pet| App[Flask app]
    App --> DB[(SQLite)]
    App -->|QR + PDF| Owner
    Tag[[QR tag on collar]] -->|scan| Finder([Finder])
    Finder -->|opens /p/ID| App
    App -->|pet details + map| Finder
    App -->|email + SMS alert| Notify[Gmail SMTP / Twilio]
    Notify --> Owner
    Cron[Daily job] -->|vaccination reminders| App
    Vet([Approved vet]) -->|verify vaccinations| App
```

## Project layout
```
app.py        routes (pages and actions)         security.py  login, CSRF, CAPTCHA, rate limits
db.py         tables                              notify.py    email / SMS / WhatsApp
helpers.py    dates, vaccinations, photos         pdfs.py      tag, poster, health card
i18n.py       English + Hindi text                tasks.py     vaccination reminders
templates/    HTML pages                          static/      CSS, icons, PWA files
tests/        automated tests                     docs/        privacy & security notes
```

## Run it
```
python -m venv venv
venv\Scripts\activate            # Windows   (Mac/Linux: source venv/bin/activate)
pip install -r requirements.txt
copy .env.example .env           # then edit .env
python app.py                    # http://127.0.0.1:5000
```
To scan a QR with your phone, set `BASE_URL` in `.env` to `http://<your-laptop-IP>:5000`
(same Wi-Fi) and register a new pet. Without email/SMS settings, alerts are printed in the terminal.

The first account created with the email in `ADMIN_EMAIL` becomes the admin.

## Tests
```
python -m unittest discover -s tests -v
```
The existing test suite covers accounts, ownership checks, CSRF, scan alerts, GPS reports, reminders, vet verification, transfers, privacy flags, PDFs, language switching and database upgrades. The PetID Plus routes were syntax-checked and the expanded SQLite schema was validated; run the test suite locally after installing requirements.

## Deploy
1. Push the project to GitHub (`.env` and the database are ignored by `.gitignore`).
2. Create a web service on Render / Railway using the `Procfile` (or `render.yaml`).
3. Set the environment variables from `.env.example` — especially `SECRET_KEY`, `BASE_URL`
   (your https address), `TRUST_PROXY=1`, `CRON_TOKEN`.
4. **Storage:** SQLite and uploaded photos live in `PETID_DATA_DIR`. Point it at a persistent
   disk/volume, otherwise they are wiped on redeploy (fine for a demo only).
5. **Reminders:** call `https://YOUR-SITE/tasks/reminders?token=<CRON_TOKEN>` once a day from a
   free cron service such as cron-job.org.
6. Finder GPS only works on **HTTPS** (browsers block location on plain http).

## Known limitations / next steps
- Email addresses are not verified at sign-up (a typo means alerts go nowhere).
- Rate limits are in memory — fine for one server process, not for several.
- SQLite is great for a demo; move to PostgreSQL for real traffic.
- The home-area map is based on the locality text, so accuracy depends on how well Google
  recognises it. The community page lists areas rather than showing one combined map.
- SMS to Indian numbers is subject to telecom registration rules; check your provider.

## Screenshots
Add images to `docs/screenshots/` (see the README there) and link them here.

## Pet services (trainers, walkers, groomers, sitters, pet taxis)

Pet owners can book help for their pets under **Services**.

- **Providers** sign up with *Offer your services*: choose service types (personal trainer, morning walker,
  evening walker, groomer, pet sitter, pet taxi), a price per session, time slots, the pets they work with and
  how many pets they take per slot. An admin approves the profile (Admin > Review service providers) before
  it is listed.
- **Owners** filter by service, city and price, then book one of their pets for a date and time slot.
  Walkers and sitters can be booked for several days in a row.
- **Privacy:** until a booking is accepted the provider only sees the pet's name, species and temperament.
  Phone numbers and medical or food notes are shared after acceptance.
- **After the session** the provider marks it completed with a note for the owner (for example how long the
  walk was), and the owner can leave a 1 to 5 star review. The provider dashboard shows earnings and ratings.
- Prices are shown for information only. There is no payment integration: owner and provider settle directly.

Tables added: `service_providers`, `provider_services`, `service_bookings`, `service_reviews`. They are created
automatically on start-up, and existing data is kept.

## Adoption: questionnaire and transfer

- To adopt, a signed-in user fills in a short form: where they live, whether they own or rent (and whether the
  landlord allows pets), whether they have a steady income (no amount is asked), whether they have had pets
  before, how many hours a day the pet would be alone, whether everyone at home agrees, a promise to provide
  food and vet care, and why they want to adopt. Answers are visible only to the pet's caretaker and admins.
- The caretaker sees every answer plus a short "Worth checking before you approve" list (for example: renting
  without landlord permission, no steady income, first-time owner, long hours alone). It is a guide, not an
  automatic rule: the caretaker decides.
- Approving transfers the pet to the applicant, closes other pending applications, records the change in the
  ownership history, emails the new owner, and shows a congratulations page to both people.

## Admin dashboard lists

Every number on the admin dashboard is a link. Click it to see the full list behind it: owners, vets, pets
(with owner name, email and phone), community animals, scans, finder messages, lost pets, found reports,
adoption listings, service providers and bookings. Scans are anonymous: PetID records which pet was scanned
and when, not who scanned it. A finder's name and phone are stored only when they send a message.

## Finder page and mobile menu

The page a finder sees after scanning the QR tag is built for phones: pet name and key facts first, then one
photo banner, the map, collapsed sections (vaccinations, health notes, emergency profile) and, at the bottom,
the "Found <name>? Help get them home" box with a big Call button and a short message form (phone, message,
optional location). The finder page shows only the PetID logo and a language switch. On every other
page the long menu collapses behind a Menu button on phones. Owner privacy settings work as before.
