from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from . import engine
from .changes import diff_configs
from .models import ActivityLog, Product, Quote, TermsheetProfile
from .products import default_products
from .services import seed_products

User = get_user_model()


def _close(a, b):
    return isinstance(a, (int, float)) and abs(a - b) <= 1e-6 * max(1, abs(b))


class EngineTests(TestCase):
    def ev(self, formula, **rows):
        return engine.Evaluator({"x": formula, **rows}).get("x")

    def test_arithmetic_and_precedence(self):
        self.assertEqual(self.ev("=1+2*3^2"), 19)
        self.assertEqual(self.ev("=-2^2"), 4)  # Excel: unary minus binds first
        self.assertEqual(self.ev("=50%"), 0.5)
        self.assertEqual(self.ev('="a"&1'), "a1")

    def test_blank_and_text_rules(self):
        self.assertEqual(self.ev("=b+1", b=None), 1)
        self.assertTrue(self.ev('=b=""', b=None))
        self.assertTrue(self.ev('="ABC"="abc"'))
        self.assertEqual(self.ev('=MAX(" ", 3, 2)'), 3)

    def test_errors_and_catching(self):
        with self.assertRaises(engine.FormulaError):
            self.ev("=IFS(FALSE, 1)")
        self.assertTrue(self.ev("=ISERROR(1/0)"))
        self.assertEqual(self.ev("=IFERROR(1/0, 7)"), 7)
        with self.assertRaises(engine.FormulaError):
            engine.Evaluator({"a": "=b", "b": "=a"}).get("a")

    def test_pmt_matches_excel(self):
        self.assertTrue(_close(self.ev("=PMT(6.5/100/12,360,120000,0)*-1"), 758.4816282))

    def test_table_lookup(self):
        tables = {"m": {"columns": [{"key": "a"}], "rows": [{"key": "FF Refi", "a": 5}]}}
        ev = engine.Evaluator({"x": '=TABLE("m","ff refi ","a")'}, tables)
        self.assertEqual(ev.get("x"), 5)


TABLES = {
    # Deliberately not sorted: tier lookups must not depend on row order.
    "fico_grid": {
        "columns": [{"key": "min_fico"}, {"key": "addon"}],
        "rows": [
            {"key": "Tier B", "min_fico": 700, "addon": 0.75},
            {"key": "Tier D", "min_fico": 0, "addon": 2},
            {"key": "Tier A", "min_fico": 740, "addon": 0.25},
            {"key": "Tier C", "min_fico": 660, "addon": 1.25},
        ],
    },
    "fees": {
        "columns": [{"key": "type"}, {"key": "amount"}],
        "rows": [
            {"key": "Title", "type": "Closing", "amount": 100},
            {"key": "Appraisal", "type": "closing", "amount": 250},
            {"key": "Servicing", "type": "Monthly", "amount": 40},
            {"key": "Other", "type": "Closing"},
        ],
    },
}


class FunctionTests(TestCase):
    """New functions, checked against what Excel returns for the same formula."""

    def ev(self, formula):
        return engine.Evaluator({"x": formula}, TABLES, today=__import__("datetime").date(2026, 12, 1)).get("x")

    def assertFormula(self, formula, expected):
        got = self.ev(formula)
        if isinstance(expected, float) or isinstance(expected, int) and not isinstance(expected, bool):
            self.assertTrue(_close(got, expected), f"{formula} -> {got!r}, expected {expected!r}")
        else:
            self.assertEqual(got, expected, formula)

    def assertError(self, formula, code):
        with self.assertRaises(engine.FormulaError) as ctx:
            self.ev(formula)
        self.assertEqual(ctx.exception.code, code, formula)

    def test_rounding_matches_excel(self):
        for f, want in [("=ROUND(1.005,2)", 1.01), ("=ROUND(2.5,0)", 3), ("=ROUND(-2.5,0)", -3),
                        ("=ROUND(1234.5,-2)", 1200), ("=ROUNDUP(3.141,2)", 3.15), ("=ROUNDUP(-3.141,2)", -3.15),
                        ("=ROUNDDOWN(3.149,2)", 3.14), ("=ROUNDDOWN(-3.149,2)", -3.14), ("=INT(-2.5)", -3),
                        ("=CEILING(1234,100)", 1300), ("=FLOOR(1234,100)", 1200), ("=CEILING(0.123,0.05)", 0.15),
                        ("=MOD(-3,2)", 1), ("=MOD(3,-2)", -1), ("=POWER(2,10)", 1024), ("=SQRT(16)", 4)]:
            self.assertFormula(f, want)
        self.assertError("=MOD(5,0)", "#DIV/0!")
        self.assertError("=SQRT(-1)", "#NUM!")

    def test_statistics(self):
        self.assertFormula('=AVERAGE(1,2," ")', 1.5)
        self.assertFormula("=MEDIAN(1,3,2,4)", 2.5)
        self.assertFormula('=COUNT(1,"a",2,TRUE)', 2)
        self.assertError('=AVERAGE("a")', "#DIV/0!")

    def test_text(self):
        for f, want in [('=LEFT("Philadelphia",5)', "Phila"), ('=LEFT("abc")', "a"), ('=RIGHT("TX 76707",5)', "76707"),
                        ('=MID("abcdef",2,3)', "bcd"), ('=LEN("abc")', 3), ('=TRIM("  a   b ")', "a b"),
                        ('=PROPER("john smith")', "John Smith"), ('=UPPER("ab")', "AB"), ('=LOWER("AB")', "ab"),
                        ('=VALUE("1,500")', 1500), ('=ISTEXT("a")', True), ("=ISTEXT(5)", False)]:
            self.assertFormula(f, want)

    def test_choose_and_switch(self):
        self.assertFormula('=CHOOSE(2,"a","b","c")', "b")
        self.assertFormula('=CHOOSE(1,"ok",1/0)', "ok")  # only the chosen value is calculated
        self.assertFormula('=SWITCH("ARM","Fixed",1,"arm",2,0)', 2)
        self.assertFormula('=SWITCH("x","a",1,99)', 99)
        self.assertError('=SWITCH("x","a",1)', "#N/A")
        self.assertError('=CHOOSE(4,"a","b")', "#VALUE!")

    def test_dates(self):
        for f, want in [("=DATE(2026,14,1)", "2027-02-01"), ("=DATE(2026,1,32)", "2026-02-01"),
                        ('=EDATE("2026-01-31",1)', "2026-02-28"), ('=EDATE("2024-03-31",-1)', "2024-02-29"),
                        ('=DAYS("2026-03-01","2026-02-01")', 28), ("=YEAR(TODAY())", 2026), ("=MONTH(TODAY())", 12),
                        ('=DAY("2026-05-17")', 17), ("=DAYS(EDATE(TODAY(),12),TODAY())", 365)]:
            self.assertFormula(f, want)
        self.assertError('=YEAR("soon")', "#VALUE!")

    def test_lookup_table(self):
        lt = 'LOOKUP_TABLE("fico_grid","min_fico",{},"addon",{})'
        self.assertFormula("=" + lt.format(685, 1), 1.25)   # tier: largest min_fico <= 685
        self.assertFormula("=" + lt.format(740, 1), 0.25)
        self.assertFormula("=" + lt.format(600, 1), 2)
        self.assertFormula("=" + lt.format(685, -1), 0.75)  # smallest min_fico >= 685
        self.assertFormula("=" + lt.format(700, 0), 0.75)   # exact
        self.assertError("=" + lt.format(701, 0), "#N/A")
        self.assertError("=" + lt.format(800, -1), "#N/A")
        self.assertFormula('=LOOKUP_TABLE("fico_grid","key","tier b","addon")', 0.75)  # row name, any case
        self.assertFormula('=LOOKUP_TABLE("fico_grid","min_fico",650,"key",1)', "Tier D")  # return the row name
        self.assertError('=LOOKUP_TABLE("fico_grid","nope",1,"addon")', "#REF!")
        self.assertError('=LOOKUP_TABLE("missing","min_fico",1,"addon")', "#REF!")
        self.assertError('=LOOKUP_TABLE("fico_grid","min_fico",1,"addon",2)', "#VALUE!")

    def test_if_table_functions(self):
        self.assertFormula('=SUMIF_TABLE("fees","type","closing","amount")', 350)   # text ignores case, blank skipped
        self.assertFormula('=COUNTIF_TABLE("fees","type","Closing")', 3)
        self.assertFormula('=COUNTIF_TABLE("fees","amount",">=100")', 2)
        self.assertFormula('=COUNTIF_TABLE("fees","amount","100")', 1)   # "100" matches the number 100
        self.assertFormula('=COUNTIF_TABLE("fees","amount","<>100")', 3)  # includes the blank amount
        self.assertFormula('=COUNTIF_TABLE("fees","amount","")', 1)       # blank cells
        self.assertFormula('=SUMIF_TABLE("fees","amount",">50","amount")', 350)  # 100 + 250; 40 is excluded
        self.assertFormula('=AVERAGEIF_TABLE("fees","type","Closing","amount")', 175)
        self.assertError('=AVERAGEIF_TABLE("fees","type","None","amount")', "#DIV/0!")

    def test_table_validation(self):
        bad = {"steps": [], "tables": {
            "my grid": {"columns": [{"key": "a"}, {"key": "a"}, {"key": "key"}], "rows": [{"key": "X"}, {"key": "x"}, {}]},
        }}
        text = " | ".join(engine.validate_config(bad))
        for part in ["letters, digits and _", "used twice", "reserved", "appears twice", "has no name"]:
            self.assertIn(part, text)
        self.assertEqual(engine.validate_config({"steps": [], "tables": TABLES}), [])


class ExcelParityTests(TestCase):
    """Each calculator reproduces the values cached in its Excel file."""

    def test_all_products_match_excel(self):
        for spec in default_products():
            with self.subTest(product=spec["key"]):
                self.assertEqual(engine.validate_config(spec["config"]), [])
                result = engine.calculate(spec["config"], spec["sample"]["inputs"])
                for key, expected in spec["sample"]["expected"].items():
                    got = result["values"].get(key)
                    if isinstance(expected, str):
                        self.assertEqual(got, expected, key)
                    else:
                        self.assertTrue(_close(got, expected), f"{key}: {got} != {expected} ({result['errors'].get(key)})")
                for key, expected in spec["sample"].get("expected_labels", {}).items():
                    self.assertEqual(result["labels"].get(key), expected, key)

    def test_matches_independent_excel_engine(self):
        """
        seed/excel_golden.json: 150 random deals whose results were calculated from Rod's original .xlsx
        files by the independent `formulas` library (not this app's engine). Every default calculator
        must give the same answers.
        """
        import json
        from pathlib import Path

        golden = json.loads((Path(__file__).parent / "seed" / "excel_golden.json").read_text(encoding="utf-8"))
        specs = {s["key"]: s for s in default_products()}
        checked = 0
        for key, cases in golden.items():
            for i, case in enumerate(cases):
                # Rod's Excel files had a fixed minimum origination fee per calculator; the app now takes it per
                # deal (Minimum Fee box). The sample carries each file's old minimum.
                inputs = {"min_fee_in": specs[key]["sample"]["inputs"].get("min_fee_in"), **case["inputs"]}
                result = engine.calculate(specs[key]["config"], inputs)
                for row_key, (kind, want) in case["expected"].items():
                    with self.subTest(product=key, case=i, row=row_key):
                        if kind == "err":
                            self.assertEqual(result["errors"].get(row_key, "").split(" ")[0], want)
                        else:
                            got = result["values"].get(row_key)
                            if isinstance(want, (int, float)) and not isinstance(want, bool):
                                self.assertTrue(_close(got, want), f"{got!r} != {want!r}")
                            elif want in (None, ""):
                                self.assertIn(got, (None, ""))
                            else:
                                self.assertEqual(" ".join(str(got).split()), " ".join(str(want).split()))
                    checked += 1
        self.assertGreater(checked, 5000)

    def test_new_construction_needs_residential_like_the_excel(self):
        """In the Excel the "New Construction" dropdown cell is blank unless the asset is Residential."""
        spec = next(s for s in default_products() if s["key"] == "bridge_ltc")
        mf = engine.calculate(spec["config"], {"loan_type": "New Construction", "asset_type": "MultiFamily/Mixed Use",
                                               "state": "OH", "fico": 700, "experience": 4})
        self.assertIn("rehab_budget", mf["hidden"])              # Excel label is blank
        self.assertEqual(mf["labels"]["as_is_value"], "As-Is Value")
        self.assertTrue(mf["errors"]["chk_state"].startswith("#N/A"))  # no matrix row, as in the Excel IFS
        res = engine.calculate(spec["config"], {"loan_type": "New Construction", "asset_type": "Residential"})
        self.assertEqual(res["labels"]["rehab_budget"], "Construction Budget")
        self.assertEqual(res["labels"]["as_is_value"], "Land Value")

    def test_hidden_rows_follow_loan_type(self):
        spec = next(s for s in default_products() if s["key"] == "bridge_ltc")
        result = engine.calculate(spec["config"], {"loan_type": "Refinance Bridge"})
        self.assertIn("arv", result["hidden"])
        self.assertEqual(result["labels"]["emd_or_mortgage"], "Mortgage Balance")


class ChangesTests(TestCase):
    """The History tab's “what changed” list."""

    def setUp(self):
        self.base = next(s for s in default_products() if s["key"] == "bridge_ltc")["config"]

    def edited(self, fn):
        import copy

        cfg = copy.deepcopy(self.base)
        fn(cfg)
        return diff_configs(self.base, cfg)

    def row(self, cfg, key):
        return next(r for s in cfg["steps"] for r in s["rows"] if r.get("key") == key)

    def test_no_change_no_entries(self):
        self.assertEqual(diff_configs(self.base, self.base), [])

    def test_formula_label_and_cell_changes_are_listed(self):
        def edit(cfg):
            self.row(cfg, "orig_fee")["formula"] = "=MAX(orig_points*total_loan/100,3000)"
            self.row(cfg, "state")["label"] = "Property State"
            cfg["tables"]["loan_matrix"]["rows"][0]["ltc1"] = 72.5
            cfg["lists"]["program"]["options"] = ["FF", "ResCap"]

        changes = {c["what"]: c for c in self.edited(edit)}
        fee = changes["Formula of “Origination Fee (orig_fee)”"]
        self.assertEqual((fee["area"], fee["old"], fee["new"]),
                         ("CALC", "=MAX(orig_points*total_loan/100,min_fee)", "=MAX(orig_points*total_loan/100,3000)"))
        self.assertEqual(changes["Label of “Property State (state)”"]["old"], "State")
        cell = changes["FF Acq › LTC/V 1"]
        self.assertEqual((cell["area"], cell["old"], cell["new"]), ("Pricing table: LOAN MATRIX", 70.0, 72.5))
        self.assertEqual(changes["Choices of “Program”"]["new"], "FF, ResCap")
        self.assertEqual(len(changes), 4)

    def test_dropdown_list_named_without_excel_cells(self):
        old = {"lists": {"io_term": {"label": "Interest Only Term (Sheet3 B6:B7)", "options": [120, 0]}}}
        new = {"lists": {"io_term": {"label": "Interest Only Term (Sheet3 B6:B7)", "options": [120, 60, 0]}}}
        self.assertEqual([c["what"] for c in diff_configs(old, new)], ["Choices of “Interest Only Term”"])

    def test_format_type_and_dropdown_changes_use_plain_names(self):
        lists = {"io_term": {"label": "Interest Only Term (Sheet3 B6:B7)", "options": [120, 0]}}

        def cfg(fmt, typ, lst):
            return {"lists": lists, "steps": [{"key": "s", "title": "Sheet2", "rows": [
                {"kind": "formula", "key": "fee", "label": "Fee", "formula": "=1", "format": fmt},
                {"kind": "input", "key": "io", "label": "IO", "type": typ, "list": lst}]}]}

        got = {c["what"]: (c["old"], c["new"]) for c in diff_configs(cfg("currency", "number", None),
                                                                     cfg("percent2", "checkbox", "io_term"))}
        self.assertEqual(got["Format of “Fee (fee)”"], ("$ amount", "Percent 0.00%"))
        self.assertEqual(got["Input type of “IO (io)”"], ("Number", "Tick box"))
        self.assertEqual(got["Dropdown of “IO (io)”"], (None, "Interest Only Term"))

    def test_added_deleted_and_moved_rows(self):
        def edit(cfg):
            rows = cfg["steps"][0]["rows"]
            rows.append({"kind": "formula", "key": "fee_x", "label": "Fee X", "formula": "=1"})
            rows[:] = [r for r in rows if r.get("key") != "entity"]
            rows[1], rows[2] = rows[2], rows[1]
            cfg["tables"]["fico"] = {"label": "FICO Grid", "columns": [{"key": "a"}], "rows": [{"key": "A"}]}

        whats = [c["what"] for c in self.edited(edit)]
        self.assertIn("Added formula row “Fee X (fee_x)”", whats)
        self.assertIn("Deleted input row “Entity (entity)”", whats)
        self.assertIn("Row order changed", whats)
        self.assertIn("Added table", whats)


class ApiTests(TestCase):
    def setUp(self):
        seed_products()
        self.admin = User.objects.create_user("ts_admin", password="pass12345")
        TermsheetProfile.objects.create(user=self.admin, role="admin")
        self.analyst = User.objects.create_user("ts_analyst", password="pass12345")
        TermsheetProfile.objects.create(user=self.analyst, role="analyst")
        self.client = APIClient()

    def login(self, username):
        res = self.client.post("/api/termsheet/auth/login/", {"username": username, "password": "pass12345"},
                               format="json")
        self.assertEqual(res.status_code, 200, res.content)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {res.json()['access']}")
        return res.json()

    def test_dashboard_users_cannot_sign_in(self):
        User.objects.create_user("dash", password="pass12345")
        res = self.client.post("/api/termsheet/auth/login/", {"username": "dash", "password": "pass12345"},
                               format="json")
        self.assertEqual(res.status_code, 401)
        # A dashboard-style token (no term sheet claim) is refused even for a term sheet user.
        token = RefreshToken.for_user(self.admin).access_token
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(self.client.get("/api/termsheet/products/").status_code, 403)

    def test_login_records_last_login(self):
        self.assertIsNone(self.analyst.last_login)
        self.login("ts_analyst")
        self.analyst.refresh_from_db()
        self.assertIsNotNone(self.analyst.last_login)
        users = {u["username"]: u for u in self.login("ts_admin") and self.client.get("/api/termsheet/users/").json()}
        self.assertIsNotNone(users["ts_analyst"]["last_login"])
        # A refused login does not count.
        User.objects.filter(pk=self.analyst.pk).update(last_login=None)
        self.client.post("/api/termsheet/auth/login/", {"username": "ts_analyst", "password": "wrong-pass"}, format="json")
        self.analyst.refresh_from_db()
        self.assertIsNone(self.analyst.last_login)

    def test_calculate_and_save_quote(self):
        self.login("ts_analyst")
        products = self.client.get("/api/termsheet/products/").json()
        self.assertEqual(len(products), 6)
        spec = next(s for s in default_products() if s["key"] == "dscr_purchase")
        res = self.client.post("/api/termsheet/products/dscr_purchase/calculate/",
                               {"inputs": spec["sample"]["inputs"]}, format="json")
        self.assertTrue(_close(res.json()["values"]["ts_cash"], 35595))
        res = self.client.post("/api/termsheet/quotes/", {"product": "dscr_purchase", "title": "Test",
                                                          "inputs": spec["sample"]["inputs"]}, format="json")
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.json()["summary"]["loan_amount"], 120000)

    def test_only_admin_edits_and_versions_are_kept(self):
        self.login("ts_analyst")
        p = self.client.get("/api/termsheet/products/dscr_purchase/").json()
        self.assertEqual(self.client.put("/api/termsheet/products/dscr_purchase/", {"config": p["config"]},
                                         format="json").status_code, 403)
        quote = Quote.objects.create(product=Product.objects.get(key="dscr_purchase"),
                                     version=Product.objects.get(key="dscr_purchase").versions.get(version=1),
                                     inputs={"purchase_price": 100000, "ltv": 0.5, "orig_points": 1,
                                             "min_fee_in": 1000})
        self.login("ts_admin")
        config = p["config"]
        for step in config["steps"]:
            for row in step["rows"]:
                if row.get("key") == "orig_fee":
                    row["formula"] = "=loan_amount*orig_points/100"
        bad = {**config, "steps": [{"key": "s", "rows": [{"kind": "formula", "key": "a", "formula": "=nope+1"}]}]}
        res = self.client.put("/api/termsheet/products/dscr_purchase/", {"config": bad}, format="json")
        self.assertEqual(res.status_code, 400)
        res = self.client.put("/api/termsheet/products/dscr_purchase/", {"config": config, "note": "no minimum"},
                              format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["version"], 2)
        # The old quote still prices with version 1 (minimum fee 1000), new calculations use version 2.
        old = self.client.get(f"/api/termsheet/quotes/{quote.pk}/").json()
        self.assertEqual(old["result"]["values"]["orig_fee"], 1000)
        new = self.client.post("/api/termsheet/products/dscr_purchase/calculate/",
                               {"inputs": {"purchase_price": 10000, "ltv": 0.5, "orig_points": 1}}, format="json")
        self.assertEqual(new.json()["values"]["orig_fee"], 50)
        self.assertEqual(len(self.client.get("/api/termsheet/products/dscr_purchase/versions/").json()), 2)
        # Saving the old quote again moves it to the current formulas.
        res = self.client.put(f"/api/termsheet/quotes/{quote.pk}/", {"title": "Re-priced"}, format="json")
        self.assertEqual(res.json()["version"], 2)
        self.assertEqual(res.json()["result"]["values"]["orig_fee"], 500)

    def test_renamed_key_keeps_saved_values_and_history(self):
        """The editor renames purchase_price -> price everywhere and records it in renamed_keys."""
        import re

        self.login("ts_analyst")
        quote = self.client.post("/api/termsheet/quotes/", {"product": "dscr_purchase",
                                 "inputs": {"purchase_price": 200000, "ltv": 0.75}}, format="json").json()
        self.assertEqual(quote["result"]["values"]["loan_amount"], 150000)

        self.login("ts_admin")
        config = self.client.get("/api/termsheet/products/dscr_purchase/").json()["config"]
        for step in config["steps"]:
            for row in step["rows"]:
                if row.get("key") == "purchase_price":
                    row["key"], row["label"] = "price", "Price"
                for field in ("formula", "label", "note"):
                    if str(row.get(field) or "").startswith("="):
                        row[field] = re.sub(r"(?<![A-Za-z0-9_.])purchase_price\b(?!\s*\()", "price", row[field])
        config["sample"]["inputs"]["price"] = config["sample"]["inputs"].pop("purchase_price")
        config["renamed_keys"] = {"purchase_price": "price"}
        res = self.client.put("/api/termsheet/products/dscr_purchase/", {"config": config, "note": "rename"},
                              format="json")
        self.assertEqual(res.status_code, 200, res.content)

        # History: one "key renamed" entry for the row, not a deleted + an added row.
        changes = self.client.get("/api/termsheet/products/dscr_purchase/versions/2/changes/").json()["changes"]
        whats = [c["what"] for c in changes]
        self.assertIn("Key of “Price (price)” renamed", whats)
        self.assertFalse([w for w in whats if w.startswith(("Deleted", "Added"))], whats)

        # The old term sheet still opens with its own version, then keeps its value when re-saved.
        old = self.client.get(f"/api/termsheet/quotes/{quote['id']}/").json()
        self.assertEqual(old["inputs"]["purchase_price"], 200000)
        res = self.client.put(f"/api/termsheet/quotes/{quote['id']}/", {"inputs": old["inputs"]}, format="json").json()
        self.assertEqual((res["version"], res["inputs"].get("price"), "purchase_price" in res["inputs"]), (2, 200000, False))
        self.assertEqual(res["result"]["values"]["loan_amount"], 150000)

        # The old name cannot be given to another row (its saved values would move away).
        config["steps"][0]["rows"].append({"kind": "input", "key": "purchase_price", "label": "Purchase Price", "type": "number"})
        problems = self.client.post("/api/termsheet/products/dscr_purchase/validate/", {"config": config},
                                    format="json").json()["problems"]
        self.assertIn("'purchase_price' was renamed to 'price' and cannot be used for another row", problems)

    def test_reset_to_excel_keeps_rename_memory(self):
        from .services import with_rename_memory

        v = lambda *keys: {"steps": [{"rows": [{"kind": "input", "key": k} for k in keys]}]}  # noqa: E731
        self.assertEqual(with_rename_memory(v("fico"), {"renamed_keys": {"fico": "credit_score"}})["renamed_keys"],
                         {"credit_score": "fico"})
        self.assertEqual(with_rename_memory(v("a"), {"renamed_keys": {"a": "c", "b": "c"}})["renamed_keys"],
                         {"c": "a", "b": "a"})
        self.assertNotIn("renamed_keys", with_rename_memory(v("a"), {}))
        # seed --reset after a rename: the Excel keys come back and the rename is turned around.
        p = Product.objects.get(key="dscr_purchase")
        config = dict(p.config, renamed_keys={"fico": "credit_score"})
        p.config = config
        p.save()
        seed_products(reset=True)
        p.refresh_from_db()
        self.assertEqual(p.config.get("renamed_keys"), {"credit_score": "fico"})

    def test_admin_adds_a_table_and_uses_it(self):
        self.login("ts_admin")
        config = self.client.get("/api/termsheet/products/dscr_purchase/").json()["config"]
        config["tables"]["fico_grid"] = TABLES["fico_grid"]
        config["steps"][0]["rows"].append({"kind": "formula", "key": "fico_addon", "label": "FICO add-on",
                                           "formula": '=LOOKUP_TABLE("fico_grid","min_fico",fico,"addon",1)',
                                           "format": "number"})
        res = self.client.put("/api/termsheet/products/dscr_purchase/", {"config": config, "note": "FICO grid"},
                              format="json")
        self.assertEqual(res.status_code, 200, res.content)
        values = self.client.post("/api/termsheet/products/dscr_purchase/calculate/", {"inputs": {"fico": 685}},
                                  format="json").json()["values"]
        self.assertEqual(values["fico_addon"], 1.25)

    def test_last_edited_by_and_history_changes(self):
        TermsheetProfile.objects.filter(user=self.admin).update(display_name="Rod Admin")
        TermsheetProfile.objects.filter(user=self.analyst).update(display_name="Mae A")
        self.login("ts_analyst")
        q = self.client.post("/api/termsheet/quotes/", {"product": "dscr_purchase", "inputs": {"fico": 700}},
                             format="json").json()
        self.assertEqual((q["created_by_name"], q["updated_by_name"]), ("Mae A", "Mae A"))
        self.login("ts_admin")
        q = self.client.put(f"/api/termsheet/quotes/{q['id']}/", {"inputs": {"fico": 720}}, format="json").json()
        self.assertEqual((q["created_by_name"], q["updated_by_name"]), ("Mae A", "Rod Admin"))
        listed = self.client.get("/api/termsheet/quotes/").json()[0]
        self.assertEqual(listed["updated_by_name"], "Rod Admin")

        config = self.client.get("/api/termsheet/products/dscr_purchase/").json()["config"]
        for row in config["steps"][0]["rows"]:
            if row.get("key") == "min_fee":
                row["formula"] = row["formula"].replace("3500", "1500")
        self.client.put("/api/termsheet/products/dscr_purchase/", {"config": config, "note": "min fee"}, format="json")
        versions = self.client.get("/api/termsheet/products/dscr_purchase/versions/").json()
        self.assertEqual([(v["version"], v["changes"], v["created_by"]) for v in versions],
                         [(2, 1, "Rod Admin"), (1, None, None)])
        res = self.client.get("/api/termsheet/products/dscr_purchase/versions/2/changes/").json()
        self.assertEqual(res["compared_with"], 1)
        self.assertEqual(res["changes"][0]["what"], "Formula of “Minimum Fee used (min_fee)”")
        self.assertIn("1500", res["changes"][0]["new"])
        self.assertEqual(self.client.get("/api/termsheet/products/dscr_purchase/versions/1/changes/").json()["changes"], [])

    def test_activity_log(self):
        self.login("ts_admin")
        uid = self.client.post("/api/termsheet/users/", {"username": "mae", "email": "mae@example.com",
                                                         "role": "analyst", "display_name": "Mae"},
                               format="json").json()["id"]
        self.client.patch(f"/api/termsheet/users/{uid}/", {"role": "admin"}, format="json")
        self.client.patch(f"/api/termsheet/users/{uid}/", {"is_active": False}, format="json")
        q = self.client.post("/api/termsheet/quotes/", {"product": "dscr_purchase", "title": "123 Main St",
                                                        "inputs": {}}, format="json").json()
        self.client.delete(f"/api/termsheet/quotes/{q['id']}/")
        config = self.client.get("/api/termsheet/products/dscr_refi/").json()["config"]
        self.client.put("/api/termsheet/products/dscr_refi/", {"config": config, "note": "no change"}, format="json")
        # A refused change is not logged
        self.client.patch(f"/api/termsheet/users/{uid}/", {"role": "analyst", "password": "short"}, format="json")

        log = self.client.get("/api/termsheet/activity/").json()
        summaries = [a["summary"] for a in log][::-1]
        self.assertEqual(summaries, [
            "Created user Mae (mae) as Loan Analyst",
            "Changed user Mae: role Loan Analyst → Admin / CEO",
            "Changed user Mae: disabled",
            "Deleted term sheet “123 Main St” (DSCR – Purchase)",
            "Published DSCR – Refinance v2: no change",
        ])
        self.assertTrue(all(a["who"] == "ts_admin" for a in log))
        self.assertEqual(len(self.client.get("/api/termsheet/activity/", {"action": "quote_deleted"}).json()), 1)
        self.login("ts_analyst")
        self.assertEqual(self.client.get("/api/termsheet/activity/").status_code, 403)

    def test_rename_on_publish_is_kept(self):
        self.login("ts_admin")
        p = self.client.get("/api/termsheet/products/dscr_refi/").json()
        res = self.client.put("/api/termsheet/products/dscr_refi/", {"config": p["config"], "name": "DSCR Refi (new)"},
                              format="json")
        self.assertEqual(res.json()["name"], "DSCR Refi (new)")
        self.assertEqual(Product.objects.get(key="dscr_refi").name, "DSCR Refi (new)")

    def test_bad_numbers_do_not_break_the_api(self):
        self.login("ts_analyst")
        for bad in ("inf", "nan", "1e400", "abc"):
            res = self.client.post("/api/termsheet/products/dscr_purchase/calculate/",
                                   {"inputs": {"purchase_price": bad, "ltv": 0.8, "rental_income": 1000}}, format="json")
            self.assertEqual(res.status_code, 200, bad)
        res = self.client.post("/api/termsheet/products/dscr_purchase/calculate/",
                               {"inputs": {"purchase_price": 1e300, "ltv": 1e300}}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()["errors"]["loan_amount"].startswith("#NUM!"))

    def test_only_owner_or_admin_deletes_a_quote(self):
        p = Product.objects.get(key="dscr_purchase")
        quote = Quote.objects.create(product=p, version=p.versions.get(version=1), inputs={}, created_by=self.admin)
        self.login("ts_analyst")
        self.assertEqual(self.client.delete(f"/api/termsheet/quotes/{quote.pk}/").status_code, 403)
        mine = self.client.post("/api/termsheet/quotes/", {"product": "dscr_purchase", "inputs": {}}, format="json")
        self.assertEqual(self.client.delete(f"/api/termsheet/quotes/{mine.json()['id']}/").status_code, 204)
        self.login("ts_admin")
        self.assertEqual(self.client.delete(f"/api/termsheet/quotes/{quote.pk}/").status_code, 204)

    def test_formula_editor_changes_formulas_but_not_users(self):
        editor = User.objects.create_user("ts_editor", password="pass12345")
        TermsheetProfile.objects.create(user=editor, role="editor")
        me = self.login("ts_editor")["user"]
        self.assertEqual((me["role"], me["is_admin"], me["can_edit_formulas"]), ("editor", False, True))
        config = self.client.get("/api/termsheet/products/dscr_purchase/").json()["config"]
        self.assertEqual(self.client.post("/api/termsheet/products/dscr_purchase/validate/", {"config": config},
                                          format="json").status_code, 200)
        draft = self.client.post("/api/termsheet/products/dscr_purchase/calculate/",
                                 {"config": config, "inputs": {}}, format="json")
        self.assertEqual(draft.status_code, 200)
        res = self.client.put("/api/termsheet/products/dscr_purchase/", {"config": config, "note": "by editor"},
                              format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["version"], 2)
        # Users and the activity log stay admin-only; editors only delete their own term sheets.
        self.assertEqual(self.client.get("/api/termsheet/users/").status_code, 403)
        self.assertEqual(self.client.post("/api/termsheet/users/", {"email": "x@example.com"},
                                          format="json").status_code, 403)
        self.assertEqual(self.client.patch(f"/api/termsheet/users/{editor.pk}/", {"role": "admin"},
                                           format="json").status_code, 403)
        self.assertEqual(self.client.get("/api/termsheet/activity/").status_code, 403)
        p = Product.objects.get(key="dscr_purchase")
        other = Quote.objects.create(product=p, version=p.versions.get(version=1), inputs={}, created_by=self.admin)
        self.assertEqual(self.client.delete(f"/api/termsheet/quotes/{other.pk}/").status_code, 403)
        # Analysts still cannot test a draft; an admin can create an editor.
        self.login("ts_analyst")
        self.assertFalse(self.client.get("/api/termsheet/me/").json()["can_edit_formulas"])
        self.assertEqual(self.client.post("/api/termsheet/products/dscr_purchase/calculate/",
                                          {"config": config, "inputs": {}}, format="json").status_code, 403)
        self.assertEqual(self.client.post("/api/termsheet/products/dscr_purchase/validate/", {"config": config},
                                          format="json").status_code, 403)
        self.login("ts_admin")
        res = self.client.post("/api/termsheet/users/", {"email": "leoma@example.com", "role": "editor"},
                               format="json")
        self.assertEqual((res.status_code, res.json()["role"]), (201, "editor"))

    def test_user_management(self):
        self.login("ts_analyst")
        self.assertEqual(self.client.get("/api/termsheet/users/").status_code, 403)
        self.login("ts_admin")
        res = self.client.post("/api/termsheet/users/", {"username": "mae", "role": "analyst"}, format="json")
        self.assertEqual(res.status_code, 400)  # an email is required (for the invite)
        res = self.client.post("/api/termsheet/users/", {"username": "mae", "email": "mae@example.com",
                                                         "role": "analyst", "display_name": "Mae"}, format="json")
        self.assertEqual(res.status_code, 201)
        uid = res.json()["id"]
        self.assertEqual(self.client.post("/api/termsheet/users/", {"username": "MAE", "email": "mae2@example.com"},
                                          format="json").status_code, 400)
        mae = User.objects.get(pk=uid)
        mae.set_password("pass12345")  # as if set from the invite
        mae.save()
        self.assertEqual(self.client.patch(f"/api/termsheet/users/{uid}/", {"is_active": False},
                                           format="json").status_code, 200)
        self.client.credentials()
        res = self.client.post("/api/termsheet/auth/login/", {"username": "mae", "password": "pass12345"}, format="json")
        self.assertEqual(res.status_code, 401)  # disabled
        me = self.login("ts_admin")["user"]
        self.assertEqual(self.client.patch(f"/api/termsheet/users/{me['id']}/", {"role": "analyst"},
                                           format="json").status_code, 400)


class GHLSyncTests(TestCase):
    """Term sheet → GHL opportunity Termsheet folder. GHL itself is never called."""

    @staticmethod
    def ghl_fields(skip=()):
        from . import ghl
        out = {}
        for i, (name, data_type) in enumerate(ghl.FIELDS):
            if name in skip:
                continue
            shown = " Purchase Price $" if name == "Purchase Price" else name  # as named in GHL today
            out[ghl.norm(shown)] = {"id": f"f{i}", "name": shown, "dataType": data_type, "parentId": "folder"}
        return out

    def test_every_term_sheet_row_goes_to_a_field(self):
        from . import ghl
        names = set(ghl.FIELD_NAMES)
        for spec in default_products():
            with self.subTest(product=spec["key"]):
                rows = ghl.term_sheet_rows(spec["config"])
                self.assertTrue(rows)
                unmapped = [r["key"] for r in rows if r["key"] not in ghl.ROWS and r["key"] not in ("ts_disclaimer", "t_disclaimer")]
                self.assertEqual(unmapped, [])
                result = engine.calculate(spec["config"], spec["sample"]["inputs"])
                filled = ghl.values_for(spec["name"], spec["config"], result)
                self.assertTrue(set(filled) <= names, set(filled) - names)
                payload, missing = ghl.build_custom_fields(spec["name"], spec["config"], result, self.ghl_fields())
                self.assertEqual(missing, [])
                self.assertEqual(len(payload), len(ghl.FIELDS))  # every field written: unused ones cleared

    def test_values_are_formatted_for_the_field_type(self):
        from . import ghl
        spec = next(s for s in default_products() if s["key"] == "dscr_purchase")
        result = engine.calculate(spec["config"], spec["sample"]["inputs"])
        fields = self.ghl_fields()
        payload, _ = ghl.build_custom_fields(spec["name"], spec["config"], result, fields)
        by_name = {f["name"].strip(): p["field_value"] for f in fields.values() for p in payload if p["id"] == f["id"]}
        v = result["values"]
        self.assertEqual(by_name["Loan Program"], spec["name"])
        self.assertEqual(by_name["Total Loan Amount"], round(v["ts_loan_amount"], 2))  # money field: a number
        self.assertTrue(str(by_name["Purchase Price $"]).startswith("$"))  # text field: shown like the term sheet
        self.assertTrue(by_name["LTV %"].endswith("%"))
        self.assertTrue(by_name["Interest Rate"].endswith("%"))
        self.assertEqual(by_name["ARV"], "")  # bridge-only field cleared
        self.assertEqual(by_name["Cash to Borrower"], "")
        self.assertEqual(len(by_name["Term Sheet Date"]), 10)

    def test_label_picks_the_field(self):
        from . import ghl
        spec = next(s for s in default_products() if s["key"] == "bridge_ltc")
        result = engine.calculate(spec["config"], spec["sample"]["inputs"])
        result["labels"]["t_cash"] = "Cash to Borrower"
        result["labels"]["t_as_is_value"] = "Land Value"
        result["labels"]["t_emd_or_mortgage"] = "Earnest Money Deposit"
        filled = ghl.values_for(spec["name"], spec["config"], result)
        self.assertIn("Cash to Borrower", filled)
        self.assertNotIn("Cash to Close", filled)
        self.assertIn("Land Value", filled)
        self.assertIn("Earnest Money Deposit", filled)
        ltv = next(s for s in default_products() if s["key"] == "bridge_ltv")
        res = engine.calculate(ltv["config"], ltv["sample"]["inputs"])
        self.assertIn("LTV %", ghl.values_for(ltv["name"], ltv["config"], res))  # LTV Pricer row labelled "LTV %"

    def test_renamed_row_key_still_syncs(self):
        from . import ghl
        spec = next(s for s in default_products() if s["key"] == "dscr_purchase")
        config = spec["config"]
        for row in ghl.term_sheet_rows(config):
            if row["key"] == "ts_hoa":
                row["key"] = "ts_monthly_hoa"
        config["renamed_keys"] = {"ts_hoa": "ts_monthly_hoa"}
        result = engine.calculate(config, spec["sample"]["inputs"])
        self.assertIn("Monthly HOA", ghl.values_for(spec["name"], config, result))

    def test_missing_field_is_reported(self):
        from . import ghl
        spec = next(s for s in default_products() if s["key"] == "bridge_ltc")
        result = engine.calculate(spec["config"], spec["sample"]["inputs"])
        _, missing = ghl.build_custom_fields(spec["name"], spec["config"], result, self.ghl_fields(skip=("ARV",)))
        self.assertEqual(missing, ["ARV"])


class GHLApiTests(TestCase):
    def setUp(self):
        from unittest import mock

        import requests
        from dashboard.models import Deal
        seed_products()
        self.analyst = User.objects.create_user("ts_analyst", password="pass12345")
        TermsheetProfile.objects.create(user=self.analyst, role="analyst")
        Deal.objects.create(ghl_id="opp1", name="Smith 123 Main St", contact_name="John Smith", loan_id="FF-1001",
                            property_address="123 Main St, Austin TX", stage_name="TERMSHEET SENT")
        Deal.objects.create(ghl_id="opp2", name="Old deal", contact_name="Gone", deleted=True)
        self.client = APIClient()
        res = self.client.post("/api/termsheet/auth/login/", {"username": "ts_analyst", "password": "pass12345"},
                               format="json")
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {res.json()['access']}")
        account = mock.Mock(location_id="loc1", access_token="tok")
        self.patches = [mock.patch("termsheet.views.get_default_ghl_account", return_value=account),
                        mock.patch("termsheet.views.get_opportunity",
                                   side_effect=requests.HTTPError("404 Not Found"))]  # GHL: no such opportunity
        for p in self.patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in self.patches])

    def test_search_finds_by_loan_id_name_and_address(self):
        for text in ("FF-1001", "smith main", "austin"):
            res = self.client.get("/api/termsheet/ghl/opportunities/", {"q": text}).json()
            self.assertEqual([o["id"] for o in res], ["opp1"], text)
        self.assertEqual(self.client.get("/api/termsheet/ghl/opportunities/", {"q": "Gone"}).json(), [])
        from dashboard.models import Deal
        Deal.objects.create(ghl_id="2Az4IKwGa943uQBD2y9V", name="Pala, Test", contact_name="Test")
        for url in ("https://app.gohighlevel.com/v2/location/loc1/opportunities/list?opportunityId=2Az4IKwGa943uQBD2y9V",
                    "https://app.gohighlevel.com/v2/location/loc1/opportunities/2Az4IKwGa943uQBD2y9V?tab=Opportunity+details",
                    "2Az4IKwGa943uQBD2y9V"):
            res = self.client.get("/api/termsheet/ghl/opportunities/", {"q": url}).json()
            self.assertEqual([o["id"] for o in res], ["2Az4IKwGa943uQBD2y9V"], url)

    def test_long_loan_id_with_digits_still_searched(self):
        from dashboard.models import Deal
        Deal.objects.create(ghl_id="opp9", name="Long id deal", loan_id="FFBRIDGE20261234")
        res = self.client.get("/api/termsheet/ghl/opportunities/", {"q": "FFBRIDGE20261234"}).json()
        self.assertEqual([o["id"] for o in res], ["opp9"])

    def test_long_search_word_does_not_call_ghl(self):
        import termsheet.views as v
        self.client.get("/api/termsheet/ghl/opportunities/", {"q": "Montgomeryvilles"})
        v.get_opportunity.assert_not_called()  # letters only: a word, not an opportunity id
        self.client.get("/api/termsheet/ghl/opportunities/", {"q": "aB3dE5fG7hJ9kL1mN"})
        v.get_opportunity.assert_called_once()

    def test_expired_ghl_login_gives_plain_message(self):
        from unittest import mock

        import requests
        q = self.client.post("/api/termsheet/quotes/", {"product": "dscr_purchase", "inputs": {},
                                                        "ghl_opportunity_id": "opp1"}, format="json").json()
        err = requests.HTTPError("401 Client Error: Unauthorized for url: https://x/locations/loc1/customFields",
                                 response=mock.Mock(status_code=401))
        with mock.patch("termsheet.ghl.list_location_custom_fields", side_effect=err):
            res = self.client.post(f"/api/termsheet/quotes/{q['id']}/send-to-ghl/")
        self.assertEqual(res.status_code, 502)
        self.assertIn("login expired", res.json()["detail"])
        self.assertNotIn("loc1", res.json()["detail"])

    def test_link_send_and_unlink(self):
        from unittest import mock
        q = self.client.post("/api/termsheet/quotes/", {"product": "dscr_purchase", "inputs": {},
                                                        "ghl_opportunity_id": "opp1"}, format="json").json()
        self.assertEqual(q["ghl"]["opportunity_name"], "Smith 123 Main St")
        self.assertTrue(q["ghl"]["url"].endswith("/location/loc1/opportunities/opp1"))
        res = self.client.put(f"/api/termsheet/quotes/{q['id']}/", {"ghl_opportunity_id": "nope"}, format="json")
        self.assertEqual(res.status_code, 400)
        sent = {}
        with mock.patch("termsheet.ghl.load_fields", return_value=(GHLSyncTests.ghl_fields(), "folder")), \
             mock.patch("termsheet.ghl.send_to_opportunity",
                        side_effect=lambda acc, opp, fields: sent.update(opp=opp, n=len(fields))):
            res = self.client.post(f"/api/termsheet/quotes/{q['id']}/send-to-ghl/")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(sent["opp"], "opp1")
        self.assertTrue(res.json()["sent_at"])
        self.assertEqual(res.json()["sent_by"], "ts_analyst")
        from .models import ActivityLog
        self.assertTrue(ActivityLog.objects.filter(action=ActivityLog.SENT_TO_GHL).exists())
        res = self.client.put(f"/api/termsheet/quotes/{q['id']}/", {"ghl_opportunity_id": ""}, format="json").json()
        self.assertEqual((res["ghl"]["opportunity_id"], res["ghl"]["sent_at"]), ("", None))
        self.assertEqual(self.client.post(f"/api/termsheet/quotes/{q['id']}/send-to-ghl/").status_code, 400)

    def test_send_stops_when_fields_are_missing(self):
        from unittest import mock
        q = self.client.post("/api/termsheet/quotes/", {"product": "bridge_ltc", "ghl_opportunity_id": "opp1",
                                                        "inputs": next(s for s in default_products()
                                                                       if s["key"] == "bridge_ltc")["sample"]["inputs"]},
                             format="json").json()
        with mock.patch("termsheet.ghl.load_fields", return_value=(GHLSyncTests.ghl_fields(skip=("ARV",)), "folder")), \
             mock.patch("termsheet.ghl.send_to_opportunity", side_effect=AssertionError("must not send")):
            res = self.client.post(f"/api/termsheet/quotes/{q['id']}/send-to-ghl/")
        self.assertEqual(res.status_code, 400)
        self.assertIn("ARV", res.json()["detail"])


class GHLFieldsCommandTests(TestCase):
    """termsheet_ghl_fields: dry run lists, --apply creates only the missing ones. GHL is faked."""

    def run_cmd(self, *args, post_status=(201,)):
        from io import StringIO
        from unittest import mock

        from django.core.management import call_command

        from . import ghl
        have = {ghl.norm(n): {"id": f"f{i}", "name": n, "dataType": t, "parentId": "folder"}
                for i, (n, t) in enumerate(ghl.FIELDS[:24])}
        statuses = list(post_status)
        posted = []

        def fake_post(url, headers=None, json=None, timeout=None):
            posted.append(json)
            code = statuses.pop(0) if statuses else 201
            if code < 300:
                have[ghl.norm(json["name"])] = {"id": "new", "name": json["name"], "dataType": json["dataType"],
                                                "parentId": json.get("parentId")}
            return mock.Mock(ok=code < 300, status_code=code, text="bad")

        out = StringIO()
        with mock.patch("termsheet.management.commands.termsheet_ghl_fields.get_default_ghl_account",
                        return_value=mock.Mock(location_id="loc1", access_token="tok")), \
             mock.patch("termsheet.ghl.load_fields", side_effect=lambda a: (dict(have), "folder")), \
             mock.patch("termsheet.management.commands.termsheet_ghl_fields.requests.post", side_effect=fake_post):
            call_command("termsheet_ghl_fields", *args, stdout=out)
        return out.getvalue(), posted

    def test_dry_run_creates_nothing(self):
        text, posted = self.run_cmd()
        self.assertEqual(posted, [])
        self.assertIn("24 exist, 27 missing", text)

    def test_apply_creates_missing_in_folder(self):
        text, posted = self.run_cmd("--apply")
        self.assertEqual(len(posted), 27)
        self.assertTrue(all(p["parentId"] == "folder" and p["model"] == "opportunity" for p in posted))
        self.assertIn("Created 27 of 27", text)
        self.assertNotIn("outside the Termsheet folder", text)

    def test_apply_retries_without_folder_and_says_to_move(self):
        text, posted = self.run_cmd("--apply", post_status=(422,))
        self.assertNotIn("parentId", posted[1])  # first field retried without the folder
        self.assertIn("Created 27 of 27", text)
        self.assertIn("outside the Termsheet folder", text)


class RateBuydownTests(TestCase):
    """1 point = 0.375% lower rate, never below 7.115%; points past that are not charged."""

    def calc(self, key="dscr_refi", **inputs):
        spec = next(p for p in default_products() if p["key"] == key)
        return engine.calculate(spec["config"], {**spec["sample"]["inputs"], **inputs})

    def test_points_lower_the_rate_and_add_the_fee(self):
        r = self.calc(interest_rate=9.125, buydown_points=1)
        v = r["values"]
        self.assertEqual(r["errors"], {})
        self.assertAlmostEqual(v["note_rate"], 8.75)
        self.assertAlmostEqual(v["ts_interest_rate"], 8.75)
        self.assertAlmostEqual(v["buydown_fee"], v["loan_amount"] / 100)
        self.assertEqual(v["buydown_warning"], "")
        base = self.calc(interest_rate=9.125)["values"]
        self.assertLess(v["total_pitia"], base["total_pitia"])  # payment uses the lower rate
        self.assertAlmostEqual(base["ts_cash"] - v["ts_cash"], v["buydown_fee"])  # refi: less cash to borrower
        p = self.calc("dscr_purchase", interest_rate=9.125, buydown_points=1)["values"]
        p0 = self.calc("dscr_purchase", interest_rate=9.125)["values"]
        self.assertAlmostEqual(p["ts_cash"] - p0["ts_cash"], p["buydown_fee"])  # purchase: more cash to close

    def test_minimum_rate_caps_points_and_fee(self):
        v = self.calc(interest_rate=7.5, buydown_points=2)["values"]
        self.assertAlmostEqual(v["note_rate"], 7.115)
        self.assertAlmostEqual(v["buydown_used"], (7.5 - 7.115) / 0.375, places=5)
        self.assertEqual(v["buydown_fee"], round(v["loan_amount"] * v["buydown_used"] / 100, 2))
        self.assertIn("at most 1.0267 points", v["buydown_warning"])
        exact = self.calc(interest_rate=7.49, buydown_points=1)["values"]  # lands exactly on the minimum
        self.assertEqual(exact["buydown_warning"], "")
        self.assertAlmostEqual(exact["buydown_used"], 1)
        low = self.calc(interest_rate=6.5, buydown_points=1)["values"]
        self.assertEqual((low["note_rate"], low["buydown_fee"]), (6.5, 0))
        self.assertIn("cannot be bought down", low["buydown_warning"])
        blank = self.calc(interest_rate=None, buydown_points=1)["values"]
        self.assertEqual((blank["buydown_warning"], blank["buydown_fee"]), ("", 0))

    def test_no_points_changes_nothing_and_rows_stay_hidden(self):
        from .products import dscr_products
        old = {p["key"]: p for p in dscr_products(rate_buydown=False)}
        for spec in dscr_products():
            with self.subTest(product=spec["key"]):
                a = engine.calculate(old[spec["key"]]["config"], spec["sample"]["inputs"])
                b = engine.calculate(spec["config"], spec["sample"]["inputs"])
                self.assertEqual({k: v for k, v in a["values"].items()},
                                 {k: v for k, v in b["values"].items() if k in a["values"]})
                for k in ("note_rate", "buydown_fee", "buydown_warning", "ts_buydown_points", "ts_buydown_fee"):
                    self.assertIn(k, b["hidden"])

    def test_big_fee_turns_cash_to_borrower_into_cash_to_close(self):
        r = self.calc(interest_rate=9.125, mortgage_balance=505000)
        self.assertEqual((r["labels"]["ts_cash"], round(r["values"]["ts_cash"], 2)), ("Cash to Borrower", 4880))
        r = self.calc(interest_rate=9.125, mortgage_balance=505000, buydown_points=1)
        self.assertEqual((r["labels"]["ts_cash"], round(r["values"]["ts_cash"], 2)), ("Cash to Close", 370))
        self.assertTrue(r["notes"]["ts_cash"].startswith("Plus"))
        # With an underwriting / prepay fee too (both refinance calculators)
        r = self.calc(interest_rate=9.125, underwriting_fee=5000, buydown_points=1)
        self.assertEqual((r["labels"]["ts_cash"], round(r["values"]["ts_cash"], 2)), ("Cash to Close", 370))
        self.assertTrue(r["notes"]["ts_cash"].startswith("Plus"))
        r = self.calc("dscr_refi_prepay", mortgage_balance=169605, buydown_points=1)
        self.assertEqual((r["labels"]["ts_cash"], round(r["values"]["ts_cash"], 2)), ("Cash to Close", 1500))
        r = self.calc("dscr_refi_prepay", mortgage_balance=169605)  # no points: Excel rule unchanged
        self.assertEqual((r["labels"]["ts_cash"], round(r["values"]["ts_cash"], 2)), ("Cash to Borrower", 300))

    def test_saved_summary_uses_rate_after_buydown(self):
        from .services import summary_from
        self.assertAlmostEqual(summary_from(self.calc(interest_rate=9.125, buydown_points=1))["interest_rate"], 8.75)
        self.assertAlmostEqual(summary_from(self.calc(interest_rate=9.125))["interest_rate"], 9.125)

    def test_buydown_goes_to_ghl(self):
        from . import ghl
        spec = next(p for p in default_products() if p["key"] == "dscr_purchase")
        r = self.calc("dscr_purchase", interest_rate=9.125, buydown_points=1)
        out = ghl.values_for(spec["name"], spec["config"], r)
        self.assertAlmostEqual(out["Rate Buydown Points"][0], 1)
        self.assertAlmostEqual(out["Interest Rate"][0], 8.75)
        none = ghl.values_for(spec["name"], spec["config"], self.calc("dscr_purchase"))
        self.assertIsNone(none["Rate Buydown Fee"][0])  # hidden row: GHL field cleared


class RateBuydownCommandTests(TestCase):
    def setUp(self):
        from .products import dscr_products
        from .services import publish
        for i, spec in enumerate(dscr_products(rate_buydown=False)):
            p = Product.objects.create(key=spec["key"], name=spec["name"], sort=i, config={}, version=0)
            publish(p, spec["config"])

    def run_cmd(self, *args):
        from io import StringIO

        from django.core.management import call_command
        out = StringIO()
        call_command("termsheet_rate_buydown", *args, stdout=out)
        return out.getvalue()

    def test_dry_run_changes_nothing(self):
        text = self.run_cmd()
        self.assertIn("add      Sheet2: buydown_points", text)
        self.assertIn("Dry run", text)
        self.assertFalse(any("buydown_points" in str(p.config) for p in Product.objects.all()))

    def test_apply_matches_new_defaults_and_is_safe_to_rerun(self):
        from .models import ActivityLog
        from .products import dscr_products
        text = self.run_cmd("--apply")
        self.assertIn("Published 4 calculator(s)", text)
        for spec in dscr_products():
            p = Product.objects.get(key=spec["key"])
            self.assertEqual(p.version, 2)
            self.assertEqual(p.config, spec["config"])
        self.assertEqual(ActivityLog.objects.filter(action=ActivityLog.FORMULAS_PUBLISHED).count(), 4)
        again = self.run_cmd("--apply")
        self.assertIn("already has the rate buydown", again)
        self.assertEqual(Product.objects.get(key="dscr_refi").version, 2)

    def test_keeps_other_edits_and_skips_edited_rows(self):
        p = Product.objects.get(key="dscr_refi")
        cfg = p.config
        for s in cfg["steps"]:
            for r in s["rows"]:
                if r.get("key") == "processing_fee":
                    r["default"] = 2500  # an unrelated edit: kept
        p.config = cfg
        p.save()
        q = Product.objects.get(key="dscr_purchase")
        cfg = q.config
        for s in cfg["steps"]:
            for r in s["rows"]:
                if r.get("key") == "total_pitia":
                    r["formula"] = r["formula"] + "+0"  # edited a row the buydown changes: left alone
        q.config = cfg
        q.save()
        text = self.run_cmd("--apply")
        self.assertIn("Published 3 calculator(s)", text)
        self.assertIn("row 'total_pitia' was edited", text)
        p.refresh_from_db()
        q.refresh_from_db()
        self.assertEqual(q.version, 1)
        rows = {r["key"]: r for s in p.config["steps"] for r in s["rows"] if r.get("key")}
        self.assertEqual(rows["processing_fee"]["default"], 2500)
        self.assertIn("note_rate", rows["total_pitia"]["formula"])


class TypedLtcTests(TestCase):
    """Non Dutch LTC tool: an optional typed LTC; empty = the Loan Matrix LTC, as before."""

    def calc(self, **inputs):
        spec = next(p for p in default_products() if p["key"] == "bridge_ltc")
        return engine.calculate(spec["config"], {**spec["sample"]["inputs"], **inputs})

    def test_empty_uses_the_matrix_and_changes_nothing(self):
        from .products import bridge_products
        old = {p["key"]: p for p in bridge_products(ltc_override=False)}
        for spec in bridge_products():
            with self.subTest(product=spec["key"]):
                a = engine.calculate(old[spec["key"]]["config"], spec["sample"]["inputs"])["values"]
                b = engine.calculate(spec["config"], spec["sample"]["inputs"])["values"]
                self.assertEqual(a, {k: v for k, v in b.items() if k in a})
        self.assertEqual(old["bridge_ltv"]["config"], next(p for p in bridge_products() if p["key"] == "bridge_ltv")["config"])
        r = self.calc()
        self.assertEqual(r["values"]["ltc_pct"], 0.885)
        self.assertEqual(r["notes"]["ltc_override"], "Leave empty to use the Loan Matrix: 88.5%")
        self.assertIn("ltc_warning", r["hidden"])

    def test_typed_ltc_is_used(self):
        v = self.calc(ltc_override=0.85)["values"]
        self.assertEqual(v["ltc_pct"], 0.85)
        self.assertAlmostEqual(v["loan_applied"], 0.85 * (135000 + 99000) - 99000)
        self.assertEqual(v["t_ltc"], 0.85)  # term sheet and GHL "LTC %"
        self.assertEqual(v["ltc_warning"], "")

    def test_above_the_matrix_shows_a_note_but_is_used(self):
        r = self.calc(ltc_override=0.95)
        self.assertEqual(r["values"]["ltc_pct"], 0.95)
        self.assertIn("Above the Loan Matrix LTC of 88.5%", r["values"]["ltc_warning"])
        self.assertNotIn("ltc_warning", r["hidden"])
        self.assertEqual(self.calc(ltc_override=0.885)["values"]["ltc_warning"], "")  # equal is not above


class TypedLtcCommandTests(TestCase):
    def setUp(self):
        from .products import bridge_products
        from .services import publish
        for i, spec in enumerate(bridge_products(ltc_override=False)):
            p = Product.objects.create(key=spec["key"], name=spec["name"], sort=i, config={}, version=0)
            publish(p, spec["config"])

    def run_cmd(self, *args):
        from io import StringIO

        from django.core.management import call_command
        out = StringIO()
        call_command("termsheet_ltc_override", *args, stdout=out)
        return out.getvalue()

    def test_dry_run_then_apply_only_the_ltc_tool(self):
        from .products import bridge_products
        text = self.run_cmd()
        self.assertIn("add      ENTRY: ltc_override", text)
        self.assertNotIn("LTV Pricer", text)
        self.assertEqual(Product.objects.get(key="bridge_ltc").version, 1)
        text = self.run_cmd("--apply")
        self.assertIn("Published 1 calculator(s)", text)
        new = {p["key"]: p["config"] for p in bridge_products()}
        self.assertEqual(Product.objects.get(key="bridge_ltc").config, new["bridge_ltc"])
        self.assertEqual(Product.objects.get(key="bridge_ltv").version, 1)
        self.assertIn("already has the typed LTC", self.run_cmd("--apply"))
        self.assertEqual(Product.objects.get(key="bridge_ltc").version, 2)

    def test_edited_ltc_formula_is_left_alone(self):
        p = Product.objects.get(key="bridge_ltc")
        cfg = p.config
        for s in cfg["steps"]:
            for r in s["rows"]:
                if r.get("key") == "ltc_pct":
                    r["formula"] = r["formula"] + "+0"
        p.config = cfg
        p.save()
        text = self.run_cmd("--apply")
        self.assertIn("row 'ltc_pct' was edited", text)
        self.assertEqual(Product.objects.get(key="bridge_ltc").version, 1)


class FeeOptionsTests(TestCase):
    """Rod: minimum fee per deal ($3,500 direct, $2,500 brokered, or typed), typed processing fee, broker
    processing fee on top."""

    def calc(self, key, **inputs):
        spec = next(p for p in default_products() if p["key"] == key)
        base = {k: v for k, v in spec["sample"]["inputs"].items() if k != "min_fee_in"}
        base.update(orig_points=0.1, **inputs)
        return engine.calculate(spec["config"], base)

    def test_minimum_fee_by_deal_type_or_typed(self):
        for key, cash in (("dscr_purchase", "ts_cash"), ("dscr_refi_prepay", "ts_cash"), ("bridge_ltc", "t_cash")):
            with self.subTest(key):
                direct, brokered = self.calc(key), self.calc(key, deal_type="Brokered")
                self.assertEqual(direct["values"]["orig_fee"], 3500)
                self.assertEqual(brokered["values"]["orig_fee"], 2500)
                self.assertEqual(self.calc(key, min_fee_in=1234)["values"]["orig_fee"], 1234)
                self.assertLess(self.calc(key, min_fee_in=0)["values"]["orig_fee"], 1000)  # 0 = no minimum
                pts = "t_orig_points" if key.startswith("bridge") else "ts_orig_points"
                self.assertEqual(direct["values"][pts], "Minimum Fee")
                sign = -1 if key == "dscr_refi_prepay" and direct["labels"].get(cash) == "Cash to Borrower" else 1
                self.assertAlmostEqual(direct["values"][cash] - brokered["values"][cash], 1000 * sign, places=2)

    def test_broker_processing_fee_on_top(self):
        for key, cash, row in (("dscr_purchase", "ts_cash", "ts_broker_processing_fee"),
                               ("dscr_refi", "ts_cash", "ts_broker_processing_fee"),
                               ("bridge_ltv", "t_cash", "t_broker_processing_fee")):
            with self.subTest(key):
                without, with_fee = self.calc(key), self.calc(key, broker_processing_fee=500)
                self.assertEqual(without["labels"][row], " ")  # hidden when not used
                self.assertEqual(with_fee["labels"][row], "Broker Processing Fee")
                to_borrower = without["labels"].get(cash) == "Cash to Borrower"
                self.assertAlmostEqual(with_fee["values"][cash] - without["values"][cash], -500 if to_borrower else 500,
                                       places=2)

    def test_bridge_processing_fee_is_typed(self):
        r = self.calc("bridge_ltc", processing_fee_in=2995)
        self.assertEqual(r["values"]["processing_fee"], 2995)
        self.assertEqual(r["values"]["t_processing_fee"], 2995)
        self.assertEqual(self.calc("bridge_ltc")["values"]["t_processing_fee"], 1995)  # default as before

    def test_off_switch_keeps_the_excel_formulas(self):
        from .products import bridge_products, dscr_products
        for spec in dscr_products(fee_options=False) + bridge_products(fee_options=False):
            keys = {r.get("key") for _s, r in engine.iter_rows(spec["config"])}
            self.assertFalse(keys & {"deal_type", "min_fee_in", "min_fee", "broker_processing_fee"}, spec["key"])
            self.assertNotIn("deal_type", spec["config"]["lists"])


class FeeOptionsCommandTests(TestCase):
    def setUp(self):
        from .products import bridge_products, dscr_products
        from .services import publish
        for i, spec in enumerate(dscr_products(fee_options=False) + bridge_products(fee_options=False)):
            p = Product.objects.create(key=spec["key"], name=spec["name"], sort=i, config={}, version=0)
            publish(p, spec["config"])

    def run_cmd(self, *args):
        from io import StringIO

        from django.core.management import call_command
        out = StringIO()
        call_command("termsheet_fee_options", *args, stdout=out)
        return out.getvalue()

    def test_dry_run_then_apply_all_six(self):
        text = self.run_cmd()
        self.assertIn("add      list: deal_type (Direct, Brokered)", text)
        self.assertIn("Dry run", text)
        self.assertEqual(set(Product.objects.values_list("version", flat=True)), {1})
        text = self.run_cmd("--apply")
        self.assertIn("Published 6 calculator(s)", text)
        new = {p["key"]: p["config"] for p in default_products()}
        for p in Product.objects.all():
            self.assertEqual(p.config, new[p.key], p.key)
        self.assertIn("already has the per-deal fees", self.run_cmd("--apply"))
        self.assertEqual(set(Product.objects.values_list("version", flat=True)), {2})

    def test_edited_list_or_row_is_left_alone(self):
        p = Product.objects.get(key="bridge_ltv")
        cfg = p.config
        cfg["lists"]["deal_type"] = {"label": "Deal Type", "options": ["Mine"]}
        p.config = cfg
        p.save()
        q = Product.objects.get(key="dscr_refi")
        cfg = q.config
        for _s, r in engine.iter_rows(cfg):
            if r.get("key") == "orig_fee":
                r["note"] = "Minimum $2,000"
        q.config = cfg
        q.save()
        text = self.run_cmd("--apply")
        self.assertIn("list 'deal_type' was edited", text)
        self.assertIn("row 'orig_fee' was edited (note)", text)
        self.assertIn("Published 4 calculator(s)", text)
        self.assertEqual(Product.objects.get(key="bridge_ltv").version, 1)
        self.assertEqual(Product.objects.get(key="dscr_refi").version, 1)


class InviteTests(TestCase):
    """Invite / forgot-password / set-password for term sheet logins (GHL is always mocked)."""

    def setUp(self):
        from unittest import mock

        from django.core.cache import cache

        cache.clear()
        self.admin = User.objects.create_user("ts_admin", password="pass12345", email="boss@example.com")
        TermsheetProfile.objects.create(user=self.admin, role="admin", display_name="Boss")
        self.client = APIClient()
        self.sent = []
        patcher = mock.patch("termsheet.invites.send_link",
                             side_effect=lambda user, kind: self.sent.append((user.get_username(), kind)) or "c1")
        self.send = patcher.start()
        self.addCleanup(patcher.stop)

    def login(self, username="ts_admin", password="pass12345"):
        res = self.client.post("/api/termsheet/auth/login/", {"username": username, "password": password},
                               format="json")
        self.assertEqual(res.status_code, 200, res.content)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {res.json()['access']}")

    def invite(self, **body):
        self.login()
        return self.client.post("/api/termsheet/users/", {"display_name": "Leoma Smith", "role": "analyst", **body},
                                format="json")

    def link_parts(self, user, kind):
        from urllib.parse import parse_qs, urlparse

        from .invites import make_link

        q = parse_qs(urlparse(make_link(user, kind)).query)
        return {"kind": q["kind"][0], "uid": q["uid"][0], "token": q["token"][0]}

    def test_create_without_password_sends_invite(self):
        res = self.invite(email="Leoma@Example.com")
        self.assertEqual(res.status_code, 201, res.content)
        body = res.json()
        self.assertEqual(body["username"], "leoma@example.com")  # email used as the login
        self.assertFalse(body["has_password"])
        self.assertEqual(body["invite"], {"sent": True, "kind": "invite", "error": ""})
        self.assertEqual(self.sent, [("leoma@example.com", "invite")])
        self.assertFalse(User.objects.get(username="leoma@example.com").has_usable_password())
        actions = list(ActivityLog.objects.values_list("action", flat=True))
        self.assertIn(ActivityLog.INVITE_SENT, actions)

    def test_admin_cannot_set_passwords(self):
        res = self.invite(username="mae", password="pass12345", email="mae@example.com")
        self.assertEqual(res.status_code, 400)
        self.assertIn("chooses their own", res.json()["detail"])
        self.assertFalse(User.objects.filter(username="mae").exists())
        res = self.client.patch(f"/api/termsheet/users/{self.admin.pk}/", {"password": "other12345"}, format="json")
        self.assertEqual(res.status_code, 400)
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.check_password("pass12345"))
        self.assertEqual(self.sent, [])

    def test_create_validation(self):
        self.assertEqual(self.invite().status_code, 400)  # no email, no username
        self.assertEqual(self.invite(username="x").status_code, 400)  # no email
        self.assertEqual(self.invite(email="not-an-email").status_code, 400)
        self.assertEqual(self.invite(email="boss@example.com").status_code, 400)  # another term sheet login
        self.assertEqual(self.invite(email=("a" * 60) + "@" + ("b" * 95) + ".com").status_code, 400)  # too long a login
        self.assertEqual(self.invite(email="new@example.com", username="boss@example.com", role="nope").status_code, 400)
        self.assertEqual(self.sent, [])

    def test_ghl_failure_still_creates_user(self):
        from .invites import InviteError

        self.send.side_effect = InviteError('The GHL contact field "Termsheet Invite Link" is missing.')
        res = self.invite(email="leoma@example.com")
        self.assertEqual(res.status_code, 201)
        self.assertFalse(res.json()["invite"]["sent"])
        self.assertIn("Termsheet Invite Link", res.json()["invite"]["error"])
        self.assertTrue(User.objects.filter(username="leoma@example.com").exists())

    def test_resend_invite_and_reset(self):
        uid = self.invite(email="leoma@example.com").json()["id"]
        self.assertEqual(self.client.post(f"/api/termsheet/users/{uid}/invite/").json()["kind"], "invite")
        self.assertEqual(self.client.post(f"/api/termsheet/users/{self.admin.pk}/invite/").json()["kind"], "reset")
        self.client.patch(f"/api/termsheet/users/{uid}/", {"is_active": False}, format="json")
        self.assertEqual(self.client.post(f"/api/termsheet/users/{uid}/invite/").status_code, 400)

    def test_resend_needs_admin(self):
        analyst = User.objects.create_user("ana", password="pass12345", email="ana@example.com")
        TermsheetProfile.objects.create(user=analyst, role="analyst")
        self.login("ana")
        self.assertEqual(self.client.post(f"/api/termsheet/users/{self.admin.pk}/invite/").status_code, 403)

    def test_resend_error_is_502(self):
        from .invites import InviteError

        self.login()
        self.send.side_effect = InviteError("GHL is not connected.")
        res = self.client.post(f"/api/termsheet/users/{self.admin.pk}/invite/")
        self.assertEqual(res.status_code, 502)
        self.assertEqual(res.json()["detail"], "GHL is not connected.")

    def test_set_password_from_invite(self):
        uid = self.invite(email="leoma@example.com").json()["id"]
        user = User.objects.get(pk=uid)
        link = self.link_parts(user, "invite")
        self.client.credentials()
        check = self.client.post("/api/termsheet/auth/set-password/", link, format="json")
        self.assertEqual(check.status_code, 200)
        self.assertEqual(check.json()["email"], "leoma@example.com")
        self.assertEqual(check.json()["name"], "Leoma Smith")
        short = self.client.post("/api/termsheet/auth/set-password/", {**link, "password": "short"}, format="json")
        self.assertEqual(short.status_code, 400)
        ok = self.client.post("/api/termsheet/auth/set-password/", {**link, "password": "newpass123"}, format="json")
        self.assertEqual(ok.status_code, 200)
        # One use only.
        again = self.client.post("/api/termsheet/auth/set-password/", {**link, "password": "other12345"}, format="json")
        self.assertEqual(again.status_code, 400)
        self.login("leoma@example.com", "newpass123")
        self.assertTrue(ActivityLog.objects.filter(action=ActivityLog.PASSWORD_SET).exists())

    def test_bad_links(self):
        from .invites import TOKENS

        uid = self.invite(email="leoma@example.com").json()["id"]
        user = User.objects.get(pk=uid)
        link = self.link_parts(user, "invite")
        self.client.credentials()
        post = lambda body: self.client.post("/api/termsheet/auth/set-password/", body, format="json").status_code
        self.assertEqual(post({**link, "token": "1-abc"}), 400)
        self.assertEqual(post({**link, "kind": "reset"}), 400)  # an invite token is not a reset token
        self.assertEqual(post({"kind": "invite", "uid": "zz", "token": "x"}), 400)
        # A dashboard link for the same user does not work here.
        from dashboard.invites import TOKENS as DASH

        self.assertEqual(post({**link, "token": DASH["invite"].make_token(user)}), 400)
        # A disabled login can't use its link.
        TermsheetProfile.objects.filter(user=user).update(is_active=False)
        self.assertEqual(post(link), 400)
        TermsheetProfile.objects.filter(user=user).update(is_active=True)
        # Expired after 7 days.
        from unittest import mock

        gen = TOKENS["invite"]
        with mock.patch.object(type(gen), "_now", lambda s: __import__("datetime").datetime.now()
                               + __import__("datetime").timedelta(days=8)):
            self.assertFalse(gen.check_token(user, link["token"]))
        self.assertEqual(post(link), 200)

    def test_forgot_password_same_answer_and_cooldown(self):
        self.client.credentials()
        url = "/api/termsheet/auth/forgot-password/"
        known = self.client.post(url, {"email": "BOSS@example.com"}, format="json")
        unknown = self.client.post(url, {"email": "nobody@example.com"}, format="json")
        self.assertEqual(known.status_code, 200)
        self.assertEqual(known.json(), unknown.json())
        self.assertEqual(self.sent, [("ts_admin", "reset")])
        self.client.post(url, {"email": "boss@example.com"}, format="json")  # within the cooldown
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.client.post(url, {"email": ""}, format="json").status_code, 400)

    def test_forgot_password_ignores_non_termsheet_logins(self):
        User.objects.create_user("dash", password="pass12345", email="dash@example.com")
        self.client.post("/api/termsheet/auth/forgot-password/", {"email": "dash@example.com"}, format="json")
        self.assertEqual(self.sent, [])

    def test_forgot_password_error_gives_same_answer(self):
        self.send.side_effect = RuntimeError("GHL down")
        res = self.client.post("/api/termsheet/auth/forgot-password/", {"email": "boss@example.com"}, format="json")
        self.assertEqual(res.status_code, 200)

    def test_login_by_email_prefers_termsheet_login(self):
        # A dashboard-only login with the same email was created first.
        User.objects.create_user("dash_boss", password="other12345", email="boss2@example.com")
        u = User.objects.create_user("ts_boss2", password="pass12345", email="boss2@example.com")
        TermsheetProfile.objects.create(user=u, role="analyst")
        self.login("boss2@example.com")

    def test_edit_email(self):
        self.login()
        uid = self.invite(username="mae", email="mae.old@example.com").json()["id"]
        res = self.client.patch(f"/api/termsheet/users/{uid}/", {"email": "Mae@Example.com"}, format="json")
        self.assertEqual(res.json()["email"], "mae@example.com")
        self.assertEqual(self.client.patch(f"/api/termsheet/users/{uid}/", {"email": "bad"}, format="json").status_code, 400)
        self.assertEqual(self.client.patch(f"/api/termsheet/users/{uid}/", {"email": "boss@example.com"},
                                           format="json").status_code, 400)


class InviteSendLinkTests(TestCase):
    """send_link talks to GHL in the right order, with term sheet fields and tags."""

    def setUp(self):
        self.user = User.objects.create_user("leoma", email="leoma@example.com")
        TermsheetProfile.objects.create(user=self.user, role="analyst", display_name="Leoma Smith")

    def test_send_link(self):
        from types import SimpleNamespace
        from unittest import mock

        from . import invites

        account = SimpleNamespace(location_id="loc", access_token="tok")
        calls = []
        post = mock.Mock()
        post.return_value.content = b"1"
        post.return_value.json.return_value = {"contact": {"id": "c9"}}
        with mock.patch("documents.survey_opportunity.get_default_ghl_account", return_value=account), \
                mock.patch.object(invites, "list_location_custom_fields",
                                  return_value=[{"name": "Termsheet Invite Link", "id": "f1"},
                                                {"name": "Dashboard Invite Link", "id": "d1"}]), \
                mock.patch.object(invites, "lookup_duplicate_contact", return_value=None), \
                mock.patch.object(invites.requests, "post", post), \
                mock.patch.object(invites, "update_contact_custom_fields",
                                  side_effect=lambda c, f, access_token: calls.append(("field", c, f[0]["id"],
                                                                                       f[0]["field_value"]))), \
                mock.patch.object(invites, "_tags", side_effect=lambda m, c, t, tok: calls.append((m, tuple(t)))):
            self.assertEqual(invites.send_link(self.user, "invite"), "c9")
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["tags"], ["termsheet user"])
        self.assertEqual((payload["firstName"], payload["lastName"]), ("Leoma", "Smith"))
        self.assertEqual(calls[0][:3], ("field", "c9", "f1"))
        self.assertTrue(calls[0][3].startswith("https://termsheet.flipfunding.com/set-password?kind=invite&uid="))
        self.assertEqual(calls[1:], [("DELETE", ("termsheet-invite",)), ("POST", ("termsheet user", "termsheet-invite"))])

    def test_missing_field(self):
        from types import SimpleNamespace
        from unittest import mock

        from . import invites

        account = SimpleNamespace(location_id="loc", access_token="tok")
        with mock.patch("documents.survey_opportunity.get_default_ghl_account", return_value=account), \
                mock.patch.object(invites, "list_location_custom_fields", return_value=[]):
            with self.assertRaisesMessage(invites.InviteError, "termsheet_invite_fields --apply"):
                invites.send_link(self.user, "reset")

    def test_no_email(self):
        from . import invites

        u = User.objects.create_user("noemail")
        with self.assertRaisesMessage(invites.InviteError, "no email"):
            invites.send_link(u, "invite")
