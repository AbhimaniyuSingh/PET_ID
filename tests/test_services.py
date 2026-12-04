"""Tests for PetID Services (trainers, walkers, groomers, sitters, pet taxis).
Run from the project folder:   python -m unittest discover -s tests -v"""
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_petid import FORM_RE, Base, Client, days, sql   # noqa: E402


def provider_form(**over):
    d = dict(display_name="Ravi Walks", city="Jammu", area="Gandhi Nagar", experience_years="3",
             bio="Calm morning walks.", pet_types=["Dog"], svc_morning_walker="on",
             price_morning_walker="150", capacity_morning_walker="2")
    d.update(over)
    return d


class SvcBase(Base):
    def setUp(self):
        for table in ("service_reviews", "service_bookings", "provider_services", "service_providers"):
            sql(f"DELETE FROM {table}")
        super().setUp()
        self.admin = self.owner("admin@example.com")
        self.walker = self.owner("walker@example.com", phone="9111111111")
        self.walker.post("/services/become-provider", provider_form())
        self.provider_id = sql("SELECT id FROM service_providers")[0][0]

    def approve(self):
        self.assertEqual(self.admin.post(f"/services/admin/{self.provider_id}/approve").status_code, 302)

    def book(self, client, pet_id, date=None, slot="morning", **extra):
        data = dict(pet_id=str(pet_id), booking_date=date or days(1), slot=slot, notes="Gate code 1234")
        data.update(extra)
        return client.post(f"/services/book/{self.provider_id}/morning_walker", data)

    def booking_ids(self):
        return [r[0] for r in sql("SELECT id FROM service_bookings ORDER BY id")]


class TestProviderApproval(SvcBase):
    def test_hidden_until_admin_approves(self):
        self.assertNotIn("Ravi Walks", Client().html("/services/"))
        self.assertEqual(Client().get(f"/services/provider/{self.provider_id}").status_code, 404)
        self.assertEqual(self.walker.get(f"/services/provider/{self.provider_id}").status_code, 200)
        self.approve()
        self.assertIn("Ravi Walks", Client().html("/services/"))
        self.assertEqual(Client().get(f"/services/provider/{self.provider_id}").status_code, 200)
        self.assertTrue(any("profile is live" in m["subject"] for m in self.sent))

    def test_only_admin_can_approve(self):
        stranger = self.owner("stranger@example.com")
        self.assertEqual(stranger.post(f"/services/admin/{self.provider_id}/approve").status_code, 403)
        self.assertEqual(sql("SELECT approved FROM service_providers")[0][0], 0)
        self.assertEqual(stranger.get("/services/admin").status_code, 403)

    def test_profile_validation(self):
        c = self.owner("new@example.com")
        self.assertEqual(c.post("/services/become-provider", provider_form(svc_morning_walker="")).status_code, 400)
        self.assertEqual(c.post("/services/become-provider", provider_form(price_morning_walker="abc")).status_code, 400)
        self.assertEqual(c.post("/services/become-provider", provider_form(pet_types=[])).status_code, 400)
        self.assertEqual(c.post("/services/become-provider", provider_form(city="")).status_code, 400)
        self.assertEqual(len(sql("SELECT id FROM service_providers")), 1)

    def test_walker_slot_is_fixed_and_edit_removes_services(self):
        self.assertEqual(sql("SELECT slots FROM provider_services")[0][0], "morning")
        self.walker.post("/services/become-provider", provider_form(
            svc_morning_walker="", svc_trainer="on", price_trainer="500", slots_trainer=["evening", "bogus"]))
        rows = sql("SELECT service_type, slots FROM provider_services")
        self.assertEqual(rows, [("trainer", "evening")])

    def test_browse_filters(self):
        self.approve()
        other = self.owner("groom@example.com")
        other.post("/services/become-provider", provider_form(
            display_name="Groom Room", city="Delhi", svc_morning_walker="", svc_groomer="on",
            price_groomer="900", slots_groomer=["afternoon"]))
        pid2 = sql("SELECT id FROM service_providers WHERE display_name = 'Groom Room'")[0][0]
        self.admin.post(f"/services/admin/{pid2}/approve")
        c = Client()
        self.assertIn("Ravi Walks", c.html("/services/?type=morning_walker"))
        self.assertNotIn("Groom Room", c.html("/services/?type=morning_walker"))
        self.assertIn("Groom Room", c.html("/services/?city=delhi"))
        self.assertNotIn("Ravi Walks", c.html("/services/?city=delhi"))
        self.assertNotIn("Groom Room", c.html("/services/?max_price=500"))
        self.assertEqual(c.get("/services/?type=bogus&max_price=x&sort=zzz").status_code, 200)

    def test_paused_provider_is_hidden_and_not_bookable(self):
        self.approve()
        owner = self.owner("owner@example.com")
        pet = owner.make_pet()
        self.walker.post("/services/provider/toggle")
        self.assertNotIn("Ravi Walks", Client().html("/services/"))
        self.assertEqual(self.book(owner, pet).status_code, 404)


class TestBooking(SvcBase):
    def setUp(self):
        super().setUp()
        self.approve()
        self.owner_c = self.owner("owner@example.com", phone="9222222222")
        self.pet = self.owner_c.make_pet(name="Bruno", temperament="Friendly", medical_notes="Allergic to chicken")

    def test_booking_needs_login(self):
        r = self.book(Client(), self.pet)
        self.assertEqual(r.status_code, 302)
        self.assertIn("/login", r.headers["Location"])
        self.assertEqual(sql("SELECT COUNT(*) FROM service_bookings")[0][0], 0)

    def test_valid_booking_notifies_provider(self):
        r = self.book(self.owner_c, self.pet)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(sql("SELECT status, price, service_type FROM service_bookings"),
                         [("requested", 150, "morning_walker")])
        self.assertTrue(any(m["email"] == "walker@example.com" and "request" in m["subject"] for m in self.sent))

    def test_validation(self):
        other = self.owner("other@example.com")
        other_pet = other.make_pet(name="Tommy")
        cat = self.owner_c.make_pet(name="Mia", species="Cat")
        bad = [self.book(self.owner_c, other_pet),                          # not your pet
               self.book(self.owner_c, cat),                                # provider only works with dogs
               self.book(self.owner_c, self.pet, date=days(-1)),            # in the past
               self.book(self.owner_c, self.pet, date=days(400)),           # too far ahead
               self.book(self.owner_c, self.pet, date="not-a-date"),
               self.book(self.owner_c, self.pet, slot="evening")]           # slot not offered
        for r in bad:
            self.assertEqual(r.status_code, 302)
        self.assertEqual(sql("SELECT COUNT(*) FROM service_bookings")[0][0], 0)
        self.assertEqual(self.book(self.walker, self.pet).status_code, 302)  # provider books own service
        self.assertEqual(sql("SELECT COUNT(*) FROM service_bookings")[0][0], 0)

    def test_repeat_booking_and_duplicates(self):
        self.book(self.owner_c, self.pet, repeat_days="5")
        rows = sql("SELECT booking_date, series_id FROM service_bookings ORDER BY booking_date")
        self.assertEqual(len(rows), 5)
        self.assertEqual(len({r[1] for r in rows}), 1)
        self.assertEqual([r[0] for r in rows], [days(i) for i in range(1, 6)])
        self.book(self.owner_c, self.pet, repeat_days="5")                   # same again
        self.assertEqual(sql("SELECT COUNT(*) FROM service_bookings")[0][0], 5)
        self.book(self.owner_c, self.pet, date=days(20), repeat_days="999")  # clamped to 1
        self.assertEqual(sql("SELECT COUNT(*) FROM service_bookings")[0][0], 6)

    def test_privacy_until_accepted(self):
        self.book(self.owner_c, self.pet)
        bid = self.booking_ids()[0]
        dash = self.walker.html("/services/dashboard")
        self.assertIn("Bruno", dash)
        self.assertIn("Friendly", dash)
        self.assertNotIn("9222222222", dash)
        self.assertNotIn("Allergic to chicken", dash)
        self.assertNotIn("9111111111", self.owner_c.html("/services/my-bookings"))
        self.assertEqual(self.walker.post(f"/services/booking/{bid}/accept").status_code, 302)
        dash = self.walker.html("/services/dashboard")
        self.assertIn("9222222222", dash)
        self.assertIn("Allergic to chicken", dash)
        self.assertIn("9111111111", self.owner_c.html("/services/my-bookings"))
        self.assertTrue(any("accepted" in m["subject"] for m in self.sent))

    def test_only_provider_can_accept_and_strangers_are_blocked(self):
        self.book(self.owner_c, self.pet)
        bid = self.booking_ids()[0]
        self.assertEqual(self.owner_c.post(f"/services/booking/{bid}/accept").status_code, 403)
        stranger = self.owner("stranger@example.com")
        for action in ("accept", "decline", "complete", "cancel"):
            self.assertEqual(stranger.post(f"/services/booking/{bid}/{action}").status_code, 403)
        self.assertEqual(stranger.post(f"/services/booking/{bid}/review", dict(rating="5")).status_code, 404)
        self.assertEqual(self.walker.post(f"/services/booking/{bid}/explode").status_code, 404)
        self.assertEqual(sql("SELECT status FROM service_bookings")[0][0], "requested")

    def test_capacity_is_enforced(self):
        pets = [self.owner_c.make_pet(name=f"Dog{i}") for i in range(3)]
        for p in pets:
            self.book(self.owner_c, p)
        ids = self.booking_ids()
        self.walker.post(f"/services/booking/{ids[0]}/accept")
        self.walker.post(f"/services/booking/{ids[1]}/accept")
        self.walker.post(f"/services/booking/{ids[2]}/accept")              # capacity is 2
        self.assertEqual([r[0] for r in sql("SELECT status FROM service_bookings ORDER BY id")],
                         ["accepted", "accepted", "requested"])
        self.walker.post(f"/services/booking/{ids[2]}/decline")
        self.assertEqual(sql("SELECT status FROM service_bookings WHERE id = ?", ids[2])[0][0], "declined")
        self.walker.post(f"/services/booking/{ids[2]}/accept")              # already handled
        self.assertEqual(sql("SELECT status FROM service_bookings WHERE id = ?", ids[2])[0][0], "declined")

    def test_complete_review_and_rating(self):
        self.book(self.owner_c, self.pet, date=days(0))
        self.book(self.owner_c, self.pet, date=days(3))
        today_id, future_id = self.booking_ids()
        self.assertEqual(self.owner_c.post(f"/services/booking/{today_id}/review", dict(rating="5")).status_code, 302)
        self.assertEqual(sql("SELECT COUNT(*) FROM service_reviews")[0][0], 0)   # not completed yet
        self.walker.post(f"/services/booking/{today_id}/complete", dict(note="x"))
        self.assertEqual(sql("SELECT status FROM service_bookings WHERE id = ?", today_id)[0][0], "requested")
        self.walker.post(f"/services/booking/{today_id}/accept")
        self.walker.post(f"/services/booking/{future_id}/accept")
        self.walker.post(f"/services/booking/{future_id}/complete", dict(note="too early"))
        self.assertEqual(sql("SELECT status FROM service_bookings WHERE id = ?", future_id)[0][0], "accepted")
        self.walker.post(f"/services/booking/{today_id}/complete", dict(note="30 minute walk, very calm"))
        self.assertEqual(sql("SELECT status, provider_note FROM service_bookings WHERE id = ?", today_id)[0],
                         ("completed", "30 minute walk, very calm"))
        self.assertIn("30 minute walk", self.owner_c.html("/services/my-bookings"))
        for bad in ("0", "6", "x"):
            self.owner_c.post(f"/services/booking/{today_id}/review", dict(rating=bad))
        self.assertEqual(sql("SELECT COUNT(*) FROM service_reviews")[0][0], 0)
        self.owner_c.post(f"/services/booking/{today_id}/review", dict(rating="4", comment="Great walker"))
        self.owner_c.post(f"/services/booking/{today_id}/review", dict(rating="1"))   # only one review
        self.assertEqual(sql("SELECT rating FROM service_reviews"), [(4,)])
        page = Client().html(f"/services/provider/{self.provider_id}")
        self.assertIn("Great walker", page)
        self.assertIn("4.0", page)
        dash = self.walker.html("/services/dashboard")
        self.assertIn("₹150", dash)

    def test_cancel_rules(self):
        self.book(self.owner_c, self.pet)
        self.book(self.owner_c, self.pet, date=days(2))
        first, second = self.booking_ids()
        self.owner_c.post(f"/services/booking/{first}/cancel")
        self.assertEqual(sql("SELECT status FROM service_bookings WHERE id = ?", first)[0][0], "cancelled")
        self.walker.post(f"/services/booking/{second}/cancel")                 # provider may cancel too
        self.assertEqual(sql("SELECT status FROM service_bookings WHERE id = ?", second)[0][0], "cancelled")
        self.assertTrue(any("cancelled" in m["subject"] for m in self.sent))
        self.owner_c.post(f"/services/booking/{first}/cancel")                 # already cancelled: no change
        self.assertEqual(sql("SELECT status FROM service_bookings WHERE id = ?", first)[0][0], "cancelled")

    def test_dashboard_requires_profile(self):
        r = self.owner_c.get("/services/dashboard")
        self.assertEqual(r.status_code, 302)
        self.assertIn("become-provider", r.headers["Location"])


class TestServiceForms(SvcBase):
    def test_every_post_form_has_csrf_token(self):
        self.approve()
        owner = self.owner("owner@example.com")
        pet = owner.make_pet()
        self.book(owner, pet)
        self.walker.post(f"/services/booking/{self.booking_ids()[0]}/accept")
        pages = [(Client(), "/services/"), (Client(), f"/services/provider/{self.provider_id}"),
                 (owner, f"/services/provider/{self.provider_id}"), (owner, "/services/my-bookings"),
                 (self.walker, "/services/dashboard"), (self.walker, "/services/become-provider"),
                 (self.admin, "/services/admin")]
        checked = 0
        for client, path in pages:
            for body in FORM_RE.findall(client.html(path)):
                checked += 1
                self.assertIn('name="csrf_token"', body, f"form without CSRF token on {path}")
        self.assertGreater(checked, 5)

    def test_post_without_csrf_is_rejected(self):
        self.approve()
        owner = self.owner("owner@example.com")
        pet = owner.make_pet()
        r = owner.c.post(f"/services/book/{self.provider_id}/morning_walker",
                         data=dict(pet_id=pet, booking_date=days(1), slot="morning"))
        self.assertIn(r.status_code, (400, 403))
        self.assertEqual(sql("SELECT COUNT(*) FROM service_bookings")[0][0], 0)

    def test_user_text_is_escaped(self):
        self.walker.post("/services/become-provider", provider_form(display_name="<script>alert(1)</script>"))
        self.approve()
        html = Client().html("/services/")
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertIn("&lt;script&gt;", html)


if __name__ == "__main__":
    unittest.main()
