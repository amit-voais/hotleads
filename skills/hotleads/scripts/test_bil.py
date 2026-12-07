#!/usr/bin/env python3
"""Offline tests for bil.py. Run: python3 -B scripts/test_bil.py (no network, no key)."""
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.parse
import urllib.request
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bil  # noqa: E402


class PhoneTests(unittest.TestCase):
    def phones(self, text):
        return bil.extract_contacts(text)["phones"]

    def test_indian_formats(self):
        cases = {
            "Call +91 9876543210": "+919876543210",
            "call +91-98765-43210 today": "+919876543210",
            "ph: 09876543210": "+919876543210",
            "number 98765 43210 pe ping karo": "+919876543210",
            "9876543210": "+919876543210",
            "(+91) 98765 43210": "+919876543210",
            "919876543210": "+919876543210",
            "+91 098765 43210": "+919876543210",
            "office 011-2345 6789": "+911123456789",
            "ph no 9876543210": "+919876543210",
            "08123456789": "+918123456789",
        }
        for text, want in cases.items():
            self.assertEqual(self.phones(text), [want], text)

    def test_international(self):
        self.assertEqual(self.phones("UK: +44 20 7946 0958"), ["+442079460958"])
        self.assertEqual(self.phones("US +1 (415) 555-2671"), ["+14155552671"])

    def test_two_numbers_run_together(self):
        self.assertEqual(self.phones("98765 43210 91234 56789"), ["+919876543210", "+919123456789"])
        self.assertEqual(self.phones("98765 43210 / 91234 56789"), ["+919876543210", "+919123456789"])

    def test_not_phones(self):
        for text in [
            "Budget 50,000 to 1,00,000",
            "budget Rs 60000-90000",
            "Budget: 6000000000 INR",
            "Pune 411001",
            "60000-90000 tak ho jayega",
            "budget 25k-40k",
            "Deadline 2026-12-20",
            "from 12.11.2026 to 20.11.2026",
            "years 2024 2025",
            "need 3 pages, 5 days",
            "see https://www.linkedin.com/feed/update/urn:li:activity:7212345678901234567/",
            "urn:li:activity:7212345678901234567",
            "ticket 12345678",
            "Ref no 7012345678",
            "Order id 7012345678",
            "UTR: 9876543210",
            "budget ₹ 9876543210",
            "+91 1234567890",
        ]:
            self.assertEqual(self.phones(text), [], text)

    def test_budget_word_does_not_eat_a_real_mobile(self):
        self.assertEqual(self.phones("Budget: DM 9876543210"), ["+919876543210"])

    def test_hindi_digits(self):
        self.assertEqual(self.phones("call ९८७६५४३२१० karo"), ["+919876543210"])
        self.assertEqual(bil.normalize_phone("९८७६५ ४३२१०"), "+919876543210")


class ContactTests(unittest.TestCase):
    def emails(self, text):
        return bil.extract_contacts(text)["emails"]

    def test_emails(self):
        self.assertEqual(self.emails("Mail me: Ravi.K@Example.co.in. or hr@startup.io, thanks"),
                         ["ravi.k@example.co.in", "hr@startup.io"])

    def test_obfuscated_email(self):
        for text in ["write to ravi [at] acme [dot] com", "ravi [at] acme dot com", "ravi at acme dot com",
                     "ravi at the rate acme dot com", "ravi[at]acme[.]com", "ravi @ acme . com",
                     "ravi@acme dot com"]:
            self.assertEqual(self.emails(text), ["ravi@acme.com"], text)
        self.assertEqual(self.emails("rahul at acme dot co dot in"), ["rahul@acme.co.in"])

    def test_not_emails(self):
        self.assertEqual(self.emails("logo@2x.png banner@3x.jpg"), [])
        self.assertEqual(self.emails("I am at home. We are at Pune."), [])
        self.assertEqual(self.emails("I am at Delhi. In need of a website"), [])
        self.assertEqual(self.emails("portfolio at acme.in"), [])

    def test_sentence_end_after_email(self):
        self.assertEqual(self.emails("mail ravi@acme.com. In case of doubt call"), ["ravi@acme.com"])
        self.assertEqual(self.emails("mail ravi@acme.co. Me too"), ["ravi@acme.co"])

    def test_whatsapp_links(self):
        c = bil.extract_contacts("WA: https://wa.me/919876543210 or https://api.whatsapp.com/send?phone=919812345678")
        self.assertEqual(c["whatsapp"], ["+919876543210", "+919812345678"])
        self.assertIn("+919876543210", c["phones"])
        self.assertEqual(c["websites"], [])

    def test_whatsapp_word(self):
        self.assertEqual(bil.extract_contacts("WhatsApp me on 98765 43210")["whatsapp"], ["+919876543210"])

    def test_whatsapp_link_and_word_both_kept(self):
        c = bil.extract_contacts("wa.me/919876543210 and WhatsApp 9876543211")
        self.assertEqual(c["whatsapp"], ["+919876543210", "+919876543211"])

    def test_websites_exclude_platforms(self):
        c = bil.extract_contacts("Our site www.acme.in, see https://lnkd.in/abc and https://x.com/a/status/1 "
                                 "and https://shop.acme.com/about.")
        self.assertEqual(c["websites"], ["https://www.acme.in", "https://shop.acme.com/about"])


class DedupeTests(unittest.TestCase):
    def test_merge_on_shared_keys(self):
        posts = [
            {"post_url": "https://www.linkedin.com/posts/ravi_abc?utm_source=share", "name": "Ravi K", "score": 70,
             "intent": "buyer", "text": "Need web developer. ravi@acme.com"},
            {"post_url": "https://linkedin.com/posts/ravi_abc/", "name": "Ravi K", "score": 85, "intent": "buyer",
             "text": ""},
            {"post_url": "https://twitter.com/ravi/status/1", "text": "dm ravi@acme.com, need website", "score": 60,
             "intent": "buyer"},
            {"post_url": "https://x.com/neha/status/2", "text": "need app dev 98765 43210", "score": 80,
             "intent": "buyer"},
            {"post_url": "https://www.facebook.com/somepage/posts/9", "text": "call 09876543210", "score": 50,
             "intent": "buyer"},
            {"post_url": "https://x.com/other/status/3", "text": "need a logo", "score": 40, "intent": "buyer"},
        ]
        leads = bil.dedupe([bil.extract_lead(p) for p in posts])
        self.assertEqual(len(leads), 3)
        ravi = leads[0]
        self.assertEqual(ravi["score"], 85)
        self.assertEqual(len(ravi["post_urls"]), 3)
        self.assertEqual(ravi["emails"], ["ravi@acme.com"])
        self.assertEqual(ravi["platform"], "linkedin")
        neha = leads[1]
        self.assertEqual(len(neha["post_urls"]), 2)
        self.assertEqual(neha["phones"], ["+919876543210"])

    def test_profile_url_merge_any_country_subdomain(self):
        a = {"profile_url": "https://in.linkedin.com/in/ravi-k/", "post_url": "https://linkedin.com/posts/1"}
        b = {"profile_url": "https://www.linkedin.com/in/ravi-k", "post_url": "https://linkedin.com/posts/2"}
        c = {"profile_url": "https://uk.linkedin.com/in/ravi-k", "post_url": "https://linkedin.com/posts/3"}
        self.assertEqual(len(bil.dedupe([bil.extract_lead(x) for x in (a, b, c)])), 1)
        self.assertEqual(bil.normalize_url("https://cy.linkedin.com/in/x/"), "https://linkedin.com/in/x")

    def test_facebook_permalinks_stay_apart(self):
        a = {"post_url": "https://www.facebook.com/permalink.php?story_fbid=111&id=222", "intent": "buyer"}
        b = {"post_url": "https://m.facebook.com/permalink.php?story_fbid=333&id=444", "intent": "buyer"}
        c = {"post_url": "https://facebook.com/permalink.php?id=222&story_fbid=111&ref=share", "intent": "buyer"}
        self.assertEqual(len(bil.dedupe([bil.extract_lead(x) for x in (a, b, c)])), 2)

    def test_no_merge_across_intents(self):
        seller = {"profile_url": "https://linkedin.com/in/p", "post_url": "https://linkedin.com/posts/s",
                  "intent": "seller", "score": 90}
        buyer = {"profile_url": "https://linkedin.com/in/p", "post_url": "https://linkedin.com/posts/b",
                 "intent": "buyer", "score": 75}
        for order in ((seller, buyer), (buyer, seller)):
            out = bil.dedupe([bil.extract_lead(x) for x in order])
            self.assertEqual(len(out), 2)
            b = [x for x in out if x["intent"] == "buyer"][0]
            self.assertEqual((b["score"], b["post_url"]), (75, "https://linkedin.com/posts/b"))

    def test_best_row_leads_the_merge(self):
        lo = {"post_url": "https://x.com/a/status/1", "intent": "buyer", "score": 50, "need": "old"}
        hi = {"post_url": "https://x.com/a/status/1?s=20", "intent": "buyer", "score": 80, "need": "new"}
        out = bil.dedupe([lo, hi])
        self.assertEqual((len(out), out[0]["need"], out[0]["score"]), (1, "new", 80))

    def test_same_post_by_id(self):
        a = {"post_url": "https://www.linkedin.com/posts/rahul_x-activity-7270000000000000000-AbCd",
             "intent": "buyer"}
        b = {"post_url": "https://www.linkedin.com/feed/update/urn:li:activity:7270000000000000000/",
             "intent": "buyer"}
        c = {"post_url": "https://x.com/i/web/status/1600000000000000000", "intent": "buyer"}
        d = {"post_url": "https://twitter.com/neha/status/1600000000000000000", "intent": "buyer"}
        self.assertEqual(len(bil.dedupe([bil.extract_lead(x) for x in (a, b, c, d)])), 2)

    def test_facebook_groups_dropped(self):
        posts = [{"post_url": "https://www.facebook.com/groups/1/posts/9", "intent": "buyer"},
                 {"post_url": "https://www.facebook.com/page/posts/9", "intent": "buyer"}]
        err = io.StringIO()
        out = bil.extract_all(posts, err=err)
        self.assertEqual([x["post_url"] for x in out], ["https://www.facebook.com/page/posts/9"])
        self.assertIn("Facebook group", err.getvalue())


class FlagTests(unittest.TestCase):
    def test_window_and_location(self):
        lead = bil.extract_lead({"post_url": "https://x.com/a/status/1600000000000000000", "location": "Pune"},
                                days=30, location="India", today="2026-12-08")
        self.assertIs(lead["in_window"], False)
        self.assertIs(lead["location_match"], True)
        lead = bil.extract_lead({"post_date": "2026-12-01", "location": "Lagos, Nigeria"}, days=30,
                                location="India", today="2026-12-08")
        self.assertIs(lead["in_window"], True)
        self.assertIs(lead["location_match"], False)
        lead = bil.extract_lead({"text": "need site"}, days=30, location="India", today="2026-12-08")
        self.assertIsNone(lead["in_window"])
        self.assertIsNone(lead["location_match"])
        self.assertIs(bil.location_match({"location": "Texas"}, "anywhere"), True)
        self.assertIs(bil.location_match({"phones": ["+919876543210"]}, "India"), True)
        self.assertIs(bil.location_match({"location": "Lagos, Nigeria", "phones": ["+918012345678"]}, "India"),
                      False)

    def test_profile_from_slug(self):
        post = "https://www.linkedin.com/posts/blockchain-developer-3790451a2_x-activity-1"
        lead = bil.extract_lead({"post_url": post,
                                 "profile_url": "https://www.linkedin.com/in/blockchain-developer-3790451a2"})
        self.assertEqual(lead["profile_url_source"], "slug")
        lead = bil.extract_lead({"post_url": post, "profile_url": "https://in.linkedin.com/in/susheel2339"})
        self.assertNotIn("profile_url_source", lead)


class SuppressTests(unittest.TestCase):
    def test_do_not_contact(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, bil.SUPPRESS_FILE)
        with open(p, "w") as f:
            f.write("# opt-outs\nravi@acme.com\n098765 43210\nhttps://in.linkedin.com/in/neha/\n")
        sup = bil.read_suppress(p)
        posts = [{"text": "mail ravi@acme.com", "intent": "buyer", "post_url": "https://x.com/a/status/1"},
                 {"text": "call 9876543210", "intent": "buyer", "post_url": "https://x.com/b/status/2"},
                 {"profile_url": "https://www.linkedin.com/in/neha", "intent": "buyer",
                  "post_url": "https://linkedin.com/posts/n"},
                 {"text": "ok", "intent": "buyer", "post_url": "https://x.com/c/status/3"}]
        out = bil.extract_all(posts, sup=sup, err=io.StringIO())
        self.assertEqual([x["post_url"] for x in out], ["https://x.com/c/status/3"])
        self.assertEqual(bil.read_suppress(os.path.join(d, "missing.txt")), set())


class QueryTests(unittest.TestCase):
    def test_queries(self):
        qs = bil.build_queries("web development", "India", 30, ["website developer"], today="2026-12-08",
                               max_queries=0)
        self.assertEqual({q["platform"] for q in qs}, {"linkedin", "x", "facebook"})
        keys = [(q["plain"].lower(), tuple(q["domains"])) for q in qs]
        self.assertEqual(len(set(keys)), len(keys))
        joined = " ".join(q["query"] for q in qs)
        for s in ["site:linkedin.com/posts", "site:x.com", "site:facebook.com", '"on LinkedIn"', 'on X "',
                  '"looking for a website developer"', '"web development required"', "chahiye", '-"we are hiring"',
                  "-inurl:groups"]:
            self.assertIn(s, joined)
        for bad in ['"DM me"', '"dm"', '"suggest"', "inurl:groups OR", '"budget"']:
            self.assertNotIn(bad, joined)
        self.assertTrue(all("after:2026-11-08" in q["query"] for q in qs))
        self.assertTrue(all(q["platform"] == "x" for q in qs if q["form"] == "hinglish_x"))
        forms = [q["form"] for q in qs]
        self.assertEqual(forms[0], "title")
        self.assertLess(max(i for i, f in enumerate(forms) if f == "title"),
                        min(i for i, f in enumerate(forms) if f == "first_person"))
        self.assertLess(max(i for i, f in enumerate(forms) if f == "first_person"),
                        min(i for i, f in enumerate(forms) if f == "operator"))

    def test_default_max_fits_search_budget(self):
        qs = bil.build_queries("web development", also=["website developer", "web developer"], today="2026-12-08")
        self.assertEqual(len(qs), 40)
        self.assertEqual([q["rank"] for q in qs], list(range(1, 41)))
        self.assertEqual({q["form"] for q in qs}, {"title", "first_person", "hinglish_x", "operator"})

    def test_role_vs_activity_wording(self):
        plains = " ".join(q["plain"] for q in bil.build_queries("web developer", today="2026-12-08", max_queries=0))
        self.assertIn('"looking for a web developer"', plains)
        plains = " ".join(q["plain"] for q in bil.build_queries("web development", today="2026-12-08",
                                                                 max_queries=0))
        self.assertNotIn("looking for a web development", plains)

    def test_date_from_url(self):
        u = ("https://www.linkedin.com/posts/someone_looking-for-a-website-developer-"
             "activity-7376909771846672384-BTBC")
        self.assertEqual(bil.date_from_url(u)[:4], "2025")
        self.assertEqual(bil.date_from_url("https://x.com/a/status/1600000000000000000"), "2022-12-06")
        self.assertEqual(bil.date_from_url("https://example.com/post/1"), "")
        self.assertEqual(bil.extract_lead({"post_url": u, "text": "need site"})["post_date_source"], "url id")

    def test_no_location(self):
        qs = bil.build_queries("app development", "anywhere", 7, today="2026-12-08", max_queries=0)
        self.assertTrue(all('"anywhere"' not in q["query"] for q in qs))
        self.assertTrue(all("after:2026-12-01" in q["query"] for q in qs))

    def test_service_required(self):
        with self.assertRaises(ValueError):
            bil.build_queries("  ")


LEADS = [
    {"name": "Ravi Kumar", "company": "Acme", "profile_url": "https://in.linkedin.com/in/ravi-k/", "score": 90,
     "intent": "buyer"},
    {"name": "Neha Shah", "company": "Shah Foods", "score": 80, "intent": "buyer",
     "profile_url": "https://x.com/neha"},
    {"name": "Full", "emails": ["a@b.com"], "phones": ["+919876543210"], "score": 95, "intent": "buyer"},
    {"name": "Solo", "score": 70, "intent": "buyer"},
    {"name": "Amit Verma", "company": "Verma Co", "score": 60, "intent": "buyer"},
    {"name": "Sell Er", "company": "Agency", "profile_url": "https://www.linkedin.com/in/seller/", "score": 99,
     "intent": "seller"},
    {"name": "Low Buyer", "company": "Low Co", "score": 45, "intent": "buyer"},
    {"name": "Mail Only", "company": "M Co", "emails": ["m@m.co"], "score": 75, "intent": "buyer"},
    {"name": "Old Post", "company": "O Co", "score": 85, "intent": "buyer", "in_window": False},
    {"name": "Far Away", "company": "F Co", "score": 85, "intent": "buyer", "location_match": False},
    {"name": "Slug Guess", "profile_url": "https://linkedin.com/in/slug", "profile_url_source": "slug",
     "score": 88, "intent": "buyer"},
]


class EnrichDryRunTests(unittest.TestCase):
    def test_dry_run_makes_no_call_and_hides_key(self):
        out, err = io.StringIO(), io.StringIO()
        boom = mock.Mock(side_effect=AssertionError("network call in dry run"))
        with mock.patch.dict(os.environ, {"APOLLO_API_KEY": "SECRET-SENTINEL-123"}), \
                mock.patch.object(urllib.request, "urlopen", boom):
            result, plan = bil.run_enrich(LEADS, cap=2, dry_run=True, out=out, err=err, opener=boom)
        boom.assert_not_called()
        self.assertIsNone(result)
        text = out.getvalue() + err.getvalue()
        self.assertNotIn("SECRET-SENTINEL-123", text)
        self.assertEqual(plan["credits_planned"], 2)
        reqs = plan["requests"]
        self.assertEqual(reqs[0]["url"].split("?")[0], "https://api.apollo.io/api/v1/people/match")
        self.assertEqual(reqs[0]["headers"]["x-api-key"], "$APOLLO_API_KEY")
        self.assertEqual(reqs[0]["params"], {"linkedin_url": "https://linkedin.com/in/ravi-k",
                                             "reveal_personal_emails": False})
        self.assertIn("linkedin_url=https%3A%2F%2Flinkedin.com%2Fin%2Fravi-k", reqs[0]["url"])
        self.assertIn("reveal_personal_emails=false", reqs[0]["url"])
        self.assertEqual(reqs[1]["params"]["organization_name"], "Shah Foods")
        self.assertEqual(reqs[1]["params"]["first_name"], "Neha")
        reasons = {s["reason"] for s in plan["skipped"]}
        for r in ["post already has email and phone", "post already has email", "over the credit cap",
                  "no LinkedIn profile URL read from the page and no full name + company", "not a buyer",
                  "below min score", "outside the date window", "location does not match"]:
            self.assertIn(r, reasons)
        self.assertIn("up to 2 credit", plan["cost_line"])
        self.assertIn("never someone else's key", plan["cost_line"])

    def test_hard_cap(self):
        many = [{"name": "A B%d" % i, "company": "C", "score": 90, "intent": "buyer"} for i in range(80)]
        _, plan = bil.run_enrich(many, cap=100000, dry_run=True, out=io.StringIO(), err=io.StringIO(), env={})
        self.assertEqual(plan["cap"], bil.HARD_CAP)
        self.assertEqual(plan["credits_planned"], bil.HARD_CAP)
        self.assertIn("clamped", plan["cost_line"])

    def test_phone_needs_https_webhook_and_costs_nine(self):
        one = [LEADS[0]]
        _, plan = bil.run_enrich(one, cap=5, dry_run=True, want_phone=True, out=io.StringIO(), err=io.StringIO(),
                                 env={})
        self.assertEqual(plan["credits_planned"], 1)
        self.assertNotIn("reveal_phone_number", plan["requests"][0]["params"])
        self.assertIn("phone reveal off", plan["cost_line"])
        _, plan = bil.run_enrich(one, cap=5, dry_run=True, want_phone=True, out=io.StringIO(), err=io.StringIO(),
                                 env={"APOLLO_WEBHOOK_URL": "http://insecure.example/h"})
        self.assertEqual(plan["credits_planned"], 1)
        out = io.StringIO()
        _, plan = bil.run_enrich(one, cap=5, dry_run=True, want_phone=True, out=out, err=io.StringIO(),
                                 env={"APOLLO_WEBHOOK_URL": "https://hooks.example.com/x?token=SECRETTOKEN"})
        self.assertEqual(plan["credits_planned"], 9)
        self.assertIn("8 per mobile", plan["cost_line"])
        self.assertIn("hooks.example.com", plan["cost_line"])
        self.assertNotIn("SECRETTOKEN", out.getvalue())

    def test_cli_dry_run(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "leads.jsonl")
        bil.write_jsonl(LEADS, p)
        buf = io.StringIO()
        with mock.patch.object(urllib.request, "urlopen", side_effect=AssertionError("network")), \
                mock.patch.object(sys, "stdout", buf):
            rc = bil.main(["enrich", "--in", p, "--cap", "25", "--dry-run"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(buf.getvalue())["credits_planned"], 3)

    def test_real_mode_needs_matching_confirm(self):
        out, err = io.StringIO(), io.StringIO()
        boom = mock.Mock(side_effect=AssertionError("network"))
        result, info = bil.run_enrich(LEADS, cap=25, dry_run=False, confirm_credits=1, out=out, err=err,
                                      opener=boom, env={"APOLLO_API_KEY": "SECRET-SENTINEL-123",
                                                        bil.OWN_KEY_FLAG: "1"})
        boom.assert_not_called()
        self.assertIsNone(result)
        self.assertEqual(info["error"], "confirm")
        self.assertIn("--confirm-credits 3", err.getvalue())

    def test_real_mode_needs_own_key_flag(self):
        boom = mock.Mock(side_effect=AssertionError("network"))
        err = io.StringIO()
        result, info = bil.run_enrich(LEADS, cap=1, dry_run=False, confirm_credits=1, out=io.StringIO(), err=err,
                                      opener=boom, env={"APOLLO_API_KEY": "k"})
        boom.assert_not_called()
        self.assertIsNone(result)
        self.assertEqual(info["error"], "own key")
        self.assertIn(bil.OWN_KEY_FLAG, err.getvalue())

    def test_real_mode_with_fake_opener(self):
        class Resp(object):
            def __init__(self, body):
                self.body = body

            def read(self):
                return self.body

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        calls = []

        def fake(req, timeout=30):
            calls.append(req)
            return Resp(json.dumps({"person": {"email": "ravi@acme.com", "email_status": "verified",
                                               "title": "Founder",
                                               "organization": {"name": "Acme",
                                                                "primary_phone": {"number": "+91 22 1234 5678"}}}}
                                   ).encode())

        result, info = bil.run_enrich(LEADS, cap=1, dry_run=False, confirm_credits=1, out=io.StringIO(),
                                      err=io.StringIO(), opener=fake, pause=0,
                                      env={"APOLLO_API_KEY": "KEYVALUE", bil.OWN_KEY_FLAG: "1"})
        self.assertEqual(len(calls), 1)
        req = calls[0]
        self.assertEqual(req.get_method(), "POST")
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(req.full_url).query)
        self.assertEqual(q["linkedin_url"], ["https://linkedin.com/in/ravi-k"])
        self.assertNotIn("KEYVALUE", req.full_url)
        self.assertEqual(req.get_header("X-api-key"), "KEYVALUE")
        self.assertEqual(result[0]["apollo_email"], "ravi@acme.com")
        self.assertEqual(result[0]["apollo_org_phone"], "+91 22 1234 5678")
        self.assertEqual(info["credits_used_max"], 1)


class ExportTests(unittest.TestCase):
    def test_export(self):
        d = tempfile.mkdtemp()
        leads = [
            {"intent": "buyer", "score": 88, "platform": "linkedin", "name": "Ravi", "need": "website | 5 pages",
             "phones": ["+919876543210"], "post_url": "https://linkedin.com/posts/1", "fetch": "ok",
             "in_window": True},
            {"intent": "seller", "score": 90, "platform": "x", "name": "Freelancer", "fetch": "HTTP 402"},
            {"intent": "buyer", "score": 40, "platform": "x", "name": "Weak", "post_url": "https://x.com/w"},
            {"intent": "buyer", "score": 70, "platform": "facebook", "name": "=HYPERLINK(1)", "emails": ["a@b.in"]},
            {"intent": "buyer", "score": 90, "platform": "x", "name": "Old", "in_window": False},
            {"intent": "buyer", "score": 50, "platform": "linkedin", "name": "OldMaybe", "in_window": False,
             "post_url": "https://linkedin.com/posts/old"},
            {"intent": "buyer", "score": 90, "platform": "x", "name": "Nigeria", "location_match": False},
            {"intent": "buyer", "score": 55, "platform": "linkedin", "name": "Hint", "evidence": "profile_snippet",
             "profile_url": "https://linkedin.com/in/hint"},
            {"intent": "subcontract", "score": 60, "platform": "x", "name": "ForClient",
             "post_url": "https://x.com/sub"},
            {"intent": "buyer", "score": "high", "platform": "x", "name": "BadScore"},
        ]
        csvp, mdp = os.path.join(d, "o.csv"), os.path.join(d, "s.md")
        rows = bil.export(leads, csvp, mdp, min_score=60, today="2026-12-08")
        self.assertEqual([r["name"] for r in rows], ["Ravi", "=HYPERLINK(1)"])
        with open(csvp, encoding="utf-8") as f:
            body = f.read()
        self.assertIn("+919876543210", body)
        self.assertNotIn("'+919876543210", body)
        self.assertIn("'=HYPERLINK(1)", body)
        with open(mdp, encoding="utf-8") as f:
            md = f.read()
        self.assertIn("Leads exported (buyers, score >= 60, in window, location ok): 2", md)
        self.assertIn("linkedin: 3 read, 3 buyers", md)
        self.assertIn("opened 1", md)
        self.assertIn("blocked 1", md)
        self.assertIn("seller 1", md)
        self.assertIn("Check by hand", md)
        self.assertIn("https://x.com/w", md)
        self.assertIn("https://linkedin.com/in/hint", md)
        self.assertIn("https://x.com/sub", md)
        self.assertNotIn("posts/old", md)
        rows = bil.export(leads, csvp, mdp, include_all=True, today="2026-12-08")  # no crash on "high"
        self.assertEqual(len(rows), len(leads))

    def test_empty_export_still_counts_platforms(self):
        d = tempfile.mkdtemp()
        bil.export([{"intent": "seller", "platform": "x"}], os.path.join(d, "o.csv"), os.path.join(d, "s.md"))
        with open(os.path.join(d, "s.md"), encoding="utf-8") as f:
            md = f.read()
        self.assertIn("x: 1 read, 0 buyers", md)

    def test_csv_injection(self):
        self.assertEqual(bil._cell("\t=1")[0], "'")
        self.assertEqual(bil._cell("-2+3"), "'-2+3")
        self.assertEqual(bil._cell("=1"), "'=1")
        self.assertEqual(bil._cell("@SUM(A1)"), "'@SUM(A1)")
        self.assertEqual(bil._cell(["+919876543210", "+918123456789"]), "+919876543210; +918123456789")


if __name__ == "__main__":
    unittest.main(verbosity=1)
