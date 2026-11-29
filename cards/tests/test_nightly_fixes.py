"""Fixes from the 2026-11-29 review: Amex reconciliation, BofA verification hold, quieter roundups."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).parents[1] / "bin"))
sys.path.insert(0, str(Path(__file__).parent))
import cards_browser as cb  # noqa: E402
import cards_journal  # noqa: E402
import cards_preflight  # noqa: E402
from test_cards_browser import BankTestCase, FakePage  # noqa: E402

LABEL = "Platinum Card® ••••03005"


def ago(**kw):
    return (datetime.now(timezone.utc) - timedelta(**kw)).isoformat()


class EarlierRuns(BankTestCase):
    def earlier(self, name, issuers, activations=()):
        path = self.path.parent / f"{name}.json"
        path.write_text(json.dumps({"started_at": ago(days=1), "status": "partial", "issuers": issuers,
                                    "activations": list(activations), "failures": []}))
        return path

    def bofa_blocked(self, name, when):
        return self.earlier(name, {"bofa": {"login_submissions": 1, "status": "blocked_mfa",
                                            "submission_recorded_at": when}})


class AmexReconcileTests(EarlierRuns):
    def test_reports_whether_last_runs_unconfirmed_clicks_stuck(self):
        gone, kept = f"{LABEL}::Shop A::10% back", f"{LABEL}::Shop B::$5 back"
        done = f"{LABEL}::Shop C::$1 back"
        self.earlier("2026-11-01T08-00-00Z", {"amex": {"login_submissions": 1, "attempted_offers": [gone, kept, done]}},
                     [{"issuer": "amex", "key": done}])
        page, bank = self.logged_in("amex")
        page.amex_tiles = [("Shop B\n$5 back", True)]
        bank.activate()
        amex = self.data()["issuers"]["amex"]
        self.assertEqual(amex["previous_uncertain"], [
            {"merchant": "Shop A", "deal": "10% back", "result": "no longer offered"},
            {"merchant": "Shop B", "deal": "$5 back", "result": "still offered"}])
        # Still offered means last night's click didn't take; this run may click it once.
        self.assertEqual(page.amex_clicks, [0])
        text = cb.render(cards_journal.Journal(self.path).read())
        self.assertIn("last run's unconfirmed Shop A is no longer offered, so it was most likely added", text)

    def test_reconciles_only_once_per_run(self):
        self.earlier("2026-11-01T08-00-00Z", {"amex": {"login_submissions": 1,
                                                       "attempted_offers": [f"{LABEL}::Shop A::10% back"]}})
        page, bank = self.logged_in("amex")
        bank.activate()
        page.amex_tiles = [("Shop A\n10% back", True)]
        self.bank(page).activate()
        self.assertEqual(self.data()["issuers"]["amex"]["previous_uncertain"][0]["result"], "no longer offered")

    def test_an_ad_hoc_run_that_skipped_amex_does_not_hide_the_last_real_run(self):
        self.earlier("2026-11-01T08-00-00Z", {"amex": {"login_submissions": 1,
                                                       "attempted_offers": [f"{LABEL}::Shop A::10% back"]}})
        self.earlier("2026-11-01T20-00-00Z", {"amex": {"login_submissions": 0, "status": "skipped_request"}})
        page, bank = self.logged_in("amex")
        bank.activate()
        self.assertEqual(self.data()["issuers"]["amex"]["previous_uncertain"][0]["merchant"], "Shop A")

    def test_diag_files_are_not_previous_runs(self):
        self.earlier("2026-11-01T08-00-00Z", {"amex": {"attempted_offers": [f"{LABEL}::Shop A::10% back"]}})
        (self.path.parent / "2026-11-01T09-00-00Z-deals-diag.json").write_text(json.dumps({"verdict": "x"}))
        self.assertEqual(cb.previous_journal(self.path)["issuers"]["amex"]["attempted_offers"][0],
                         f"{LABEL}::Shop A::10% back")


class BofaHoldTests(EarlierRuns):
    def test_two_blocked_nights_hold_the_sign_in_and_fail_once(self):
        self.bofa_blocked("2026-10-31T08-00-00Z", ago(days=2))
        self.bofa_blocked("2026-11-01T08-00-00Z", ago(days=1))
        page = FakePage("bofa")
        bank = self.bank(page)
        bank.attach()
        result = bank.prepare_login("user")
        self.assertEqual(result["status"], "held")
        self.assertEqual(page.submits, [])
        bofa = self.data()["issuers"]["bofa"]
        self.assertEqual((bofa["status"], bofa["hold_known"], bofa["login_submissions"]), ("held_mfa", False, 0))
        self.assertEqual(self.data()["failures"][-1]["reason"], "held_mfa")
        # A second call in the same run stays held without another failure.
        self.assertEqual(self.bank(page).prepare_login("user")["status"], "held")
        self.assertEqual(sum(f["reason"] == "held_mfa" for f in self.data()["failures"]), 1)

    def test_later_held_nights_do_not_fail_the_run(self):
        self.bofa_blocked("2026-10-30T08-00-00Z", ago(days=3))
        self.bofa_blocked("2026-10-31T08-00-00Z", ago(days=2))
        self.earlier("2026-11-01T08-00-00Z", {"bofa": {"login_submissions": 0, "status": "held_mfa"}})
        hold = cb.mfa_hold(self.path)
        self.assertTrue(hold["known"])
        self.journal.hold("bofa", hold)
        bofa = self.data()["issuers"]["bofa"]
        self.assertTrue(cards_journal.held_known(bofa))
        self.assertFalse(any(f["reason"] == "held_mfa" for f in self.data()["failures"]))
        self.assertIn("BofA still paused", cb.render(self.data()))

    def test_one_blocked_night_does_not_hold(self):
        self.earlier("2026-10-31T08-00-00Z", {"bofa": {"login_submissions": 1, "status": "partial"}})
        self.bofa_blocked("2026-11-01T08-00-00Z", ago(days=1))
        self.assertIsNone(cb.mfa_hold(self.path))

    def test_runs_that_skipped_bofa_are_passed_over(self):
        self.bofa_blocked("2026-10-30T08-00-00Z", ago(days=2))
        self.earlier("2026-10-31T08-00-00Z", {"bofa": {"login_submissions": 0, "status": "skipped_request"}})
        self.bofa_blocked("2026-11-01T08-00-00Z", ago(days=1))
        self.assertIsNotNone(cb.mfa_hold(self.path))

    def test_retries_after_seven_days(self):
        self.bofa_blocked("2026-10-31T08-00-00Z", ago(days=9))
        self.bofa_blocked("2026-11-01T08-00-00Z", ago(days=8))
        self.assertIsNone(cb.mfa_hold(self.path))

    def test_resume_file_newer_than_the_last_attempt_lifts_the_hold(self):
        self.bofa_blocked("2026-10-31T08-00-00Z", ago(days=2))
        self.bofa_blocked("2026-11-01T08-00-00Z", ago(days=1))
        self.assertIsNotNone(cb.mfa_hold(self.path))
        (self.path.parent / "bofa-resume").touch()
        self.assertIsNone(cb.mfa_hold(self.path))

    def test_first_held_night_tells_george_how_to_resume(self):
        self.bofa_blocked("2026-10-31T08-00-00Z", ago(days=2))
        self.bofa_blocked("2026-11-01T08-00-00Z", ago(days=1))
        self.journal.hold("bofa", cb.mfa_hold(self.path))
        text = cb.render(self.data())
        self.assertIn("BofA: paused, no sign-in tried (identity verification blocked the last 2 sign-ins)", text)
        self.assertIn("tick 'remember this device', then touch bofa-resume", text)
        self.assertNotIn("Issue: bofa held_mfa", text)


class RoundupNoiseTests(EarlierRuns):
    def test_same_bonus_reminder_is_shown_once(self):
        review = {"month": "2026-11", "status": "action_required", "note": "Monthly Spend and Get manual check"}
        self.earlier("2026-11-01T08-00-00Z", {"chase": {"login_submissions": 1, "bonus_review": review}})
        self.earlier("2026-11-01T20-00-00Z", {"chase": {"login_submissions": 0, "status": "skipped_request"}})
        self.journal.issuer("chase", bonus_review=review)
        self.assertNotIn("bonus review", cb.roundup(self.path))

    def test_new_bonus_status_is_shown(self):
        self.earlier("2026-11-01T08-00-00Z", {"chase": {"login_submissions": 1,
                                                        "bonus_review": {"month": "2026-10", "status": "checked"}}})
        self.journal.issuer("chase", bonus_review={"month": "2026-11", "status": "action_required"})
        self.assertIn("Chase bonus review 2026-11: action_required", cb.roundup(self.path))


class BlankTabTests(unittest.TestCase):
    def test_closes_only_blank_tabs_and_never_the_last_page(self):
        closed = []
        fetch = lambda url: closed.append(url.rsplit("/", 1)[1]) or "Target is closing"
        tabs = [{"id": "A", "url": "about:blank"}, {"id": "B", "url": "https://www.chase.com/"},
                {"id": "C", "url": "about:blank"}, {"id": "D", "url": "about:blank#x"}]
        self.assertEqual(cards_preflight.close_blank_tabs(tabs, fetch), ["A", "C"])
        self.assertEqual(closed, ["A", "C"])
        closed.clear()
        only_blank = [{"id": "A", "url": "about:blank"}, {"id": "C", "url": "about:blank"}]
        self.assertEqual(cards_preflight.close_blank_tabs(only_blank, fetch), ["C"])


if __name__ == "__main__":
    unittest.main()
