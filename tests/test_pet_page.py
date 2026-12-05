"""Tests for the finder-friendly public pet page (what a person sees after scanning the QR tag).
Run from the project folder:   python -m unittest discover -s tests -v"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_petid import Base, Client, sql   # noqa: E402


class TestFinderPage(Base):
    def setUp(self):
        super().setUp()
        self.c = self.owner(name="Olive Owner", phone="9876543210")
        self.pet = self.c.make_pet(name="Bruno", show_phone="on", medical_notes="Allergic to chicken",
                                   show_notes="on", vacc_count="1", vacc_name_1="Rabies", show_vacc="on")
        self.url = f"/p/{self.public_id(self.pet)}"

    def page(self, client=None):
        return (client or Client()).html(self.url)

    def test_found_box_comes_last_after_all_details(self):
        html = self.page()
        self.assertIn("Found Bruno? Help get them home", html)
        self.assertIn('href="tel:9876543210"', html)
        self.assertIn("Olive Owner", html)
        found = html.index("Found Bruno?")
        for earlier in ("hero-media", "map-card", "Vaccinations", "Health and food notes", "Emergency profile"):
            self.assertLess(html.index(earlier), found, earlier)                       # everything else is above it

    def test_finder_page_has_no_site_navigation(self):
        html = self.page()
        for link in ("Pet Assistant", "Heroes", "Rescue Map", "Sign up"):
            self.assertNotIn(link, html)
        self.assertNotIn('class="menu-btn"', html)
        self.assertIn("PetID", html)

    def test_other_pages_get_a_collapsible_menu_button(self):
        html = Client().html("/adopt")
        self.assertIn('class="menu-btn"', html)
        self.assertIn('id="site-nav"', html)
        self.assertIn("Pet Assistant", html)                                          # links are still there

    def test_details_are_in_collapsible_sections(self):
        html = self.page()
        self.assertGreaterEqual(html.count('<details class="acc">'), 3)
        for text in ("Rabies", "Allergic to chicken", "Emergency profile"):
            self.assertIn(text, html)

    def test_map_is_visible_not_collapsed(self):
        html = self.page()
        self.assertIn('class="card map-card"', html)
        self.assertIn("maps.google.com/maps?q", html)
        self.assertIn("Open in Google Maps", html)
        self.assertLess(html.index("map-card"), html.index("Vaccinations"))
        card = html[html.index("map-card"):html.index("Open in Google Maps")]
        self.assertNotIn("<details", card)

    def test_photo_banner_and_placeholder(self):
        self.assertIn("hero-media noimg", self.page())                                # no photo yet: friendly placeholder
        sql("UPDATE pets SET photo = ? WHERE id = ?", "coco.png", self.pet)
        html = self.page()
        self.assertIn("coco.png", html)
        self.assertNotIn("hero-media noimg", html)

    def test_finder_form_fields_still_work(self):
        finder = Client()
        finder.get(self.url)
        r = finder.post(f"{self.url}/report", dict(captcha=finder.captcha(), finder_phone="9555555555",
                                                   message="Found him near the park"))
        self.assertEqual(r.status_code, 302)
        self.assertIn("Found him near the park", self.c.html(f"/pets/{self.pet}"))

    def test_phone_stays_private_when_hidden(self):
        self.c.post(f"/pets/{self.pet}/edit", dict(name="Bruno", species="Dog", area="Exchange Road", city="Jammu",
                                                   show_phone="", vacc_count="0"))
        html = self.page()
        self.assertNotIn("9876543210", html)

    def test_hindi_version_renders(self):
        finder = Client()
        finder.get("/lang/hi")
        html = finder.html(self.url)
        self.assertIn("उसे घर पहुँचाने में मदद करें", html)
        self.assertIn("English", html)

    def test_community_animal_page(self):
        community = self.c.make_pet(name="Street Dog", kind="community", caretaker_note="Feeds near the temple")
        html = Client().html(f"/p/{self.public_id(community)}")
        self.assertIn("Street Dog", html)
        self.assertIn("Feeds near the temple", html)


if __name__ == "__main__":
    import unittest
    unittest.main()
