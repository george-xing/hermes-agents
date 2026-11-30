"""cards_browser against a fake browser_exec harness: no browser, bank or secrets."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).parents[1] / "bin"))
import cards_browser as cb  # noqa: E402
import cards_journal  # noqa: E402
import cards_preflight  # noqa: E402


DEALS_HREF = "https://secure.bankofamerica.com/myaccounts/brain/redirect.go?target=offers&request_locale=en-us"
DEALS = "https://deals.merchant-rewards.com"


def starts(expr, template):
    return expr.startswith(template.split("%s")[0])


class FakePage:
    """Just enough of a bank tab to answer the helper's JS by template."""

    def __init__(self, issuer, tabs=None):
        self.issuer = issuer
        self.cfg = cb.BANKS[issuer]
        self.now = 0.0
        self.tabs = tabs if tabs is not None else [{"target_id": "T1", "url": self.cfg["destination"]}]
        self.attached = None
        self.activated = []
        self.origin = self.cfg["login_origin"]
        self.ready_after = 0          # READY polls before the fields count as fillable
        self.ready_on_reveal = False
        self.ready_calls = []
        self.username_ok = True
        self.password_ok = True
        self.after_submit = "offers_ready"
        self.submits = []
        self.journal_at_submit = None
        self.offers = False           # offers_ready answer before login
        self.summary_calls = 0
        # Amex
        self.amex_tiles = []          # [(text, verifies)]
        self.amex_counter = 0
        self.amex_clicks = []
        self.amex_last = None
        # Chase
        self.chase_cards = {}         # label -> [(id, text, verifies)]
        self.selected = None
        self.force_selected = None    # Hub shows this card regardless (mismatch)
        self.chase_clicks = []
        self.location = ""
        # Sign-out
        self.sign_out_control = True
        self.after_sign_out = {"origin": self.origin, "body": "Log in", "password_input": True}
        self.signed_out = False
        # Pop-ups: [{"title", "buttons", "closes_on"}]; clicking "closes_on" closes that dialog.
        self.dialogs = []
        self.dialog_clicks = []
        # BofA Deals: links on the account page, then one probe per poll after navigating (last repeats).
        self.deals_links = [DEALS_HREF]
        self.deals_probes = []
        self.deals_scrolls = []
        self.scroll_error = None
        self.goto_error = None
        self.scripts, self.removed_scripts, self.cdp_sessions = {}, [], []
        self.events = []              # What drain_events() hands back once after navigation.
        self.frame_state = {"origin": DEALS, "visibility": "hidden", "hidden": True, "loading": [],
                            "shim": {"mode": "stalled", "reason": "hidden", "observers": 3, "observed": 7,
                                     "fired": 7, "frames": 40}}
        self.event_chunks = None      # Or one list per drain_events() call after the shim is added.

    def harness(self, journal_path=None):
        self.journal_path = journal_path
        return {"js": self.js, "switch_tab": self.switch_tab, "current_tab": self.current_tab,
                "list_tabs": lambda: list(self.tabs), "goto_url": self.goto_url, "new_tab": self.new_tab,
                "cdp": self.cdp, "drain_events": self.drain_events}

    def drain_events(self):
        if self.event_chunks is not None:
            return self.event_chunks.pop(0) if self.scripts and self.event_chunks else []
        events, self.events = (self.events, []) if self.scripts else ([], self.events)
        return events

    def cdp(self, method, session_id=None, **params):
        self.cdp_sessions.append((method, session_id))
        if method == "Page.addScriptToEvaluateOnNewDocument":
            identifier = str(len(self.scripts) + 1)
            self.scripts[identifier] = params["source"]
            return {"identifier": identifier}
        if method == "Page.removeScriptToEvaluateOnNewDocument":
            self.removed_scripts.append(params["identifier"])
            return {}
        if method in ("Page.enable", "Network.enable", "Runtime.enable", "Log.enable"):
            return {}
        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "F1", "url": DEALS + "/?ff-upside=true&token=SECRET123",
                                            "securityOrigin": DEALS}}}
        if method == "Runtime.evaluate" and params.get("contextId") == 7:
            return {"result": {"value": self.frame_state}}
        raise AssertionError("unexpected cdp: " + method)

    def sleep(self, seconds):
        self.now += seconds

    def clock(self):
        return self.now

    def switch_tab(self, target, activate=False):
        self.attached = target
        self.activated.append(activate)
        return "S-" + str(target)

    def current_tab(self):
        return {"target_id": self.attached}

    def new_tab(self, url):
        self.tabs.append({"target_id": "NEW", "url": url})
        self.attached = "NEW"
        return "NEW"

    def goto_url(self, url):
        if self.goto_error and "redirect.go" in url:
            raise self.goto_error
        self.location = url

    def js(self, expr):
        cfg = self.cfg
        if expr == "location.origin":
            return self.origin
        if expr == cfg["offers_ready"]:
            return self.offers or bool(self.submits and self.after_submit in ("offers_ready", "signed_in"))
        if starts(expr, cb.READY_JS):
            reveal = expr.rstrip().endswith("true)")
            self.ready_calls.append(reveal)
            ready = (len(self.ready_calls) > self.ready_after) if not reveal else self.ready_on_reveal
            return {"ready": ready, "found": [True, True], "fields": [ready, ready], "revealed": int(reveal)}
        if starts(expr, cb.SET_USERNAME_JS):
            return True
        if starts(expr, cb.CHECK_FIELDS_JS):
            return {"username": self.username_ok, "password": self.password_ok}
        if starts(expr, cb.CLICK_JS):
            self.journal_at_submit = json.loads(Path(self.journal_path).read_text())
            self.submits.append(expr)
            return True
        if starts(expr, cb.LOGIN_PROBE_JS):
            outcome = self.after_submit
            return {"path": "/two-step-verification/verify" if outcome == "mfa" else "/x",
                    "ready": outcome in ("offers_ready", "signed_in"), "captcha": outcome == "captcha",
                    "body": {"rejected": "The User ID or Password is incorrect"}.get(outcome, "Loading")}
        if expr == cb.MFA_DETAILS_JS:
            return {"heading": "Choose a Method to Verify Your Identity", "path": "/two-step-verification/verify",
                    "options": ["Text Message", "Email"], "remember": True}
        if expr == cb.SUMMARY_JS:
            self.summary_calls += 1
            return {"origin": self.origin, "path": "/", "title": "Card 4111111111111111"}
        if starts(expr, cb.SIGN_OUT_CLICK_JS):
            self.signed_out = self.sign_out_control
            return self.sign_out_control
        if expr == cb.SIGN_OUT_PROBE_JS:
            return self.after_sign_out if self.signed_out else {"origin": self.origin, "body": "Offers", "password_input": False}
        if expr == cb.DEALS_LINKS_JS:
            return list(self.deals_links)
        if expr == cb.DEALS_FRAME_JS:
            return self.frame_state
        if starts(expr, cb.DEALS_SCROLL_JS):
            if self.scroll_error:
                raise self.scroll_error
            visits = json.loads(expr[expr.rindex('})(') + 3:-1])
            pending = self.deals_probes[0].get('loading', [])
            section = min(pending, key=lambda name: visits.get(name, 0)) if pending else None
            self.deals_scrolls.append(section)
            return section
        if expr == cb.DEALS_PROBE_JS:
            probe = self.deals_probes.pop(0) if len(self.deals_probes) > 1 else self.deals_probes[0]
            if isinstance(probe, Exception):
                raise probe
            return probe
        if expr == cb.INTERSTITIAL_PROBE_JS:
            return [{"marker": f"d{i}", "title": d["title"], "buttons": list(d["buttons"])}
                    for i, d in enumerate(self.dialogs) if not d.get("closed")]
        if starts(expr, cb.INTERSTITIAL_CLICK_JS):
            marker, index = json.loads("[" + expr[expr.rindex("})(") + 3:-1] + "]")
            dialog = self.dialogs[int(marker[1:])]
            self.dialog_clicks.append(dialog["buttons"][index])
            dialog["closed"] = dialog["buttons"][index] == dialog.get("closes_on")
            return True
        if starts(expr, cb.INTERSTITIAL_GONE_JS):
            return self.dialogs[int(json.loads(expr[expr.rindex("})(") + 3:-1])[1:])].get("closed", False)
        return self.amex_js(expr) if self.issuer == "amex" else self.chase_js(expr)

    def amex_js(self, expr):
        if "simple_switcher_display_label" in expr:
            return "Platinum Card® ••••03005"
        if starts(expr, cb.AMEX_NEXT_JS):
            skip = json.loads("[" + expr[expr.rindex("})(") + 3:-1] + "]")[1]
            for i, (text, _) in enumerate(self.amex_tiles):
                key = "Platinum Card® ••••03005::" + "::".join(cards_journal.parse_amex_offer(text).values())
                if key not in skip:
                    self.amex_last = i
                    return {"marker": f"m{i}", "text": text, "added": self.amex_counter}
            return None
        if starts(expr, cb.AMEX_MARK_JS):
            return True
        if starts(expr, cb.AMEX_CLICK_JS):
            i = self.amex_last
            self.amex_clicks.append(i)
            text, verifies = self.amex_tiles[i]
            if verifies:
                # "silent": Amex took it (the tile leaves the list) but the counter never moved.
                if verifies != "silent":
                    self.amex_counter += 1
                self.amex_tiles.pop(i)
                self.amex_last = None
            return True
        if starts(expr, cb.AMEX_VERIFY_JS):
            button = None if self.amex_last is None else {"text": "Add to Card", "aria": "", "disabled": False}
            return {"added": self.amex_counter, "button": button, "dialog": getattr(self, "amex_dialog", "")}
        if starts(expr, cb.AMEX_LIST_JS):
            return {"added": self.amex_counter, "loading": False, "tiles": [t for t, _ in self.amex_tiles]}
        raise AssertionError("unexpected js: " + expr[:80])

    def chase_js(self, expr):
        if expr == "location.href":
            return self.location
        if "select-credit-card-account" in expr and "innerText || ''" in expr and expr.startswith("document"):
            return self.selected or ""
        if expr.startswith("document.querySelector") and expr.endswith("?.click()"):
            return None
        if expr.startswith("[...document.querySelectorAll") and ".map(" in expr:
            return list(self.chase_cards)
        if expr.startswith("[...document.querySelectorAll") and ".find(" in expr:
            label = json.loads(expr[expr.rindex("=== ") + 4:expr.rindex(")?.click()")])
            self.selected = label
            self.location = "https://secure.chase.com/web/auth/dashboard#/dashboard/merchantOffers/offer-hub?accountId=1"
            return None
        if starts(expr, cb.CHASE_HUB_JS):
            skip = json.loads("[" + expr[expr.rindex("})(") + 3:-1] + "]")[3]
            shown = self.force_selected or self.selected
            tiles = [t for t in self.chase_cards.get(shown, []) if t[0] not in skip]
            return {"url": self.location, "selected": shown, "total": len(self.chase_cards.get(shown, [])) or 0,
                    "tile": {"id": tiles[0][0], "text": tiles[0][1]} if tiles else None}
        if expr.startswith("((id) => { const e = document.getElementById(id)"):
            offer_id = json.loads(expr[expr.rindex("})(") + 3:-1])
            self.chase_clicks.append(offer_id)
            tiles = self.chase_cards[self.selected]
            tile = next(t for t in tiles if t[0] == offer_id)
            if tile[2]:
                tiles.remove(tile)
                self.location = ("https://secure.chase.com/web/auth/dashboard#/dashboard/merchantOffers/"
                                 f"offer-activated/{offer_id}")
                self.chase_body = f"Added to card\nPay with {self.selected}"
            else:
                self.chase_body = "Loading"
            return True
        if expr == "({url: location.href, body: document.body?.innerText || ''})":
            return {"url": self.location, "body": getattr(self, "chase_body", "")}
        if starts(expr, cb.CHASE_TILE_DONE_JS):
            return False
        raise AssertionError("unexpected js: " + expr[:80])


class BankTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "hermes-runs/2026-11-02T08-00-00Z.json"
        self.journal = cards_journal.Journal(self.path)
        self.journal.prepare(required_issuers=("chase", "amex", "bofa"))

    def bank(self, page, **kw):
        return cb.Bank(page.issuer, self.path, harness=page.harness(self.path),
                       sleep=page.sleep, clock=page.clock, rand=lambda a, b: a, **kw)

    def logged_in(self, issuer):
        page = FakePage(issuer)
        bank = self.bank(page)
        self.assertEqual(bank.attach()["status"], "attached")
        self.assertEqual(bank.prepare_login("user")["status"], "ready_for_vault_fill")
        self.assertEqual(bank.submit_login("user", "T1")["status"], "offers_ready")
        return page, bank

    def data(self):
        return json.loads(self.path.read_text())


class LoginTests(BankTestCase):
    def test_submit_refuses_without_prepare(self):
        page = FakePage("amex")
        bank = self.bank(page)
        bank.attach()
        result = bank.submit_login("user", "T1")
        self.assertEqual(result["status"], "refused")
        self.assertEqual(page.submits, [])
        self.assertEqual(self.data()["issuers"]["amex"]["login_submissions"], 0)

    def test_submit_reserves_before_the_single_click_and_refuses_a_second_call(self):
        page, bank = self.logged_in("amex")
        self.assertEqual(len(page.submits), 1)
        self.assertEqual(page.journal_at_submit["issuers"]["amex"]["login_submissions"], 1)
        again = self.bank(page).submit_login("user", "T1")
        self.assertEqual(again["status"], "refused")
        self.assertEqual(len(page.submits), 1)

    def test_submit_refuses_mismatched_target_username_or_empty_password(self):
        for change in ("target", "username", "password"):
            with self.subTest(change=change):
                self.setUp()
                page = FakePage("chase")
                bank = self.bank(page)
                bank.attach()
                bank.prepare_login("user")
                page.username_ok = change != "username"
                page.password_ok = change != "password"
                result = bank.submit_login("user", "OTHER" if change == "target" else "T1")
                self.assertEqual(result["status"], "refused")
                self.assertEqual(page.submits, [])

    def test_submit_waits_for_login_spacing_before_reserving(self):
        self.journal.issuer("chase", status="completed", sign_out="verified")
        with self.journal.transaction() as data:
            data["issuers"]["chase"]["submission_recorded_at"] = cards_journal.now()
        page = FakePage("amex")
        bank = self.bank(page)
        bank.attach()
        bank.prepare_login("user")
        # The helper sleeps out the spacing first; the fake clock does not move real time, so the
        # journal still refuses, and nothing is reserved or clicked.
        self.assertEqual(bank.submit_login("user", "T1")["status"], "refused")
        self.assertGreaterEqual(page.now, 60)
        self.assertEqual(page.submits, [])
        self.assertEqual(self.data()["issuers"]["amex"]["login_submissions"], 0)

    def test_prepare_returns_vault_target_and_frame(self):
        page = FakePage("chase")
        bank = self.bank(page)
        bank.attach()
        result = bank.prepare_login("sentinel-identifier")
        self.assertEqual((result["target_id"], result["frame_selector"]), ("T1", "#logonbox"))
        self.assertEqual(page.location, cb.BANKS["chase"]["destination"])
        self.assertNotIn("sentinel-identifier", json.dumps(self.data()) + json.dumps(result))

    def test_fill_ready_activates_and_polls_without_reveal(self):
        page = FakePage("chase")
        page.ready_after = 2
        bank = self.bank(page)
        bank.attach()
        self.assertEqual(bank.prepare_login("user")["status"], "ready_for_vault_fill")
        self.assertIn(True, page.activated)
        self.assertEqual(page.ready_calls, [False, False, False])

    def test_fade_in_reveal_is_bofa_only(self):
        page = FakePage("bofa")
        page.ready_after, page.ready_on_reveal = 99, True
        bank = self.bank(page)
        bank.attach()
        self.assertEqual(bank.prepare_login("user")["status"], "ready_for_vault_fill")
        self.assertEqual(page.ready_calls, [False] * 16 + [True])
        page = FakePage("amex")
        page.ready_after, page.ready_on_reveal = 99, True
        bank = self.bank(page)
        bank.attach()
        self.assertEqual(bank.prepare_login("user")["status"], "blocked_fields_hidden")
        self.assertEqual(self.data()["issuers"]["amex"]["status"], "blocked_fields_hidden")

    def test_mfa_rejected_and_captcha_block_the_issuer(self):
        for outcome, status in (("mfa", "blocked_mfa"), ("rejected", "blocked_rejected"), ("captcha", "blocked_captcha")):
            with self.subTest(outcome=outcome):
                self.setUp()
                page = FakePage("amex")
                page.after_submit = outcome
                bank = self.bank(page)
                bank.attach()
                bank.prepare_login("user")
                self.assertEqual(bank.submit_login("user", "T1")["status"], outcome)
                self.assertEqual(self.data()["issuers"]["amex"]["status"], status)
                self.assertEqual(len(page.submits), 1)

    def test_mfa_details_are_recorded_for_the_roundup(self):
        page = FakePage("amex")
        page.after_submit = "mfa"
        bank = self.bank(page)
        bank.attach()
        bank.prepare_login("user")
        bank.submit_login("user", "T1")
        text = cb.roundup(self.path)
        self.assertIn("Amex needs a one-time verification; see thread.", text)
        self.assertIn("Text Message, Email", text)
        self.assertIn("Tick 'remember this device'", text)

    def test_unclear_login_after_45_seconds(self):
        page = FakePage("chase")
        page.after_submit = "loading"
        bank = self.bank(page)
        bank.attach()
        bank.prepare_login("user")
        result = bank.submit_login("user", "T1")
        self.assertEqual(result["status"], "needs_judgment")
        self.assertGreaterEqual(page.now, cb.LOGIN_POLL_SECONDS)
        self.assertEqual(len(page.submits), 1)

    def test_budget_gate_skips_before_navigation(self):
        page = FakePage("bofa")
        bank = self.bank(page, turn=cards_journal.MAX_TURNS - 5)
        bank.attach()
        self.assertEqual(bank.prepare_login("user")["status"], "skipped_budget")
        self.assertEqual(page.location, "")


class AttachTests(BankTestCase):
    def test_ambiguous_tabs_need_judgment_and_prefer_previous_journal_tab(self):
        tabs = [{"target_id": "A", "url": "https://secure.chase.com/x"},
                {"target_id": "B", "url": "https://www.chase.com/logout"},
                {"target_id": "Z", "url": "https://example.com/"}]
        page = FakePage("chase", tabs=tabs)
        self.assertEqual(self.bank(page).attach()["status"], "needs_judgment")
        old = cards_journal.Journal(self.path.parent / "2026-11-01T08-00-50Z.json")
        old.prepare()
        old.issuer("chase", tab_id="B")
        result = self.bank(page).attach()
        self.assertEqual((result["status"], result["target_id"]), ("attached", "B"))

    def test_absent_tab_is_created_once(self):
        page = FakePage("amex", tabs=[{"target_id": "Z", "url": "https://example.com/"}])
        self.assertTrue(self.bank(page).attach()["created"])
        self.assertFalse(self.bank(page).attach()["created"])

    def test_selector_override_is_recorded_and_flagged(self):
        page = FakePage("amex")
        bank = self.bank(page, overrides={"username": "#newUserId"})
        bank.attach()
        self.assertEqual(self.data()["issuers"]["amex"]["selector_overrides"][0]["value"], "#newUserId")
        self.assertIn("selector override username=#newUserId", cb.roundup(self.path))
        with self.assertRaises(ValueError):
            self.bank(page, overrides={"nonsense": "x"})

    def test_needs_judgment_summary_masks_digits(self):
        page = FakePage("amex")
        bank = self.bank(page)
        bank.attach()
        page.origin = "https://elsewhere.example"
        result = bank.prepare_login("user")
        self.assertEqual(result["status"], "needs_judgment")
        self.assertNotIn("4111111111111111", json.dumps(result))
        self.assertIn("…1111", result["page"]["title"])


class AmexActivationTests(BankTestCase):
    def test_verifies_each_click_and_records_counts(self):
        page, bank = self.logged_in("amex")
        page.amex_tiles = [("NEW\nShop A\n10% back", True), ("Shop B\n$5 back", True)]
        result = bank.activate()
        self.assertEqual((result["status"], result["activated"]), ("exhausted", 2))
        self.assertEqual(len(self.data()["activations"]), 2)
        self.assertTrue(self.data()["issuers"]["amex"]["offers_done"])

    def test_skips_one_unverified_click_and_keeps_going(self):
        page, bank = self.logged_in("amex")
        page.amex_dialog = "Something went wrong"
        page.amex_tiles = [("Shop A\n10% back", False), ("Shop B\n$5 back", True)]
        result = bank.activate()
        self.assertEqual((result["status"], result["activated"], result["uncertain"]), ("exhausted", 1, 1))
        self.assertEqual(page.amex_clicks, [0, 1])
        amex = self.data()["issuers"]["amex"]
        self.assertEqual(amex["uncertain_offers"], ["Platinum Card® ••••03005::Shop A::10% back"])
        self.assertNotIn("offers_done", amex)
        self.assertEqual(amex["unverified_clicks"][0]["dialog"], "Something went wrong")
        self.assertEqual(self.data()["activations"][0]["proof"], "counter")

    def test_stops_after_two_unverified_clicks_in_a_row(self):
        page, bank = self.logged_in("amex")
        page.amex_tiles = [("Shop A\n10% back", False), ("Shop B\n$5 back", False), ("Shop C\n$1 back", True)]
        result = bank.activate()
        self.assertEqual((result["status"], result["activated"]), ("unverified", 0))
        self.assertEqual(page.amex_clicks, [0, 1])
        self.assertTrue(self.data()["issuers"]["amex"]["pending_offer"])

    def test_offer_leaving_the_add_list_counts_when_the_counter_does_not_move(self):
        page, bank = self.logged_in("amex")
        page.amex_tiles = [("Shop A\n10% back", "silent"), ("Shop B\n$5 back", True)]
        result = bank.activate()
        self.assertEqual((result["status"], result["activated"]), ("exhausted", 2))
        self.assertEqual([a["proof"] for a in self.data()["activations"]], ["left add list", "counter"])
        self.assertTrue(self.data()["issuers"]["amex"]["offers_done"])

    def test_never_clicks_an_attempted_key(self):
        page, bank = self.logged_in("amex")
        self.journal.reserve_offer("amex", "Platinum Card® ••••03005::Shop A::10% back")
        page.amex_tiles = [("Shop A\n10% back", True), ("Shop B\n$5 back", True)]
        result = self.bank(page).activate()
        self.assertEqual(page.amex_clicks, [1])
        self.assertEqual((result["activated"], result["uncertain"]), (1, 1))
        amex = self.data()["issuers"]["amex"]
        self.assertNotIn("offers_done", amex)
        self.assertEqual(amex["uncertain_offers"], ["Platinum Card® ••••03005::Shop A::10% back"])

    def test_deadline_stops_the_loop(self):
        page, bank = self.logged_in("amex")
        page.amex_tiles = [(f"Shop {i}\n{i}% back", True) for i in range(200)]
        result = bank.activate()
        self.assertEqual(result["status"], "deadline")
        self.assertGreater(result["activated"], 10)
        self.assertLess(result["activated"], 200)
        self.assertLessEqual(page.now, cards_journal.LOOP_SECONDS + 30)

    def test_cap_stops_before_clicking(self):
        page, bank = self.logged_in("amex")
        with self.journal.transaction() as data:
            data["issuers"]["amex"]["attempted_offers"] = [f"old::{i}" for i in range(cb.MAX_CLICKS)]
        page.amex_tiles = [("Shop A\n10% back", True)]
        self.assertEqual(self.bank(page).activate()["status"], "cap")
        self.assertEqual(page.amex_clicks, [])

    def test_activate_refuses_before_a_verified_login(self):
        page = FakePage("amex")
        bank = self.bank(page)
        bank.attach()
        self.assertEqual(bank.activate()["status"], "refused")


class ChaseActivationTests(BankTestCase):
    EXISTING, AMAZON = "Sapphire Reserve (...8423)", "Prime Visa (...0768)"

    def chase(self):
        page, bank = self.logged_in("chase")
        page.selected = self.AMAZON  # Chase may remember the last card.
        page.chase_cards = {self.EXISTING: [("CDLX:1", "Shop A\n10% cash back", True)],
                            self.AMAZON: [("FIGG:2", "New\nShop B\n$5 cash back\n3d left", True),
                                          ("FIGG:3", "Shop C\n5% cash back", True)]}
        return page, bank

    def test_both_cards_are_covered_with_card_specific_keys(self):
        page, bank = self.chase()
        result = bank.activate()
        self.assertEqual((result["status"], result["activated"]), ("exhausted", 3))
        chase = self.data()["issuers"]["chase"]
        self.assertEqual({s: c["status"] for s, c in chase["cards"].items()},
                         {self.EXISTING: "completed", self.AMAZON: "completed"})
        self.assertEqual(chase["required_cards"], [self.EXISTING, self.AMAZON])
        self.assertIn(f"chase::{self.AMAZON}::FIGG:2", {a["key"] for a in self.data()["activations"]})
        self.assertTrue(chase["offers_done"])

    def test_card_mismatch_stops_before_clicking(self):
        page, bank = self.chase()
        page.force_selected = self.AMAZON
        result = bank.activate(card=self.EXISTING)
        self.assertEqual(result["status"], "card_mismatch")
        self.assertEqual(page.chase_clicks, [])
        existing = self.data()["issuers"]["chase"]["cards"][self.EXISTING]
        self.assertEqual((existing["status"], existing["scan"]), ("partial", "card_mismatch"))

    def test_unverified_chase_click_stops_and_is_never_repeated(self):
        page, bank = self.chase()
        page.chase_cards[self.EXISTING] = [("CDLX:1", "Shop A\n10% cash back", False),
                                           ("CDLX:4", "Shop D\n10% cash back", True)]
        self.assertEqual(bank.activate()["status"], "unverified")
        result = self.bank(page).activate(card=self.EXISTING)
        self.assertEqual((result["status"], result["activated"], result["uncertain"]), ("exhausted", 1, 1))
        self.assertEqual(page.chase_clicks, ["CDLX:1", "CDLX:4"])
        # The uncertain click keeps the card from counting as covered.
        self.assertEqual(self.data()["issuers"]["chase"]["cards"][self.EXISTING]["status"], "partial")

    def test_every_card_in_the_switcher_is_covered(self):
        page, bank = self.chase()
        freedom = "Freedom Unlimited (...1234)"
        page.chase_cards[freedom] = [("CDLX:9", "Shop F\n3% cash back", True)]
        result = bank.activate()
        self.assertEqual((result["status"], result["activated"]), ("exhausted", 4))
        chase = self.data()["issuers"]["chase"]
        self.assertEqual(chase["required_cards"], [self.EXISTING, self.AMAZON, freedom])
        self.assertEqual(chase["cards"][freedom]["activations"], 1)
        self.assertTrue(chase["offers_done"])
        text = cb.roundup(self.path)
        self.assertIn(f"{freedom} — 1 activated", text)

    def test_card_list_is_read_once_per_run(self):
        page, bank = self.chase()
        bank.activate()
        page.chase_cards["Ink Business (...5555)"] = [("CDLX:7", "Shop I\n2% cash back", True)]
        self.bank(page).activate()
        self.assertNotIn("Ink Business (...5555)", self.data()["issuers"]["chase"]["required_cards"])

    def test_a_card_that_cannot_be_selected_stops_before_clicking(self):
        page, bank = self.chase()
        page.force_selected = self.AMAZON
        page.selected = None
        result = bank.activate()
        self.assertEqual(result["status"], "card_mismatch")
        self.assertEqual(page.chase_clicks, [])


class SignOutTests(BankTestCase):
    def test_classifier(self):
        self.assertTrue(cb.signed_out({"origin": "https://www.chase.com",
                                       "body": "You have successfully signed out"}, "chase"))
        self.assertTrue(cb.signed_out({"origin": "https://www.americanexpress.com", "body": "Log In",
                                       "password_input": True}, "amex"))
        self.assertFalse(cb.signed_out({"origin": "https://www.americanexpress.com", "body": "Offers"}, "amex"))
        self.assertFalse(cb.signed_out({"origin": "https://example.com", "body": "Log In", "password_input": True}, "amex"))
        self.assertFalse(cb.signed_out({"origin": "https://secure.chase.com", "body": "Loading",
                                        "password_input": True}, "chase"))

    def test_bofa_offers_landing_page_counts_as_signed_out(self):
        landing = {"origin": "https://secure.bankofamerica.com", "path": "/secure-offers-saso/",
                   "title": "Thanks for choosing Bank of America. We look forward to serving you", "body": "Offers"}
        self.assertTrue(cb.signed_out(landing, "bofa"))
        self.assertFalse(cb.signed_out(dict(landing, path="/accounts-home/"), "bofa"))
        self.assertFalse(cb.signed_out(dict(landing, title="Special offers", body="Log Out"), "bofa"))
        self.assertFalse(cb.signed_out(landing, "chase"))
        page, bank = InterstitialTests.signed_in_bofa(self)
        page.after_sign_out = landing
        self.assertEqual(bank.sign_out()["status"], "verified")
        self.assertEqual(self.data()["issuers"]["bofa"]["sign_out_proof"], "BofA signed-out page")

    def test_sign_out_completes_only_after_offers(self):
        page, bank = self.logged_in("amex")
        page.amex_tiles = []
        bank.activate()
        self.assertEqual(bank.sign_out()["status"], "verified")
        amex = self.data()["issuers"]["amex"]
        self.assertEqual((amex["status"], amex["sign_out"]), ("completed", "verified"))

    def test_unverified_sign_out_is_partial(self):
        page, bank = self.logged_in("amex")
        page.after_sign_out = {"origin": page.origin, "body": "Offers", "password_input": False}
        self.assertEqual(bank.sign_out()["status"], "unverified")
        self.assertEqual(self.data()["issuers"]["amex"]["sign_out"], "unverified")

    def test_missing_control_needs_judgment(self):
        page, bank = self.logged_in("chase")
        page.sign_out_control = False
        self.assertEqual(bank.sign_out()["status"], "needs_judgment")


PROFILE_REVIEW = {"title": "Welcome to Online Banking — It’s time to review your customer profile information",
                  "buttons": ["Review your info", "Remind me later"], "closes_on": "Remind me later"}


class InterstitialTests(BankTestCase):
    def signed_in_bofa(self, *dialogs):
        page = FakePage("bofa")
        page.after_submit = "signed_in"
        bank = self.bank(page)
        bank.attach()
        bank.prepare_login("user")
        self.assertEqual(bank.submit_login("user", "T1")["status"], "signed_in")
        page.dialogs = [dict(d) for d in dialogs]
        return page, bank

    def test_profile_review_is_dismissed_with_remind_me_later_only(self):
        page, bank = self.signed_in_bofa(PROFILE_REVIEW)
        result = bank.clear_interstitial()
        self.assertEqual(result["status"], "dismissed")
        self.assertEqual(page.dialog_clicks, ["Remind me later"])
        bofa = self.data()["issuers"]["bofa"]
        self.assertEqual({k: bofa["interstitial"][k] for k in ("title", "action", "dismissed")},
                         {"title": PROFILE_REVIEW["title"], "action": "remind_later", "dismissed": True})
        self.assertEqual(bofa["interstitial_clicks"], 1)
        self.assertEqual(bofa["status"], "running")
        # Called again before the next navigation: nothing showing, nothing clicked.
        self.assertEqual(self.bank(page).clear_interstitial()["status"], "clear")
        self.assertEqual(page.dialog_clicks, ["Remind me later"])

    def test_nothing_showing_is_read_only(self):
        page, bank = self.signed_in_bofa()
        self.assertEqual(bank.clear_interstitial()["status"], "clear")
        self.assertEqual(page.dialog_clicks, [])
        self.assertNotIn("interstitial_clicks", self.data()["issuers"]["bofa"])

    def test_refused_before_a_login_in_this_run(self):
        page = FakePage("bofa")
        bank = self.bank(page)
        bank.attach()
        page.dialogs = [dict(PROFILE_REVIEW)]
        self.assertEqual(bank.clear_interstitial()["status"], "refused")
        self.assertEqual(page.dialog_clicks, [])

    def test_unknown_or_undismissable_pop_ups_block_without_a_click(self):
        cases = {"no dismiss control": dict(PROFILE_REVIEW, buttons=["Review your info"]),
                 "unknown pop-up": {"title": "Confirm your mailing address", "buttons": ["Remind me later"],
                                    "closes_on": "Remind me later"}}
        for reason, dialog in cases.items():
            with self.subTest(reason=reason):
                self.setUp()
                page, bank = self.signed_in_bofa(dialog)
                result = bank.clear_interstitial()
                self.assertEqual((result["status"], result["reason"]), ("interstitial_blocked", reason))
                self.assertEqual(page.dialog_clicks, [])
                data = self.data()
                self.assertEqual(data["issuers"]["bofa"]["status"], "partial")
                self.assertIn("interstitial_blocked", [f["reason"] for f in data["failures"]])

    def test_a_dismiss_that_does_not_close_is_clicked_once_then_blocks(self):
        page, bank = self.signed_in_bofa(dict(PROFILE_REVIEW, closes_on=None))
        result = bank.clear_interstitial()
        self.assertEqual(result["status"], "interstitial_blocked")
        self.assertEqual(page.dialog_clicks, ["Remind me later"])
        self.assertIn("still showing", result["reason"])

    def test_a_pop_up_that_keeps_returning_stops_at_the_click_cap(self):
        page, bank = self.signed_in_bofa(*[PROFILE_REVIEW] * (cb.MAX_INTERSTITIAL_CLICKS + 1))
        result = bank.clear_interstitial()
        self.assertEqual(result["status"], "interstitial_blocked")
        self.assertEqual(len(page.dialog_clicks), cb.MAX_INTERSTITIAL_CLICKS)

    def test_roundup_names_the_pop_up_instead_of_nothing_new(self):
        page, bank = self.signed_in_bofa(dict(PROFILE_REVIEW, buttons=["Review your info"]))
        bank.clear_interstitial()
        bank.sign_out()
        text = cb.roundup(self.path)
        self.assertIn("BofA: offers not reached (pop-up) [partial]", text)
        self.assertIn("BofA blocked by a pop-up: Welcome to Online Banking — It’s time to review your customer "
                      "profile information (buttons: Review your info; no dismiss control). Nothing on it was clicked.",
                      text)
        self.assertNotIn("BofA: 0 activated", text)
        self.assertNotIn("Issue: bofa interstitial_blocked", text)

    def test_roundup_reports_a_dismissed_pop_up(self):
        page, bank = self.signed_in_bofa(PROFILE_REVIEW)
        bank.clear_interstitial()
        self.assertIn('BofA: dismissed pop-up "Welcome to Online Banking — It’s time to review your customer '
                      'profile information" with "Remind me later".', cb.roundup(self.path))


class DealsTests(BankTestCase):
    signed_in_bofa = InterstitialTests.signed_in_bofa

    def loading(self, *names, tiles=0):
        return {"origin": DEALS, "tiles": tiles, "loading": list(names), "empty": False, "expired": False}

    def test_below_fold_sections_load_after_scrolling(self):
        page, bank = self.signed_in_bofa()
        page.deals_probes = [self.loading("Brands You'll Love", "Local Dining Deals", tiles=10)]
        original_js = page.js

        def js(expr):
            result = original_js(expr)
            if starts(expr, cb.DEALS_SCROLL_JS) and result:
                page.deals_probes[0]['loading'].remove(result)
                page.deals_probes[0]['tiles'] += 12
            return result

        page.js = js
        bank = self.bank(page)
        result = bank.open_deals()
        self.assertEqual((result['status'], result['tiles'], result['sections_loading']),
                         ('deals_ready', 34, []))
        self.assertEqual(page.deals_scrolls, ["Brands You'll Love", "Local Dining Deals"])
        self.assertEqual(self.data()['issuers']['bofa']['deals_scroll_visits'],
                         {"Brands You'll Love": 1, "Local Dining Deals": 1})
        self.assertFalse(self.data()['issuers']['bofa'].get('offers_done'))

    def test_upside_tiles_without_detail_links_are_listed(self):
        page, bank = self.signed_in_bofa()
        page.deals_probes = [dict(self.loading(tiles=112), upside=["Activate | BP | Gas | 13¢/gal Cash back"])]
        result = bank.open_deals()
        self.assertEqual((result['status'], result['upside_tiles']),
                         ('deals_ready', ["Activate | BP | Gas | 13¢/gal Cash back"]))
        self.assertEqual(self.data()['issuers']['bofa']['deals']['upside_tiles'],
                         ["Activate | BP | Gas | 13¢/gal Cash back"])

    def test_stuck_section_does_not_starve_later_sections_or_extend_deadline(self):
        page, bank = self.signed_in_bofa()
        page.deals_probes = [self.loading('Brands', 'Dining', 'Activated', tiles=10)]
        started = page.now
        result = bank.open_deals()
        self.assertEqual(page.deals_scrolls[:6], ['Brands', 'Dining', 'Activated'] * 2)
        self.assertEqual(result['sections_loading'], ['Brands', 'Dining', 'Activated'])
        self.assertEqual(page.now - started, cb.DEALS_SECONDS)
        self.assertFalse(self.data()['issuers']['bofa'].get('offers_done'))

    def test_scroll_context_error_keeps_partial_result_and_cleanup(self):
        page, bank = self.signed_in_bofa()
        page.deals_probes = [self.loading('Brands')]
        page.scroll_error = RuntimeError('context destroyed')
        self.assertEqual(bank.open_deals()['status'], 'deals_not_loaded')
        self.assertEqual(page.removed_scripts, ['1'])

    def test_scroll_is_not_attempted_for_wrong_origin_expired_or_ready_pages(self):
        for probe in ({'origin': 'https://secure.bankofamerica.com', 'loading': ['Brands']},
                      dict(self.loading('Brands'), expired=True), self.loading(tiles=2)):
            with self.subTest(probe=probe):
                self.setUp()
                page, bank = self.signed_in_bofa()
                page.deals_probes = [probe]
                bank.open_deals()
                self.assertEqual(page.deals_scrolls, [])

    def test_ready_page_is_verified_and_the_shim_is_removed_on_the_same_session(self):
        page, bank = self.signed_in_bofa(PROFILE_REVIEW)
        page.deals_probes = [RuntimeError("context destroyed"), {"origin": "https://secure.bankofamerica.com"},
                             self.loading("Featured Deals", "Daily Essentials"), self.loading(tiles=14)]
        result = bank.open_deals()
        self.assertEqual(result, {"status": "deals_ready", "reached": True, "tiles": 14, "sections_loading": [],
                                  "reason": ""})
        self.assertEqual(page.dialog_clicks, ["Remind me later"])  # Pop-up cleared before navigating.
        self.assertEqual(page.location, DEALS_HREF)
        self.assertEqual(list(page.scripts), ["1"])
        self.assertEqual(page.scripts["1"], cb.DEALS_SHIM_JS)
        self.assertEqual(page.removed_scripts, ["1"])
        self.assertEqual({s for _, s in page.cdp_sessions}, {"S-T1"})
        bofa = self.data()["issuers"]["bofa"]
        self.assertTrue(bofa["offers_page_verified"])
        self.assertTrue(bofa["deals_shim_removed"])

    def test_sections_that_never_load_are_recorded_and_reported(self):
        page, bank = self.signed_in_bofa()
        page.deals_probes = [self.loading("Featured Deals", "Brands You'll Love")]
        result = bank.open_deals()
        self.assertEqual((result["status"], result["reached"], result["sections_loading"]),
                         ("deals_not_loaded", False, ["Featured Deals", "Brands You'll Love"]))
        self.assertGreaterEqual(page.now, cb.DEALS_SECONDS)
        self.assertEqual(page.removed_scripts, ["1"])
        self.assertIn("deals_not_loaded", [f["reason"] for f in self.data()["failures"]])
        bank.sign_out()
        text = cb.roundup(self.path)
        self.assertIn("BofA: offers not reached (Deals page didn't load) [partial]", text)
        self.assertIn("BofA Deals sections still loading after 45 s: Featured Deals, Brands You'll Love.", text)
        self.assertNotIn("Issue: bofa deals_not_loaded", text)

    def test_tiles_with_a_few_sections_still_loading_count_as_reached(self):
        page, bank = self.signed_in_bofa()
        page.deals_probes = [self.loading("Local Dining Deals", tiles=9)]
        result = bank.open_deals()
        self.assertEqual((result["status"], result["reached"], result["tiles"], result["reason"]),
                         ("deals_ready", True, 9, "some sections still loading"))

    def test_explicit_empty_and_expired_pages(self):
        for probe, status in (({"origin": DEALS, "tiles": 0, "loading": [], "empty": True}, "deals_empty"),
                              ({"origin": DEALS, "tiles": 0, "loading": [], "expired": True}, "deals_not_loaded")):
            with self.subTest(status=status):
                self.setUp()
                page, bank = self.signed_in_bofa()
                page.deals_probes = [probe]
                self.assertEqual(bank.open_deals()["status"], status)
                self.assertEqual(page.removed_scripts, ["1"])

    def test_the_shim_is_removed_even_when_navigation_raises(self):
        page, bank = self.signed_in_bofa()
        page.goto_error = RuntimeError("daemon went away")
        with self.assertRaises(RuntimeError):
            bank.open_deals()
        self.assertEqual(page.removed_scripts, ["1"])
        self.assertTrue(self.data()["issuers"]["bofa"]["deals_shim_removed"])

    def test_only_bofas_offers_redirect_is_followed(self):
        page, bank = self.signed_in_bofa()
        page.deals_links = ["https://deals.merchant-rewards.com/", "https://secure.bankofamerica.com.evil.example/"
                            "myaccounts/brain/redirect.go?target=offers"]
        self.assertEqual(bank.open_deals()["status"], "needs_judgment")
        self.assertEqual((page.scripts, page.location), ({}, cb.BANKS["bofa"]["destination"]))

    def test_refused_without_a_signed_in_login_and_stopped_by_a_blocking_pop_up(self):
        page = FakePage("bofa")
        bank = self.bank(page)
        bank.attach()
        self.assertEqual(bank.open_deals()["status"], "refused")
        page, bank = self.signed_in_bofa(dict(PROFILE_REVIEW, buttons=["Review your info"]))
        self.assertEqual(bank.open_deals()["status"], "interstitial_blocked")
        self.assertEqual(page.scripts, {})

    def test_page_domain_is_enabled_before_the_shim_is_added(self):
        page, bank = self.signed_in_bofa()
        page.deals_probes = [self.loading(tiles=3)]
        bank.open_deals()
        methods = [m for m, _ in page.cdp_sessions]
        self.assertLess(methods.index("Page.enable"), methods.index("Page.addScriptToEvaluateOnNewDocument"))

    def test_not_loaded_writes_redacted_diagnostics_next_to_the_journal(self):
        page, bank = self.signed_in_bofa()
        page.deals_probes = [self.loading("Featured Deals")]
        page.frame_state = {"origin": DEALS, "visibility": "hidden", "hidden": True, "shim": None,
                            "loading": [{"text": "Loading Featured Deals", "section": "section-featured"}]}
        page.events = [
            {"session_id": "S-T1", "method": "Runtime.executionContextCreated",
             "params": {"context": {"id": 7, "auxData": {"frameId": "F1", "isDefault": True}}}},
            {"session_id": "S-T1", "method": "Network.requestWillBeSent",
             "params": {"requestId": "r1", "type": "Fetch", "timestamp": 10.0,
                        "request": {"url": "https://deals.merchant-rewards.com/api/offers?card=4111111111111111&t=abc",
                                    "method": "GET"}}},
            {"session_id": "S-T1", "method": "Network.responseReceived",
             "params": {"requestId": "r1", "timestamp": 10.25, "response": {"status": 401}}},
            {"session_id": "S-T1", "method": "Runtime.exceptionThrown",
             "params": {"exceptionDetails": {"exception": {"description": "TypeError: x is undefined"}}}},
            {"session_id": "OTHER", "method": "Runtime.consoleAPICalled",
             "params": {"type": "error", "args": [{"value": "another tab"}]}}]
        self.assertEqual(bank.open_deals()["status"], "deals_not_loaded")
        diag_path = self.path.with_name(self.path.stem + "-deals-diag.json")
        report = json.loads(diag_path.read_text())
        self.assertEqual(report["offer_requests"],
                         [{"url": "https://deals.merchant-rewards.com/api/offers", "method": "GET", "type": "Fetch",
                           "status": 401, "ms": 250}])
        self.assertEqual(report["console"], [{"type": "exception", "text": "TypeError: x is undefined"}])
        self.assertEqual(report["frames"][0]["url"], DEALS + "/")
        self.assertEqual(report["frames"][0]["state"]["shim"], None)
        self.assertNotIn("SECRET123", diag_path.read_text())
        self.assertNotIn("4111111111111111", diag_path.read_text())
        summary = self.data()["issuers"]["bofa"]["deals_diag"]
        self.assertEqual(summary, {"file": diag_path.name, "summary": "loading: 1 frame(s); shim ran in 0; "
                                   "1 XHR/offer request(s) [401]; 1 console error(s)"})
        bank.sign_out()
        self.assertIn("BofA Deals diagnostics: loading: 1 frame(s); shim ran in 0;", cb.roundup(self.path))

    def test_ready_page_gets_a_short_diagnostics_summary(self):
        page, bank = self.signed_in_bofa()
        page.deals_probes = [self.loading(tiles=5)]
        page.events = [{"session_id": "S-T1", "method": "Runtime.executionContextCreated",
                        "params": {"context": {"id": 7, "auxData": {"frameId": "F1", "isDefault": True}}}}]
        self.assertEqual(bank.open_deals()["status"], "deals_ready")
        self.assertEqual(self.data()["issuers"]["bofa"]["deals_diag"]["summary"],
                         "ready: 1 frame(s); shim ran in 1 (stalled: hidden; observers 3, fired 7); "
                         "0 XHR/offer request(s) [none]; 0 console error(s)")

    def test_events_are_kept_from_every_poll_so_the_daemon_buffer_cannot_drop_them(self):
        page, bank = self.signed_in_bofa()
        page.deals_probes = [self.loading("Featured Deals")]
        start = {"session_id": "S-T1", "method": "Network.requestWillBeSent",
                 "params": {"requestId": "r1", "type": "Fetch", "timestamp": 1.0,
                            "request": {"url": DEALS + "/api/sections", "method": "GET"}}}
        noise = {"session_id": "S-T1", "method": "Network.dataReceived", "params": {"requestId": "r1"}}
        done = {"session_id": "S-T1", "method": "Network.responseReceived",
                "params": {"requestId": "r1", "timestamp": 1.5, "response": {"status": 200}}}
        page.event_chunks = [[start, noise], [noise] * 3, [done]]  # Each poll drains one chunk.
        bank.open_deals()
        report = json.loads(self.path.with_name(self.path.stem + "-deals-diag.json").read_text())
        self.assertEqual(report["offer_requests"], [{"url": DEALS + "/api/sections", "method": "GET", "type": "Fetch",
                                                     "status": 200, "ms": 500}])

    def test_a_failing_diagnostics_step_never_changes_the_outcome(self):
        page, bank = self.signed_in_bofa()
        page.deals_probes = [self.loading(tiles=2)]
        page.cdp = lambda method, session_id=None, **params: (_ for _ in ()).throw(RuntimeError("boom")) \
            if method == "Page.getFrameTree" else FakePage.cdp(page, method, session_id, **params)
        bank = self.bank(page)
        self.assertEqual(bank.open_deals()["status"], "deals_ready")
        self.assertEqual(self.data()["issuers"]["bofa"]["deals_diag"],
                         {"file": None, "summary": "diagnostics failed: RuntimeError"})
        self.assertEqual(page.removed_scripts, ["1"])

    def test_sign_out_returns_from_the_deals_site_first(self):
        page, bank = self.signed_in_bofa()
        page.origin = DEALS
        visited = []
        page.goto_url = lambda url: (visited.append(url), setattr(page, "origin", "https://secure.bankofamerica.com"))
        bank = self.bank(page)
        self.assertEqual(bank.sign_out()["status"], "verified")
        self.assertEqual(visited, [cb.BANKS["bofa"]["accounts_url"]])


class RoundupTests(BankTestCase):
    def test_bofa_review_blocker_and_already_active_are_reported_without_new_activations(self):
        self.journal.issuer('bofa', status='partial', offers_page_verified=True,
                            already_active=[{'offer_id': '123', 'merchant': 'Shop', 'deal': '4% back'}],
                            review_note='Offer 456: eligible card could not be verified in the detail terms.')
        text = cb.roundup(self.path)
        self.assertIn('BofA: 0 activated [partial]', text)
        self.assertIn('BofA: 1 offer(s) already active; no new activation.', text)
        self.assertIn('BofA review: Offer 456: eligible card could not be verified in the detail terms.', text)
        self.assertIn('Total: nothing new activated.', text)

    def test_grouped_details_distinguish_identical_offers_by_card(self):
        data = {"status": "partial", "started_at": "2026-11-08T08:00:00+00:00",
                "issuers": {"chase": {"status": "completed", "cards": {
                    "existing": {"card_id": "Sapphire (...1111)", "status": "completed"},
                    "amazon": {"card_id": "Prime (...2222)", "status": "completed"}}},
                    "amex": {"status": "partial", "card_id": "Platinum (...3333)",
                             "attempted_offers": ["uncertain"]},
                    "bofa": {"status": "blocked_mfa"}},
                "activations": [
                    {"issuer": "chase", "key": "a", "card_id": "Sapphire (...1111)", "merchant": "Shop", "deal": "10% back"},
                    {"issuer": "chase", "key": "b", "card_id": "Prime (...2222)", "merchant": "Shop", "deal": "10% back"},
                    {"issuer": "amex", "key": "c", "card_id": "Platinum (...3333)", "merchant": "Other", "deal": "$5 back"}],
                "failures": []}
        text = cb.render(data)
        self.assertEqual(text.splitlines()[0], "[CRON_FAILURE]")
        self.assertIn("Sapphire (...1111) — 1 activated\n  • Shop — 10% back", text)
        self.assertIn("Prime (...2222) — 1 activated\n  • Shop — 10% back", text)
        self.assertIn("Amex Platinum (...3333): 1 activated [partial]\n  • Other — $5 back", text)
        self.assertIn("1 click(s) not confirmed", text)
        self.assertIn("blocked_mfa", text)
        self.assertNotIn("nothing new", text)
        self.assertIn("Total: 3 activated.", text)

    def test_signed_in_issuer_that_never_reached_offers_says_why(self):
        self.journal.issuer("bofa", tab_id="T1")
        self.journal.reserve_login("bofa")
        self.journal.issuer("bofa", login_result="signed_in")
        self.journal.fail("bofa", "Cash Back Deals sections remained loading after 40 seconds", status="partial")
        self.journal.issuer("bofa", sign_out="verified")
        self.journal.fail("bofa", "offers not finished before sign-out")
        text = cb.roundup(self.path)
        self.assertIn("BofA: offers not reached (Cash Back Deals sections remained loading after 40 seconds) [partial]",
                      text)
        self.assertNotIn("BofA: 0 activated", text)

    def test_by_card_layout_keeps_pop_up_and_deals_lines_with_their_issuer(self):
        data = {"status": "partial", "started_at": "2026-11-13T08:00:00+00:00",
                "issuers": {"chase": {"status": "completed", "cards": {
                    "existing": {"card_id": "Sapphire (...1111)", "status": "completed"},
                    "amazon": {"card_id": "Prime (...2222)", "status": "completed"}}},
                    "amex": {"status": "completed", "card_id": "Platinum (...3333)"},
                    "bofa": {"status": "partial", "login_submissions": 1, "sign_out": "verified",
                             "interstitials": [{"title": "It’s time to review your customer profile information",
                                                "label": "Remind me later", "action": "remind_later", "dismissed": True}],
                             "deals": {"tiles": 0, "sections_loading": ["Featured Deals", "Daily Essentials"],
                                       "reason": "sections still loading"}}},
                "activations": [
                    {"issuer": "chase", "key": "a", "card_id": "Sapphire (...1111)", "merchant": "Shop", "deal": "10% back"},
                    {"issuer": "chase", "key": "b", "card_id": "Prime (...2222)", "merchant": "Shop", "deal": "10% back"}],
                "failures": [{"issuer": "bofa", "reason": "deals_not_loaded", "status": "partial"}]}
        text = cb.render(data)
        self.assertIn("Chase: 2 activated\n  Sapphire (...1111) — 1 activated\n  • Shop — 10% back\n"
                      "  Prime (...2222) — 1 activated\n  • Shop — 10% back", text)
        self.assertIn("BofA: offers not reached (Deals page didn't load) [partial]\n"
                      "BofA Deals sections still loading after 45 s: Featured Deals, Daily Essentials.\n"
                      'BofA: dismissed pop-up "It’s time to review your customer profile information" with '
                      '"Remind me later".', text)
        self.assertNotIn("Issue: bofa", text)
        self.assertIn("Total: 2 activated.", text)

    def test_partial_run_starts_with_cron_failure_and_stays_under_limit(self):
        for i in range(400):
            key = f"chase::Prime Visa (...0768)::FIGG:{i}"
            self.journal.issuer("chase")
            self.journal.reserve_offer("chase", key)
            self.journal.record("chase", key, merchant=f"Merchant number {i} with a long name",
                                deal="10% cash back", card_id="Prime Visa (...0768)")
        self.journal.skip("bofa", "turn budget")
        text = cb.roundup(self.path)
        self.assertEqual(text.splitlines()[0], "[CRON_FAILURE]")
        self.assertLess(cb.utf16_len(text), cb.LIMIT)
        self.assertRegex(text, r"and \d+ more activated offers")
        self.assertIn("Total: 400 activated.", text)
        self.assertIn("BofA was skipped: not enough turns left; no login was submitted.", text)
        self.assertEqual(self.data()["status"], "partial")

    def test_completed_run_has_no_failure_marker(self):
        for name in ("chase", "amex", "bofa"):
            self.journal.issuer(name, status="completed", sign_out="verified")
        text = cb.roundup(self.path)
        self.assertFalse(text.startswith("[CRON_FAILURE]"))
        self.assertIn("nothing new", text)

    def test_calls_are_logged_with_turns(self):
        page = FakePage("amex")
        self.bank(page, turn=3).attach()
        data = self.data()
        self.assertEqual((data["calls"][-1]["method"], data["calls"][-1]["turn"], data["turns_used"]), ("attach", 3, 3))


class PreflightTests(unittest.TestCase):
    def test_closes_only_stale_running_journals_and_creates_todays(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp) / "hermes-runs"
            now = datetime(2026, 11, 2, 8, 0, tzinfo=timezone.utc)
            stale = cards_journal.Journal(runs / "2026-11-01T08-00-50Z.json")
            stale.prepare(required_issuers=("chase", "amex", "bofa"))
            stale.issuer("chase")
            stale.reserve_login("chase")
            raw = json.loads(stale.path.read_text())
            raw["updated_at"] = (now - timedelta(hours=24)).isoformat()
            stale.path.write_text(json.dumps(raw))
            live = cards_journal.Journal(runs / "2026-11-02T07-50-00Z.json")
            live.prepare()
            raw = json.loads(live.path.read_text())
            raw["updated_at"] = (now - timedelta(minutes=5)).isoformat()
            live.path.write_text(json.dumps(raw))
            (runs / "legacy.json").write_text(json.dumps({"status": "running"}))
            pages = {"/json/version": {"Browser": "Chrome/1"},
                     "/json/list": [{"id": "C1", "type": "page", "url": "https://secure.chase.com/web?accountId=123456789"},
                                    {"id": "X", "type": "service_worker", "url": "https://x"}]}
            out = cards_preflight.run(runs=runs, fetch=lambda url: json.dumps(pages[url[len(cards_preflight.CDP):]]),
                                      now=now)
            self.assertTrue(out["cdp"]["ok"])
            self.assertEqual([c["journal"] for c in out["closed_orphans"]], ["2026-11-01T08-00-50Z.json"])
            self.assertEqual(json.loads(stale.path.read_text())["issuers"]["chase"]["status"], "partial")
            self.assertEqual(json.loads(live.path.read_text())["status"], "running")
            self.assertEqual(out["orphan_errors"][0]["journal"], "legacy.json")
            self.assertEqual(out["tabs"], [{"target_id": "C1", "origin": "https://secure.chase.com", "issuer": "chase"}])
            new = json.loads(Path(out["journal"]).read_text())
            self.assertEqual((new["status"], sorted(new["issuers"])), ("running", ["amex", "bofa", "chase"]))

    def test_cdp_down_still_creates_journal(self):
        with tempfile.TemporaryDirectory() as tmp:
            def down(url):
                raise OSError("refused")
            out = cards_preflight.run(runs=Path(tmp), fetch=down)
            self.assertFalse(out["cdp"]["ok"])
            self.assertIn("cdp down", out["next"])


class JournalAdditionsTests(BankTestCase):
    def test_every_partial_issuer_gets_one_failure_entry(self):
        self.journal.issuer("chase", status="completed", sign_out="verified")
        self.assertEqual(self.journal.finish(), "partial")
        self.assertEqual(self.journal.finish(), "partial")
        failures = self.data()["failures"]
        self.assertEqual(sorted(f["issuer"] for f in failures), ["amex", "bofa"])
        for name in ("amex", "bofa"):
            self.journal.issuer(name, status="completed", sign_out="verified")
        self.assertEqual(self.journal.finish(), "completed")
        self.assertTrue(all(f["resolved"] for f in self.data()["failures"]))

    def test_card_merges_scopes(self):
        self.journal.card("chase", "existing", card_id="A (...1111)", status="completed")
        self.journal.card("chase", "amazon", status="running")
        self.journal.card("chase", "amazon", status="completed")
        cards = self.data()["issuers"]["chase"]["cards"]
        self.assertEqual(cards, {"existing": {"card_id": "A (...1111)", "status": "completed"},
                                 "amazon": {"status": "completed"}})

    def test_log_call_keeps_only_small_whitelisted_detail(self):
        self.journal.log_call("amex", "activate", "deadline", turn=9, stop="deadline", password="x")
        call = self.data()["calls"][-1]
        self.assertNotIn("password", call)
        self.assertEqual(call["stop"], "deadline")


if __name__ == "__main__":
    unittest.main()
