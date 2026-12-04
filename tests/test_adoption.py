"""Tests for the adoption questionnaire and the approve-and-transfer flow.
Run from the project folder:   python -m unittest discover -s tests -v"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_petid import FORM_RE, Base, Client, sql   # noqa: E402


def answers(**over):
    d = dict(address="Gandhi Nagar, Jammu", housing="own", income_stable="yes", had_pets="yes",
             past_pets="A Labrador for nine years", hours_alone="4", household_agrees="yes",
             vet_commit="on", message="I work from home and can give Bruno long walks every day.")
    d.update(over)
    return d


class AdoptionBase(Base):
    def setUp(self):
        for table in ("adoption_applications", "ownership_history", "community_points"):
            sql(f"DELETE FROM {table}")
        super().setUp()
        self.giver = self.owner("giver@example.com", name="Giver Singh", phone="9000000001")
        self.pet = self.giver.make_pet(name="Bruno")
        self.giver.post(f"/pets/{self.pet}/adoption")
        self.adopter = self.owner("adopter@example.com", name="Adi Kumar", phone="9000000002")

    def apply(self, client=None, **over):
        return (client or self.adopter).post(f"/adopt/{self.pet}/apply", answers(**over))

    def app_ids(self):
        return [r[0] for r in sql("SELECT id FROM adoption_applications ORDER BY id")]

    def pet_owner_email(self):
        return sql("SELECT u.email FROM pets p JOIN users u ON u.id = p.user_id WHERE p.id = ?", self.pet)[0][0]


class TestQuestionnaire(AdoptionBase):
    def test_form_page_needs_login_and_shows_questions(self):
        r = Client().get(f"/adopt/{self.pet}/apply")
        self.assertEqual(r.status_code, 302)
        self.assertIn("/login", r.headers["Location"])
        html = self.adopter.html(f"/adopt/{self.pet}/apply")
        for text in ("Where do you live", "steady source of income", "had pets before", "Hours a day"):
            self.assertIn(text, html)

    def test_valid_application_is_saved_and_owner_notified(self):
        r = self.apply()
        self.assertEqual(r.status_code, 302)
        row = sql("SELECT address, housing, income_stable, had_pets, hours_alone, household_agrees, status "
                  "FROM adoption_applications")[0]
        self.assertEqual(row, ("Gandhi Nagar, Jammu", "own", "yes", "yes", 4, "yes", "pending"))
        self.assertTrue(any(m["email"] == "giver@example.com" and "application" in m["subject"] for m in self.sent))

    def test_every_required_answer_is_enforced(self):
        bad = [dict(address="x"), dict(housing=""), dict(housing="rented", landlord_ok=""), dict(income_stable=""),
               dict(had_pets=""), dict(had_pets="yes", past_pets=""), dict(hours_alone=""), dict(hours_alone="30"),
               dict(hours_alone="abc"), dict(household_agrees=""), dict(vet_commit=""), dict(message="too short")]
        for over in bad:
            self.assertEqual(self.apply(**over).status_code, 400, over)
        self.assertEqual(sql("SELECT COUNT(*) FROM adoption_applications")[0][0], 0)

    def test_hidden_answers_are_cleared(self):
        self.apply(housing="own", landlord_ok="no", had_pets="no", past_pets="ignored text")
        self.assertEqual(sql("SELECT landlord_ok, past_pets FROM adoption_applications")[0], ("", ""))

    def test_duplicate_and_own_pet_are_blocked(self):
        self.apply()
        self.apply()
        self.assertEqual(sql("SELECT COUNT(*) FROM adoption_applications")[0][0], 1)
        self.apply(client=self.giver)
        self.assertEqual(sql("SELECT COUNT(*) FROM adoption_applications")[0][0], 1)

    def test_unlisted_pet_cannot_be_applied_for(self):
        self.giver.post(f"/pets/{self.pet}/adoption")           # remove the listing
        self.assertEqual(self.adopter.get(f"/adopt/{self.pet}/apply").status_code, 404)

    def test_owner_sees_answers_and_concerns_but_strangers_do_not(self):
        self.apply(housing="rented", landlord_ok="no", income_stable="no", had_pets="no", hours_alone="10",
                   household_agrees="no")
        page = self.giver.html(f"/pets/{self.pet}/applications")
        for text in ("Gandhi Nagar, Jammu", "Worth checking before you approve", "landlord", "No steady income",
                     "First-time pet owner", "10 hours", "Not everyone at home"):
            self.assertIn(text, page)
        stranger = self.owner("stranger@example.com")
        self.assertEqual(stranger.get(f"/pets/{self.pet}/applications").status_code, 404)

    def test_strong_application_shows_no_concerns(self):
        self.apply()
        page = self.giver.html(f"/pets/{self.pet}/applications")
        self.assertNotIn("Worth checking", page)
        self.assertIn("Nothing stands out", page)

    def test_old_application_without_answers_still_renders(self):
        uid = sql("SELECT id FROM users WHERE email = 'adopter@example.com'")[0][0]
        sql("INSERT INTO adoption_applications (pet_id, applicant_id, message, status, created_at) "
            "VALUES (?,?,?,?,?)", self.pet, uid, "Old style message", "pending", "2026-10-01T10:00:00")
        page = self.giver.html(f"/pets/{self.pet}/applications")
        self.assertIn("Old style message", page)
        self.assertIn("before the questionnaire existed", page)


class TestApproveAndTransfer(AdoptionBase):
    def setUp(self):
        super().setUp()
        self.apply()
        self.app_id = self.app_ids()[0]

    def approve(self, client=None, app_id=None):
        return (client or self.giver).post(f"/adoption-application/{app_id or self.app_id}/approve")

    def test_approval_shows_congratulations_instead_of_404(self):
        r = self.approve()
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r.headers["Location"].endswith(f"/adopt/transferred/{self.app_id}"))
        page = self.giver.get(r.headers["Location"])
        self.assertEqual(page.status_code, 200)
        text = page.get_data(as_text=True)
        self.assertIn("Congratulations", text)
        self.assertIn("Bruno has been transferred to Adi Kumar", text)
        self.assertIn("9000000002", text)

    def test_pet_moves_to_new_owner_and_history_is_recorded(self):
        self.approve()
        self.assertEqual(self.pet_owner_email(), "adopter@example.com")
        self.assertEqual(sql("SELECT adoption_status FROM pets WHERE id = ?", self.pet)[0][0], 0)
        self.assertEqual(sql("SELECT previous_owner, new_owner FROM ownership_history")[0], ("Giver Singh", "Adi Kumar"))
        self.assertEqual(sql("SELECT status FROM adoption_applications")[0][0], "approved")

    def test_new_owner_sees_welcome_page_and_gets_email(self):
        self.approve()
        text = self.adopter.html(f"/adopt/transferred/{self.app_id}")
        self.assertIn("Bruno is now your pet", text)
        self.assertIn("9000000001", text)
        self.assertEqual(self.adopter.get(f"/pets/{self.pet}").status_code, 200)
        self.assertTrue(any(m["email"] == "adopter@example.com" and "congratulations" in m["subject"].lower()
                            for m in self.sent))

    def test_other_applicants_are_closed(self):
        other = self.owner("other@example.com")
        self.apply(client=other)
        ids = self.app_ids()
        self.approve(app_id=ids[0])
        self.assertEqual([r[0] for r in sql("SELECT status FROM adoption_applications ORDER BY id")],
                         ["approved", "closed"])

    def test_previous_owner_cannot_open_applications_after_transfer_but_page_still_works(self):
        self.approve()
        self.assertEqual(self.giver.get(f"/pets/{self.pet}/applications").status_code, 404)
        self.assertEqual(self.giver.get(f"/adopt/transferred/{self.app_id}").status_code, 200)

    def test_strangers_cannot_approve_or_view_congratulations(self):
        stranger = self.owner("stranger@example.com")
        self.assertEqual(self.approve(client=stranger).status_code, 403)
        self.assertEqual(self.approve(client=self.adopter).status_code, 403)    # applicants can't approve themselves
        self.assertEqual(self.pet_owner_email(), "giver@example.com")
        self.assertEqual(stranger.get(f"/adopt/transferred/{self.app_id}").status_code, 404)   # not approved yet
        self.approve()
        self.assertEqual(stranger.get(f"/adopt/transferred/{self.app_id}").status_code, 403)
        self.assertEqual(Client().get(f"/adopt/transferred/{self.app_id}").status_code, 302)

    def test_approving_twice_does_not_transfer_again(self):
        admin = self.owner("admin@example.com")
        self.approve()
        r = self.approve(client=admin)                                       # admin acts on an already approved one
        self.assertEqual(r.status_code, 302)
        self.assertEqual(sql("SELECT COUNT(*) FROM ownership_history")[0][0], 1)
        self.assertEqual(self.pet_owner_email(), "adopter@example.com")

    def test_decline_keeps_pet_and_notifies_applicant(self):
        r = self.giver.post(f"/adoption-application/{self.app_id}/decline")
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r.headers["Location"].endswith(f"/pets/{self.pet}/applications"))
        self.assertEqual(self.giver.get(r.headers["Location"]).status_code, 200)
        self.assertEqual(self.pet_owner_email(), "giver@example.com")
        self.assertEqual(sql("SELECT status FROM adoption_applications")[0][0], "declined")
        self.assertTrue(any(m["email"] == "adopter@example.com" and "update" in m["subject"] for m in self.sent))

    def test_forms_have_csrf_tokens(self):
        pages = [(self.adopter, f"/adopt/{self.pet}/apply"), (self.giver, f"/pets/{self.pet}/applications"),
                 (Client(), "/adopt")]
        checked = 0
        for client, path in pages:
            for body in FORM_RE.findall(client.html(path)):
                checked += 1
                self.assertIn('name="csrf_token"', body, path)
        self.assertGreater(checked, 2)


class TestAdoptionMigration(unittest.TestCase):
    def test_new_columns_exist(self):
        import sqlite3
        cols = {r[1] for r in sqlite3.connect(os.path.join(os.environ["PETID_DATA_DIR"], "petid.db"))
                .execute("PRAGMA table_info(adoption_applications)")}
        for col in ("address", "housing", "income_stable", "had_pets", "hours_alone", "household_agrees", "decided_by"):
            self.assertIn(col, cols)


if __name__ == "__main__":
    unittest.main()
