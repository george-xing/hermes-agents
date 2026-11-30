import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("health", Path(__file__).parents[1] / "bin/hermes_health.py")
health = importlib.util.module_from_spec(spec)
spec.loader.exec_module(health)

NOW = datetime(2026, 9, 29, 12, tzinfo=timezone.utc)


def completed():
    return {"status": "completed", "started_at": "2026-09-29T11:50:00Z", "issuers": {
        name: {"status": "completed", "sign_out": "verified"} for name in ("chase", "amex")}}


class HealthTests(unittest.TestCase):
    def job(self, **kwargs):
        return {"id": "test", "last_status": "ok", "skills": ["credit-card-offers"],
                "last_run_at": "2026-09-29T12:00:00Z", **kwargs}

    def test_partial_cards_is_failure_even_when_scheduler_says_ok(self):
        journal = completed()
        journal.update(status="partial", failures=["loop incomplete"])
        result = health.assess(self.job(), journal=journal, now=NOW)
        self.assertIn("cards_partial", result["issues"])

    def test_completed_scheduler_and_banks_are_healthy(self):
        self.assertEqual(health.assess(self.job(), journal=completed(), now=NOW)["issues"], [])

    def test_bofa_is_required_when_declared_or_present(self):
        data = completed()
        data["required_issuers"] = ["chase", "amex", "bofa"]
        self.assertIn("bofa_incomplete", health.card_issues(data))
        data["issuers"]["bofa"] = {"status": "completed", "sign_out": "verified", "pending_offer": "example"}
        self.assertIn("bofa_uncertain_click", health.card_issues(data))
        data["issuers"]["bofa"].pop("pending_offer")
        self.assertEqual(health.card_issues(data), [])
        data.pop("required_issuers")
        data["issuers"]["bofa"]["sign_out"] = "unverified"
        self.assertIn("bofa_signout_unverified", health.card_issues(data))

    def test_missing_amazon_coverage_is_not_healthy(self):
        data = completed()
        data["issuers"]["chase"].update(required_cards=["existing", "amazon"], cards={"existing": {"status": "completed"}})
        self.assertIn("chase_card_coverage_incomplete", health.card_issues(data))

    def test_resolved_historical_failure_does_not_trigger_replay(self):
        data = completed()
        data["failures"] = [{"issuer": "chase", "reason": "sign-out not verified", "resolved": True}]
        self.assertEqual(health.card_issues(data), [])

    def test_active_run_does_not_replay_previous_failure(self):
        execution = {"status": "running", "claimed_at": "2026-09-29T11:59:00Z"}
        result = health.assess(self.job(last_status="error"), execution, now=NOW)
        self.assertTrue(result["running"])
        self.assertFalse(result["issues"])
        with self.assertRaisesRegex(ValueError, "already running"):
            health.retry_allowed(result, None, [], "a")

    def test_delivery_failure_does_not_replay_business_actions(self):
        entry = {"role": "cards", "issues": ["delivery_failed"]}
        with self.assertRaisesRegex(ValueError, "delivery"):
            health.retry_allowed(entry, completed(), [], "a")

    def test_missing_stale_and_incomplete_journals_are_detected(self):
        self.assertIn("missing_cards_journal", health.assess(self.job(), now=NOW)["issues"])
        stale = completed()
        stale["started_at"] = "2026-09-28T11:50:00Z"
        self.assertIn("cards_journal_stale", health.assess(self.job(), journal=stale, now=NOW)["issues"])
        broken = completed()
        broken["issuers"].pop("chase")
        self.assertIn("chase_incomplete", health.card_issues(broken))

    def test_latest_journal_uses_file_time_not_inconsistent_timestamp_spelling(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            old = directory / "20260928.json"
            old.write_text(json.dumps({"status": "old"}))
            fresh = directory / "2026-09-29.json"
            fresh.write_text(json.dumps({"status": "fresh"}))
            import os
            os.utime(old, (1, 1))
            self.assertEqual(health.latest_journal(directory)[1]["status"], "fresh")
            fresh.write_text("truncated")
            self.assertEqual(health.latest_journal(directory)[1]["status"], "invalid_journal")

    def test_deals_diagnostic_is_not_a_journal(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            journal = directory / "2026-11-14T08-00-40Z.json"
            journal.write_text(json.dumps(completed()))
            diagnostic = directory / "2026-11-14T08-00-40Z-deals-diag.json"
            diagnostic.write_text(json.dumps({"verdict": "ready"}))
            self.assertEqual(health.latest_journal(directory)[0], journal)

    def test_historical_cleanup_does_not_hide_newer_run(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            fresh = directory / "replacement.json"
            fresh.write_text(json.dumps(completed()))
            old = directory / "setup.json"
            old.write_text(json.dumps({"status": "failed", "started_at": "2026-09-29T11:49:00Z"}))
            import os
            os.utime(fresh, (1, 1))
            self.assertEqual(health.latest_journal(directory)[0], fresh)
            self.assertEqual(health.card_issues(health.latest_journal(directory)[1]), [])

    def test_retries_require_new_code_and_have_daily_cap(self):
        entry = {"role": "twitter", "issues": ["scheduler_failed"]}
        health.retry_allowed(entry, None, [], "a")
        with self.assertRaisesRegex(ValueError, "same code"):
            health.retry_allowed(entry, None, [{"fingerprint": "a"}], "a")
        with self.assertRaisesRegex(ValueError, "three"):
            health.retry_allowed(entry, None, [{"fingerprint": str(i)} for i in range(3)], "new")

    def test_challenges_and_uncertain_clicks_cannot_be_replayed(self):
        entry = {"role": "cards", "issues": ["cards_partial"]}
        for issuer in [{"status": "blocked_mfa"}, {"status": "rejected_login"}, {"pending_offer": "example"}]:
            with self.subTest(issuer=issuer), self.assertRaises(ValueError):
                health.retry_allowed(entry, {"issuers": {"chase": issuer}}, [], "a")

    def test_unknown_jobs_are_monitored_but_not_blindly_replayed(self):
        result = health.assess({"id": "new", "last_status": "error"}, now=NOW)
        self.assertIn("scheduler_failed", result["issues"])
        with self.assertRaisesRegex(ValueError, "Unknown"):
            health.retry_allowed(result, None, [], "a")

    def test_dependency_repair_changes_retry_fingerprint_without_source_edits(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(health, "REPO", Path(directory)), \
             patch.object(health, "HERMES", Path(directory)):
            with patch.object(health, "version", side_effect=health.PackageNotFoundError):
                missing = health.source_fingerprint("agentmail")
            with patch.object(health, "version", return_value="2.0.6"):
                repaired = health.source_fingerprint("agentmail")
                self.assertEqual(repaired, health.source_fingerprint("agentmail"))
            self.assertNotEqual(missing, repaired)

    def test_agentmail_fingerprint_tracks_repo_package_not_hermes_scripts(self):
        with tempfile.TemporaryDirectory() as repo, tempfile.TemporaryDirectory() as hermes, \
             patch.object(health, "REPO", Path(repo)), patch.object(health, "HERMES", Path(hermes)), \
             patch.object(health, "version", return_value="2.0.6"):
            (Path(repo) / "agentmail/bin").mkdir(parents=True)
            (Path(hermes) / "scripts").mkdir()
            before = health.source_fingerprint("agentmail")
            (Path(hermes) / "scripts/agentmail_reconcile.py").write_text("shim")
            self.assertEqual(before, health.source_fingerprint("agentmail"))
            (Path(repo) / "agentmail/bin/agentmail_reconcile.py").write_text("fixed")
            self.assertNotEqual(before, health.source_fingerprint("agentmail"))


class QuietKnownTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Path(self.tmp.name) / "alerted.json"

    def report(self, *issues):
        return {"jobs": [{"id": "cards", "issues": list(issues)}], "wakeAgent": bool(issues)}

    def test_same_issues_wake_once_then_stay_quiet_for_a_week(self):
        first = health.quiet_known(self.report("cards_partial", "amex_uncertain_click"), self.store, NOW)
        self.assertTrue(first["wakeAgent"])
        self.assertEqual(first["new_issues"], ["cards:amex_uncertain_click", "cards:cards_partial"])
        later = NOW + health.timedelta(days=1)
        second = health.quiet_known(self.report("cards_partial", "amex_uncertain_click"), self.store, later)
        self.assertFalse(second["wakeAgent"])
        self.assertEqual(len(second["quieted"]), 2)
        week = NOW + health.timedelta(days=7, minutes=1)
        self.assertTrue(health.quiet_known(self.report("cards_partial"), self.store, week)["wakeAgent"])

    def test_a_new_issue_wakes_and_a_cleared_one_alerts_again_when_it_returns(self):
        health.quiet_known(self.report("cards_partial"), self.store, NOW)
        day = health.timedelta(days=1)
        self.assertTrue(health.quiet_known(self.report("cards_partial", "bofa_incomplete"), self.store, NOW + day)["wakeAgent"])
        health.quiet_known(self.report(), self.store, NOW + 2 * day)
        self.assertTrue(health.quiet_known(self.report("cards_partial"), self.store, NOW + 3 * day)["wakeAgent"])

    def test_unreadable_store_fails_open(self):
        self.store.write_text("not json")
        self.assertTrue(health.quiet_known(self.report("cards_partial"), self.store, NOW)["wakeAgent"])

    def test_scheduler_issue_counts(self):
        report = {"jobs": [], "wakeAgent": True, "scheduler_issue": "ticker_stale"}
        self.assertTrue(health.quiet_known(report, self.store, NOW)["wakeAgent"])
        report = {"jobs": [], "wakeAgent": True, "scheduler_issue": "ticker_stale"}
        self.assertFalse(health.quiet_known(report, self.store, NOW)["wakeAgent"])


class HeldIssuerTests(unittest.TestCase):
    def test_known_bofa_hold_is_not_an_issue_but_the_first_night_is(self):
        data = completed()
        data["required_issuers"] = ["chase", "amex", "bofa"]
        data["issuers"]["bofa"] = {"status": "held_mfa", "login_submissions": 0, "hold_known": True}
        self.assertEqual(health.card_issues(data), [])
        data["issuers"]["bofa"]["hold_known"] = False
        self.assertEqual(health.card_issues(data), ["bofa_held_for_verification"])


def night(day, **issuers):
    """A cards journal for 2026-11-<day> with the given issuer statuses (default completed)."""
    base = {name: {"status": "completed", "sign_out": "verified"} for name in ("chase", "amex", "bofa")}
    base.update(issuers)
    status = "completed" if all(v.get("status") == "completed" and not v.get("pending_offer")
                                for v in base.values()) else "partial"
    return {"status": status, "started_at": f"2026-11-{day:02d}T08:00:42Z",
            "required_issuers": ["chase", "amex", "bofa"], "issuers": base}


MFA = {"status": "blocked_mfa", "sign_out": "unverified"}
CLICK = {"status": "partial", "sign_out": "verified", "pending_offer": "Card::Embark - Dog DNA::Spend $114"}


class StreakTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def write(self, name, journal):
        (self.dir / name).write_text(json.dumps(journal))

    def test_counts_nights_back_until_the_issue_was_absent(self):
        self.write("a.json", night(26, bofa={"status": "partial", "sign_out": "verified"}))
        for day in (27, 28, 29):
            self.write(f"{day}.json", night(day, bofa=MFA))
        streaks = health.issue_streaks(self.dir)
        self.assertEqual(streaks["bofa=blocked_mfa"], {"nights": 3, "since": "2026-11-27"})
        self.assertEqual(streaks["bofa_incomplete"]["nights"], 4)  # the reason changed, the symptom didn't

    def test_newest_run_of_a_night_wins_and_a_missing_night_ends_the_streak(self):
        self.write("25.json", night(25, amex=CLICK))
        self.write("27.json", night(27, amex=CLICK))
        early = night(28)
        early["started_at"] = "2026-11-28T01:00:00Z"
        self.write("28-manual.json", early)
        self.write("28.json", night(28, amex=CLICK))
        self.assertEqual(health.issue_streaks(self.dir)["amex_uncertain_click"]["nights"], 2)

    def test_healthy_latest_run_has_no_streaks(self):
        self.write("28.json", night(28, bofa=MFA))
        self.write("29.json", night(29))
        self.assertEqual(health.issue_streaks(self.dir), {})


class PersistentAndRecordTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Path(self.tmp.name) / "alerted.json"

    def report(self, persistent=()):
        return {"jobs": [{"id": "cards", "issues": ["amex_uncertain_click"]}], "wakeAgent": True,
                "persistent": list(persistent)}

    def test_third_night_wakes_once_more_then_stays_quiet(self):
        day = health.timedelta(days=1)
        self.assertTrue(health.quiet_known(self.report(), self.store, NOW)["wakeAgent"])
        self.assertFalse(health.quiet_known(self.report(), self.store, NOW + day)["wakeAgent"])
        third = health.quiet_known(self.report(["cards:amex_uncertain_click"]), self.store, NOW + 2 * day)
        self.assertTrue(third["wakeAgent"])
        self.assertEqual(third["new_issues"], ["cards:amex_uncertain_click@persistent"])
        self.assertFalse(health.quiet_known(self.report(["cards:amex_uncertain_click"]), self.store, NOW + 3 * day)["wakeAgent"])

    def test_manual_check_does_not_mark_issues_reported(self):
        health.quiet_known(self.report(), self.store, NOW, record=False)
        self.assertFalse(self.store.exists())
        self.assertTrue(health.quiet_known(self.report(), self.store, NOW)["wakeAgent"])


class BriefTests(unittest.TestCase):
    WHEN = datetime(2026, 11, 29, 14, tzinfo=timezone.utc)

    def report(self, cards_issues, **extra):
        return {"jobs": [
            {"id": "a", "role": "agentmail", "issues": []},
            {"id": "t", "role": "twitter", "issues": []},
            {"id": "c", "role": "cards", "issues": cards_issues}], **extra}

    def test_groups_by_who_has_to_act_with_streaks(self):
        journal = night(29, bofa=MFA, amex=CLICK)
        journal["failures"] = [{"issuer": "amex", "reason": "offers not finished before sign-out"},
                               {"issuer": "bofa", "reason": "mfa", "status": "blocked_mfa"}]
        issues = health.card_issues(journal)
        streaks = {"bofa=blocked_mfa": {"nights": 12, "since": "2026-11-18"}}
        text = health.render_brief(self.report(issues, streaks=streaks), journal, now=self.WHEN)
        self.assertTrue(text.startswith("🔧 **Hermes maintenance, Sun Nov 29**: 1 needs you, 1 still failing"))
        needs, failing = text.split("**Needs you**")[1].split("**Still failing")
        self.assertIn("BofA stopped at identity verification (12 nights in a row, since Nov 18). Log in once", needs)
        self.assertIn("Amex: didn't finish, click on Embark not confirmed (first night).", failing)
        self.assertIn("Tonight's run checks whether it was added", failing)
        self.assertTrue(text.endswith("✅ Healthy: AgentMail, Twitter digest"))
        for jargon in ("journal", "replay", "reconcil", "CRON_FAILURE", "validation"):
            self.assertNotIn(jargon, text)

    def test_a_bank_maintenance_already_explained_is_one_line(self):
        journal = night(30, bofa={"status": "partial", "login_submissions": 1, "sign_out": "verified"})
        journal["failures"] = [{"issuer": "bofa", "reason": "offers not finished before sign-out"}]
        notes = {"still_failing": ["Bank of America review remains incomplete: 3 tiles weren't classified."]}
        text = health.render_brief(self.report(health.card_issues(journal)), journal, notes, now=self.WHEN)
        self.assertIn(": 1 still failing", text.splitlines()[0])
        self.assertNotIn("BofA:", text)

    def test_uses_the_longest_streak_and_the_review_note(self):
        journal = night(30, bofa={"status": "partial", "login_submissions": 1, "sign_out": "verified",
                                  "review_note": "3 tiles without detail links were not classified."})
        journal["failures"] = [{"issuer": "bofa", "reason": "offers not finished before sign-out"}]
        streaks = {"bofa=partial": {"nights": 1, "since": "2026-11-30"},
                   "bofa_incomplete": {"nights": 32, "since": "2026-10-30"}}
        text = health.render_brief(self.report(health.card_issues(journal), streaks=streaks), journal, now=self.WHEN)
        self.assertIn("BofA: review didn't finish: 3 tiles without detail links were not classified "
                      "(32 nights in a row, since Oct 30).", text)
        self.assertNotIn("offers not finished before sign-out", text)

    def test_agent_notes_fill_fixed_and_proposed(self):
        notes = {"fixed": ["AgentMail: reinstalled its SDK; the rerun passed."],
                 "proposed": ["Amex clicks marked unconfirmed while the counter lags: automation/state/proposed.diff"]}
        text = health.render_brief(self.report([]), None, notes, now=self.WHEN)
        self.assertIn("1 fixed, 1 fix to review", text.splitlines()[0])
        self.assertIn("**Fixed**\n• AgentMail: reinstalled its SDK", text)
        self.assertIn("**Fix proposed, not applied**\n• Amex clicks", text)
        self.assertNotIn("Needs you", text)

    def test_nothing_to_say_is_silent(self):
        self.assertEqual(health.render_brief(self.report([]), None, {}, now=self.WHEN), "[SILENT]")

    def test_other_jobs_show_the_error_and_run_count(self):
        report = self.report([])
        report["jobs"][0].update(issues=["scheduler_failed", "execution_failed"], failure_streak=2,
                                 error_tail=health.error_tail("Traceback...\nhttpx.ConnectError: [Errno 8] nodename"))
        text = health.render_brief(report, None, now=self.WHEN)
        self.assertIn("• AgentMail: last run failed (2 runs in a row). Error: httpx.ConnectError: [Errno 8] nodename", text)
        self.assertIn("✅ Healthy: Twitter digest", text)

    def test_known_bofa_hold_is_not_repeated(self):
        journal = night(29, bofa={"status": "held_mfa", "login_submissions": 0, "hold_known": True})
        journal["status"] = "completed"  # cards_journal counts a known hold as done for the night
        self.assertEqual(health.render_brief(self.report(health.card_issues(journal)), journal, now=self.WHEN), "[SILENT]")
        journal["issuers"]["bofa"]["hold_known"] = False
        text = health.render_brief(self.report(health.card_issues(journal)), journal, now=self.WHEN)
        self.assertIn("BofA sign-ins paused after repeated identity checks (first night). Log in once by hand", text)
