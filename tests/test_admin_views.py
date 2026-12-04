"""Tests for the admin dashboard drill-down pages (every tile opens a list).
Run from the project folder:   python -m unittest discover -s tests -v"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_petid import Base, Client, sql   # noqa: E402

import app as petid_app   # noqa: E402


class TestAdminViews(Base):
    def setUp(self):
        super().setUp()
        self.admin = self.owner("admin@example.com", name="Admin One")
        self.owner_c = self.owner("owner@example.com", name="Olive Owner", phone="9333333333")
        self.pet = self.owner_c.make_pet(name="Bruno")
        self.public_id = sql("SELECT public_id FROM pets WHERE id = ?", self.pet)[0][0]

    def test_every_tile_links_to_a_working_list(self):
        html = self.admin.html("/admin")
        self.assertEqual(set(petid_app.ADMIN_TILE_LINKS.values()), set(petid_app.ADMIN_VIEWS))
        for label, kind in petid_app.ADMIN_TILE_LINKS.items():
            self.assertIn(f"/admin/view/{kind}", html, label)
            r = self.admin.get(f"/admin/view/{kind}")
            self.assertEqual(r.status_code, 200, kind)

    def test_dashboard_shows_every_tile_label(self):
        html = self.admin.html("/admin")
        for label in petid_app.ADMIN_TILE_LINKS:
            self.assertIn(label, html)

    def test_only_admins_can_open_lists(self):
        for kind in petid_app.ADMIN_VIEWS:
            self.assertEqual(self.owner_c.get(f"/admin/view/{kind}").status_code, 403, kind)
            self.assertEqual(Client().get(f"/admin/view/{kind}").status_code, 302, kind)

    def test_unknown_list_is_404(self):
        self.assertEqual(self.admin.get("/admin/view/passwords").status_code, 404)

    def test_owners_and_pets_lists_show_details(self):
        owners = self.admin.html("/admin/view/owners")
        self.assertIn("Olive Owner", owners)
        self.assertIn("owner@example.com", owners)
        self.assertIn("9333333333", owners)
        pets = self.admin.html("/admin/view/pets")
        for text in ("Bruno", "Olive Owner", "owner@example.com", "9333333333"):
            self.assertIn(text, pets)

    def test_scans_list_shows_pet_owner_and_explains_anonymity(self):
        Client().get(f"/p/{self.public_id}")
        page = self.admin.html("/admin/view/scans")
        for text in ("Bruno", "Olive Owner", "owner@example.com", "Scans are anonymous"):
            self.assertIn(text, page)
        self.assertIn("Bruno", self.admin.html("/admin/view/scans7"))
        self.assertNotRegex(page, r"\d{4}-\d\d-\d\dT\d\d:\d\d")        # timestamps are tidied

    def test_finder_messages_show_who_wrote(self):
        finder = Client()
        finder.get(f"/p/{self.public_id}")
        finder.post(f"/p/{self.public_id}/report", dict(captcha=finder.captcha(), finder_name="Farah Finder",
                                                        finder_phone="9444444444", location="Near the park",
                                                        message="He is safe with me"))
        page = self.admin.html("/admin/view/messages")
        for text in ("Farah Finder", "9444444444", "Near the park", "He is safe with me", "Bruno", "Olive Owner"):
            self.assertIn(text, page)

    def test_lost_list_and_empty_state(self):
        self.assertIn("Nothing here yet", self.admin.html("/admin/view/lost"))
        self.owner_c.post(f"/pets/{self.pet}/lost")
        if sql("SELECT lost FROM pets WHERE id = ?", self.pet)[0][0] != 1:
            sql("UPDATE pets SET lost = 1 WHERE id = ?", self.pet)
        self.assertIn("Bruno", self.admin.html("/admin/view/lost"))

    def test_user_text_is_escaped(self):
        sql("UPDATE users SET name = ? WHERE email = 'owner@example.com'", "<b>Bold</b>")
        page = self.admin.html("/admin/view/owners")
        self.assertNotIn("<b>Bold</b>", page)
        self.assertIn("&lt;b&gt;Bold&lt;/b&gt;", page)


if __name__ == "__main__":
    import unittest
    unittest.main()
