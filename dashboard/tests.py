from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from .constants import LOAN_PIPELINE_NAME, PROCESSING_PIPELINE_NAME, STAGE_FLOW
from .finance import FinanceContext, deal_financials
from .issues import refresh_issues
from .metrics import load_dataset, overview, scorecards
from .models import CompanySettings, DashboardProfile, Deal, DealEvent, DealIssue, DealMeta, DealMilestone, PipelineStage
from .periods import business_days, prior_period, resolve_period
from .sync import SyncContext, _load_stages, parse_money, upsert_opportunity

FIELDS = {
    "f_ae": "Account Executive",
    "f_an": "Loan Analysts",
    "f_amt": "Total Loan Amount",
    "f_fee": "Origination Fee",
    "f_pts": "Origination Points",
    "f_bk": "Broker Name",
    "f_bkfee": "Broker Fee",
    "f_p1": "Processor 1",
    "f_p2": "Processor 2",
    "f_src": "Deal Sourced By",
    "f_bpb": "Broker Paid By",
    "f_fd": "Funded Date",
}
PIPE_IDS = {LOAN_PIPELINE_NAME: "p01", PROCESSING_PIPELINE_NAME: "p02"}


def make_stages():
    for i, (key, pipeline, name) in enumerate(STAGE_FLOW):
        PipelineStage.objects.create(ghl_id=f"s_{key}", pipeline_id=PIPE_IDS[pipeline], pipeline_name=pipeline, name=name, position=i, stage_key=key)
    PipelineStage.objects.create(ghl_id="s_other", pipeline_id="p99", pipeline_name="Leads", name="New", position=0)


def make_ctx():
    ctx = SyncContext(account=SimpleNamespace(location_id="loc1", access_token="tok"))
    _load_stages(ctx)
    ctx.field_names = dict(FIELDS)
    return ctx


def iso(dt):
    return dt.isoformat().replace("+00:00", "Z")


def opp(opp_id="o1", stage="quick_app", status="open", created=None, stage_at=None, **fields):
    created = created or timezone.now() - timedelta(days=20)
    key_to_pipe = {k: p for k, p, _ in STAGE_FLOW}
    monetary = fields.pop("monetary", None)
    return {
        "monetaryValue": monetary,
        "id": opp_id,
        "name": f"Deal {opp_id}",
        "pipelineId": PIPE_IDS.get(key_to_pipe.get(stage), "p99"),
        "pipelineStageId": f"s_{stage}" if stage in key_to_pipe else "s_other",
        "status": status,
        "contactId": fields.pop("contact", "c1"),
        "contact": {"id": "c1", "name": "Borrower One"},
        "assignedTo": fields.pop("assigned", ""),
        "createdAt": iso(created),
        "updatedAt": iso(timezone.now()),
        "lastStageChangeAt": iso(stage_at or created),
        "lastStatusChangeAt": iso(stage_at or created),
        "customFields": [{"id": fid, "fieldValueString": str(v)} for fid, v in fields.items()],
    }


def datetime_combine(day, at, tz):
    from datetime import datetime

    return datetime.combine(day, at, tzinfo=tz)


class ParsingTests(TestCase):
    def test_parse_money(self):
        self.assertEqual(parse_money("$12,500.50"), Decimal("12500.50"))
        self.assertEqual(parse_money(2.5), Decimal("2.5"))
        self.assertIsNone(parse_money(""))
        self.assertIsNone(parse_money("n/a"))

    def test_periods(self):
        p = resolve_period("custom", "2026-10-01", "2026-10-15")
        prior = prior_period(p)
        self.assertEqual((prior.start, prior.end), (date(2026, 9, 16), date(2026, 9, 30)))
        mtd = resolve_period("mtd")
        self.assertEqual(prior_period(mtd).start.day, 1)
        self.assertEqual(business_days(date(2026, 11, 2), date(2026, 11, 8)), 5)


class SyncTests(TestCase):
    def setUp(self):
        make_stages()
        self.ctx = make_ctx()

    def test_lifecycle_records_events_and_milestones(self):
        created = timezone.now() - timedelta(days=30)
        deal = upsert_opportunity(opp(stage="quick_app", created=created, f_ae="Anna"), self.ctx)
        self.assertEqual(deal.stage_key, "quick_app")
        self.assertEqual(deal.ae_name, "Anna")
        self.assertTrue(DealMilestone.objects.filter(deal=deal, key="quick_app").exists())

        t1 = timezone.now() - timedelta(days=10)
        upsert_opportunity(opp(stage="onboarded", created=created, stage_at=t1, f_ae="Anna"), self.ctx)
        t2 = timezone.now() - timedelta(days=2)
        deal = upsert_opportunity(opp(stage="funded", created=created, stage_at=t2, f_ae="Anna", f_amt="500000"), self.ctx)

        self.assertEqual(deal.funded_at, DealMilestone.objects.get(deal=deal, key="funded").reached_at)
        self.assertEqual(deal.ae_at_application, "Anna")
        self.assertEqual(deal.ae_at_funding, "Anna")
        self.assertEqual(deal.total_loan_amount, Decimal("500000"))
        self.assertEqual(DealEvent.objects.filter(deal=deal, kind="stage_change").count(), 2)
        # Skipped stages are not invented.
        self.assertFalse(DealMilestone.objects.filter(deal=deal, key="underwriting").exists())

    def test_lost_then_reopened(self):
        upsert_opportunity(opp(stage="term_sheet_sent"), self.ctx)
        deal = upsert_opportunity(opp(stage="term_sheet_sent", status="abandoned"), self.ctx)
        self.assertTrue(deal.is_lost)
        self.assertIsNotNone(deal.lost_at)
        deal = upsert_opportunity(opp(stage="term_sheet_sent", status="open"), self.ctx)
        self.assertFalse(deal.is_lost)
        self.assertIsNone(deal.lost_at)
        self.assertEqual(DealEvent.objects.filter(deal=deal, kind="status_change").count(), 2)

    def test_out_of_scope_pipeline_ignored_and_left_scope(self):
        self.assertIsNone(upsert_opportunity(opp("o9", stage="leads"), self.ctx))
        upsert_opportunity(opp("o2", stage="under_review"), self.ctx)
        deal = upsert_opportunity(opp("o2", stage="leads"), self.ctx)
        self.assertFalse(deal.in_scope)

    def test_owner_fallback_only_for_known_aes(self):
        from .models import GHLUser

        self.ctx.users = {
            "u_an": GHLUser.objects.create(ghl_id="u_an", name="Leoma Smith"),
            "u_ae": GHLUser.objects.create(ghl_id="u_ae", name="Anna Lee"),
        }
        self.ctx.known_aes = {"anna": "Anna"}
        self.assertEqual(upsert_opportunity(opp("x1", assigned="u_an"), self.ctx).ae_name, "")
        self.assertEqual(upsert_opportunity(opp("x2", assigned="u_ae"), self.ctx).ae_name, "Anna")
        self.assertEqual(upsert_opportunity(opp("x3", f_ae="N/A", assigned="u_an"), self.ctx).ae_name, "")

    def test_backfilled_milestones_excluded_from_cohorts(self):
        from .metrics import milestone_in

        user = get_user_model().objects.create_superuser("su@x.com", password="pw123456")
        upsert_opportunity(opp("b1", stage="onboarded", stage_at=timezone.now() - timedelta(days=1)), self.ctx)
        ms = DealMilestone.objects.get(deal_id="b1", key="onboarded")
        self.assertEqual(ms.source, "ghl_last_stage_change")
        ds = load_dataset(user)
        self.assertEqual(milestone_in(ds, "onboarded", resolve_period("rolling_30")), [])
        self.assertIsNotNone(ds.ms(ds.deals[0], "onboarded"))  # still used for days-in-stage

    def test_syncs_opportunity_value_processors_and_sourcing(self):
        deal = upsert_opportunity(opp("v1", stage="processing", monetary=7500.5, f_p1="Shan Iqbal", f_p2="Pranav Bora",
                                      f_src="AE", f_bpb="Title Company"), self.ctx)
        self.assertEqual(deal.monetary_value, Decimal("7500.5"))
        self.assertEqual((deal.processor_name, deal.processor2_name), ("Shan Iqbal", "Pranav Bora"))
        self.assertEqual((deal.deal_sourced_by, deal.broker_paid_by), ("AE", "Title Company"))
        deal = upsert_opportunity(opp("v1", stage="processing", f_p1="Pranav Bora"), self.ctx)
        self.assertIsNone(deal.monetary_value)
        self.assertEqual(DealEvent.objects.filter(deal=deal, kind="processor_change").count(), 1)

    def test_post_closing_counts_as_funded_and_funded_date_wins(self):
        from datetime import time as dtime
        from zoneinfo import ZoneInfo

        created = timezone.now() - timedelta(days=90)
        moved = timezone.now() - timedelta(days=3)
        upsert_opportunity(opp("pc", stage="processing", created=created), self.ctx)
        # Straight to Post Closing (Funded skipped) → funded, dated when it was seen there.
        deal = upsert_opportunity(opp("pc", stage="post_closing", created=created, stage_at=moved, status="won"), self.ctx)
        self.assertTrue(deal.is_funded)
        self.assertEqual(deal.funded_at, DealMilestone.objects.get(deal=deal, key="post_closing").reached_at)
        # The GHL "Funded Date" back-dates it (noon, company time).
        deal = upsert_opportunity(opp("pc", stage="post_closing", created=created, status="won", f_fd="2025-03-14"), self.ctx)
        tz = ZoneInfo(CompanySettings.load().timezone)
        self.assertEqual(deal.funded_at, datetime_combine(date(2025, 3, 14), dtime(12), tz))
        # Clearing it falls back to the observed date again.
        deal = upsert_opportunity(opp("pc", stage="post_closing", created=created, status="won"), self.ctx)
        self.assertEqual(deal.funded_at, DealMilestone.objects.get(deal=deal, key="post_closing").reached_at)
        # A Funded Date on a loan that hasn't reached Funded is ignored.
        early = upsert_opportunity(opp("e1", stage="underwriting", f_fd="2025-03-14"), self.ctx)
        self.assertIsNone(early.funded_at)
        self.assertFalse(early.is_funded)

    def test_partial_webhook_keeps_status_when_absent(self):
        upsert_opportunity(opp(stage="term_sheet_sent", status="open", f_ae="Rod"), self.ctx)
        partial = {"id": "o1", "pipelineId": "p01", "pipelineStageId": "s_term_sheet_accepted"}
        deal = upsert_opportunity(partial, self.ctx, source="webhook", partial=True)
        self.assertEqual(deal.status, "open")
        self.assertEqual(deal.ae_name, "Rod")
        self.assertEqual(deal.stage_key, "term_sheet_accepted")
        self.assertTrue(DealMilestone.objects.filter(deal=deal, key="term_sheet_accepted", source="webhook").exists())


class FinanceTests(TestCase):
    def test_revenue_commission_profit(self):
        settings = CompanySettings.load()
        user = get_user_model().objects.create_user("anna@x.com", password="pw123456")
        DashboardProfile.objects.create(user=user, role="ae", ae_name="Anna", commission_pct=Decimal("25"))
        fctx = FinanceContext.build(settings)

        deal = Deal(ghl_id="d1", ae_name="Anna", total_loan_amount=Decimal("400000"), origination_points=Decimal("2"))
        fin = deal_financials(deal, fctx)
        self.assertEqual(fin["revenue"], Decimal("8000.00"))
        self.assertTrue(fin["revenue_estimated"])
        self.assertEqual(fin["ae_commission"], Decimal("2000.00"))
        self.assertEqual(fin["profit"], Decimal("6000.00"))  # no broker → no referral cost
        self.assertTrue(fin["complete"])

        broker_deal = Deal(ghl_id="d2", ae_name="Anna", origination_fee=Decimal("5000"), broker_name="Acme")
        fin = deal_financials(broker_deal, fctx)
        self.assertIsNone(fin["profit"])
        self.assertIn("broker_fee", fin["missing"])

        unknown_ae = deal_financials(Deal(ghl_id="d3", ae_name="Zed", origination_fee=Decimal("1000")), fctx)
        self.assertIn("ae_commission", unknown_ae["missing"])  # never silently zero

    def test_rod_gross_profit_sourcing_and_broker_rules(self):
        settings = CompanySettings.load()
        fctx = FinanceContext.build(settings)
        self.assertEqual((settings.company_sourced_commission_pct, settings.ae_sourced_commission_pct), (30, 50))

        # Opportunity Value is the gross profit and wins over the origination fee.
        base = dict(ae_name="Zed", monetary_value=Decimal("10000"), origination_fee=Decimal("4000"))
        company = deal_financials(Deal(ghl_id="g1", deal_sourced_by="Flip Funding", **base), fctx)
        self.assertEqual((company["revenue"], company["revenue_source"], company["revenue_estimated"]), (Decimal("10000"), "opportunity_value", False))
        self.assertEqual((company["ae_commission"], company["commission_source"]), (Decimal("3000.00"), "sourced_company"))
        self.assertEqual(company["profit"], Decimal("7000.00"))

        ae = deal_financials(Deal(ghl_id="g2", deal_sourced_by="ae", **base), fctx)  # case-insensitive
        self.assertEqual((ae["ae_commission"], ae["commission_source"]), (Decimal("5000.00"), "sourced_ae"))

        # A typed "AE Commission" amount still overrides the % rules.
        fixed = deal_financials(Deal(ghl_id="g3", deal_sourced_by="AE", ae_commission=Decimal("1200"), **base), fctx)
        self.assertEqual((fixed["ae_commission"], fixed["commission_source"]), (Decimal("1200"), "field"))

        # Broker: deducted only when Flip Funding pays it.
        broker = dict(base, deal_sourced_by="Flip Funding", broker_name="Acme", broker_fee=Decimal("1000"))
        ff = deal_financials(Deal(ghl_id="g4", broker_paid_by="Flip Funding", **broker), fctx)
        self.assertEqual((ff["broker_cost"], ff["profit"]), (Decimal("1000"), Decimal("6000.00")))
        title = deal_financials(Deal(ghl_id="g5", broker_paid_by="Title Company", **broker), fctx)
        self.assertEqual((title["broker_cost"], title["profit"], title["broker_paid_by"]), (Decimal("0"), Decimal("7000.00"), "title_company"))
        no_fee = deal_financials(Deal(ghl_id="g6", broker_paid_by="Flip Funding", **dict(broker, broker_fee=None)), fctx)
        self.assertIn("broker_fee", no_fee["missing"])

        # GHL stores 0 for an empty Opportunity Value: fall back to the origination fee, flagged.
        zero = deal_financials(Deal(ghl_id="g7", ae_name="Zed", deal_sourced_by="AE", monetary_value=Decimal("0"), origination_fee=Decimal("4000")), fctx)
        self.assertEqual((zero["revenue"], zero["revenue_source"], zero["revenue_estimated"]), (Decimal("4000"), "origination_fee", True))
        nothing = deal_financials(Deal(ghl_id="g8", ae_name="Zed"), fctx)
        self.assertIn("opportunity_value", nothing["missing"])


class DashboardDataMixin:
    def build(self):
        make_stages()
        ctx = make_ctx()
        now = timezone.now()
        User = get_user_model()
        self.ceo = User.objects.create_user("rod@x.com", password="pw123456")
        DashboardProfile.objects.create(user=self.ceo, role="ceo", ae_name="Rod")
        self.anna = User.objects.create_user("anna@x.com", password="pw123456")
        self.anna_p = DashboardProfile.objects.create(user=self.anna, role="ae", ae_name="Anna", commission_pct=Decimal("20"))
        self.leoma = User.objects.create_user("leoma@x.com", password="pw123456")
        self.leoma_p = DashboardProfile.objects.create(user=self.leoma, role="processor", analyst_name="Leoma")
        # Anna: funded today; Rod: stalled in underwriting.
        upsert_opportunity(opp("a1", stage="quick_app", created=now - timedelta(days=40), f_ae="Anna"), ctx)
        upsert_opportunity(opp("a1", stage="funded", created=now - timedelta(days=40), stage_at=now - timedelta(minutes=5),
                               f_ae="Anna", f_an="Cara", f_p1="Leoma", f_src="AE", f_amt="300000", f_fee="6000"), ctx)
        upsert_opportunity(opp("r1", stage="underwriting", created=now - timedelta(days=60), stage_at=now - timedelta(days=20),
                               f_ae="Rod", f_amt="200000", f_fee="4000", contact="c2"), ctx)
        CompanySettings.load()  # make sure the row exists before setting go-live
        CompanySettings.objects.filter(pk=1).update(coverage_start=now - timedelta(days=90))


class MetricsTests(DashboardDataMixin, TestCase):
    def setUp(self):
        self.build()

    def test_overview_and_scope(self):
        period = resolve_period("today")
        ceo_view = overview(load_dataset(self.ceo), period)
        self.assertEqual(ceo_view["funded_loans"]["count"], 1)
        self.assertEqual(ceo_view["funded_loans"]["volume"], 300000.0)
        self.assertEqual(ceo_view["funded_revenue"]["actual"], 6000.0)
        self.assertEqual(ceo_view["contribution_profit"]["actual"], 3000.0)  # "AE" sourced: 50% beats her own 20%
        self.assertEqual(ceo_view["intervention"]["count"], 1)
        self.assertEqual(ceo_view["intervention"]["deal_ids"], ["r1"])
        self.assertEqual(len(ceo_view["trends"]), 12)
        self.assertEqual(ceo_view["trends"][-1]["funded"], 1)

        anna_ds = load_dataset(self.anna)
        self.assertEqual([d.ghl_id for d in anna_ds.deals], ["a1"])
        leoma_ds = load_dataset(self.leoma)
        self.assertEqual([d.ghl_id for d in leoma_ds.deals], ["a1"])  # via Processor 1
        cara = get_user_model().objects.create_user("cara@x.com", password="pw123456")
        DashboardProfile.objects.create(user=cara, role="processor", analyst_name="Cara")
        self.assertEqual(load_dataset(cara).deals, [])  # a Loan Analyst match is not a processor match

    def test_all_time_has_no_prior_or_target(self):
        view = overview(load_dataset(self.ceo), resolve_period("all_time"))
        self.assertIsNone(view["prior_period"])
        self.assertEqual(view["funded_loans"]["count"], 1)
        self.assertIsNone(view["funded_loans"]["prior_count"])
        self.assertIsNone(view["funded_loans"]["target"])
        self.assertIsNone(view["applications"]["prior_received"])

    def test_no_goal_for_months_before_go_live(self):
        from .metrics import period_target

        ds = load_dataset(self.ceo)
        past = resolve_period("custom", "2003-01-01", "2004-12-31")
        self.assertIsNone(period_target(ds, past, "volume_target"))
        self.assertEqual(period_target(ds, resolve_period("mtd"), "volume_target"), Decimal("10000000"))
        start_year = ds.settings.coverage_start.astimezone(ds.tz).year
        jan = resolve_period("custom", f"{start_year}-01-01", f"{start_year}-01-31")
        self.assertEqual(period_target(ds, jan, "volume_target"), Decimal("10000000"))  # same year as go-live

    def test_forecast_leaves_out_stalled_deals(self):
        from .metrics import month_end_forecast

        f = month_end_forecast(load_dataset(self.ceo))
        self.assertIn("r1", f["excluded_stalled_ids"])  # 20 days in underwriting
        self.assertNotIn("r1", f["deal_ids"])
        self.assertEqual(f["completeness"]["excluded_stalled"], 1)

    def test_ae_pipelines(self):
        upsert_opportunity(opp("u1", stage="under_review", contact="c9"), make_ctx())
        rows = scorecards(load_dataset(self.ceo), resolve_period("mtd"))["pipelines"]
        self.assertEqual([r["ae"] for r in rows], ["Rod", "Unassigned"])  # a1 is funded, so not open
        rod = rows[0]
        self.assertEqual((rod["open"]["count"], rod["processing_pipeline"], rod["stalled"]["count"]), (1, 1, 1))
        self.assertEqual((rod["volume"], rod["volume_known"]), (200000.0, 1))
        self.assertEqual(rod["by_stage"][0]["stage_key"], "underwriting")
        self.assertTrue(rows[-1]["unassigned"])

    def test_scorecards_ranked_by_profit(self):
        rows = scorecards(load_dataset(self.ceo), resolve_period("mtd"))["rows"]
        self.assertEqual(rows[0]["ae"], "Anna")
        self.assertEqual(rows[0]["funded_count"], 1)
        self.assertEqual(rows[0]["volume"]["target"], 1_000_000.0)
        self.assertEqual(rows[0]["self_generated"]["self_generated"]["count"], 1)
        self.assertEqual(rows[0]["self_generated"]["company_assigned"]["count"], 0)


class IssueTests(DashboardDataMixin, TestCase):
    def setUp(self):
        self.build()

    def test_stalled_issue_lifecycle(self):
        refresh_issues()
        issue = DealIssue.objects.get(deal_id="r1", issue_type="stalled_stage")
        self.assertEqual(issue.severity, "critical")
        self.assertEqual(issue.status, "open")

        # Manual resolve holds while the condition persists.
        issue.status, issue.details = "resolved", {**issue.details, "hold": True}
        issue.save()
        refresh_issues()
        self.assertEqual(DealIssue.objects.filter(deal_id="r1", issue_type="stalled_stage").count(), 1)

        # Deal moves on → nothing re-opens and the hold clears.
        Deal.objects.filter(pk="r1").update(stage_key="clear_to_close", stage_index=9, last_stage_change_at=timezone.now())
        DealMilestone.objects.create(deal_id="r1", key="clear_to_close", reached_at=timezone.now())
        refresh_issues()
        issue.refresh_from_db()
        self.assertNotIn("hold", issue.details)

    def test_dormant_is_low_and_silent(self):
        from .models import Notification

        refresh_issues()  # baseline run: no notifications
        self.assertEqual(Notification.objects.count(), 0)
        upsert_opportunity(opp("old1", stage="term_sheet_sent", created=timezone.now() - timedelta(days=200),
                               stage_at=timezone.now() - timedelta(days=150), f_ae="Anna"), make_ctx())
        refresh_issues()
        issue = DealIssue.objects.get(deal_id="old1", issue_type="stalled_stage")
        self.assertEqual(issue.severity, "low")
        self.assertTrue(issue.details["dormant"])
        self.assertEqual(Notification.objects.filter(issue=issue).count(), 0)
        view = overview(load_dataset(self.ceo), resolve_period("mtd"))
        self.assertIn("old1", view["dormant"]["deal_ids"])
        self.assertNotIn("old1", view["intervention"]["deal_ids"])

    def test_missing_financials_on_funded_deal(self):
        Deal.objects.filter(pk="a1").update(origination_fee=None)
        refresh_issues()
        issue = DealIssue.objects.get(deal_id="a1", issue_type="missing_financials")
        self.assertEqual(issue.owner, self.leoma_p)


class ApiTests(DashboardDataMixin, TestCase):
    def setUp(self):
        self.build()
        self.client = APIClient()

    def login(self, email):
        resp = self.client.post("/api/dashboard/auth/login/", {"username": email, "password": "pw123456"}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {resp.json()['access']}")

    def test_requires_auth(self):
        self.assertEqual(self.client.get("/api/dashboard/overview/").status_code, 401)

    def test_role_modules(self):
        self.login("anna@x.com")
        me = self.client.get("/api/dashboard/me/").json()
        self.assertEqual(me["role"], "ae")
        self.assertEqual(self.client.get("/api/dashboard/overview/").status_code, 200)
        self.assertEqual(self.client.get("/api/dashboard/leaderboards/").status_code, 403)
        self.assertEqual(self.client.get("/api/dashboard/settings/").status_code, 403)
        self.assertEqual(self.client.get("/api/dashboard/deals/r1/").status_code, 404)  # not her deal
        self.assertEqual(self.client.get("/api/dashboard/deals/a1/").status_code, 200)

    def test_ceo_modules_and_drill(self):
        self.login("rod@x.com")
        for path in ("overview", "funnel", "loss", "scorecards", "leaderboards", "exceptions", "deals", "settings", "options", "status"):
            self.assertEqual(self.client.get(f"/api/dashboard/{path}/").status_code, 200, path)
        rows = self.client.post("/api/dashboard/deals/lookup/", {"ids": ["r1"]}, format="json").json()
        self.assertEqual(rows["count"], 1)
        self.assertEqual(self.client.get("/api/dashboard/leaderboards/?dimension=broker").status_code, 200)

    @mock.patch("dashboard.views._ghl_token", return_value="tok")
    @mock.patch("dashboard.ghl_client.create_contact_task", return_value={"id": "t1"})
    def test_task_assignment_rules(self, _task, _tok):
        self.login("anna@x.com")
        ok = self.client.post("/api/dashboard/deals/a1/tasks/", {"title": "Call borrower", "due_at": "2026-12-01", "assignee_id": self.leoma_p.id}, format="json")
        self.assertEqual(ok.status_code, 201, ok.content)
        self.assertTrue(ok.json()["synced_to_ghl"])
        self.assertTrue(_task.call_args.args[2].endswith("Z"))
        self.assertEqual(self.client.get("/api/dashboard/deals/?ordering=-funded").status_code, 200)
        outsider = DashboardProfile.objects.create(user=get_user_model().objects.create_user("x@x.com", password="pw123456"), role="processor", analyst_name="Mae")
        bad = self.client.post("/api/dashboard/deals/a1/tasks/", {"title": "x", "due_at": "2026-12-01", "assignee_id": outsider.id}, format="json")
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(self.leoma.dashboard_notifications.count(), 1)

    @mock.patch("dashboard.views._push_loss_to_ghl", return_value=False)
    def test_meta_validation(self, _push):
        self.login("rod@x.com")
        r = self.client.patch("/api/dashboard/deals/r1/meta/", {"paused": True}, format="json")
        self.assertEqual(r.status_code, 400)
        r = self.client.patch("/api/dashboard/deals/r1/meta/", {"loss_primary_reason": "Other"}, format="json")
        self.assertEqual(r.status_code, 400)
        r = self.client.patch("/api/dashboard/deals/r1/meta/", {"loss_primary_reason": "Rate or points", "recoverable": "yes"}, format="json")
        self.assertEqual(r.status_code, 200)

    @mock.patch("dashboard.views._push_loss_to_ghl", return_value=False)
    def test_loss_fields_follow_ghl(self, _push):
        from .metrics import loss_reason

        Deal.objects.filter(pk="r1").update(ghl_loss_reason="Other", ghl_loss_notes="")
        DealMeta.objects.update_or_create(deal_id="r1", defaults={"loss_primary_reason": "Rate or points"})
        deal = Deal.objects.get(pk="r1")
        self.assertEqual(loss_reason(deal), "Other")  # GHL wins over the dashboard value
        self.login("rod@x.com")
        meta = self.client.get("/api/dashboard/deals/r1/").json()["meta"]
        self.assertEqual(meta["loss_primary_reason"], "Other")
        # Saving the pre-filled form (GHL "Other" with no notes) must not block unrelated edits.
        r = self.client.patch("/api/dashboard/deals/r1/meta/", {**meta, "recoverable": "no"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        # A reason that only exists in the GHL dropdown is accepted when it is what GHL holds.
        Deal.objects.filter(pk="r1").update(ghl_loss_reason="Went silent", ghl_loss_notes="no reply")
        meta = self.client.get("/api/dashboard/deals/r1/").json()["meta"]
        self.assertEqual((meta["loss_primary_reason"], meta["loss_notes"]), ("Went silent", "no reply"))
        self.assertEqual(self.client.patch("/api/dashboard/deals/r1/meta/", meta, format="json").status_code, 200)
        # Choosing "Other" in the dashboard still needs notes.
        r = self.client.patch("/api/dashboard/deals/r1/meta/", {"loss_primary_reason": "Other", "loss_notes": ""}, format="json")
        self.assertEqual(r.status_code, 400)

    def test_change_own_password(self):
        self.login("leoma@x.com")
        url = "/api/dashboard/me/password/"
        self.assertEqual(self.client.post(url, {"current_password": "wrong", "new_password": "newpass123"}, format="json").status_code, 400)
        self.assertEqual(self.client.post(url, {"current_password": "pw123456", "new_password": "short"}, format="json").status_code, 400)
        self.assertEqual(self.client.post(url, {"current_password": "pw123456", "new_password": "pw123456"}, format="json").status_code, 400)
        self.assertEqual(self.client.post(url, {"current_password": "pw123456", "new_password": "newpass123"}, format="json").status_code, 200)
        self.leoma.refresh_from_db()
        self.assertTrue(self.leoma.check_password("newpass123"))
        self.client.credentials()
        self.assertEqual(self.client.post(url, {"current_password": "newpass123", "new_password": "other1234"}, format="json").status_code, 401)

    def test_settings_commission_rates_and_dormant_default(self):
        self.login("rod@x.com")
        s = self.client.get("/api/dashboard/settings/").json()
        self.assertEqual((s["company_sourced_commission_pct"], s["ae_sourced_commission_pct"], s["dormant_days"]), (30.0, 50.0, 30))
        ok = self.client.patch("/api/dashboard/settings/", {"ae_sourced_commission_pct": 45}, format="json")
        self.assertEqual(ok.json()["ae_sourced_commission_pct"], 45.0)
        bad = self.client.patch("/api/dashboard/settings/", {"company_sourced_commission_pct": 120}, format="json")
        self.assertEqual(bad.status_code, 400)

    def test_issue_resolve_requires_note(self):
        refresh_issues()
        issue = DealIssue.objects.get(deal_id="r1", issue_type="stalled_stage")
        self.login("rod@x.com")
        listed = self.client.get("/api/dashboard/exceptions/?status=active&period=mtd").json()
        self.assertEqual(listed["headline"]["deals"], 1)  # issue status must not filter deals
        self.assertEqual(self.client.patch(f"/api/dashboard/exceptions/{issue.id}/", {"action": "resolve"}, format="json").status_code, 400)
        r = self.client.patch(f"/api/dashboard/exceptions/{issue.id}/", {"action": "resolve", "resolution_note": "UW call booked"}, format="json")
        self.assertEqual(r.json()["status"], "resolved")
        r = self.client.patch(f"/api/dashboard/exceptions/{issue.id}/", {"action": "snooze", "snooze_reason": "x"}, format="json")
        self.assertEqual(r.status_code, 400)


class InviteAndPasswordResetTests(TestCase):
    """Invite / forgot-password links: GHL sends the email, the dashboard checks the link and sets the password."""

    def setUp(self):
        User = get_user_model()
        self.ceo = User.objects.create_user("rod@x.com", email="rod@x.com", password="pw123456")
        DashboardProfile.objects.create(user=self.ceo, role="ceo")
        self.client = APIClient()
        resp = self.client.post("/api/dashboard/auth/login/", {"username": "rod@x.com", "password": "pw123456"}, format="json")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {resp.json()['access']}")
        patcher = mock.patch("dashboard.invites.send_link", return_value="contact1")
        self.send = patcher.start()
        self.addCleanup(patcher.stop)

    def _link_parts(self, user, kind):
        from urllib.parse import parse_qs, urlparse

        from .invites import make_link

        q = parse_qs(urlparse(make_link(user, kind)).query)
        return {"kind": q["kind"][0], "uid": q["uid"][0], "token": q["token"][0]}

    def _create(self, **extra):
        body = {"email": "Anna@X.com", "first_name": "Anna", "role": "ae", "ae_name": "Anna", **extra}
        return self.client.post("/api/dashboard/team/", body, format="json")

    def test_create_with_invite_needs_no_password(self):
        resp = self._create(send_invite=True)
        self.assertEqual(resp.status_code, 201, resp.content)
        data = resp.json()
        self.assertFalse(data["has_password"])
        self.assertEqual(data["invite"], {"sent": True, "kind": "invite", "error": ""})
        user = get_user_model().objects.get(username="anna@x.com")
        self.assertFalse(user.has_usable_password())
        self.send.assert_called_once_with(user, "invite")

    def test_create_without_invite_still_needs_password(self):
        self.assertEqual(self._create().status_code, 400)
        self.assertEqual(self._create(password="pw123456").status_code, 201)
        self.send.assert_not_called()

    def test_invite_failure_keeps_the_user_and_reports_error(self):
        from .invites import InviteError

        self.send.side_effect = InviteError('The GHL contact field "Dashboard Invite Link" is missing.')
        resp = self._create(send_invite=True)
        self.assertEqual(resp.status_code, 201)
        self.assertFalse(resp.json()["invite"]["sent"])
        self.assertIn("missing", resp.json()["invite"]["error"])
        self.assertTrue(get_user_model().objects.filter(username="anna@x.com").exists())

    def test_resend_invite_ceo_only_and_reset_once_password_set(self):
        profile_id = self._create(send_invite=True).json()["id"]
        url = f"/api/dashboard/team/{profile_id}/invite/"
        self.assertEqual(self.client.post(url).json()["kind"], "invite")
        anna = get_user_model().objects.get(username="anna@x.com")
        anna.set_password("annapass1")
        anna.save()
        self.assertEqual(self.client.post(url).json()["kind"], "reset")
        other = APIClient()
        tok = other.post("/api/dashboard/auth/login/", {"username": "anna@x.com", "password": "annapass1"}, format="json").json()["access"]
        other.credentials(HTTP_AUTHORIZATION=f"Bearer {tok}")
        self.assertEqual(other.post(url).status_code, 403)

    def test_invite_link_sets_password_once(self):
        self._create(send_invite=True)
        anna = get_user_model().objects.get(username="anna@x.com")
        parts = self._link_parts(anna, "invite")
        url = "/api/dashboard/auth/set-password/"
        anon = APIClient()
        check = anon.post(url, parts, format="json")
        self.assertEqual(check.status_code, 200)
        self.assertEqual(check.json()["email"], "anna@x.com")
        self.assertEqual(anon.post(url, {**parts, "password": "short"}, format="json").status_code, 400)
        self.assertEqual(anon.post(url, {**parts, "password": "annapass1"}, format="json").status_code, 200)
        self.assertEqual(anon.post(url, {**parts, "password": "annapass2"}, format="json").status_code, 400)  # used
        login = anon.post("/api/dashboard/auth/login/", {"username": "anna@x.com", "password": "annapass1"}, format="json")
        self.assertEqual(login.status_code, 200)

    def test_bad_wrong_kind_and_expired_links_rejected(self):
        from .invites import TOKENS

        self.ceo.refresh_from_db()  # signing in (setUp) changed last_login, which old links depend on
        parts = self._link_parts(self.ceo, "reset")
        url = "/api/dashboard/auth/set-password/"
        anon = APIClient()
        self.assertEqual(anon.post(url, parts, format="json").status_code, 200)
        self.assertEqual(anon.post(url, {**parts, "token": parts["token"] + "x"}, format="json").status_code, 400)
        self.assertEqual(anon.post(url, {**parts, "kind": "invite"}, format="json").status_code, 400)
        self.assertEqual(anon.post(url, {**parts, "uid": "zzz"}, format="json").status_code, 400)
        later = TOKENS["reset"]._now() + timedelta(days=2)  # reset links last 1 day
        with mock.patch.object(TOKENS["reset"], "_now", return_value=later):
            self.assertEqual(anon.post(url, parts, format="json").status_code, 400)
        self.ceo.is_active = False
        self.ceo.save()
        self.assertEqual(anon.post(url, parts, format="json").status_code, 400)

    def test_forgot_password_same_answer_and_cooldown(self):
        url = "/api/dashboard/auth/forgot-password/"
        anon = APIClient()
        known = anon.post(url, {"email": "ROD@x.com"}, format="json")
        unknown = anon.post(url, {"email": "nobody@x.com"}, format="json")
        self.assertEqual(known.status_code, 200)
        self.assertEqual(known.json(), unknown.json())
        self.send.assert_called_once_with(self.ceo, "reset")
        anon.post(url, {"email": "rod@x.com"}, format="json")  # within the cooldown
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(anon.post(url, {"email": ""}, format="json").status_code, 400)

    def test_forgot_password_ignores_users_without_dashboard_access(self):
        get_user_model().objects.create_user("plain@x.com", email="plain@x.com", password="pw123456")
        APIClient().post("/api/dashboard/auth/forgot-password/", {"email": "plain@x.com"}, format="json")
        self.send.assert_not_called()

    def test_unexpected_ghl_failure_is_handled(self):
        self.send.side_effect = KeyError("boom")
        forgot = APIClient().post("/api/dashboard/auth/forgot-password/", {"email": "rod@x.com"}, format="json")
        self.assertEqual(forgot.status_code, 200)  # same answer as always, no 500
        created = self._create(send_invite=True)
        self.assertEqual(created.status_code, 201)
        self.assertFalse(created.json()["invite"]["sent"])
        self.assertEqual(created.json()["invite"]["error"], "Could not send the email. Please try again.")


class InviteGhlTests(TestCase):
    """What send_link does in GHL: link field first, then remove + add the trigger tag."""

    def test_send_link_writes_field_then_retriggers_tag(self):
        from . import invites

        user = get_user_model().objects.create_user("mae@x.com", password="pw123456")  # email only in the login
        account = SimpleNamespace(location_id="loc", access_token="tok")
        calls = []
        with mock.patch("documents.survey_opportunity.get_default_ghl_account", return_value=account), \
                mock.patch.object(invites, "list_location_custom_fields",
                                  return_value=[{"id": "f-reset", "name": "Dashboard Password Reset Link"}]), \
                mock.patch.object(invites, "lookup_duplicate_contact", return_value=None), \
                mock.patch.object(invites.requests, "post") as post, \
                mock.patch.object(invites, "update_contact_custom_fields",
                                  side_effect=lambda *a, **k: calls.append(("field", a[1][0]["id"]))), \
                mock.patch.object(invites, "_tags", side_effect=lambda m, c, t, tok: calls.append((m, tuple(t)))):
            post.return_value = mock.Mock(content=b"x", json=lambda: {"contact": {"id": "c9"}}, raise_for_status=lambda: None)
            self.assertEqual(invites.send_link(user, "reset"), "c9")
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["email"], "mae@x.com")
        self.assertEqual(payload["tags"], ["dashboard user"])  # tagged from creation, before any workflow runs
        self.assertEqual(calls, [
            ("field", "f-reset"),
            ("DELETE", ("dashboard-password-reset",)),
            ("POST", ("dashboard user", "dashboard-password-reset")),
        ])

    def test_missing_field_is_a_clear_error(self):
        from . import invites

        user = get_user_model().objects.create_user("mae@x.com", email="mae@x.com", password="pw123456")
        account = SimpleNamespace(location_id="loc", access_token="tok")
        with mock.patch("documents.survey_opportunity.get_default_ghl_account", return_value=account), \
                mock.patch.object(invites, "list_location_custom_fields", return_value=[]):
            with self.assertRaisesMessage(invites.InviteError, "Dashboard Invite Link"):
                invites.send_link(user, "invite")


class StallAlertTests(DashboardDataMixin, TestCase):
    """Rod (Nov 2026): one alert at 30 days stalled, 02 Processing only, AE + CEO, forward-only."""

    def setUp(self):
        self.build()
        self.now = timezone.now()
        CompanySettings.objects.filter(pk=1).update(stall_alerts_since=self.now - timedelta(days=5))

    def _add(self, opp_id, stage, days, ae=None):
        fields = {"f_ae": ae} if ae else {}
        upsert_opportunity(opp(opp_id, stage=stage, created=self.now - timedelta(days=days + 5),
                               stage_at=self.now - timedelta(days=days), contact=f"c_{opp_id}", **fields), make_ctx())

    def _alerts(self, deal_id):
        from .models import Notification

        return sorted(Notification.objects.filter(kind="stall_alert", deal_id=deal_id).values_list("recipient__username", flat=True))

    def test_who_gets_alerted_and_only_once(self):
        self._add("p1", "onboarded", 31, ae="Anna")  # hit 30 days yesterday → alert
        self._add("p2", "onboarded", 60, ae="Anna")  # hit 30 days before go-live → no alert
        self._add("p3", "qc_review", 31)  # no AE → CEO only
        self._add("p4", "onboarded", 31, ae="Kurt")  # AE without a login → CEO only
        self._add("l1", "under_review", 31, ae="Anna")  # 01 pipeline → no alert
        self._add("p5", "onboarded", 29, ae="Anna")  # not yet 30 days
        stats = refresh_issues()
        self.assertEqual(stats["stall_alerts"], 3)
        self.assertEqual(self._alerts("p1"), ["anna@x.com", "rod@x.com"])
        self.assertEqual(self._alerts("p2"), [])
        self.assertEqual(self._alerts("p3"), ["rod@x.com"])
        self.assertEqual(self._alerts("p4"), ["rod@x.com"])
        self.assertEqual(self._alerts("l1"), [])
        self.assertEqual(self._alerts("p5"), [])
        self.assertEqual(refresh_issues()["stall_alerts"], 0)  # never twice
        self.assertEqual(self._alerts("p1"), ["anna@x.com", "rod@x.com"])

    def test_paused_loans_are_not_alerted(self):
        self._add("p1", "onboarded", 31, ae="Anna")
        DealMeta.objects.create(deal_id="p1", paused=True, pause_review_date=date.today() + timedelta(days=10))
        refresh_issues()
        self.assertEqual(self._alerts("p1"), [])

    def test_first_run_without_start_date_starts_now(self):
        CompanySettings.objects.filter(pk=1).update(stall_alerts_since=None)
        self._add("p1", "onboarded", 31, ae="Anna")
        self.assertEqual(refresh_issues()["stall_alerts"], 0)
        self.assertIsNotNone(CompanySettings.load().stall_alerts_since)

    def test_stalled_issue_no_longer_notifies_but_no_ae_is_flagged(self):
        from .models import Notification

        refresh_issues()  # baseline
        self._add("p6", "onboarded", 10)  # stalled (over the 7-day stage limit), no AE
        refresh_issues()
        self.assertTrue(DealIssue.objects.filter(deal_id="p6", issue_type="stalled_stage").exists())
        self.assertTrue(DealIssue.objects.filter(deal_id="p6", issue_type="no_ae", status="open").exists())
        self.assertFalse(Notification.objects.filter(kind="issue_opened", deal_id="p6").exists())
        self.assertFalse(DealIssue.objects.filter(deal_id="r1", issue_type="no_ae").exists())  # has an AE
        self.assertFalse(DealIssue.objects.filter(deal_id="a1", issue_type="no_ae").exists())  # funded

    def test_stalled_owner_is_ae_on_02(self):
        refresh_issues()
        issue = DealIssue.objects.get(deal_id="r1", issue_type="stalled_stage")
        self.assertEqual(issue.owner.user, self.ceo)  # Rod is r1's AE


class LoanStallTaskTests(DashboardDataMixin, TestCase):
    """Rod (Nov 2026): 01 loans stalled 30 days → GHL task for the Loan Analyst (Mae / Leoma), forward-only."""

    def setUp(self):
        from .models import GHLUser

        self.build()
        self.now = timezone.now()
        CompanySettings.objects.filter(pk=1).update(loan_stall_alerts_since=self.now - timedelta(days=5))
        GHLUser.objects.create(ghl_id="g_mae", name="Mae A")
        GHLUser.objects.create(ghl_id="g_leoma", name="Leoma B")
        # Mae and Leoma are the Loan Analysts on older (closed) 01 loans.
        upsert_opportunity(opp("old1", stage="under_review", status="lost", f_an="Mae"), make_ctx())
        upsert_opportunity(opp("old2", stage="under_review", status="lost", f_an="Leoma"), make_ctx())
        self.token = mock.patch("dashboard.issues._ghl_token", return_value="tok")
        self.token.start()
        self.addCleanup(self.token.stop)

    def _add(self, opp_id, stage, days, analyst=None):
        fields = {"f_an": analyst} if analyst else {}
        upsert_opportunity(opp(opp_id, stage=stage, created=self.now - timedelta(days=days + 5),
                               stage_at=self.now - timedelta(days=days), contact=f"c_{opp_id}", **fields), make_ctx())

    def _tasks(self, create):
        return sorted((c.args[0], c.kwargs["assigned_to"]) for c in create.call_args_list)

    def test_analyst_gets_a_task_once(self):
        self._add("l1", "under_review", 31, analyst="Mae")  # → Mae
        self._add("l2", "under_review", 31, analyst="Leoma")  # → Leoma
        self._add("l3", "under_review", 31)  # no analyst → both
        self._add("l4", "under_review", 60, analyst="Mae")  # hit 30 days before go-live → nothing
        self._add("l5", "under_review", 29, analyst="Mae")  # not yet 30 days
        self._add("p1", "onboarded", 31, analyst="Mae")  # 02 loan → not a 01 task
        with mock.patch("dashboard.ghl_client.create_contact_task", return_value={"id": "t1"}) as create:
            stats = refresh_issues()
            self.assertEqual(stats["loan_stall_tasks"], 3)
            self.assertEqual(self._tasks(create), [("c_l1", "g_mae"), ("c_l2", "g_leoma"), ("c_l3", "g_leoma"), ("c_l3", "g_mae")])
            self.assertIn("Stalled 31 days", create.call_args_list[0].args[1])
            bodies = {c.args[0]: c.kwargs["body"] for c in create.call_args_list}
            self.assertNotIn("every Loan Analyst", bodies["c_l1"])
            self.assertIn("No Loan Analyst is set", bodies["c_l3"])
            create.reset_mock()
            self.assertEqual(refresh_issues()["loan_stall_tasks"], 0)  # never twice
            create.assert_not_called()
        from .models import Notification

        self.assertFalse(Notification.objects.filter(kind="stall_alert", deal_id__in=["l1", "l2", "l3"]).exists())  # Rod not alerted

    def test_unknown_analyst_goes_to_everyone(self):
        self._add("l1", "under_review", 31, analyst="Cara")  # not a GHL user
        with mock.patch("dashboard.ghl_client.create_contact_task", return_value={}) as create:
            refresh_issues()
            self.assertEqual(self._tasks(create), [("c_l1", "g_leoma"), ("c_l1", "g_mae")])
            self.assertIn("(Cara) has no GHL user", create.call_args_list[0].kwargs["body"])

    def test_ghl_failure_is_retried_next_run(self):
        self._add("l1", "under_review", 31, analyst="Mae")
        with mock.patch("dashboard.ghl_client.create_contact_task", side_effect=RuntimeError("GHL down")):
            self.assertEqual(refresh_issues()["loan_stall_tasks"], 0)
        with mock.patch("dashboard.ghl_client.create_contact_task", return_value={"id": "t1"}) as create:
            self.assertEqual(refresh_issues()["loan_stall_tasks"], 1)
            self.assertEqual(self._tasks(create), [("c_l1", "g_mae")])

    def test_paused_and_first_run_are_skipped(self):
        self._add("l1", "under_review", 31, analyst="Mae")
        DealMeta.objects.create(deal_id="l1", paused=True, pause_review_date=date.today() + timedelta(days=10))
        CompanySettings.objects.filter(pk=1).update(loan_stall_alerts_since=None)
        self._add("l2", "under_review", 31, analyst="Mae")
        with mock.patch("dashboard.ghl_client.create_contact_task", return_value={}) as create:
            self.assertEqual(refresh_issues()["loan_stall_tasks"], 0)  # paused + start date set to now
            create.assert_not_called()
        self.assertIsNotNone(CompanySettings.load().loan_stall_alerts_since)


class DealEditTests(DashboardDataMixin, TestCase):
    """Rod (Nov 2026): CEO, AE and processor can edit Total Loan Amount, AE and Opportunity Value."""

    def setUp(self):
        self.build()
        self.client = APIClient()
        ctx = SimpleNamespace(ae_options=["Rod", "Anna", "Kurt"], known_aes={"anna": "Anna", "rod": "Rod"}, token="tok",
                              field_names={"f_ae": "Account Executive", "f_amt": "Total Loan Amount"})
        self.addCleanup(mock.patch.stopall)
        mock.patch("dashboard.sync.build_context", return_value=ctx).start()
        self.ghl = mock.patch("dashboard.ghl_client.update_opportunity", return_value={}).start()

    def login(self, user):
        tok = self.client.post("/api/dashboard/auth/login/", {"username": user.username, "password": "pw123456"}, format="json").json()["access"]
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {tok}")

    def patch(self, deal_id, body):
        return self.client.patch(f"/api/dashboard/deals/{deal_id}/fields/", body, format="json")

    def test_ceo_edits_all_three_and_history_shows_who(self):
        self.login(self.ceo)
        self.assertEqual(self.client.get("/api/dashboard/deals/r1/fields/").json()["ae_options"], ["Rod", "Anna", "Kurt"])
        resp = self.patch("r1", {"ae": "anna", "total_loan_amount": "$250,000", "monetary_value": 5000})
        self.assertEqual(resp.status_code, 200, resp.content)
        kwargs = self.ghl.call_args.kwargs
        self.assertEqual(kwargs["monetary_value"], Decimal("5000.00"))
        self.assertEqual(kwargs["custom_fields"], [{"id": "f_ae", "field_value": "Anna"}, {"id": "f_amt", "field_value": 250000.0}])
        deal = Deal.objects.get(pk="r1")
        self.assertEqual((deal.ae_name, deal.total_loan_amount, deal.monetary_value), ("Anna", Decimal("250000.00"), Decimal("5000.00")))
        data = resp.json()
        self.assertEqual(data["changed"], ["ae", "monetary_value", "total_loan_amount"])
        mine = [e for e in data["events"] if e["source"] == "dashboard"]
        self.assertEqual({e["kind"] for e in mine}, {"ae_change", "loan_amount_change", "value_change"})
        self.assertTrue(all(e["by"] == "rod@x.com" for e in mine))
        amount = next(e for e in mine if e["kind"] == "loan_amount_change")
        self.assertEqual((amount["from"], amount["to"]), ("$200,000.00", "$250,000.00"))

    def test_unchanged_values_do_not_call_ghl(self):
        self.login(self.ceo)
        resp = self.patch("r1", {"ae": "Rod", "total_loan_amount": "200000"})
        self.assertEqual(resp.json()["changed"], [])
        self.ghl.assert_not_called()

    def test_who_can_edit(self):
        self.login(self.anna)
        self.assertEqual(self.patch("r1", {"monetary_value": 1}).status_code, 404)  # not her loan
        self.assertTrue(self.patch("a1", {"monetary_value": 1}).json()["visible"])
        self.login(self.leoma)  # processor on a1
        self.assertEqual(self.patch("a1", {"monetary_value": 2}).status_code, 200)
        analyst = get_user_model().objects.create_user("mae@x.com", password="pw123456")
        DashboardProfile.objects.create(user=analyst, role="analyst", analyst_name="Mae")
        self.login(analyst)
        self.assertEqual(self.patch("a1", {"monetary_value": 3}).status_code, 403)
        self.assertFalse(self.client.get("/api/dashboard/deals/a1/").json()["can_edit_fields"])

    def test_bad_values_rejected(self):
        self.login(self.ceo)
        for body in ({"ae": "Bob"}, {"total_loan_amount": "-5"}, {"monetary_value": "abc"}, {"monetary_value": ""},
                     {"total_loan_amount": "1.234"}, {"monetary_value": "NaN"}):
            self.assertEqual(self.patch("r1", body).status_code, 400, body)
        self.ghl.assert_not_called()

    def test_ghl_failure_changes_nothing(self):
        import requests

        self.ghl.side_effect = requests.HTTPError("422")
        self.login(self.ceo)
        resp = self.patch("r1", {"monetary_value": 7000})
        self.assertEqual(resp.status_code, 502)
        self.assertIsNone(Deal.objects.get(pk="r1").monetary_value)
        self.assertFalse(DealEvent.objects.filter(deal_id="r1", source="dashboard").exists())

    def test_setting_ae_clears_no_ae_flag(self):
        upsert_opportunity(opp("p3", stage="qc_review", stage_at=timezone.now() - timedelta(days=2), contact="c3"), make_ctx())
        refresh_issues()
        self.login(self.ceo)
        row = self.client.post("/api/dashboard/deals/lookup/", {"ids": ["p3"]}, format="json").json()["results"][0]
        self.assertTrue(row["no_ae"])
        self.assertEqual(self.patch("p3", {"ae": "Kurt"}).status_code, 200)
        self.assertEqual(DealIssue.objects.get(deal_id="p3", issue_type="no_ae").status, "resolved")

    def test_ae_handing_loan_away_is_told_it_left_their_list(self):
        self.login(self.anna)
        resp = self.patch("a1", {"ae": "Kurt"})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertFalse(resp.json()["visible"])
        self.assertEqual(self.client.get("/api/dashboard/deals/a1/").status_code, 404)
