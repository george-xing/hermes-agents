#!/usr/bin/env python3
"""Check actual scheduled workflow outcomes; test and safely rerun repaired jobs."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
from importlib.metadata import PackageNotFoundError, version
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile

REPO = Path(__file__).resolve().parents[2]
HERMES = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes"))
STATE = REPO / "automation/state"
CARDS_STATE = Path.home() / ".claude/skills/credit-card-offers/state/hermes-runs"
MAINTENANCE_SKILL = "hermes-maintenance"


def timestamp(value):
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def role(job):
    if "credit-card-offers" in job.get("skills", []):
        return "cards"
    return {"twitter_digest_cron.sh": "twitter", "agentmail_reconcile.py": "agentmail"}.get(job.get("script"))


def latest_journal(directory=CARDS_STATE):
    candidates = journal_candidates(directory)
    if not candidates:
        return None, None
    return candidates[0][3], candidates[0][4]


def journal_candidates(directory=CARDS_STATE):
    """Run journals, newest first: (sort time, mtime, name, path, data)."""
    # BofA writes a separate diagnostic JSON alongside the actual run journal.
    files = [path for path in directory.glob("*.json")
             if not path.name.endswith("-deals-diag.json")]
    candidates = []
    for path in files:
        modified = path.stat().st_mtime
        try:
            data = json.loads(path.read_text())
            if not isinstance(data, dict):
                raise ValueError("journal must be an object")
            started = timestamp(data.get("started_at"))
        except (OSError, ValueError, TypeError, AttributeError):
            data, started = {"status": "invalid_journal"}, None
        # Cleanup can touch an older run after its replacement finishes.
        # Missing/corrupt timestamps fall back to mtime, failing closed.
        candidates.append((started.timestamp() if started else modified,
                           modified, str(path), path, data))
    return sorted(candidates, key=lambda item: item[:3], reverse=True)


def issuer_keys(journal):
    """Card issues plus 'issuer=status' for each unfinished issuer, so a streak can tell
    'BofA stuck at verification' apart from 'BofA stuck on a pop-up' the week before."""
    keys = set(card_issues(journal))
    for name, issuer in (journal or {}).get("issuers", {}).items():
        if isinstance(issuer, dict) and issuer.get("status") not in ("completed", None):
            keys.add(f"{name}={issuer['status']}")
    return keys


def issue_streaks(directory=CARDS_STATE, limit=60):
    """How many nights in a row each cards issue has shown up, counting back from the latest run.

    The maintenance agent used to look at each morning on its own and call the same failure a
    'safety stop' 17 days running (Amex unconfirmed clicks, 2026-11-12..29) without ever treating it
    as a defect. Only the newest run of each night counts, so a manual retry can't break a streak."""
    nights = {}
    for sort_time, _, _, _, data in journal_candidates(directory)[:limit]:
        nights.setdefault(datetime.fromtimestamp(sort_time, timezone.utc).date(), data)
    streaks, alive, previous = {}, None, None
    for night in sorted(nights, reverse=True):
        if previous and (previous - night).days > 1:
            break  # a night with no run at all ends every streak
        keys = issuer_keys(nights[night])
        alive = keys if alive is None else alive & keys
        if not alive:
            break
        for key in alive:
            streaks[key] = {"nights": streaks.get(key, {}).get("nights", 0) + 1, "since": night.isoformat()}
        previous = night
    return streaks


def card_issues(journal):
    if journal is None:
        return ["missing_cards_journal"]
    reasons = []
    if journal.get("status") != "completed":
        reasons.append("cards_" + str(journal.get("status", "missing_status")))
    if any(not isinstance(f, dict) or not f.get("resolved") for f in journal.get("failures", [])):
        reasons.append("cards_unresolved_failures")
    for name in sorted(set(journal.get("required_issuers", ("chase", "amex"))) | set(journal.get("issuers", {}))):
        issuer = journal.get("issuers", {}).get(name, {})
        if issuer.get("status") == "held_mfa" and not issuer.get("login_submissions"):
            # Deliberately not signed in after repeated identity verification; only the first
            # night (not hold_known) needs George, and the cards roundup already told him how.
            if not issuer.get("hold_known"):
                reasons.append(name + "_held_for_verification")
            continue
        if issuer.get("status") != "completed":
            reasons.append(name + "_incomplete")
        signout = issuer.get("sign_out")
        verified = signout == "verified" or (isinstance(signout, dict) and signout.get("verified_login_wall") is True)
        if not verified:
            reasons.append(name + "_signout_unverified")
        if issuer.get("pending_offer"):
            reasons.append(name + "_uncertain_click")
        if any(issuer.get("cards", {}).get(card, {}).get("status") != "completed"
               for card in issuer.get("required_cards", [])):
            reasons.append(name + "_card_coverage_incomplete")
    return reasons


def assess(job, execution=None, journal=None, now=None):
    now = now or datetime.now(timezone.utc)
    result = {"id": job["id"], "name": job.get("name"), "role": role(job), "issues": []}
    if execution and execution.get("status") in ("claimed", "running"):
        result["running"] = True
        if now - timestamp(execution["claimed_at"]) > timedelta(hours=1):
            result["issues"].append("execution_stuck")
        return result
    if job.get("last_status") not in (None, "ok", "success"):
        result["issues"].append("scheduler_failed")
    if execution and execution.get("status") in ("failed", "unknown"):
        result["issues"].append("execution_" + execution["status"])
    if job.get("last_delivery_error"):
        result["issues"].append("delivery_failed")
    due = timestamp(job.get("next_run_at"))
    if due and (now - due).total_seconds() > 3600:
        result["issues"].append("schedule_overdue")
    if role(job) == "cards" and job.get("last_run_at"):
        result["issues"].extend(card_issues(journal))
        started = timestamp((journal or {}).get("started_at"))
        if started and (timestamp(job["last_run_at"]) - started).total_seconds() > 3600:
            result["issues"].append("cards_journal_stale")
    return result


def snapshot():
    sys.path.insert(0, str(HERMES / "hermes-agent"))
    from cron.jobs import list_jobs
    from cron.executions import latest_executions
    jobs = [j for j in list_jobs() if j.get("enabled", True) and MAINTENANCE_SKILL not in j.get("skills", [])]
    executions = latest_executions([j["id"] for j in jobs])
    path, journal = latest_journal()
    results = [assess(j, executions.get(j["id"]), journal) for j in jobs]
    for job, result in zip(jobs, results):
        if result["issues"]:
            result["failure_streak"] = job.get("failure_streak") or 0
            result["error_tail"] = error_tail(job.get("last_error"))
    report = {"jobs": results, "wakeAgent": any(j["issues"] for j in results)}
    if path:
        report["cards_journal"] = str(path)
    cards = next((r for r in results if r["role"] == "cards" and r["issues"]), None)
    if cards:
        try:
            streaks = issue_streaks()
        except Exception:  # history is a nicety; never let it break the gate
            streaks = {}
        report["streaks"] = {k: v for k, v in streaks.items() if k in cards["issues"] or "=" in k}
        report["persistent"] = sorted(f"{cards['id']}:{issue}" for issue in cards["issues"]
                                      if issue not in GENERIC_ISSUES
                                      and streaks.get(issue, {}).get("nights", 0) >= PERSISTENT_NIGHTS)
    heartbeat = HERMES / "cron/ticker_last_success"
    try:
        age = datetime.now(timezone.utc).timestamp() - float(heartbeat.read_text())
        if age > 600:
            report.update(wakeAgent=True, scheduler_issue="ticker_stale")
    except (OSError, ValueError):
        report.update(wakeAgent=True, scheduler_issue="ticker_health_unknown")
    return report


def error_tail(error, width=110):
    """Last meaningful line of a job's error (a traceback ends with the exception), shortened."""
    lines = [line.strip() for line in str(error or "").splitlines() if line.strip()]
    if not lines:
        return ""
    tail = lines[-1]
    return tail if len(tail) <= width else tail[:width - 1].rstrip() + "…"


REALERT_AFTER = timedelta(days=7)
ALERTED = STATE / "alerted.json"
PERSISTENT_NIGHTS = 3
# Symptoms every failed cards night has; the specific issuer issues say what actually broke.
GENERIC_ISSUES = {"scheduler_failed", "execution_failed", "cards_partial", "cards_unresolved_failures"}


def quiet_known(report, store=ALERTED, now=None, record=True):
    """Wake maintenance only for an issue it hasn't reported in the last week.

    The 09:00 job used to wake every day for the same cards partial and send a second Telegram
    message saying what the 03:00 roundup already said (30 days in a row to 2026-11-29). Issues are
    remembered per job; one that clears and comes back alerts again. A broken checker still wakes.

    An issue that reaches PERSISTENT_NIGHTS in a row counts as new once more (`id:issue@persistent`),
    so maintenance gets one wake to treat it as a defect rather than a one-off. Only the scheduled
    run records (`record`): a manual `check` used to mark issues as reported that nobody was told about."""
    now = now or datetime.now(timezone.utc)
    current = {f"{job['id']}:{issue}" for job in report.get("jobs", []) for issue in job.get("issues", [])}
    current.update(key + "@persistent" for key in report.get("persistent", []))
    if report.get("scheduler_issue"):
        current.add("scheduler:" + report["scheduler_issue"])
    try:
        seen = json.loads(store.read_text())
        if not isinstance(seen, dict):
            seen = {}
    except (OSError, ValueError):
        seen = {}
    fresh = sorted(i for i in current if not (i in seen and now - timestamp(seen[i]) < REALERT_AFTER))
    if report.get("wakeAgent") and current and not fresh:
        report.update(wakeAgent=False, quieted=sorted(current))
    remembered = {i: t for i, t in seen.items() if i in current}
    if report.get("wakeAgent"):
        remembered.update({i: now.isoformat() for i in current})
        report["new_issues"] = fresh
    if record:
        atomic_json(store, remembered)
    return report


BANKS = {"chase": "Chase", "amex": "Amex", "bofa": "BofA"}
# How maintenance's own notes may name a bank; a note that does replaces the automatic line for it.
BANK_ALIASES = {"chase": ("chase",), "amex": ("amex", "american express"), "bofa": ("bofa", "bank of america")}
# Follow-on failures that only restate that a bank didn't finish (cards_browser.CONSEQUENTIAL_FAILURES).
CONSEQUENTIAL = {"offers not finished before sign-out", "sign-out not verified", "issuer incomplete"}
JOB_LABELS = {"cards": "Card offers", "twitter": "Twitter digest", "agentmail": "AgentMail"}
JOB_ISSUES = {
    "scheduler_failed": "last run failed", "execution_failed": "last run failed",
    "execution_unknown": "last run ended without a result", "execution_stuck": "has been running for over an hour",
    "delivery_failed": "ran, but its message wasn't delivered", "schedule_overdue": "is more than an hour overdue",
    "missing_cards_journal": "no record of last night's run", "cards_journal_stale": "last night's run left no record",
}
SCHEDULER_ISSUES = {"ticker_stale": "Hermes scheduler hasn't ticked for over 10 minutes",
                    "ticker_health_unknown": "can't tell whether the Hermes scheduler is ticking"}


def _streak_text(streak):
    if not streak or streak.get("nights", 1) <= 1:
        return "first night"
    since = datetime.fromisoformat(streak["since"]).strftime("%b %-d")
    return f"{streak['nights']} nights in a row, since {since}"


def _issuer_line(name, issuer, issues, journal, streaks):
    """(needs George?, one line) for an unfinished bank. Says what happened, how long, what's next."""
    bank, status = BANKS.get(name, name.title()), str(issuer.get("status") or "missing")
    action = None
    if status == "held_mfa":
        what = "sign-ins paused after repeated identity checks"
        action = ("Log in once by hand in the cards Chrome, tick 'remember this device', "
                  "then touch bofa-resume (steps in the 3 AM report).")
    elif "mfa" in status or "verification" in status:
        what = "stopped at identity verification"
        action = "Log in once by hand in the cards Chrome and pass the check."
    elif "reject" in status:
        what = "login rejected"
        action = "Check its saved login in the AI agents vault."
    elif "captcha" in status:
        what = "stopped at a CAPTCHA"
        action = "Log in once by hand in the cards Chrome."
    elif status == "missing":
        what = "didn't run"
    else:
        reasons = [f.get("reason") for f in journal.get("failures", [])
                   if isinstance(f, dict) and f.get("issuer") == name and not f.get("resolved")
                   and f.get("reason") and f.get("reason") != f.get("status") and f.get("reason") not in CONSEQUENTIAL]
        note = str(issuer.get("review_note") or "").strip()[:160].rstrip(" .")
        what = reasons[0] if reasons else ("finished" if status == "completed" else
                                           f"review didn't finish: {note}" if note else "didn't finish")
    details = [what] if status != "completed" or not issues else []
    if name + "_uncertain_click" in issues:
        offer = str(issuer.get("pending_offer", "")).split("::")
        title = offer[1].split(" - ")[0].strip() if len(offer) > 1 else "one offer"
        details.append(f"click on {title} not confirmed")
    if name + "_card_coverage_incomplete" in issues:
        details.append("not every card checked")
    if name + "_signout_unverified" in issues and action is None:
        details.append("sign-out not confirmed")
    # The longest matching streak: "partial" may be new tonight while the bank hasn't finished in weeks.
    candidates = [streaks.get(f"{name}={status}"), streaks.get(f"{name}_incomplete")] + [streaks.get(i) for i in issues]
    streak = max((c for c in candidates if c), key=lambda c: c.get("nights", 0), default=None)
    when = _streak_text(streak)
    if action:
        return True, f"{bank} {what} ({when}). {action}"
    nxt = " Tonight's run checks whether it was added." if name + "_uncertain_click" in issues else ""
    return False, f"{bank}: {', '.join(details)} ({when}).{nxt}"


def render_brief(report, journal=None, notes=None, now=None):
    """The Telegram message, laid out the same way every time: what needs George, what maintenance
    fixed or proposes, what is still broken but needs nobody, and what is healthy. Returns [SILENT]
    when there is nothing to say. The agent's own outcomes come in through `notes`."""
    now = (now or datetime.now(timezone.utc)).astimezone()
    notes = notes if isinstance(notes, dict) else {}
    journal = journal or {}
    streaks = report.get("streaks", {})
    needs = [str(x) for x in notes.get("needs_you", [])]
    fixed = [str(x) for x in notes.get("fixed", [])]
    proposed = [str(x) for x in notes.get("proposed", [])]
    failing = [str(x) for x in notes.get("still_failing", [])]
    healthy = []
    for job in report.get("jobs", []):
        label = JOB_LABELS.get(job.get("role"), job.get("name") or job["id"])
        issues = job.get("issues", [])
        if not issues:
            healthy.append(label)
            continue
        if job.get("role") == "cards":
            issuers = journal.get("issuers", {})
            # card_issues() already names every unfinished bank (and leaves out a known BofA hold).
            names = sorted({i.split("_", 1)[0] for i in issues if i.split("_", 1)[0] in BANKS})
            written = " ".join(needs + fixed + proposed + failing).lower()
            for name in names:
                if any(alias in written for alias in BANK_ALIASES[name]):
                    continue  # Maintenance already explained this bank in its own words: one problem, one line.
                mine = [i for i in issues if i.startswith(name + "_")]
                needs_george, line = _issuer_line(name, issuers.get(name, {}), mine, journal, streaks)
                (needs if needs_george else failing).append(line)
            other = [JOB_ISSUES[i] for i in issues if i in JOB_ISSUES and i not in ("scheduler_failed", "execution_failed")]
            if other or not names:
                failing.append(f"{label}: {', '.join(other) or 'last run failed'}.")
            continue
        what = list(dict.fromkeys(JOB_ISSUES.get(i, i.replace("_", " ")) for i in issues))
        runs = job.get("failure_streak") or 0
        when = f"{runs} runs in a row" if runs > 1 else "first time"
        tail = f" Error: {job['error_tail']}" if job.get("error_tail") else ""
        failing.append(f"{label}: {', '.join(what)} ({when}).{tail}")
    if report.get("scheduler_issue"):
        failing.append(SCHEDULER_ISSUES.get(report["scheduler_issue"], report["scheduler_issue"]) + ".")
    if report.get("checker_error"):
        failing.append(f"The health check itself crashed ({report['checker_error']}).")
    if not (needs or fixed or proposed or failing):
        return SILENT
    counts = [f"{len(needs)} need{'s' if len(needs) == 1 else ''} you" if needs else "",
              f"{len(fixed)} fixed" if fixed else "",
              f"{len(proposed)} fix{'es' if len(proposed) > 1 else ''} to review" if proposed else "",
              f"{len(failing)} still failing" if failing else ""]
    lines = [f"🔧 **Hermes maintenance, {now:%a %b %-d}**: " + ", ".join(c for c in counts if c)]
    for title, items in (("Needs you", needs), ("Fixed", fixed),
                         ("Fix proposed, not applied", proposed), ("Still failing, nothing for you to do", failing)):
        if items:
            lines += ["", f"**{title}**"] + [f"• {item}" for item in items]
    if healthy:
        lines += ["", "✅ Healthy: " + ", ".join(healthy)]
    return "\n".join(lines)


SILENT = "[SILENT]"


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def source_fingerprint(kind):
    digest = hashlib.sha256()
    roots = [REPO / "automation", REPO / kind]
    for root in roots:
        for path in sorted(root.rglob("*")):
            if path.is_file() and not {"state", "__pycache__", ".git"}.intersection(path.parts):
                if path.suffix in (".py", ".sh", ".md", ".txt"):
                    digest.update(str(path).encode())
                    digest.update(path.read_bytes())
    if kind == "twitter":
        client_pid = Path.home() / ".browser-use/twitter-production.pid"
        digest.update(client_pid.read_bytes() if client_pid.exists() else b"client-disconnected")
    if kind == "agentmail":
        try:
            digest.update(version("agentmail").encode())
        except PackageNotFoundError:
            digest.update(b"agentmail-missing")
    return digest.hexdigest()


def retry_allowed(entry, journal, history, fingerprint):
    if entry.get("running"):
        raise ValueError("Job already running; wait for its recorded result")
    if not entry.get("issues"):
        raise ValueError("Job is healthy; no replay needed")
    if entry.get("role") not in ("cards", "twitter", "agentmail"):
        raise ValueError("Unknown job side effects; diagnose and report before adding a retry adapter")
    if entry["issues"] == ["delivery_failed"]:
        raise ValueError("Repair delivery using its existing receipt/outbox; do not rerun business actions")
    if len(history) >= 3:
        raise ValueError("Daily limit of three repair attempts reached")
    if any(h["fingerprint"] == fingerprint for h in history):
        raise ValueError("The same code/runtime has already failed today; make and test a supported repair first")
    if entry["role"] == "cards":
        for issuer in (journal or {}).get("issuers", {}).values():
            status = str(issuer.get("status", "")).lower()
            if any(s in status for s in ("mfa", "captcha", "rejected", "rejection", "challenge", "verification_required")):
                raise ValueError("Bank authentication requires user action; no automatic resubmission")
            if issuer.get("pending_offer"):
                raise ValueError("Uncertain offer click: reconcile live state before another run")


def validate(kind):
    commands = [[sys.executable, "-m", "unittest", "discover", "-s", str(REPO / "automation/tests"), "-q"]]
    if kind in ("cards", "twitter"):
        commands.append([sys.executable, "-m", "unittest", "discover", "-s", str(REPO / kind / "tests"), "-q"])
    elif kind == "agentmail":
        commands.append([sys.executable, str(Path(__file__)), "dependency-check"])
    for command in commands:
        result = subprocess.run(command, capture_output=True, text=True, timeout=180)
        if result.returncode:
            # Tests contain synthetic fixtures; no runtime secrets are loaded.
            print(result.stderr[-8000:], file=sys.stderr)
            raise ValueError("Validation failed; job was not rerun")


def rerun(job_id):
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "retry.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        entry = next((j for j in snapshot()["jobs"] if j["id"] == job_id), None)
        if entry is None:
            raise ValueError("Job absent, disabled, or maintenance itself")
        path = STATE / "retries.json"
        ledger = json.loads(path.read_text()) if path.exists() else {}
        day_key = datetime.now(timezone.utc).date().isoformat() + ":" + job_id
        history = ledger.get(day_key, [])
        fingerprint = source_fingerprint(entry["role"])
        retry_allowed(entry, latest_journal()[1], history, fingerprint)
        validate(entry["role"])
        history.append({"fingerprint": fingerprint, "started_at": datetime.now(timezone.utc).isoformat()})
        ledger[day_key] = history
        atomic_json(path, ledger)  # Charge attempt before launch, even if interrupted.
        log = STATE / (day_key.replace(":", "-") + f"-{len(history)}.log")
        with log.open("w") as output:
            proc = subprocess.Popen([str(Path.home() / ".local/bin/hermes"), "cron", "run", job_id],
                                    stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
            try:
                proc.wait(timeout=1500)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
                raise ValueError("Rerun timed out; reconcile execution ledger before any further attempt")
        after = next(j for j in snapshot()["jobs"] if j["id"] == job_id)
        history[-1].update(returncode=proc.returncode, issues=after["issues"], log=str(log))
        atomic_json(path, ledger)
        print(json.dumps(after))
        return 1 if after["issues"] or proc.returncode else 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["check", "brief", "retry", "test", "dependency-check"])
    parser.add_argument("target", nargs="?")
    parser.add_argument("--record", action="store_true",
                        help="check: remember these issues as reported (only the scheduled gate does this)")
    parser.add_argument("--notes", type=Path, help="brief: JSON with fixed/proposed/needs_you/still_failing lists")
    args = parser.parse_args()
    if args.action == "check":
        # Hermes's wake gate parses the final nonempty line as one JSON object.
        try:
            report = quiet_known(snapshot(), record=args.record)
        except Exception as error:
            # A broken checker must wake maintenance, not silently suppress it.
            report = {"wakeAgent": True, "checker_error": type(error).__name__}
        print(json.dumps(report))
    elif args.action == "brief":
        report = snapshot()
        path = report.get("cards_journal")
        journal = json.loads(Path(path).read_text()) if path else None
        notes = json.loads(args.notes.read_text()) if args.notes else None
        print(render_brief(report, journal, notes))
    elif args.action == "retry":
        return rerun(args.target)
    elif args.action == "test":
        validate(args.target)
        print("Validation passed")
    else:
        import agentmail
        import yaml
        subprocess.run([sys.executable, "-m", "pip", "check"], check=True)
        print("AgentMail imports in the scheduler interpreter")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        print(f"health: {type(error).__name__}: {error}", file=sys.stderr)
        sys.exit(1)
