"""
Operational exception engine (module 6) + notifications.

refresh_issues() re-evaluates every in-scope deal: new triggers open an issue and
notify the owner, cleared triggers auto-resolve (history is kept), expired snoozes
re-open. Thresholds come from CompanySettings and are configurable, not SLAs.
"""
import logging
from datetime import timedelta
from datetime import timezone as dt_timezone

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from .constants import (
    ISSUE_CLOSING_MISSED,
    ISSUE_INCOMPLETE_APP,
    ISSUE_MISSING_FINANCIALS,
    ISSUE_MISSING_LOSS,
    ISSUE_NO_AE,
    ISSUE_NO_PROGRESS,
    ISSUE_PAUSE_OVERDUE,
    ISSUE_STALLED,
    ISSUE_TYPE_CHOICES,
    ROLE_CEO,
    STAGE_INDEX,
)
from .metrics import (
    APP_COMPLETE_INDEX,
    APPROVED_INDEX,
    _meta,
    days_in_stage,
    is_dormant,
    is_open,
    is_paused,
    load_dataset,
    local_today,
    loss_reason,
)
from . import ghl_client
from .models import (
    CompanySettings,
    DashboardProfile,
    Deal,
    DealEvent,
    DealIssue,
    DealNote,
    DealTask,
    GHLUser,
    Notification,
    StallAlert,
)

logger = logging.getLogger(__name__)
ISSUE_LABELS = dict(ISSUE_TYPE_CHOICES)
ACCEPTED_INDEX = STAGE_INDEX["term_sheet_accepted"]


def notify(users, kind, title, body="", deal=None, issue=None, task=None):
    seen = set()
    for user in users:
        if not user or user.pk in seen:
            continue
        seen.add(user.pk)
        Notification.objects.create(recipient=user, kind=kind, title=title[:255], body=body, deal=deal, issue=issue, task=task)


def ceo_users():
    User = get_user_model()
    return list(User.objects.filter(dashboard_profile__role=ROLE_CEO, is_active=True))


class Owners:
    def __init__(self):
        self.by_ae, self.by_analyst = {}, {}
        for p in DashboardProfile.objects.select_related("user").filter(user__is_active=True):
            if p.ae_name:
                self.by_ae[p.ae_name.lower()] = p
            if p.analyst_name:
                self.by_analyst[p.analyst_name.lower()] = p

    def ae(self, deal):
        return self.by_ae.get((deal.ae_name or "").lower()), deal.ae_name

    def processor(self, deal):
        """Processor 1/2 first (Rod: separate from analysts), then the loan analysts, then the AE."""
        for name in (deal.processor_name, deal.processor2_name, deal.analyst_name, deal.analyst2_name):
            if name and name.lower() in self.by_analyst:
                return self.by_analyst[name.lower()], name
        for name in (deal.processor_name, deal.processor2_name, deal.analyst_name, deal.analyst2_name):
            if name:
                return None, name
        return self.ae(deal)

    def analyst(self, deal):
        for name in (deal.analyst_name, deal.analyst2_name):
            if name and name.lower() in self.by_analyst:
                return self.by_analyst[name.lower()], name
        return None, deal.analyst_name or deal.analyst2_name

    def stage_owner(self, deal):
        """Rod: the AE follows up on 02 Processing loans, the Loan Analyst on 01 Loan Pipeline loans."""
        return self.ae(deal) if deal.pipeline_key == "processing" else self.analyst(deal)


def _last_human_activity(deal_ids):
    latest = {}
    for model, field in ((DealNote, "created_at"), (DealTask, "created_at")):
        for deal_id, at in model.objects.filter(deal_id__in=deal_ids).values_list("deal_id", field):
            if at and (deal_id not in latest or at > latest[deal_id]):
                latest[deal_id] = at
    return latest


def evaluate(ds, owners, activity):
    """Yield (deal, issue_type, severity, days_overdue, details, (owner_profile, owner_name))."""
    s = ds.settings
    today = local_today(ds.tz)
    coverage = s.coverage_start
    recent_moves = {}
    for deal_id, old, new in DealEvent.objects.filter(
        kind="close_date_change", occurred_at__gte=ds.now - timedelta(days=7)
    ).values_list("deal_id", "from_value", "to_value"):
        if old and new and new > old:
            recent_moves[deal_id] = (old, new)

    for deal in ds.deals:
        fin = ds.fin[deal.ghl_id]
        stalled = False
        if is_open(deal) and deal.stage_key:
            days = days_in_stage(ds, deal)
            limit = s.stall_days_for(deal.stage_key)
            if days is not None and days > limit:
                stalled = True
                dormant = is_dormant(ds, deal)
                if dormant:
                    severity = "low"
                elif deal.stage_key in ("clear_to_close", "underwriting"):
                    severity = "critical"
                else:
                    severity = "high" if deal.pipeline_key == "processing" else "medium"
                yield deal, ISSUE_STALLED, severity, days - limit, {
                    "days_in_stage": days, "threshold": limit, "stage": deal.stage_name, "dormant": dormant,
                }, owners.stage_owner(deal)

            entered = ds.ms(deal, deal.stage_key) or deal.last_stage_change_at
            last = max(filter(None, [entered, activity.get(deal.ghl_id)]), default=None)
            if not stalled and last and (ds.now - last).days > s.no_progress_days:
                idle = (ds.now - last).days
                yield deal, ISSUE_NO_PROGRESS, "medium", idle - s.no_progress_days, {"days_without_progress": idle, "threshold": s.no_progress_days}, owners.stage_owner(deal)

            if deal.expected_close_date and deal.expected_close_date < today:
                late = (today - deal.expected_close_date).days
                yield deal, ISSUE_CLOSING_MISSED, "critical" if late > 7 else "high", late, {"expected_close_date": deal.expected_close_date.isoformat()}, owners.ae(deal)
            elif deal.ghl_id in recent_moves:
                old, new = recent_moves[deal.ghl_id]
                yield deal, ISSUE_CLOSING_MISSED, "medium", 0, {"moved_from": old, "moved_to": new}, owners.ae(deal)

            if ACCEPTED_INDEX <= deal.furthest_stage_index < APP_COMPLETE_INDEX:
                started = ds.ms(deal, "term_sheet_accepted") or ds.ms(deal, "qc_review") or deal.last_stage_change_at
                if started:
                    age = (ds.now - started).days
                    if age > s.incomplete_application_days:
                        yield deal, ISSUE_INCOMPLETE_APP, "medium", age - s.incomplete_application_days, {"days_incomplete": age, "threshold": s.incomplete_application_days}, owners.ae(deal)

        if deal.is_lost and loss_reason(deal) == "Unknown" and coverage and deal.lost_at and deal.lost_at >= coverage:
            yield deal, ISSUE_MISSING_LOSS, "medium", (ds.now - deal.lost_at).days, {"lost_at": deal.lost_at.isoformat(), "status": deal.status}, owners.ae(deal)

        meta = _meta(deal)
        if is_paused(deal) and meta.pause_review_date and meta.pause_review_date < today:
            yield deal, ISSUE_PAUSE_OVERDUE, "medium", (today - meta.pause_review_date).days, {"review_date": meta.pause_review_date.isoformat()}, owners.ae(deal)

        if deal.stage_index >= APPROVED_INDEX and not deal.is_lost:
            missing = [m for m in fin["missing"] if m == "opportunity_value"]
            if fin["loan_amount"] is None:
                missing.append("total_loan_amount")
            if not deal.ae_name:
                missing.append("account_executive")
            if missing:
                yield deal, ISSUE_MISSING_FINANCIALS, "high", 0, {"missing": missing}, owners.processor(deal)

        # Rod: every loan in 02 Processing should have an AE.
        if is_open(deal) and deal.pipeline_key == "processing" and not deal.ae_name:
            yield deal, ISSUE_NO_AE, "high", 0, {"stage": deal.stage_name}, (None, "")


def refresh_issues():
    ds = load_dataset(None, system=True)
    owners = Owners()
    activity = _last_human_activity([d.ghl_id for d in ds.deals])
    now = timezone.now()
    current = {
        (i.deal_id, i.issue_type): i
        for i in DealIssue.objects.exclude(status=DealIssue.STATUS_RESOLVED).select_related("deal")
    }
    # Manually resolved issues stay resolved until their condition clears once.
    held = {
        (i.deal_id, i.issue_type): i
        for i in DealIssue.objects.filter(status=DealIssue.STATUS_RESOLVED, auto_resolved=False, details__hold=True)
    }
    triggered = set()
    stats = {"opened": 0, "updated": 0, "resolved": 0, "reopened": 0}
    ceos = ceo_users()
    # First run builds the baseline backlog silently instead of flooding everyone.
    baseline = not DealIssue.objects.exists()

    with transaction.atomic():
        for deal, itype, severity, overdue, details, (owner, owner_name) in evaluate(ds, owners, activity):
            key = (deal.ghl_id, itype)
            triggered.add(key)
            if key in held and key not in current:
                continue
            issue = current.get(key)
            if issue:
                issue.severity = severity
                issue.days_overdue = max(0, overdue)
                issue.details = {**issue.details, **details}
                if not issue.details.get("owner_manual"):
                    issue.owner, issue.owner_name = owner, owner_name or ""
                if issue.status == DealIssue.STATUS_SNOOZED and issue.snoozed_until and issue.snoozed_until <= now:
                    issue.status = DealIssue.STATUS_OPEN
                    stats["reopened"] += 1
                issue.save()
                stats["updated"] += 1
                continue
            issue = DealIssue.objects.create(
                deal=deal, issue_type=itype, severity=severity, days_overdue=max(0, overdue),
                details=details, owner=owner, owner_name=owner_name or "",
            )
            stats["opened"] += 1
            # Stalled loans alert through send_stall_alerts (30 days, 02 only), not here.
            if baseline or severity == "low" or itype == ISSUE_STALLED:
                continue
            recipients = [owner.user] if owner else []
            if severity == "critical":
                recipients += ceos
            notify(recipients, "issue_opened", f"{ISSUE_LABELS[itype]}: {deal.name}", _issue_body(details), deal=deal, issue=issue)

        for key, issue in current.items():
            if key in triggered:
                continue
            issue.status = DealIssue.STATUS_RESOLVED
            issue.auto_resolved = True
            issue.resolved_at = now
            issue.resolution_note = issue.resolution_note or "Triggering condition cleared."
            issue.save()
            stats["resolved"] += 1

        for key, issue in held.items():
            if key not in triggered:
                issue.details = {k: v for k, v in issue.details.items() if k != "hold"}
                issue.save(update_fields=["details", "updated_at"])
    stats["stall_alerts"] = send_stall_alerts(ds, owners, ceos)
    stats["loan_stall_tasks"] = send_loan_stall_tasks(ds)
    return stats


def _stall_candidates(ds, pipeline_key, limit, since):
    """
    Open, unpaused loans in the pipeline that have sat in their stage `limit`+ days and hit
    that mark after `since` (forward-only). Yields (deal, stage_entered_at, days), oldest first.
    """
    found = []
    for deal in ds.deals:
        if not (is_open(deal) and deal.pipeline_key == pipeline_key and deal.stage_key) or is_paused(deal):
            continue
        entered = ds.ms(deal, deal.stage_key) or deal.last_stage_change_at or deal.ghl_created_at
        days = days_in_stage(ds, deal)
        if not entered or days is None or days < limit or entered + timedelta(days=limit) < since:
            continue
        found.append((deal, entered, days))
    found.sort(key=lambda row: row[1])
    return found


def send_stall_alerts(ds, owners, ceos):
    """
    Rod (Nov 2026): when an open loan in 02 Processing has sat in its stage for
    stall_alert_days (30), alert its AE and the CEO once in the dashboard. No AE: CEO only.
    Only loans that reach the mark after stall_alerts_since are alerted, so the old backlog
    stays in the stalled list instead of flooding everyone.
    """
    s = ds.settings
    if not s.stall_alerts_since:
        s.stall_alerts_since = ds.now
        CompanySettings.objects.filter(pk=s.pk).update(stall_alerts_since=ds.now)
    limit = s.stall_alert_days
    if not limit:
        return 0
    sent = 0
    for deal, entered, days in _stall_candidates(ds, "processing", limit, s.stall_alerts_since):
        alert, created = StallAlert.objects.get_or_create(deal=deal, stage_key=deal.stage_key, stage_entered_at=entered)
        if not created:
            continue
        owner, ae_name = owners.ae(deal)
        recipients = ([owner.user] if owner else []) + ceos
        if not deal.ae_name:
            who = "No AE is set on this loan."
        elif not owner:
            who = f"AE: {ae_name} (no dashboard login, so only you were alerted)."
        else:
            who = f"AE: {ae_name}."
        notify(recipients, "stall_alert", f"Stalled {days} days in {deal.stage_name}: {deal.name}",
               f"No stage movement for {days} days in 02 Processing. {who}", deal=deal)
        alert.recipients = sorted({u.get_username() for u in recipients if u})
        alert.save(update_fields=["recipients"])
        sent += 1
    return sent


LOAN_STALL_TASKS_PER_RUN = 25  # GHL calls per 15-minute run; the rest go out on the next runs


def _analyst_ghl_users(ds):
    """
    {analyst name (lower): (GHL user id, display name)} for the names used in the GHL
    "Loan Analysts" dropdown (e.g. "Mae" -> GHL user "Mae A"). A dashboard login with that
    analyst name and a linked GHL user wins; otherwise the GHL user whose first name matches.
    """
    # Every analyst name ever set on a loan (any status), so Mae / Leoma never drop out.
    names = {
        n.strip().lower()
        for pair in Deal.objects.values_list("analyst_name", "analyst2_name").distinct()
        for n in pair
        if n and n.strip()
    }
    found = {}
    for p in DashboardProfile.objects.exclude(analyst_name="").exclude(ghl_user_id=""):
        key = p.analyst_name.strip().lower()
        if key in names:
            found[key] = (p.ghl_user_id, p.display_name)
    for u in GHLUser.objects.exclude(name=""):
        first = u.name.split()[0].lower()
        if first in names and first not in found:
            found[first] = (u.ghl_id, u.name)
    return found


def _ghl_token():
    from documents.survey_opportunity import get_default_ghl_account

    account = get_default_ghl_account()
    return account.access_token if account else None


def send_loan_stall_tasks(ds):
    """
    Rod (Nov 2026): when an open loan in 01 Loan Pipeline has sat in its stage for
    stall_alert_days (30), its Loan Analyst (Mae / Leoma) gets a GHL task, once per stage.
    No analyst on the loan (or one without a GHL user): every Loan Analyst gets it, since they
    manage the whole pipeline. Rod is not alerted for 01. Forward-only from loan_stall_alerts_since.
    If GHL refuses every task, nothing is recorded and the next run tries again.
    """
    s = ds.settings
    if not s.loan_stall_alerts_since:
        s.loan_stall_alerts_since = ds.now
        CompanySettings.objects.filter(pk=s.pk).update(loan_stall_alerts_since=ds.now)
    limit = s.stall_alert_days
    if not limit:
        return 0
    candidates = [row for row in _stall_candidates(ds, "loan", limit, s.loan_stall_alerts_since) if row[0].contact_id]
    if not candidates:
        return 0
    analysts = _analyst_ghl_users(ds)
    team = sorted(set(analysts.values()))
    token = _ghl_token()
    if not team or not token:
        logger.warning("01 stalled tasks skipped: %s", "no Loan Analyst GHL users" if not team else "no GHL token")
        return 0
    due = (ds.now + timedelta(days=1)).astimezone(dt_timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    sent = 0
    for deal, entered, days in candidates:
        if sent >= LOAN_STALL_TASKS_PER_RUN:
            break
        named = [analysts[n.strip().lower()] for n in (deal.analyst_name, deal.analyst2_name) if n and n.strip().lower() in analysts]
        targets = sorted(set(named)) or team
        alert, created = StallAlert.objects.get_or_create(deal=deal, stage_key=deal.stage_key, stage_entered_at=entered)
        if not created:
            continue
        set_names = [n.strip() for n in (deal.analyst_name, deal.analyst2_name) if n and n.strip()]
        if named:
            who = ""
        elif set_names:
            who = f" Loan Analyst on the loan ({', '.join(set_names)}) has no GHL user, so it went to every Loan Analyst."
        else:
            who = " No Loan Analyst is set on this loan, so it went to every Loan Analyst."
        body = (f"No stage movement for {days} days in {deal.stage_name} (01 Loan Pipeline). "
                f"Please follow up with the borrower, then move the loan forward or mark it Lost with a reason.{who}")
        label = deal.name or deal.contact_name or deal.ghl_id
        done = []
        for ghl_id, name in targets:
            try:
                ghl_client.create_contact_task(deal.contact_id, f"Stalled {days} days: {label}"[:255], due,
                                               body=body, assigned_to=ghl_id, access_token=token)
                done.append(name)
            except Exception:  # noqa: BLE001
                logger.exception("Could not create the 01 stalled task for %s (%s)", deal.ghl_id, name)
        if not done:
            alert.delete()  # retry on the next run
            continue
        alert.recipients = [f"GHL task: {name}" for name in done]
        alert.save(update_fields=["recipients"])
        sent += 1
    return sent


def _issue_body(details):
    return ", ".join(f"{k.replace('_', ' ')}: {v}" for k, v in details.items() if k != "owner_manual")


def send_reminders():
    """Due tasks and overdue issue deadlines → in-app notifications (once each)."""
    now = timezone.now()
    sent = 0
    for task in DealTask.objects.filter(completed_at__isnull=True, reminded_at__isnull=True, due_at__lte=now).select_related("assignee__user", "deal"):
        if task.assignee:
            notify([task.assignee.user], "task_due", f"Task due: {task.title}", task.deal.name, deal=task.deal, task=task)
            sent += 1
        task.reminded_at = now
        task.save(update_fields=["reminded_at"])

    today = timezone.localdate()
    for issue in DealIssue.objects.filter(status=DealIssue.STATUS_OPEN, deadline__lt=today).select_related("owner__user", "deal"):
        if issue.details.get("deadline_reminded_on") == today.isoformat() or not issue.owner:
            continue
        notify([issue.owner.user], "issue_deadline", f"Deadline passed: {ISSUE_LABELS.get(issue.issue_type)} — {issue.deal.name}",
               issue.next_action, deal=issue.deal, issue=issue)
        issue.details = {**issue.details, "deadline_reminded_on": today.isoformat()}
        issue.save(update_fields=["details", "updated_at"])
        sent += 1
    return sent
