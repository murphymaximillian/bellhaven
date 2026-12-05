import os
import re
import unittest
from copy import deepcopy
from io import BytesIO
from tempfile import TemporaryDirectory
from urllib.parse import urlencode
from unittest.mock import patch

from app import handler, run_pipeline, start_token
from matching import find_parent, plan
from review import Review
from sources import CRM, SITE, SourceError, scrape


def location(name="Bellhaven at Ash", street="12 North Ash Street", slug="ash"):
    return {
        "name": name, "street": street, "city": "Findlay", "state": "OH", "zip": "45840",
        "care": ["Memory Support"], "phone": "(419) 555-0150",
        "url": SITE + "/communities/" + slug, "discovery": "Directory",
    }


def account(account_id, name="Bellhaven at Ash", **updates):
    return {
        "id": account_id, "name": name, "street": "12 N Ash St", "city": "Findlay",
        "state": "OH", "zip": "45840", "parent_id": "bell", "status": "Active",
        "note": "", "lifetime_revenue": 0, "outstanding_ar": 0, "care_type": "Memory Care",
        "phone": "(419) 555-0190", **updates,
    }


class FakeCRM:
    def __init__(self, accounts):
        self.rows = {value["id"]: deepcopy(value) for value in accounts}
        self.creates = 0
        self.patches = []
        self.fail_patch = False
        self.lose_create_response = False

    def accounts(self):
        return deepcopy(list(self.rows.values()))

    def get(self, account_id):
        return deepcopy(self.rows[account_id])

    def create(self, fields):
        self.creates += 1
        account_id = f"created-{self.creates}"
        self.rows[account_id] = account(account_id, **fields)
        if self.lose_create_response:
            self.lose_create_response = False
            raise SourceError("Connection lost after creating account.")
        return self.get(account_id)

    def patch(self, account_id, fields):
        if self.fail_patch:
            self.fail_patch = False
            raise SourceError("Temporary failure.")
        self.patches.append((account_id, fields))
        self.rows[account_id].update(fields)
        return self.get(account_id)


class ScrapeTest(unittest.TestCase):
    def test_interactive_start_accepts_assessment_link_or_token(self):
        for value in ("bh_fixture", SITE + "/welcome/bh_fixture", 'curl -H "Authorization: Bearer bh_fixture"'):
            with self.subTest(value=value), patch("app.getpass.getpass", return_value=value):
                self.assertEqual(start_token(), "bh_fixture")
        with patch("app.getpass.getpass", return_value=""), self.assertRaises(SourceError):
            start_token()

    def test_directory_pagination_homepage_and_details(self):
        detail = """<h1>{name}</h1><dl class='detail'>
            <dt>Address</dt><dd>1800 N Blanchard St<br>Findlay, OH 45840</dd>
            <dt>Care Offerings</dt><dd><span class='badge'>Assisted Living</span>
            <span class='badge'>Memory Support</span></dd></dl>"""
        directory = '<p>Page 1 of 2 · 2 communities listed</p>'
        data = {
            "/": '<a href="/communities/featured">featured</a>',
            "/communities": directory + '<a href="/communities/ash">Ash</a><a href="?page=2">Next</a>',
            "/communities?page=2": directory + '<a href="/communities/oak">Oak</a>',
            "/communities/featured": detail.format(name="Featured"),
            "/communities/ash": detail.format(name="Ash"),
            "/communities/oak": detail.format(name="Oak"),
        }
        fetch = lambda url: data[url.removeprefix(SITE)]
        results = scrape(fetch=fetch)
        self.assertEqual(len(results), 3)
        self.assertEqual(results[1]["discovery"], "Homepage")
        self.assertEqual(results[1]["care"], ["Assisted Living", "Memory Support"])
        self.assertEqual(results[1]["street"], "1800 N Blanchard St")
        data["/communities?page=2"] = directory
        with self.assertRaisesRegex(SourceError, "Incomplete directory"):
            scrape(fetch=fetch)

    def test_api_pagination(self):
        client = CRM("synthetic-token")
        with patch.object(client, "call", side_effect=[
            {"data": [{"account_id": str(index)} for index in range(50)], "page": 1, "total": 51},
            {"data": [{"account_id": "50"}], "page": 2, "total": 51},
        ]):
            self.assertEqual(len(client.accounts()), 51)

    def test_live_account_field_names_are_used_for_reads_and_writes(self):
        client = CRM("synthetic-token")
        response = {"data": {"account_id": "crm-id", "billing_street": "12 N Ash St",
                             "billing_city": "Findlay", "billing_state": "OH", "billing_zip": "45840"}}
        with patch.object(client, "call", return_value=response) as call:
            account = client.get("crm-id")
            self.assertEqual([account[key] for key in ("id", "street", "city", "state", "zip")],
                             ["crm-id", "12 N Ash St", "Findlay", "OH", "45840"])
            self.assertEqual(client.create({"street": "12 N Ash St"})["id"], "crm-id")
            call.assert_called_with("/accounts", method="POST", body={"billing_street": "12 N Ash St"})
            client.patch("crm-id", {"zip": "45840", "parent_id": "parent"})
            call.assert_called_with("/accounts/crm-id", method="PATCH",
                                    body={"billing_zip": "45840", "parent_id": "parent"})


class ReconciliationTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.review = Review(os.path.join(temp.name, "review.sqlite3"), "fake-workspace")
        self.parent = account("bell", "Bellhaven Senior Living (Parent Account)", parent_id=None)
        self.locations = [location()]

    def queue(self, crm):
        with patch("app.scrape", return_value=self.locations):
            return run_pipeline(self.review, crm)

    def test_reparent_matrix_and_rerun(self):
        for revenue, receivable in ((100, 0), (0, 20), (0, 0)):
            with self.subTest(revenue=revenue, receivable=receivable):
                crm = FakeCRM([self.parent, account("old", parent_id=None,
                                                    lifetime_revenue=revenue, outstanding_ar=receivable)])
                self.queue(crm)
                item = next(row for row in self.review.list() if row["state"] == "pending")
                self.assertEqual(item["kind"], "reparent")
                self.review.decide(item["id"], "approve", crm)
                self.assertEqual(crm.get("old")["parent_id"], "bell")
                self.assertEqual(crm.creates, 0)
                self.queue(crm)
                self.assertFalse(any(row["state"] == "pending" for row in self.review.list()))

    def test_chow_recovers_lost_create_response_and_failed_link(self):
        original = account("old", "Former name", parent_id="former",
                           lifetime_revenue=100, outstanding_ar=20)
        crm = FakeCRM([self.parent, original])
        self.queue(crm)
        item = self.review.list()[0]
        self.assertEqual(item["kind"], "chow")
        crm.fail_patch = crm.lose_create_response = True
        self.review.decide(item["id"], "approve", crm)
        self.assertEqual(self.review.list()[0]["state"], "retry")
        self.queue(crm)
        self.assertFalse(any(row["state"] == "pending" for row in self.review.list()))
        self.review.decide(item["id"], "retry", crm)
        self.assertEqual(self.review.list()[0]["state"], "retry")
        self.review.decide(item["id"], "retry", crm)
        self.assertEqual(crm.creates, 1)
        self.assertEqual(crm.get("old"), {**original, "chow_current_account": "created-1"})
        self.assertEqual(crm.get("created-1")["parent_id"], "bell")
        self.assertEqual(self.review.list()[0]["state"], "applied")
        self.queue(crm)
        self.assertFalse(any(row["state"] == "pending" for row in self.review.list()))

    def test_reject_conflict_and_stale_billing(self):
        crm = FakeCRM([self.parent, account("old", parent_id=None), account("absent", "Elsewhere", street="2 Elm Street")])
        self.queue(crm)
        item = next(row for row in self.review.list() if row["kind"] == "unlisted")
        self.review.decide(item["id"], "reject", crm)
        self.queue(crm)
        self.assertEqual(next(row for row in self.review.list() if row["id"] == item["id"])["state"], "rejected")
        reparent = next(row for row in self.review.list() if row["kind"] == "reparent")
        crm.rows["old"].update(lifetime_revenue=100, outstanding_ar=20)
        self.review.decide(reparent["id"], "approve", crm)
        self.assertEqual(next(row for row in self.review.list() if row["id"] == reparent["id"])["state"], "stale")
        self.assertEqual(crm.patches, [])
        self.queue(crm)
        self.assertTrue(any(row["kind"] == "chow" and row["state"] == "pending" for row in self.review.list()))

    def test_duplicate_and_shared_address(self):
        survivor = account("winner", lifetime_revenue=50)
        duplicate = account("copy", "Bellhaven Ash")
        crm = FakeCRM([self.parent, survivor, duplicate])
        self.queue(crm)
        item = next(row for row in self.review.list() if row["kind"] == "duplicate")
        self.review.decide(item["id"], "approve", crm)
        self.assertEqual(crm.get("copy")["duplicate_of_account"], "winner")
        self.assertEqual(crm.get("copy")["status"], "Inactive")
        second = location("Bellhaven Nursing Pavilion", slug="pavilion")
        proposals, _ = plan([self.locations[0], second], crm.accounts(), find_parent(crm.accounts()))
        by_url = {proposal["location"]["url"]: proposal["kind"] for proposal in proposals}
        self.assertNotIn(self.locations[0]["url"], by_url)
        self.assertEqual(by_url[second["url"]], "ambiguous")

    def test_missing_care_type_on_existing_record(self):
        self.locations[0]["care"] = ["Assisted Living"]
        crm = FakeCRM([self.parent, account("existing", care_type="")])
        self.queue(crm)
        item = self.review.list()[0]
        self.assertEqual(item["fields"], {"care_type": "Assisted Living"})
        self.review.decide(item["id"], "approve", crm)
        self.assertEqual(crm.get("existing")["care_type"], "Assisted Living")
        self.assertEqual(crm.creates, 0)

    def test_missing_phone_is_filled_but_a_new_value_blocks_approval(self):
        crm = FakeCRM([self.parent, account("existing", phone="")])
        self.queue(crm)
        item = next(row for row in self.review.list() if row["state"] == "pending")
        self.assertEqual(item["fields"], {"phone": "(419) 555-0150"})
        crm.rows["existing"]["phone"] = "(419) 555-0199"
        self.review.decide(item["id"], "approve", crm)
        self.assertEqual(crm.get("existing")["phone"], "(419) 555-0199")
        self.assertEqual(self.review.list()[0]["state"], "stale")

    def test_compass_abbreviation_prevents_false_new_and_unlisted_pair(self):
        self.locations[0].update(name="Bellhaven of Chesterton", street="1250 NW Franklin Street")
        crm = FakeCRM([self.parent, account("existing", "Chesterton Senior Commons",
                                            street="1250 Northwest Franklin St")])
        self.queue(crm)
        item = self.review.list()[0]
        self.assertEqual(item["kind"], "update")
        self.assertEqual(item["fields"], {"name": "Bellhaven of Chesterton"})

    def test_published_street_does_not_overwrite_billing_po_box(self):
        crm = FakeCRM([self.parent, account("existing", street="P.O. Box 12", phone="(419) 555-0150")])
        self.queue(crm)
        self.assertEqual(self.review.list(), [])

    def test_create_and_unlisted_apply(self):
        crm = FakeCRM([self.parent, account("absent", "Elsewhere", street="2 Elm Street")])
        self.queue(crm)
        for row in self.review.list():
            self.review.decide(row["id"], "approve", crm)
        self.assertEqual(crm.get("absent")["status"], "Needs Review")
        self.assertEqual(crm.get("created-1")["parent_id"], "bell")
        self.assertEqual(crm.get("created-1")["care_type"], "Memory Care")
        self.queue(crm)
        self.assertEqual({row["state"] for row in self.review.list()}, {"applied"})

    def test_review_http_flow_requires_approval(self):
        class Connection:
            def __init__(self, request_bytes):
                self.request = BytesIO(request_bytes)
                self.response = bytearray()

            def makefile(self, *_args):
                return self.request

            def sendall(self, data):
                self.response.extend(data)

        crm = FakeCRM([self.parent, account("old", parent_id=None)])
        self.queue(crm)
        app = handler(self.review, crm, 8765)

        def send(method, path, fields=None):
            body = urlencode(fields or {}).encode()
            headers = f"{method} {path} HTTP/1.1\r\nHost: localhost:8765\r\nContent-Length: {len(body)}\r\n\r\n"
            conn = Connection(headers.encode() + body)
            app(conn, ("127.0.0.1", 10000), object())
            return conn.response.decode()

        page = send("GET", "/")
        self.assertIn("Approve and apply", page)
        self.assertIn("Normalized street address matches", page)
        self.assertFalse(crm.patches)
        csrf = re.search(r'name="csrf" value="([^"]+)"', page)[1]
        proposal = self.review.list()[0]
        fields = {"csrf": csrf, "id": proposal["id"], "decision": "approve"}
        self.assertIn("403", send("POST", "/decision", {**fields, "csrf": "forged"}))
        self.assertFalse(crm.patches)
        self.assertIn("303", send("POST", "/decision", fields))
        self.assertIn("Applied", send("GET", "/?view=history"))
        self.assertEqual(crm.get("old")["parent_id"], "bell")


if __name__ == "__main__":
    unittest.main()
