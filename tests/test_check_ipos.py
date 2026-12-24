import os
import sys
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("NOTION_TOKEN", "test-token")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import check_ipos  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"


class ParseTableTests(unittest.TestCase):
    def test_gmp_table_maps_by_header(self):
        html = (FIXTURES / "ipowatch_gmp.html").read_text()
        data = check_ipos.parse_gmp_table(html)
        self.assertIsNotNone(data)
        row = data["Tata Technologies"]
        self.assertEqual(row["gmp"], "₹170")
        self.assertEqual(row["trend"], "🟢")
        self.assertEqual(row["price"], "₹807")
        self.assertEqual(row["est_listing"], "₹977 (21.06%)")
        self.assertEqual(row["dates"], "10-12 August")

    def test_listing_table_does_not_populate_gmp_from_wrong_column(self):
        html = (FIXTURES / "ipowatch_listing.html").read_text()
        data = check_ipos.parse_gmp_table(html)
        self.assertIsNotNone(data)
        row = data["Beta Industries"]
        self.assertNotIn("gmp", row)
        self.assertEqual(row["dates"], "28 Dec 2026")
        self.assertEqual(row["price"], "₹120")
        self.assertEqual(row["est_listing"], "₹150")
        self.assertEqual(row["list_gain"], "₹30 (25%)")
        self.assertEqual(row["returns"], "+25%")

    def test_unexpected_layout_is_rejected(self):
        html = (FIXTURES / "ipowatch_unexpected.html").read_text()
        self.assertIsNone(check_ipos.parse_gmp_table(html))


class DateTests(unittest.TestCase):
    def test_parse_date_formats(self):
        self.assertEqual(check_ipos.parse_date("28 Dec 2026"), "2026-12-28")
        self.assertEqual(check_ipos.parse_date("Mon, Jan 05, 2027"), "2027-01-05")
        self.assertEqual(check_ipos.parse_date("28th December 2026"), "2026-12-28")
        self.assertIsNone(check_ipos.parse_date("not a date"))
        self.assertIsNone(check_ipos.parse_date(""))

    def test_extract_dates_current_markup(self):
        html = (FIXTURES / "chittorgarh_ipo.html").read_text()
        self.assertEqual(check_ipos.extract_ipo_dates(html), ("2026-12-28", "2026-12-30"))

    def test_extract_dates_comments_markup(self):
        html = (FIXTURES / "chittorgarh_ipo_comments.html").read_text()
        self.assertEqual(check_ipos.extract_ipo_dates(html), ("2027-01-05", "2027-01-07"))

    def test_status_missing_dates_is_none_not_upcoming(self):
        self.assertIsNone(check_ipos.determine_status(None, None))
        self.assertIsNone(check_ipos.determine_status("bad", "2026-12-30"))
        self.assertEqual(check_ipos.determine_status("2026-12-28", "2026-12-30", today="2026-12-24"), "Upcoming")
        self.assertEqual(check_ipos.determine_status("2026-12-28", "2026-12-30", today="2026-12-29"), "Active - Apply Now")
        self.assertEqual(check_ipos.determine_status("2026-12-28", "2026-12-30", today="2026-12-31"), "Closed")


class MatchTests(unittest.TestCase):
    def setUp(self):
        self.gmp = {
            "Tata Technologies IPO": {"gmp": "₹170"},
            "Tata Motors": {"gmp": "₹20"},
            "Alpha Logistics": {"gmp": "₹45"},
        }

    def test_normalized_exact_match(self):
        self.assertEqual(check_ipos.match_gmp("Tata Technologies", self.gmp), {"gmp": "₹170"})

    def test_does_not_match_by_first_word(self):
        self.assertIsNone(check_ipos.match_gmp("Tata Steel", self.gmp))

    def test_ambiguous_token_match_returns_none(self):
        gmp = {
            "Alpha Logistics Ltd": {"gmp": "₹45"},
            "Alpha Logistics India": {"gmp": "₹50"},
        }
        self.assertIsNone(check_ipos.match_gmp("Alpha Logistics", gmp))

    def test_token_match_unique(self):
        gmp = {"Beta Industries Limited": {"gmp": "₹10"}}
        self.assertEqual(check_ipos.match_gmp("Beta Industries IPO", gmp), {"gmp": "₹10"})


class NotionTests(unittest.TestCase):
    def test_query_paginates(self):
        calls = []
        pages = [
            {"results": [{"id": "p1", "properties": {"Company Name": {"title": [{"plain_text": "Alpha IPO"}]}}}], "has_more": True, "next_cursor": "c1"},
            {"results": [{"id": "p2", "properties": {"Company Name": {"title": [{"plain_text": "Beta IPO"}]}}}], "has_more": False},
        ]

        def fake_api(method, endpoint, payload=None):
            calls.append((method, endpoint, payload))
            return pages[len(calls) - 1]

        with mock.patch.object(check_ipos, "notion_api", side_effect=fake_api):
            existing = check_ipos.get_existing_notion_ipos()
        self.assertEqual(set(existing), {"Alpha", "Beta"})
        self.assertEqual(calls[1][2]["start_cursor"], "c1")

    def test_update_preserves_existing_when_fetch_fails(self):
        old_blocks = [
            {"id": "b1", "type": "paragraph", "paragraph": {"rich_text": [{"plain_text": "🏷️ Status: Active - Apply Now"}]}},
            {"id": "b2", "type": "paragraph", "paragraph": {"rich_text": [{"plain_text": "📅 Open: 2026-12-20 | Close: 2026-12-22"}]}},
            {"id": "b3", "type": "paragraph", "paragraph": {"rich_text": [{"plain_text": "📈 GMP (Grey Market Premium): ₹100 🟢"}]}},
        ]
        props = {
            "Tags": {"multi_select": [{"name": "Mainboard"}, {"name": "Active - Apply Now"}]},
            "Last Date": {"date": {"start": "2026-12-22"}},
            "GMP": {"rich_text": [{"plain_text": "₹100 🟢"}]},
            "Expected Listing": {"rich_text": [{"plain_text": "₹120"}]},
        }
        calls = []

        def fake_api(method, endpoint, payload=None):
            calls.append((method, endpoint, payload))
            if method == "GET":
                return {"results": old_blocks, "has_more": False}
            return {}

        ipo = {"name": "Alpha", "slug": "alpha", "status": None, "open_date": None,
               "close_date": None, "gmp_data": None}
        with mock.patch.object(check_ipos, "notion_api", side_effect=fake_api):
            ok = check_ipos.update_ipo_in_notion("page1", ipo, existing={"id": "page1", "properties": props})
        self.assertTrue(ok)
        patch = [c for c in calls if c[0] == "PATCH" and c[1] == "pages/page1"]
        self.assertEqual(len(patch), 1)
        updated_props = patch[0][2]["properties"]
        self.assertNotIn("GMP", updated_props)
        self.assertNotIn("Expected Listing", updated_props)
        self.assertEqual(updated_props["Last Date"], {"date": {"start": "2026-12-22"}})
        self.assertIn({"name": "Active - Apply Now"}, updated_props["Tags"]["multi_select"])
        deleted = [c for c in calls if c[0] == "DELETE"]
        self.assertEqual({c[1] for c in deleted}, {"blocks/b1", "blocks/b2", "blocks/b3"})

    def test_add_uses_chittorgarh_slug_link(self):
        captured = {}

        def fake_api(method, endpoint, payload=None):
            captured["payload"] = payload
            return {"id": "new-page"}

        ipo = {"name": "Alpha", "slug": "alpha-ipo", "status": "Upcoming",
               "open_date": "2026-12-28", "close_date": "2026-12-30", "gmp_data": None}
        with mock.patch.object(check_ipos, "notion_api", side_effect=fake_api):
            page = check_ipos.add_ipo_to_notion(ipo)
        self.assertIsNotNone(page)
        texts = [c["paragraph"]["rich_text"][0]["text"]["content"] for c in captured["payload"]["children"]]
        self.assertTrue(any("https://www.chittorgarh.com/ipo/alpha-ipo/" in t for t in texts))


if __name__ == "__main__":
    unittest.main()
