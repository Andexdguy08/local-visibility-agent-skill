"""Tests for lvp.py (stdlib unittest; no network, no spend).  Run: python3 scripts/test_lvp.py -v"""
import csv, json, math, os, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(__file__))
import lvp

CFG = json.load(open(os.path.join(lvp.VERTICALS, "medspa.json")))
OWNER = {"first": "Sarah", "last": "Lee", "title": "Owner"}


def results_with(rank, pid="P1", site="https://glowspa.com"):
    lr = [{"title": f"Rival {i}", "rating": 4.9, "reviews": 40 + i, "place_id": f"R{i}", "website": f"https://r{i}.com"} for i in range(1, 21)]
    if rank: lr[rank - 1] = {"title": "Glow Spa", "rating": 5, "reviews": 276, "place_id": pid, "website": site}
    return {"local_results": lr}


class Judge(unittest.TestCase):
    def test_qualifies_at_4_of_6(self):
        c = [{"rank": r} for r in (9, 2, None, 5, 3, 12)]
        self.assertEqual(lvp.judge(CFG, c), ("not_showing_up", 4))
        self.assertEqual(lvp.judge(CFG, [{"rank": r} for r in (1, 2, 3, 5, 9, 12)]), ("showing_up", 3))
        self.assertEqual(lvp.judge(CFG, [{"rank": 9}, {"error": "429"}])[0], "error")

    def test_points_are_radius_out(self):
        for _, deg in CFG["points"]:
            la, lo = lvp.offset(30.35, -97.72, deg, 2.4)
            d = math.hypot((la - 30.35) * 111.32, (lo + 97.72) * 111.32 * math.cos(math.radians(30.35)))
            self.assertAlmostEqual(d, 2.4, delta=0.05)

    def test_distance_phrase(self):
        self.assertEqual(lvp.distance_phrase(2.4), "a mile and a half")


class Contacts(unittest.TestCase):
    def test_order(self):
        for e in ("sarah@glow.com", "sarah.lee@glow.com", "slee@glow.com", "sarahlee.rn@gmail.com"):
            self.assertEqual(lvp.pick(["info@glow.com", e], {"owner": OWNER, "manager": None}, "glow.com")["tier"], "owner_personal", e)
        self.assertEqual(lvp.pick(["info@glow.com"], {"owner": OWNER, "manager": None}, "glow.com")["tier"], "owner_at_generic")
        self.assertEqual(lvp.pick(["hello@glow.com"], {"owner": None, "manager": OWNER}, "glow.com")["tier"], "manager")
        self.assertEqual(lvp.pick(["info@glow.com"], {"owner": None, "manager": None}, "glow.com")["tier"], "none")

    def test_live_mismatches(self):
        self.assertEqual(lvp.clean_emails(["jobs@x.com", "%20Info@www.Glow.com", "logo@2x.png", "first.last@company.com"]), ["info@glow.com"])
        ed = {"first": "Ed", "last": "", "title": "Owner"}
        self.assertEqual(lvp.pick(["aestheticamedspasd@gmail.com"], {"owner": ed, "manager": None}, "aesthetica.com")["tier"], "owner_at_generic")
        gab = {"first": "Gabriela", "last": "Carroll", "title": "Owner"}
        self.assertEqual(lvp.pick(["jimcarrollr1@gmail.com"], {"owner": gab, "manager": None}, "bellag.com")["tier"], "none")

    def test_cloudflare(self):
        enc = "2a" + "".join("%02x" % (ord(c) ^ 0x2a) for c in "info@glow.com")
        self.assertEqual(lvp.cf_decode(enc), "info@glow.com")

    def test_names_must_be_on_the_page(self):
        ask = lambda p: '{"owner": {"first": "Jessica", "last": "Wong", "title": "Owner"}, "manager": null}'
        self.assertIsNone(lvp.read_people("Glow", "Welcome. Book today.", "spa", ask=ask)[0]["owner"])
        self.assertEqual(lvp.read_people("Glow", "Founded by Jessica Wong, NP.", "spa", ask=ask)[0]["owner"]["first"], "Jessica")

    def test_heuristic_without_llm(self):
        os.environ.pop("ANTHROPIC_API_KEY", None)
        p, src = lvp.read_people("Glow", "Meet Our Team\nSarah Lee, Owner & Lead Injector\nTina Ray - Practice Manager", "spa")
        self.assertEqual((src, p["owner"]["first"], p["manager"]["first"]), ("heuristic", "Sarah", "Tina"))
        self.assertIsNone(lvp.read_people("Glow", "Book your Botox today. Call Us.", "spa")[0]["owner"])
        card = "Our Team\nDana Van Holt, FNP\nFounder/Co-Owner\nFNP-BC Board Certified\nChris Ortega, AEMT\nOffice Supervisor"   # layout seen on a real med spa site
        o = lvp.read_people("Example Med Spa", card, "spa")[0]["owner"]
        self.assertEqual((o["first"], o["last"]), ("Dana", "Van Holt"))


class Verify(unittest.TestCase):
    def test_identity_check_on_generic_inbox_is_risky_not_dead(self):
        r = {"output": {"status": "invalid"}, "raw": {"reasonCode": "invalid_identity_provider"}}     # response shape seen on a live verification
        self.assertEqual(lvp.verdict(r, "info@examplemedspa.com"), "risky")
        self.assertEqual(lvp.verdict(r, "dana@examplemedspa.com"), "invalid")
        self.assertEqual(lvp.verdict({"output": {"status": "catch_all"}}, "x@y.com"), "risky")
        self.assertEqual(lvp.verdict({"output": {"status": "ok"}}, "x@y.com"), "valid")


class Opener(unittest.TestCase):
    def c(self, kw, pt, rank, revs):
        return {"kw": kw, "point": pt, "rank": rank, "top": [{"title": n, "reviews": r} for n, r in zip(("Skin Lab\u00ae", "Glow | Botox", "Radiance - Austin"), revs)]}

    def test_sharpest_true_line(self):
        ch = [self.c("med spa", "north", 2, (500, 400, 300)), self.c("botox", "north", 9, (37, 80, 105)), self.c("med spa", "southeast", None, (900, 50, 40))]
        f = lvp.opener_facts(CFG, {"reviews": 276, "rating": 4.9}, {"checks": json.dumps(ch)})
        self.assertEqual(f["v_keyword"], "botox"); self.assertEqual(f["v_rivals"], "Skin Lab, Glow and Radiance")
        self.assertEqual(f["v_contrast"], "You have 276 reviews at 4.9 stars, more than any of them.")
        self.assertEqual(f["v_where"], "a mile and a half north of")

    def test_thousands_separator(self):
        f = lvp.opener_facts(CFG, {"reviews": 1228, "rating": 4.9}, {"checks": json.dumps([self.c("botox", "north", 9, (83, 60, 17))])})
        self.assertEqual(f["v_reviews"], "1,228")

    def test_never_claims_more_reviews_than_true(self):
        f = lvp.opener_facts(CFG, {"reviews": 97, "rating": 4.8}, {"checks": json.dumps([self.c("botox", "sw", 12, (900, 700, 20))])})
        self.assertEqual(f["v_contrast"], "Reviews aren't the problem: you're at 4.8 stars with 97.")


class Cap(unittest.TestCase):
    def test_429_stops_and_is_error_not_not_found(self):
        lvp.CAPPED.clear(); calls = []
        def refuse(endpoint, **k):
            calls.append(1); lvp.CAPPED.set(); raise lvp.ApiError("429: daily usage limit reached")
        orig = lvp.treg_call; lvp.treg_call = refuse
        try:
            r = lvp.rank_one(None, CFG, {"domain": "glow.com", "name": "Glow", "lat": None})
            self.assertEqual(r["status"], "error"); n = len(calls)
            self.assertEqual(lvp.rank_one(None, CFG, {"domain": "b.com", "name": "B", "lat": None})["status"], "error")
            self.assertEqual(len(calls), n)
        finally:
            lvp.treg_call = orig; lvp.CAPPED.clear()


class EndToEnd(unittest.TestCase):
    """source -> rank -> contacts -> verify -> emails -> maps -> report with fake treg + fake website."""
    def test_pipeline(self):
        d = tempfile.mkdtemp(); lvp.cmd_init(d, "medspa")
        glow = {"title": "Glow Med Spa | Botox", "website": "https://glowspa.com/", "rating": 5, "reviews": 276, "place_id": "P1",
                "type": ["Medical spa"], "address": "1 Main", "gps_coordinates": {"latitude": 30.35, "longitude": -97.72}}
        low = dict(glow, title="Low Spa", website="https://low.com", place_id="P2", rating=4.2)
        nosite = dict(glow, title="No Site", website=None, place_id="P3")
        seq = iter(["source"] + ["rank"] * 6)
        def fake(endpoint, query=None, body=None, con=None):
            if endpoint == lvp.VERIFY_ENDPOINT: return {"output": {"status": "valid"}}
            if "start" in (query or {}): return {"local_results": [glow, low, nosite]}
            return results_with(9 if query["q"] == "botox" else None)
        site = {"https://glowspa.com": ("https://glowspa.com/", '<a href="/about">About</a><a href="mailto:info@glowspa.com">x</a>'),
                "https://glowspa.com/about": ("https://glowspa.com/about", "<p>Sarah Lee, Owner and founder</p>")}
        orig_call, orig_get = lvp.treg_call, lvp.http_get
        lvp.treg_call = fake; lvp.http_get = lambda u, insecure=False: site[u.rstrip("/")]
        os.environ.pop("ANTHROPIC_API_KEY", None)
        try:
            self.assertEqual(lvp.cmd_source(d, ["Austin, Texas"], pages=1)["new"], 2)            # no-website place skipped
            r = lvp.cmd_rank(d, workers=1)
            self.assertEqual((r.get("not_showing_up"), r.get("below_floor")), (1, 1))
            self.assertEqual(lvp.cmd_contacts(d, workers=1), {"checked": 1, "owner_at_generic": 1})
            self.assertEqual(lvp.cmd_verify(d), {"valid": 1})
            e = lvp.cmd_emails(d, sender="Andy")
            self.assertEqual((e["leads"], e["lint_issues"]), (1, []))
            rows = list(csv.DictReader(open(os.path.join(d, "out", "emails.csv"))))
            self.assertEqual(len(rows), 4)
            self.assertTrue(rows[0]["body"].startswith("Sarah, ") and "Glow Med Spa" in rows[0]["body"] and "Not you." in rows[0]["body"])
            self.assertNotIn("{{", "".join(r["body"] + r["subject"] for r in rows))
            self.assertEqual(lvp.cmd_maps(d)["maps"], 1)
            self.assertIn(">check it</a>", open(os.path.join(d, "out", "maps", "glowspa.com.html")).read())
            self.assertEqual(lvp.cmd_report(d)["sendable"], 1)
            self.assertEqual(lvp.cmd_rank(d, workers=1)["checked"], 0)                         # resumable: nothing redone
        finally:
            lvp.treg_call, lvp.http_get = orig_call, orig_get


if __name__ == "__main__":
    unittest.main()
