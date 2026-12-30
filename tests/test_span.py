"""
Tests on a small slice of a real NSE Clearing SPAN file (tests/fixtures: NIFTY + RELIANCE only).

    python -m unittest discover tests -v
"""
import csv
import json
from datetime import datetime, timedelta, timezone
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from build import is_nse_expiry, nse_only_history, nse_only_stocks  # noqa: E402
from build import bod_vs_bod, build, load_mcx_margins, mcx_lot_table, prune_history, update_corporate_actions, ca_price_factor, history_ca_factors  # noqa: E402
from span.margin import portfolio_margin  # noqa: E402
from span.parser import parse_span, snapshot_from_name  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "nsccl.20261127.i1.spn"
LOT = 65  # NIFTY lot size


class ParserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.snap = parse_span(FIXTURE)
        cls.nifty = cls.snap["underlyings"]["NIFTY"]

    def test_file_names(self):
        self.assertEqual(snapshot_from_name("nsccl.20261127.i1.zip"), ("20261127", "i1"))
        self.assertEqual(snapshot_from_name("nsccl_20261127_i01.spn"), ("20261127", "i1"))
        self.assertEqual(snapshot_from_name("nsccl.20261127.s.spn"), ("20261127", "s"))

    def test_header(self):
        self.assertEqual(self.snap["date"], "2026-11-27")
        self.assertEqual(self.snap["snapshot"], "i1")
        self.assertEqual(set(self.snap["underlyings"]), {"NIFTY", "RELIANCE"})

    def test_contracts(self):
        self.assertAlmostEqual(self.nifty["spot"], 25884.5)
        self.assertAlmostEqual(self.nifty["priceScan"], 2407.26)
        self.assertEqual([f["pe"] for f in self.nifty["futures"]], ["20261229", "20270125", "20270223"])
        for c in self.nifty["futures"] + self.nifty["options"]:
            self.assertEqual(len(c["ra"]), 16)
        self.assertTrue(self.nifty["spreads"])


class DeltaKindTests(unittest.TestCase):
    """Each contract has two deltas in the SPAN file: its own <d> (shown, and used for delta and F&O ban checks)
    and the composite one in <ra> (SPAN's scenario-weighted delta, used only for the margin's spread charges)."""

    def test_mcx_has_no_own_delta(self):
        # MCX files carry <d>0</d> for every contract: the shown delta falls back to the composite one
        u = parse_span(ROOT / "tests" / "fixtures" / "MCXRPF-20261130-0300-01-I.spn")["underlyings"]["GOLD"]
        self.assertTrue(any(o["od"] for o in u["options"]))
        for r in u["options"] + u["futures"]:
            self.assertEqual(r["od"], r["d"])

    def test_own_and_composite_delta(self):
        from span import ban
        snap = parse_span(FIXTURE)
        nifty = snap["underlyings"]["NIFTY"]
        o = next(o for o in nifty["options"] if o["pe"] == "20261201" and o["o"] == "C" and o["k"] == 24850)
        self.assertEqual((o["d"], o["od"]), (0.7978, 0.983361))
        self.assertEqual(ban.deltas_of(nifty)["d"]["C|20261201|24850"], 0.983361)  # ban checks: own delta
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            raw = tmp / "raw"; raw.mkdir()
            shutil.copy(FIXTURE, raw / FIXTURE.name)
            api = tmp / "api"
            build(raw, api=api, store=tmp / "store")
            c = json.loads((api / "contracts" / "NIFTY.json").read_text())
            i = next(i for i, r in enumerate(c["options"]["20261201"]) if r[0] == "C" and r[1] == 24850)
            self.assertEqual(c["options"]["20261201"][i][3], 0.983361)  # shown: own delta
            self.assertEqual(c["cd"]["20261201"][i], 0.7978)  # margin: composite delta
            if not shutil.which("node"):
                self.skipTest("Node.js not installed")
            f = nifty["futures"]
            cases = [  # calendar spreads and an option against a future: the spread charge uses the delta
                [{"u": "NIFTY", "kind": "F", "pe": f[0]["pe"], "qty": 75}, {"u": "NIFTY", "kind": "F", "pe": f[1]["pe"], "qty": -75}],
                [{"u": "NIFTY", "kind": "C", "pe": "20261201", "k": 24850, "qty": -75}, {"u": "NIFTY", "kind": "F", "pe": f[1]["pe"], "qty": 75}],
            ]
            meta = json.loads((api / "meta.json").read_text())
            js = f"""
              import {{ expandUnderlying, portfolioMargin }} from {json.dumps((ROOT / "site/js/margin.js").as_uri())};
              import fs from "fs";
              const u = {{ NIFTY: expandUnderlying(JSON.parse(fs.readFileSync({json.dumps(str(api / "contracts" / "NIFTY.json"))}))) }};
              const o = u.NIFTY.options.find((x) => x.pe === "20261201" && x.o === "C" && x.k === 24850);
              console.log(JSON.stringify({{ d: o.d, cd: o.cd, m: {json.dumps(cases)}.map((c) => portfolioMargin(u, c, {json.dumps(meta["config"])})) }}));"""
            out = json.loads(subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True, text=True, check=True).stdout)
            self.assertEqual((out["d"], out["cd"]), (0.983361, 0.7978))
            for case, j in zip(cases, out["m"]):
                py = portfolio_margin(snap, case, meta["config"])
                for key in ("span", "exposure", "total"):
                    self.assertAlmostEqual(py[key], j[key], places=2, msg=f"{key} for {case}")


class MarginTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.snap = parse_span(FIXTURE)
        n = cls.snap["underlyings"]["NIFTY"]
        cls.f0, cls.f1 = n["futures"][0]["pe"], n["futures"][1]["pe"]
        cls.pe = n["options"][0]["pe"]
        ks = sorted({o["k"] for o in n["options"] if o["pe"] == cls.pe})
        cls.atm = min(ks, key=lambda k: abs(k - n["spot"]))
        cls.otm_call = min(ks, key=lambda k: abs(k - n["spot"] * 1.03))

    def m(self, *legs):
        return portfolio_margin(self.snap, [dict(zip(("u", "kind", "pe", "k", "qty"), l)) for l in legs])

    def test_short_future(self):
        r = self.m(("NIFTY", "F", self.f0, None, -LOT))
        fut = self.snap["underlyings"]["NIFTY"]["futures"][0]
        self.assertAlmostEqual(r["span"], LOT * max(-a for a in fut["ra"]), places=2)
        self.assertAlmostEqual(r["exposure"], LOT * fut["p"] * 0.02, places=2)

    def test_calendar_spread_is_cheaper(self):
        single = self.m(("NIFTY", "F", self.f0, None, -LOT))["span"]
        cal = self.m(("NIFTY", "F", self.f0, None, -LOT), ("NIFTY", "F", self.f1, None, LOT))
        self.assertLess(cal["span"], single / 3)
        self.assertGreater(cal["byUnderlying"][0]["spread"], 0)

    def test_nse_calendar_spread_rules(self):
        """NSE: 1.75% of the far month for index spreads, ELM on a third of the far future, none on expiry day."""
        cfg = {"calendar_spread_index_pct": 1.75, "calendar_spread_stock_pct": 2.2, "as_of": "20000101"}
        legs = [{"u": "NIFTY", "kind": "F", "pe": self.f0, "qty": -LOT}, {"u": "NIFTY", "kind": "F", "pe": self.f1, "qty": LOT}]
        far = next(f for f in self.snap["underlyings"]["NIFTY"]["futures"] if f["pe"] == self.f1)
        u = portfolio_margin(self.snap, legs, cfg)["byUnderlying"][0]
        n = sum(x["spreads"] for x in u["spreadsUsed"])
        self.assertAlmostEqual(u["spread"], n * 0.0175 * far["p"], places=2)
        self.assertAlmostEqual(u["exposure"], LOT * far["p"] * 0.02 / 3, places=2)
        self.assertEqual(u["calendarFutures"], [{"near": self.f0, "far": self.f1, "qty": LOT}])
        # an unpaired extra lot pays full exposure
        extra = portfolio_margin(self.snap, legs + [{"u": "NIFTY", "kind": "F", "pe": self.f1, "qty": LOT}], cfg)
        self.assertAlmostEqual(extra["exposure"], LOT * far["p"] * 0.02 * (1 / 3 + 1), places=2)
        # expiry day of the near leg: no spread, both legs in full
        day = portfolio_margin(self.snap, legs, {**cfg, "as_of": self.f0})
        self.assertTrue(all(r["spread"] == 0 and r["calendarFutures"] == [] for r in day["byUnderlying"]))
        self.assertGreater(day["exposure"], u["exposure"] * 3)
        # ...and no offset in the scan risk either: each leg is margined as if alone
        both = portfolio_margin(self.snap, legs, {**cfg, "as_of": self.f0})
        alone = sum(portfolio_margin(self.snap, [l], {**cfg, "as_of": self.f0})["total"] for l in legs)
        self.assertAlmostEqual(both["total"], alone, places=2)
        self.assertEqual([r.get("expiringToday", False) for r in both["byUnderlying"]], [True, False])

    def test_hedge_reduces_margin(self):
        short = self.m(("NIFTY", "C", self.pe, self.atm, -LOT), ("NIFTY", "P", self.pe, self.atm, -LOT))
        hedged = self.m(("NIFTY", "C", self.pe, self.atm, -LOT), ("NIFTY", "P", self.pe, self.atm, -LOT),
                        ("NIFTY", "C", self.pe, self.otm_call, LOT))
        self.assertLess(hedged["span"], short["span"])

    def test_short_option_value_is_in_span(self):
        result = self.m(("NIFTY", "C", self.pe, self.atm, -LOT))
        row = result["byUnderlying"][0]
        risk = max(row["scan"] + row["spread"], row["som"])
        self.assertGreater(row["premiumReceived"], 0)
        self.assertAlmostEqual(row["span"], risk + row["premiumReceived"])
        self.assertAlmostEqual(row["total"], row["span"] + row["exposure"])

    def test_long_option_pays_premium_only(self):
        r = self.m(("NIFTY", "C", self.pe, self.atm, LOT))
        self.assertEqual(r["span"], 0)
        self.assertEqual(r["exposure"], 0)
        self.assertGreater(r["premiumPaid"], 0)

    def test_portfolio_option_value(self):
        """NSE: SPAN margin = SPAN risk requirement less the whole portfolio's net option value."""
        n = self.snap["underlyings"]["NIFTY"]
        deep = min(o["k"] for o in n["options"] if o["pe"] == self.pe and o["o"] == "C")
        rel = self.snap["underlyings"]["RELIANCE"]["futures"][0]["pe"]
        legs = [{"u": "NIFTY", "kind": "C", "pe": self.pe, "k": deep, "qty": LOT},
                {"u": "RELIANCE", "kind": "F", "pe": rel, "qty": -500}]
        apart = portfolio_margin(self.snap, legs)
        net = portfolio_margin(self.snap, legs, {"portfolio_option_value": True})
        raw = sum(r["spanRaw"] for r in net["byUnderlying"])
        self.assertLess(apart["byUnderlying"][0]["spanRaw"], 0)  # spare long option value in NIFTY
        self.assertEqual(apart["optionValueOffset"], 0)
        self.assertAlmostEqual(net["span"], max(0.0, raw), places=2)
        self.assertAlmostEqual(net["optionValueOffset"], apart["span"] - net["span"], places=2)
        self.assertAlmostEqual(net["total"], apart["total"] - net["optionValueOffset"], places=2)
        self.assertGreater(net["optionValueOffset"], 0)
        # a long option alone still never makes the margin negative
        alone = portfolio_margin(self.snap, legs[:1], {"portfolio_option_value": True})
        self.assertEqual(alone["span"], 0)
        self.assertAlmostEqual(alone["total"], alone["premiumPaid"], places=2)


class NclRulesTests(unittest.TestCase):
    """Rules checked against NSE Clearing's client margin file (every client within Rs 22 on SPAN, exposure exact)."""

    @classmethod
    def setUpClass(cls):
        cls.snap = parse_span(FIXTURE)
        cls.cfg = {"calendar_spread_index_pct": 1.75, "calendar_spread_stock_pct": 2.2}

    def test_futures_pair_closest_expiries(self):
        from span.margin import pair_futures
        # long Dec + long Jan, short Feb: Feb pairs with Jan (not Dec)
        self.assertEqual(pair_futures({"20261229": 195, "20270125": 130, "20270223": -65}),
                         [("20270125", "20270223", 65)])
        self.assertEqual(pair_futures({"20261229": 100, "20270125": -150, "20270223": 100}),
                         [("20261229", "20270125", 100), ("20270125", "20270223", 50)])
        self.assertEqual(pair_futures({"20261229": 10, "20270125": 5}), [])

    def test_calendar_spread_file_rate(self):
        legs = [{"u": "NIFTY", "kind": "F", "pe": "20261229", "qty": 65},
                {"u": "NIFTY", "kind": "F", "pe": "20270125", "qty": -65}]
        pct = portfolio_margin(self.snap, legs, self.cfg)["byUnderlying"][0]
        filer = portfolio_margin(self.snap, legs, {**self.cfg, "calendar_spread_file_rates": True})["byUnderlying"][0]
        nifty = self.snap["underlyings"]["NIFTY"]
        rates = [sp["rate"] for sp in nifty["spreads"]
                 if {l["pe"] for l in sp["legs"]} == {"20261229", "20270125"}]
        self.assertTrue(rates)
        self.assertAlmostEqual(filer["spread"], filer["spreadsUsed"][0]["spreads"] * rates[0], places=6)
        self.assertNotAlmostEqual(filer["spread"], pct["spread"], places=2)
        self.assertAlmostEqual(filer["exposure"], pct["exposure"], places=6)  # NSE's 1/3 futures exposure stays

    def test_bought_options_only_need_no_margin(self):
        opts = sorted({(o["pe"], o["k"]) for o in self.snap["underlyings"]["NIFTY"]["options"] if o["o"] == "C"})
        pes = sorted({pe for pe, _ in opts})
        legs = []
        for pe, kind in ((pes[0], "C"), (pes[-1], "P")):
            ks = sorted(k for e, k in opts if e == pe)
            legs.append({"u": "NIFTY", "kind": kind, "pe": pe, "k": ks[len(ks) // 2], "qty": 650})
        for cfg in (self.cfg, {**self.cfg, "calendar_spread_file_rates": True}):
            r = portfolio_margin(self.snap, legs, cfg)
            self.assertEqual(r["span"], 0.0)
            self.assertEqual(r["exposure"], 0.0)


MCX_FIXTURE = ROOT / "tests" / "fixtures" / "MCXRPF-20261130-0300-01-I.spn"  # GOLD + CRUDEOIL, a few strikes
MCX_MARGINS = ROOT / "tests" / "fixtures" / "DailyMargin_20261130140456.csv"  # MCX's daily margin file, FileIDs 1-3


class McxTests(unittest.TestCase):
    """MCX Clearing's SPAN file: options on futures and calendar spreads over expiry ranges."""

    @classmethod
    def setUpClass(cls):
        cls.snap = parse_span(MCX_FIXTURE)
        cls.gold = cls.snap["underlyings"]["GOLD"]
        cls.cfg = {"index_underlyings": [], "exposure_index_pct": 1.0, "exposure_stock_pct": 1.0,
                   "exposure_overrides_pct": {}}

    def test_file_names(self):
        self.assertEqual(snapshot_from_name("MCXRPF-20261130-0300-01-I.spn"), ("20261130", "i1"))
        self.assertEqual(snapshot_from_name("mcxrpf-20261130-1430-04-i.zip"), ("20261130", "i4"))

    def test_parse(self):
        self.assertEqual(self.snap["date"], "2026-11-30")
        self.assertEqual(self.snap["snapshot"], "i1")
        self.assertEqual(set(self.snap["underlyings"]), {"GOLD", "CRUDEOIL"})
        futs = {f["pe"] for f in self.gold["futures"]}
        self.assertTrue(self.gold["options"])
        for o in self.gold["options"]:
            self.assertIn(o["upe"], futs)  # every option sits on a listed GOLD future
            self.assertEqual(len(o["ra"]), 16)
        sp = self.gold["spreads"][0]
        self.assertEqual({l["rs"] for l in sp["legs"]}, {"A", "B"})
        self.assertEqual(sp["legs"][0]["sPe"], sp["legs"][1]["sPe"])

    def test_calendar_spread_over_a_range(self):
        f = self.gold["futures"]
        sp = self.gold["spreads"][0]
        in_range = [x["pe"] for x in f if sp["legs"][0]["sPe"] <= x["pe"] <= sp["legs"][0]["ePe"]]
        self.assertGreaterEqual(len(in_range), 2)
        pos = [{"u": "GOLD", "kind": "F", "pe": in_range[0], "qty": 100},
               {"u": "GOLD", "kind": "F", "pe": in_range[1], "qty": -100}]
        r = portfolio_margin(self.snap, pos, self.cfg)["byUnderlying"][0]
        self.assertAlmostEqual(r["spread"], 100 * sp["rate"])
        one = portfolio_margin(self.snap, pos[:1], self.cfg)["byUnderlying"][0]
        self.assertEqual(one["spread"], 0)
        self.assertLess(r["scan"], one["scan"])  # the two legs offset in the scenarios
        same_side = [dict(pos[0]), dict(pos[1], qty=100)]
        self.assertEqual(portfolio_margin(self.snap, same_side, self.cfg)["byUnderlying"][0]["spread"], 0)

    def test_short_option_exposure_on_its_future(self):
        o = next(o for o in self.gold["options"] if o["upe"] != self.gold["futures"][0]["pe"])
        fut = next(f for f in self.gold["futures"] if f["pe"] == o["upe"])
        pos = [{"u": "GOLD", "kind": o["o"], "pe": o["pe"], "k": o["k"], "qty": -100}]
        r = portfolio_margin(self.snap, pos, self.cfg)["byUnderlying"][0]
        self.assertAlmostEqual(r["exposure"], 100 * fut["p"] * 0.01)

    def test_daily_margin_file(self):
        m1 = load_mcx_margins(MCX_MARGINS, 1)
        self.assertEqual(m1["GOLD"]["20261204"]["initial"], 10.13)  # the same 10.13% our SPAN gives
        self.assertEqual(m1["GOLD"]["20261204"]["elmS"], 1.25)
        al = m1["ALUMINI"]["20261130"]
        self.assertEqual((al["tender"], al["delivery"]), (25.02, 25.0))
        self.assertEqual(m1["COTTONOIL"]["20261130"]["addS"], 2.0)
        self.assertEqual(m1["MCXBULLDEX"]["20261230"]["elmL"], 1.0)
        self.assertEqual(load_mcx_margins(MCX_MARGINS, 5)["GOLD"]["20261204"]["initial"], 9.82)  # latest issued: FileID 3
        self.assertEqual(load_mcx_margins(MCX_MARGINS, 1, include_delivery=False)["ALUMINI"]["20261130"]["delivery"], 0)
        # SPAN's own price scan % for GOLD Dec matches the file's initial margin
        f = self.gold["futures"][0]
        self.assertAlmostEqual(max(f["ra"]) / f["p"] * 100, 10.13, places=2)

    def test_lot_table(self):
        cfg = json.loads((ROOT / "config.json").read_text())
        t = mcx_lot_table(cfg)
        self.assertEqual((t["GOLD"], t["GOLDM"], t["SILVER"], t["SILVER100"]), (100, 10, 30, 10))
        self.assertEqual((t["CRUDEOIL"], t["NATURALGAS"], t["COPPER"], t["NICKEL"]), (100, 1250, 2500, 250))
        self.assertEqual((t["NATGASLITE"], t["NATGASMINI"]), (500, 250))  # NATGASLITE: MCX/TRD/702/2026
        self.assertEqual(mcx_lot_table({**cfg, "mcx_lots": {"GOLD": 7}})["GOLD"], 7)  # config wins

    def test_extra_margins(self):
        under = dict(self.gold)
        f = under["futures"][0]
        x = {"elmL": 1.25, "elmS": 1.5, "addL": 2.0, "addS": 3.0, "splL": 4.0, "splS": 5.0, "tender": 25.0, "delivery": 10.0}
        under["extra"] = {f["pe"]: x}
        snap = {"underlyings": {"GOLD": under}}
        v = 100 * f["p"]
        r = portfolio_margin(snap, [{"u": "GOLD", "kind": "F", "pe": f["pe"], "qty": 100}], self.cfg)
        self.assertAlmostEqual(r["exposure"], v * 0.0125)
        self.assertAlmostEqual(r["additional"], v * 0.02)
        self.assertAlmostEqual(r["special"], v * 0.04)
        self.assertAlmostEqual(r["tender"], v * 0.25)
        self.assertAlmostEqual(r["delivery"], v * 0.10)
        self.assertAlmostEqual(r["total"], r["span"] + v * (0.0125 + 0.02 + 0.04 + 0.25 + 0.10))
        s = portfolio_margin(snap, [{"u": "GOLD", "kind": "F", "pe": f["pe"], "qty": -100}], self.cfg)
        self.assertAlmostEqual(s["exposure"] + s["otherMargins"], v * (0.015 + 0.03 + 0.05 + 0.25 + 0.10))

    def test_bhavcopy_value_and_initial_margin_floor(self):
        under = dict(self.gold)
        f = under["futures"][0]
        x = {"elmL": 1.25, "elmS": 1.25, "addL": 0, "addS": 0, "splL": 0, "splS": 0, "tender": 0, "delivery": 0}
        snap = {"underlyings": {"GOLD": under}}
        pos = [{"u": "GOLD", "kind": "F", "pe": f["pe"], "qty": 100}]
        # % margins at the bhavcopy close (vp), not the SPAN file's price
        under["extra"] = {f["pe"]: {**x, "vp": f["p"] * 1.1}}
        r = portfolio_margin(snap, pos, self.cfg)
        self.assertAlmostEqual(r["exposure"], 100 * f["p"] * 1.1 * 0.0125)
        # Initial Margin % above the SPAN scan: the floor sets the SPAN margin
        under["extra"] = {f["pe"]: {**x, "vp": f["p"], "initial": 90.0}}
        r = portfolio_margin(snap, pos, self.cfg)
        self.assertAlmostEqual(r["span"], 100 * f["p"] * 0.9)
        self.assertTrue(r["byUnderlying"][0]["floorApplied"])
        # below the scan: SPAN unchanged
        under["extra"] = {f["pe"]: {**x, "vp": f["p"], "initial": 0.01}}
        self.assertFalse(portfolio_margin(snap, pos, self.cfg)["byUnderlying"][0]["floorApplied"])
        # a calendar spread (long one month, short another) gets no floor
        if len(under["futures"]) > 1:
            g = under["futures"][1]
            under["extra"] = {f["pe"]: {**x, "vp": f["p"], "initial": 90.0}, g["pe"]: {**x, "vp": g["p"], "initial": 90.0}}
            r = portfolio_margin(snap, pos + [{"u": "GOLD", "kind": "F", "pe": g["pe"], "qty": -100}], self.cfg)
            self.assertEqual(r["byUnderlying"][0]["initialMarginFloor"], 0)

    def test_build_and_browser_engine(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            raw = tmp / "raw"
            raw.mkdir()
            shutil.copy(MCX_FIXTURE, raw / MCX_FIXTURE.name)
            shutil.copy(FIXTURE, raw / FIXTURE.name)
            # MCX's margin file, with tender/additional/special/delivery put on GOLD's near month to exercise them
            near = self.gold["futures"][0]["pe"]
            exp = datetime.strptime(near, "%Y%m%d").strftime("%d%b%Y").upper()
            rows = list(csv.reader(MCX_MARGINS.open(newline="")))
            hdr = rows[0]
            for r in rows[1:]:
                if r[1] == "1" and r[3] == "GOLD" and r[4] == exp:
                    for col, val in (("Tender Margin(%)", "5"), ("Additional Short Margin(%)", "2"),
                                     ("Special Long Margin(%)", "3"), ("Delivery Margin(%)", "4")):
                        r[hdr.index(col)] = val
            with open(raw / MCX_MARGINS.name, "w", newline="") as fh:
                csv.writer(fh, quoting=csv.QUOTE_ALL).writerows(rows)
            api = tmp / "api"
            build(raw, api=api, store=tmp / "store")
            build(raw, api=api / "mcx", store=tmp / "store" / "mcx", exchange="mcx")
            meta = json.loads((api / "mcx" / "meta.json").read_text())
            self.assertEqual(meta["exchange"], "mcx")
            self.assertEqual({u["sym"] for u in meta["underlyings"]}, {"GOLD", "CRUDEOIL"})
            self.assertEqual(meta["config"]["exposure_stock_pct"], 1.0)
            self.assertEqual(json.loads((api / "mcx" / "lots.json").read_text())["GOLD"][self.gold["futures"][0]["pe"]], 100)
            self.assertEqual(meta["marginFile"], MCX_MARGINS.name)
            gold_c = json.loads((api / "mcx" / "contracts" / "GOLD.json").read_text())
            self.assertEqual(gold_c["extra"][near][:8], [1.25, 1.25, 0.0, 2.0, 3.0, 0.0, 5.0, 4.0])
            # Initial Margin %, then the value price: no bhavcopy before this day, so the SPAN file's price
            self.assertEqual(gold_c["extra"][near][9], self.gold["futures"][0]["p"])
            hist = json.loads((api / "mcx" / "history" / "GOLD.json").read_text())[-1]
            self.assertEqual((hist["expPct"], hist["othPct"]), (1.25, 5 + 2 + 0 + 4))
            self.assertTrue((api / "meta.json").exists())  # NSE output untouched by the MCX build
            self.assertEqual({u["sym"] for u in json.loads((api / "meta.json").read_text())["underlyings"]},
                             {"NIFTY", "RELIANCE"})
            build(raw, api=api, store=tmp / "store")  # rebuilding NSE keeps api/mcx
            self.assertTrue((api / "mcx" / "meta.json").exists())
            if not shutil.which("node"):
                self.skipTest("Node.js not installed: skipping browser-engine check")
            f = self.gold["futures"]
            o = next(o for o in self.gold["options"] if o["upe"] != f[0]["pe"])
            o_near = next((o for o in self.gold["options"] if o["upe"] == f[0]["pe"]), o)
            cases = [
                [{"u": "GOLD", "kind": "F", "pe": f[0]["pe"], "qty": 100}],
                [{"u": "GOLD", "kind": "F", "pe": f[0]["pe"], "qty": -100},
                 {"u": "GOLD", "kind": o_near["o"], "pe": o_near["pe"], "k": o_near["k"], "qty": -100}],
                [{"u": "GOLD", "kind": "F", "pe": f[0]["pe"], "qty": 100},
                 {"u": "GOLD", "kind": "F", "pe": f[1]["pe"], "qty": -100}],
                [{"u": "GOLD", "kind": o["o"], "pe": o["pe"], "k": o["k"], "qty": -100},
                 {"u": "GOLD", "kind": "F", "pe": o["upe"], "qty": 100},
                 {"u": "CRUDEOIL", "kind": "F", "pe": self.snap["underlyings"]["CRUDEOIL"]["futures"][0]["pe"], "qty": -100}],
            ]
            js = f"""
              import {{ expandUnderlying, portfolioMargin }} from {json.dumps((ROOT / "site/js/margin.js").as_uri())};
              import fs from "fs";
              const u = {{}};
              for (const s of ["GOLD", "CRUDEOIL"])
                u[s] = expandUnderlying(JSON.parse(fs.readFileSync({json.dumps(str(api / "mcx" / "contracts"))} + "/" + s + ".json")));
              console.log(JSON.stringify({json.dumps(cases)}.map((c) => portfolioMargin(u, c, {json.dumps(meta["config"])}))));
            """
            out = subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True, text=True, check=True)
            snap = parse_span(MCX_FIXTURE)  # the Python engine with the same margin rates the build attached
            mm = load_mcx_margins(raw / MCX_MARGINS.name, 1)
            for sym, u in snap["underlyings"].items():
                u["extra"] = {x["pe"]: mm[sym][x["pe"]] for x in u["futures"] if x["pe"] in mm.get(sym, {})}
            results = json.loads(out.stdout)
            self.assertGreater(results[0]["tender"], 0)
            for case, j in zip(cases, results):
                p = portfolio_margin(snap, case, meta["config"])
                for key in ("span", "exposure", "additional", "special", "tender", "delivery", "premiumPaid", "total"):
                    self.assertAlmostEqual(p[key], j[key], places=2, msg=f"{key} for {case}")
        finally:
            shutil.rmtree(tmp)


class PortfolioFileTests(unittest.TestCase):
    """span/portfolio.py (the desktop app's engine): reading positions files and margining them."""

    @classmethod
    def setUpClass(cls):
        from span.portfolio import load_market
        cls.m = load_market(FIXTURE)

    def _read(self, text, name="pos.csv", **kw):
        from span.portfolio import read_positions
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / name
            if name.endswith(".gz"):
                import gzip
                with gzip.open(p, "wt", encoding="utf-8", newline="") as fh:
                    fh.write(text)
            else:
                p.write_text(text, encoding="utf-8")
            return read_positions(p, self.m, **kw)

    def _direct(self, legs):
        return portfolio_margin(self.m["snapshot"], legs, self.m["cfg"])

    def test_broker_export(self):
        from span.portfolio import compute
        book = self._read('"Product","Instrument","Qty.","Avg.","LTP"\n'
                          '"NRML","NIFTY26DECFUT",65,1,1\n'
                          '"NRML","NIFTY26D0125000PE",-65,1,1\n'
                          '"NRML","RELIANCE26DECFUT",-500,1,1\n'
                          '"NRML","RELIANCE26DECFUT",500,1,1\n'
                          '"NRML","TCS26DECFUT",100,1,1\n'
                          '"NRML","NIFTY26DEC99000CE",65,1,1\n')
        # RELIANCE monthly is 29 Dec (NSE, Tuesday), not the BSE 31 Dec in the same file; its two rows net to zero
        self.assertEqual(book["groups"], {"": {("NIFTY", "F", "20261229", None): 65,
                                               ("NIFTY", "P", "20261201", 25000.0): -65}})
        self.assertEqual(sorted(r["status"] for r in book["skipped"]),
                         ["Contract not recognised (or not in this SPAN file)", "Strike not in this SPAN file"])
        res = compute(self.m, book)
        direct = self._direct([{"u": "NIFTY", "kind": "F", "pe": "20261229", "qty": 65},
                               {"u": "NIFTY", "kind": "P", "pe": "20261201", "k": 25000, "qty": -65}])
        self.assertAlmostEqual(res["total"]["total"], direct["total"], places=6)
        self.assertAlmostEqual(res["total"]["need"], direct["total"] - direct["premiumPaid"], places=6)
        self.assertFalse(res["multi"])

    def test_exchange_file_with_clients(self):
        from span.portfolio import compute
        book = self._read("Client Code,Instrument Type,Symbol,Expiry Date,Strike Price,Option Type,"
                          "BF Long Qty,BF Short Qty,Post Ex Asgmnt Long Qty,Post Ex Asgmnt Short Qty\n"
                          "A1,FUTIDX,NIFTY,29-DEC-2026,0,XX,0,0,130,0\n"
                          "A1,OPTIDX,NIFTY,01-DEC-2026,25000,PE,0,0,0,65\n"
                          "B2,FUTSTK,RELIANCE,29-DEC-2026,0,XX,500,0,0,500\n")
        self.assertEqual(book["clients"], ["A1", "B2"])
        self.assertEqual(book["groups"], {"A1": {("NIFTY", "F", "20261229", None): 130,
                                                 ("NIFTY", "P", "20261201", 25000.0): -65},
                                          "B2": {("RELIANCE", "F", "20261229", None): -500}})
        res = compute(self.m, book)
        a1 = self._direct([{"u": "NIFTY", "kind": "F", "pe": "20261229", "qty": 130},
                           {"u": "NIFTY", "kind": "P", "pe": "20261201", "k": 25000, "qty": -65}])
        b2 = self._direct([{"u": "RELIANCE", "kind": "F", "pe": "20261229", "qty": -500}])
        self.assertAlmostEqual(res["total"]["total"], a1["total"] + b2["total"], places=6)  # no offset across clients

    def test_ncl_position_file(self):
        """NSE Clearing's UDiFF position file: net = PstExrcAssgndLngQty - PstExrcAssgndShrtQty, per client."""
        from span.portfolio import NCL_COLS, client_detail, compute, export_xlsx
        h = ("Sgmt,Src,RptgDt,BizDt,TradRegnOrgn,ClrMmbId,BrkrOrCtdnPtcptId,ClntTp,ClntId,FinInstrmTp,ISIN,TckrSymb,"
             "XpryDt,FininstrmActlXpryDt,StrkPric,OptnTp,NewBrdLotQty,OpngLngQty,OpngLngVal,OpngShrtQty,OpngShrtVal,"
             "OpnBuyTradgQty,OpnBuyTradgVal,OpnSellTradgQty,OpnSellTradgVal,PreExrcAssgndLngQty,PreExrcAssgndLngVal,"
             "PreExrcAssgndShrtQty,PreExrcAssgndShrtVal,ExrcdQty,AssgndQty,PstExrcAssgndLngQty,PstExrcAssgndLngVal,"
             "PstExrcAssgndShrtQty,PstExrcAssgndShrtVal,SttlmPric,RefRate,PrmAmt,DalyMrkToMktSettlmVal,"
             "FutrsFnlSttlmVal,ExrcAssgndVal,Rmks,Rsvd1,Rsvd2,Rsvd3,Rsvd4")
        self.assertTrue(all(c in h for c in NCL_COLS))

        def row(client, tp, sym, xp, k, opt, lng, sht, lot=65):
            c = dict.fromkeys(h.split(","), "0")
            c.update(Sgmt="FO", Src="NCL", RptgDt="2026-11-27", BizDt="2026-11-27", ClntTp="C", ClntId=client,
                     FinInstrmTp=tp, TckrSymb=sym, XpryDt=xp, FininstrmActlXpryDt=xp, StrkPric=f" {k:.2f}",
                     OptnTp=opt, NewBrdLotQty=str(lot), PstExrcAssgndLngQty=str(lng), PstExrcAssgndShrtQty=str(sht))
            return ",".join(c[x] for x in h.split(","))
        text = "\n".join([h,
                          row("C1", "IDF", "NIFTY", "2026-12-29", 0, "", 130, 0),
                          row("C1", "IDO", "NIFTY", "2026-12-01", 25000, "PE", 0, 65),
                          row("C1", "IDO", "NIFTY", "2026-12-01", 25050, "PE", 65, 65),       # flat: ignored
                          row("C2", "STF", "RELIANCE", "2026-12-29", 0, "", 0, 500, 500),
                          row("C2", "IDO", "NIFTY", "2026-11-27", 25000, "CE", 0, 65),       # expired that day
                          row("C3", "STO", "NOSUCH", "2026-12-29", 100, "CE", 10, 0)]) + "\n"
        book = self._read(text, name="Position_NCL_FO_0_TM_1_20261127_F_0000.csv.gz")
        self.assertEqual(book["format"], "ncl")
        self.assertEqual(book["groups"], {"C1": {("NIFTY", "F", "20261229", None): 130.0,
                                                 ("NIFTY", "P", "20261201", 25000.0): -65.0},
                                          "C2": {("RELIANCE", "F", "20261229", None): -500.0}})
        self.assertEqual(book["contracts"][("RELIANCE", "F", "20261229", None)][1], 500)  # lot from NewBrdLotQty
        self.assertEqual(sorted(r["status"][:12] for r in book["skipped"]), ["Expired on 2", "Underlying n"])
        res = compute(self.m, book)
        c1 = self._direct([{"u": "NIFTY", "kind": "F", "pe": "20261229", "qty": 130},
                           {"u": "NIFTY", "kind": "P", "pe": "20261201", "k": 25000, "qty": -65}])
        c2 = self._direct([{"u": "RELIANCE", "kind": "F", "pe": "20261229", "qty": -500}])
        self.assertAlmostEqual(res["total"]["total"], c1["total"] + c2["total"], places=6)
        self.assertEqual([c[0] for c in res["clients"]], sorted(["C1", "C2"], key=lambda c: -{"C1": c1, "C2": c2}[c]["total"]))
        self.assertAlmostEqual(client_detail(self.m, book, "C1")["res"]["total"], c1["total"], places=6)
        self.assertEqual({(c["label"], c["net"], c["clients"]) for c in res["contracts"]},
                         {("NIFTY 29 DEC 2026 FUT", 130, 1), ("NIFTY 1 DEC 2026 25000 PE", -65, 1),
                          ("RELIANCE 29 DEC 2026 FUT", -500, 1)})
        try:
            import openpyxl  # noqa: F401
        except ImportError:
            return
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "m.xlsx"
            export_xlsx(res, self.m, book, out)
            wb = openpyxl.load_workbook(out, read_only=True)
            self.assertEqual(wb.sheetnames, ["Summary", "Clients", "By underlying", "Contracts", "Positions", "Not used"])
            wb.close()

    def test_mg13_compare(self):
        from span.portfolio import compare_mg13, read_mg13
        res = {"clients": [("A1", 2, 1000.0, 200.0, 0, 0, 0, 0, 1200.0, 1200.0),
                           ("B2", 1, 500.0, 50.0, 0, 0, 0, 0, 550.0, 550.0),
                           ("C3", 1, 0.0, 0.0, 0, 0, 0, 0, 10.0, 0.0)]}
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "F_MG13_1_04122026.lis"
            p.write_text("04-DEC-2026,A1,1000.40,0.00,200.00,0.00,0.00,1200.40,1300.00,C\n"
                         "04-DEC-2026,B2,480.00,0.00,50.00,0.00,25.00,555.00,560.00,C\n"
                         "04-DEC-2026,Z9,0.00,0.00,0.00,0.00,0.00,0.00,99.00,C\n", encoding="utf-8")
            mg = read_mg13(p)
        self.assertEqual(mg["clients"]["B2"], {"span": 480.0, "exposure": 50.0, "premium": 25.0, "eod": 555.0,
                                               "peak": 560.0})
        cmp = compare_mg13(res, mg)
        self.assertEqual([r[0] for r in cmp["rows"]], ["B2", "A1"])  # largest difference first; no-margin clients out
        self.assertEqual(cmp["bands"], {"within ₹1": 1, "within ₹100": 1, "within 1%": 0, "more than 1%": 0})
        self.assertAlmostEqual(cmp["appSpan"] - cmp["mgSpan"], 19.6, places=6)

    def test_ncl_margin_file(self):
        """Margin_NCL_FO_0_CM_*: client (Lvl P) rows; .s run -> SPANMrgn/LossMrgn, i1 run -> the Min columns."""
        import gzip
        from span.portfolio import compare_mg13, find_mg13, read_mg13
        head = ("Sgmt,Src,RptgDt,BizDt,Lvl,ClntId,SPANMrgn,LossMrgn,CnsltdCrstllsdOblgtnMrg,SPANMrgnMin,"
                "XtrmLossMrgnMin,AggtPeakLbltyRptd,EndOfDayRqrmntRptd")
        body = ["FO,NCL,2026-12-04,2026-12-04,P,A1,1100.00,210.00,0.00,1000.00,200.00,1400.00,1310.00",
                "FO,NCL,2026-12-04,2026-12-04,C,A1,,205.00,,,,,",  # contract-level row: ignored
                "FO,NCL,2026-12-04,2026-12-04,P,Z9,0.00,0.00,5.00,0.00,0.00,5.00,5.00"]
        res = {"clients": [("A1", 2, 1100.0, 210.0, 0, 0, 0, 0, 1310.0, 1310.0)], "snapshot": "s"}
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "Margin_NCL_FO_0_CM_1_20261204_F_0000.csv.gz"
            with gzip.open(p, "wt", encoding="utf-8") as fh:
                fh.write(chr(10).join([head, *body]) + chr(10))
            (Path(d) / "F_MG13_1_04122026.lis").write_text("", encoding="utf-8")
            self.assertEqual(find_mg13(Path(d) / "Position_NCL_FO_0_TM_1_20261204_F_0000.csv.gz").name, p.name)
            mg = read_mg13(p)
        self.assertEqual(mg["kind"], "ncl")
        self.assertEqual(mg["clients"]["A1"]["span"], 1000.0)
        cmp = compare_mg13(res, mg)
        self.assertEqual(cmp["rows"], [("A1", 1100.0, 1100.0, 210.0, 210.0, 0.0)])
        cmp = compare_mg13({**res, "snapshot": "i1"}, mg)
        self.assertAlmostEqual(cmp["rows"][0][5], 110.0)
        self.assertIn("SPANMrgnMin", cmp["basis"])

    def test_lots_need_a_lot_size(self):
        book = self._read("Symbol,Type,Expiry,Strike,Lots\nNIFTY,FUT,2026-12-29,,2\n")
        self.assertTrue(book["qtyIsLots"])
        self.assertIn("no lot size", book["skipped"][0]["status"])


class HistoryWindowTests(unittest.TestCase):
    def test_prune_keeps_every_file_of_the_window(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            days = ["2026-11-20", "2026-11-23", "2026-11-25", "2026-11-26", "2026-11-27"]
            for d in days:
                for s in ("i1", "i2", "i3", "i4", "i5", "s"):
                    (tmp / f"{d}_{s}.json").write_text("{}")
            dropped = prune_history(tmp, 3)
            left = sorted(p.stem for p in tmp.glob("*.json"))
            self.assertEqual(left, sorted(f"{d}_{s}" for d in days[-3:]  # every file of the last 3 days
                                          for s in ("i1", "i2", "i3", "i4", "i5", "s")))
            self.assertEqual(dropped, 30 - len(left))
            self.assertEqual(prune_history(tmp, 3), 0)  # idempotent
        finally:
            shutil.rmtree(tmp)


class BodTests(unittest.TestCase):
    def test_bod_vs_bod(self):
        def snap(date, s, spot, fut, scan, exp):
            return {"date": date, "snap": s, "created": "", "rows": {"ABC": {
                "spot": spot, "scanPct": 10.0, "fut": fut, "futExpiry": "20261229",
                "futScanShort": scan, "expPct": exp, "atmIv": 30.0}}}
        summaries = [snap("2026-11-26", "i1", 100, 101, 10, 3.5), snap("2026-11-26", "s", 99, 100, 10, 3.5),
                     snap("2026-11-27", "i1", 110, 111, 12, 18.5), snap("2026-11-27", "i2", 1, 1, 1, 1)]
        bod = bod_vs_bod(summaries, {"ABC": {"20261229": 100}})
        self.assertEqual((bod["prevDate"], bod["date"]), ("2026-11-26", "2026-11-27"))  # i1 vs i1, not s or i2
        r = bod["rows"][0]
        self.assertEqual(r["priceChgPct"], 10.0)
        self.assertAlmostEqual(r["totalPrev"], 10 * 100 + 101 * 0.035 * 100)  # SPAN + exposure, per lot
        self.assertAlmostEqual(r["total"], 12 * 100 + 111 * 0.185 * 100)
        self.assertAlmostEqual(r["totalChg"], r["total"] - r["totalPrev"], places=2)
        self.assertIsNone(bod_vs_bod(summaries[:2], {}))  # one day only: nothing to compare


class ImporterTests(unittest.TestCase):
    """site/js/importer.js: reading positions from broker CSVs and screenshot text (runs under Node)."""

    def _run(self, js_body):
        if not shutil.which("node"):
            self.skipTest("Node.js not installed")
        js = f"""
          import * as I from {json.dumps((ROOT / "site/js/importer.js").as_uri())};
          const syms = ["NIFTY", "BANKNIFTY", "NIFTYNXT50", "RELIANCE", "M&M", "BAJAJ-AUTO", "IDEA", "SENSEX"];
          const pick = (c) => c && [c.u, c.kind, c.year, c.month, c.day, c.k];
          {js_body}
        """
        out = subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True, text=True, check=True)
        return json.loads(out.stdout)

    def test_contract_formats(self):
        got = self._run("""console.log(JSON.stringify([
            "NIFTY26DEC26000CE", "NIFTY26DECFUT", "NIFTY2612326000CE", "M&M26DECFUT", "BAJAJ-AUTO26DEC9000PE",
            "NIFTY 30 DEC 26000 CE", "NIFTY DEC FUT", "NIFTY 30th w DEC 26000 PE", "BANKNIFTY 30-Dec-2026 52000 CE",
            "NIFTY 2026-12-29 26000 CALL", "RELIANCE DEC 1400 CE", "IDEA 30 DEC 12.5 PE", "NIFTYNXT50 DEC FUT",
            "TCS DEC FUT"].map((t) => pick(I.parseContract(t, syms)?.contract))));""")
        self.assertEqual(got, [
            ["NIFTY", "C", 2026, 12, None, 26000], ["NIFTY", "F", 2026, 12, None, None],
            ["NIFTY", "C", 2026, 1, 23, 26000], ["M&M", "F", 2026, 12, None, None],
            ["BAJAJ-AUTO", "P", 2026, 12, None, 9000], ["NIFTY", "C", None, 12, 30, 26000],
            ["NIFTY", "F", None, 12, None, None], ["NIFTY", "P", None, 12, 30, 26000],
            ["BANKNIFTY", "C", 2026, 12, 30, 52000], ["NIFTY", "C", 2026, 12, 29, 26000],
            ["RELIANCE", "C", None, 12, None, 1400],  # strike 1400 isn't a year
            ["IDEA", "P", None, 12, 30, 12.5], ["NIFTYNXT50", "F", None, 12, None, None],
            None,  # unknown underlying
        ])

    def test_csv_and_screenshot_text(self):
        got = self._run("""
          const zerodha = "Product,Instrument,Qty.,Avg.,LTP\\nNRML,NIFTY26DEC26000CE,-75,125.4,130\\nNRML,NIFTY26DECFUT,75,25900,25910\\nNRML,BANKNIFTY26DECFUT,0,1,1\\n";
          const tpl = "Symbol,Type,Expiry,Strike,Qty\\nNIFTY,FUT,2026-12-29,,65\\nNIFTY,CE,2026-12-29,26000,-65\\n";
          const sides = "Scrip,Buy/Sell,Quantity\\nNIFTY 29 DEC 2026 25000 PE,SELL,130\\n";
          const ocr = ["NRML NIFTY 30th w DEC 26000 CE NFO -75 125.40 130.05", "NIFTY DEC FUT NFO 1,950 25,900.00", "BANKNIFTY DEC 52000 PE", "Qty. -30 Avg. 410.20",
                       "NRML  BANKNIFTY DEC FUT NFO           30            63,500.00 63,535.30"];
          const q = (r) => r.candidates.map((c) => [...pick(c), c.qty]);
          console.log(JSON.stringify([q(I.candidatesFromCSV(zerodha, syms)), q(I.candidatesFromCSV(tpl, syms)),
            q(I.candidatesFromCSV(sides, syms)), I.candidatesFromText(ocr, syms).map((c) => [...pick(c), c.qty])]));""")
        self.assertEqual(got[0], [["NIFTY", "C", 2026, 12, None, 26000, -75], ["NIFTY", "F", 2026, 12, None, None, 75]])  # qty 0 skipped
        self.assertEqual(got[1], [["NIFTY", "F", 2026, 12, 29, None, 65], ["NIFTY", "C", 2026, 12, 29, 26000, -65]])
        self.assertEqual(got[2], [["NIFTY", "P", 2026, 12, 29, 25000, -130]])  # SELL column makes it short
        self.assertEqual(got[3], [["NIFTY", "C", None, 12, 30, 26000, -75], ["NIFTY", "F", None, 12, None, None, 1950],
                                  ["BANKNIFTY", "P", None, 12, None, 52000, -30],  # qty from the "Qty." line below
                                  ["BANKNIFTY", "F", None, 12, None, None, 30]])   # 30 is the qty, not the year 2030

    def test_overnight_and_open_quantities(self):
        """A delta report with overnight_qty (start of day) and open_qty (now): both are read; summary rows skipped."""
        got = self._run("""
          const csv = "tradingsymbol,Underlying,overnight_qty,open_qty,delta,lot_size\\n" +
            "Z=====Summary=====Z,NIFTY,150,0,,75\\nNIFTY26DEC26000CE,NIFTY,300,150,0.12,75\\n" +
            "NIFTY26DEC25000CE,NIFTY,-300,-300,0.27,75\\nNIFTY26DEC24000CE,NIFTY,150,0,0.5,75\\n";
          const ocr = ["tradingsymbol Underlying overnight_qty open_qty delta", "Z=====Summary=====Z NIFTY 150 0 18.03",
                       "NIFTY26DEC26000CE NIFTY 300 150 0.12 37.05"];
          const q = (r) => r.candidates.map((c) => [c.k, c.bodQty, c.qty]);
          console.log(JSON.stringify([q(I.candidatesFromCSV(csv, syms)),
            I.candidatesFromText(ocr, syms).map((c) => [c.k, c.bodQty, c.qty])]));""")
        self.assertEqual(got[0], [[26000, 300, 150], [25000, -300, -300], [24000, 150, 0]])  # closed today: kept
        self.assertEqual(got[1], [[26000, 300, 150]])

    def test_delta_report_with_underlying_first(self):
        """The RMS delta report has an Underlying column before tradingsymbol: the full contract name wins."""
        got = self._run("""
          const csv = "silo,account_id,exchange,product,Underlying,tradingsymbol,overnight_qty,open_qty,lot_size,delta\\n" +
            'i,ZS1,NFO,NRML,NIFTY,Z=====Summary=====Z,"1,050","1,050",75,\\n' +
            "i,ZS1,NFO,NRML,NIFTY,NIFTY26DEC26000CE,150,300,75,0.64\\n";
          const ocr = ["silo account_id exchange product Underlying tradingsymbol overnight_qty open_qty lot_size delta",
                       "i ZS1 NFO NRML NIFTY NIFTY26DEC26000CE 150 300 75 0.64"];
          console.log(JSON.stringify([I.candidatesFromCSV(csv, syms).candidates.map((c) => [c.u, c.k, c.bodQty, c.qty, c.error || null]),
            I.candidatesFromText(ocr, syms).map((c) => [c.u, c.k, c.bodQty, c.qty])]));""")
        self.assertEqual(got[0], [["NIFTY", 26000, 150, 300, None]])
        self.assertEqual(got[1], [["NIFTY", 26000, 150, 300]])

    def _ban(self, cases):
        """banCheck on each case: [rows [[bq, lq, d], ...], spot] -> the fields that matter."""
        js = f"""
          import {{ banCheck }} from {json.dumps((ROOT / "site/js/banrules.js").as_uri())};
          const cases = {json.dumps(cases)};
          console.log(JSON.stringify(cases.map(([rows, spot]) => {{
            const r = banCheck(rows.map(([bq, lq, d]) => ({{ bq, lq, d }})), spot);
            return {{ breach: r.breach, base: r.base ?? null, now: r.now ?? null, addSum: r.addSum ?? null,
              fresh: r.fresh.map((a) => a.i), qty: r.qty, total: Math.round(r.total * 100) / 100, missing: !!r.missing }};
          }})));"""
        out = subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True, text=True, check=True)
        return json.loads(out.stdout)

    def test_ban_rules(self):
        """F&O ban: the user's APLAPOLLO cases (lot 350, spot 1,613.50) and the edges of the rules."""
        if not shutil.which("node"):
            self.skipTest("Node.js not installed")
        C1500, C1520, FUT, C1620 = 0.6897, 0.6608, 1, 0.51
        bod = [[350, 350, C1500], [700, 700, C1520]]  # BOD: 1 lot 1500 CE, 2 lots 1520 CE, FutEq +704
        got = self._ban([
            # calls closed, a future bought: FutEq fell, but the only addition adds delta -> breach, no penalty
            [[[350, 0, C1500], [700, 0, C1520], [0, 350, FUT]], 1613.5],
            # calls kept, future bought and 4 lots of 1620 CE sold: additions together -364 -> fine
            [bod + [[0, 350, FUT], [0, -1400, C1620]], 1613.5],
            # the same without the future: FutEq +704 -> -10 changes sign -> 10 violated, min Rs 5,000 + GST
            [bod + [[0, -1400, C1620]], 1613.5],
            # no trades: deltas moving alone is never a breach
            [[[350, 350, 0.9], [700, 700, 0.9]], 1613.5],
            # flat at BOD, a future sold: any addition is a breach; 350 x 1613.5 -> 1% = 5,647.25 + GST
            [[[0, -350, FUT]], 1613.5],
            # FutEq grows 100x: penalty capped at Rs 1,00,000 + GST
            [[[350, 35000, FUT]], 1613.5],
            # a delta missing: can't be worked out, no breach claimed
            [[[350, 700, None]], 1613.5],
            # part of a position closed: not an addition, FutEq fell
            [[[700, 350, C1520]], 1613.5],
            # a long call turned short: the new side is an addition; FutEq changes sign
            [[[700, -350, C1520]], 1613.5],
            # a short future closed, far calls left: only +2.1, but the sign changed
            [[[-40000, 0, FUT], [50000, 50000, 0.000042]], 100],
            # the same with under half a unit left: still a change of sign
            [[[-40000, 0, FUT], [5000, 5000, 0.000042]], 100],
            # everything closed: 0 isn't a change of sign
            [[[-40000, 0, FUT], [50000, 0, 0.000042]], 100],
        ])
        self.assertEqual(got[0], {"breach": True, "base": 704, "now": 350, "addSum": 350, "fresh": [2], "qty": 0, "total": 0, "missing": False})
        self.assertEqual(got[1], {"breach": False, "base": 704, "now": 340, "addSum": -364, "fresh": [], "qty": 0, "total": 0, "missing": False})
        self.assertEqual(got[2], {"breach": True, "base": 704, "now": -10, "addSum": -714, "fresh": [], "qty": 10, "total": 5900, "missing": False})
        self.assertEqual(got[3], {"breach": False, "base": 945, "now": 945, "addSum": 0, "fresh": [], "qty": 0, "total": 0, "missing": False})
        self.assertEqual(got[4], {"breach": True, "base": 0, "now": -350, "addSum": -350, "fresh": [0], "qty": 350, "total": 6663.76, "missing": False})
        self.assertEqual(got[5], {"breach": True, "base": 350, "now": 35000, "addSum": 34650, "fresh": [0], "qty": 34650, "total": 118000, "missing": False})
        self.assertEqual(got[6], {"breach": False, "base": None, "now": None, "addSum": None, "fresh": [], "qty": 0, "total": 0, "missing": True})
        self.assertEqual(got[7], {"breach": False, "base": 463, "now": 231, "addSum": 0, "fresh": [], "qty": 0, "total": 0, "missing": False})
        self.assertEqual([(g["breach"], g["qty"], g["total"]) for g in got[9:]], [(True, 2, 5900), (True, 1, 5900), (False, 0, 0)])
        self.assertEqual(got[8], {"breach": True, "base": 463, "now": -231, "addSum": -231, "fresh": [], "qty": 231, "total": 5900, "missing": False})

    def test_zerodha_weekly_marks(self):
        """Kite prints "3rd" with a raised "rd" and a tiny "w" icon; OCR turns those into stray marks."""
        got = self._run("""console.log(JSON.stringify([
            "NRML SENSEX 3rd w DEC 73500 PE BFO -20 4.35 3.15 +24.00 -27.59%",
            "NRML SENSEX 3\\" w DEC 74000 PE BFO 20 5.75 3.55 -44.00 -38.26%",
            "NRML SENSEX 3° » DEC 73500 PE BFO -20 4.35",
            "NRML NIFTY DEC 22500 PE NFO -65 19.55 10.20 +607.75 -47.83%",
          ].map((l) => { const c = I.candidatesFromText([l], syms)[0]; return [...pick(c), c.qty]; })));""")
        self.assertEqual(got, [
            ["SENSEX", "P", None, 12, 3, 73500, -20],  # day 3, not strike 3
            ["SENSEX", "P", None, 12, 3, 74000, 20],
            ["SENSEX", "P", None, 12, 3, 73500, -20],
            ["NIFTY", "P", None, 12, None, 22500, -65],
        ])

    def test_resolve_expiry(self):
        got = self._run("""
          const e = ["20261201", "20261208", "20261229", "20270126", "20271228"];
          console.log(JSON.stringify([
            I.resolveExpiry({ month: 12, year: null, day: null }, e, "20261130"),  // monthly: last in Dec 2026
            I.resolveExpiry({ month: 12, year: 2026, day: 8 }, e, "20261130"),     // exact weekly
            I.resolveExpiry({ month: 12, year: null, day: 26 }, e, "20261130"),    // "26 DEC" = Dec 2026
            I.resolveExpiry({ month: 12, year: 2027, day: null }, e, "20261130"),
            I.resolveExpiry({ month: 3, year: null, day: null }, e, "20261130"),   // no March expiry
          ]));""")
        self.assertEqual(got, ["20261229", "20261208", "20261229", "20271228", None])


class CorporateActionTests(unittest.TestCase):
    def test_merge_bc_files(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            raw = tmp / "raw"; raw.mkdir()
            hdr = "SERIES,SYMBOL,SECURITY,RECORD_DT,BC_STRT_DT,BC_END_DT,EX_DT,ND_STRT_DT,ND_END_DT,PURPOSE\n"
            today = datetime.now(timezone.utc).date()
            ex = (today + timedelta(days=1)).isoformat()
            (raw / "bc27112026.csv").write_text(hdr + f"EQ,TECHM,Tech Mahindra Limited,{ex},,,{ex},,,BONUS 1:1\n"
                                                      f"N1,1003SCL32,Sammaan,{ex},,,{ex},,,INTEREST PAYMENT\n")
            (raw / "bc30112026.csv").write_text(hdr + f"EQ,TECHM,Tech Mahindra Limited,{ex},,,{ex},,,BONUS  1:1\n"
                                                      f"EQ,SPAL,S. P. Apparels Limited,{ex},,,{ex},,,FVSPLT FRM RS 10 TO RS 2\n")
            data = update_corporate_actions(tmp / "ca.json", [raw])
            self.assertEqual(sorted((a["sym"], a["purpose"]) for a in data["actions"]),
                             [("SPAL", "FVSPLT FRM RS 10 TO RS 2"), ("TECHM", "BONUS 1:1")])  # EQ only, deduplicated
            self.assertEqual(data["files"], ["2026-11-27", "2026-11-30"])
            again = update_corporate_actions(tmp / "ca.json", [])  # kept in the store without the raw files
            self.assertEqual(len(again["actions"]), 2)
        finally:
            shutil.rmtree(tmp)


class CorporateActionAdjustmentTests(unittest.TestCase):
    """NSE: bonus A:B -> (A+B)/B, split -> old FV / new FV."""

    def test_factors(self):
        self.assertEqual(ca_price_factor(["BONUS 1:1"]), 2)
        self.assertEqual(ca_price_factor(["BONUS 2:1"]), 3)
        self.assertEqual(ca_price_factor(["FVSPLT FRM RS 10 TO RS 2"]), 5)
        self.assertEqual(ca_price_factor(["INTDIV - RS 15 PER SH"]), 1)  # ordinary dividend: no adjustment
        self.assertEqual(ca_price_factor(["SPECIAL DIVIDEND - RS 60 PER SH"]), 1)
        self.assertEqual(ca_price_factor(["RIGHTS 1:5 @ PREMIUM RS 100"]), 1)  # not adjusted, only tagged

    def test_history_adjusts_only_snapshots_before_each_ex_date(self):
        dates = ["2026-11-26", "2026-11-27", "2026-11-30"]
        split = {"exDate": dates[1], "purpose": "FVSPLT FRM RS 10 TO RS 2"}
        bonus = {"exDate": dates[2], "purpose": "BONUS 1:1"}
        future = {"exDate": "2026-12-01", "purpose": "BONUS 1:1"}
        self.assertEqual(history_ca_factors(dates, [split, bonus, bonus, future]),
                         {dates[0]: 10, dates[1]: 2})

    def test_bod_adjusted_for_bonus(self):
        def snap(date, spot, scan, lot_note=""):
            return {"date": date, "snap": "i1", "created": "", "rows": {"TECHM": {
                "spot": spot, "scanPct": 15.2, "fut": spot, "futExpiry": "20261229",
                "futScanShort": scan, "expPct": 3.5, "atmIv": 34.0}}}
        summaries = [snap("2026-11-27", 1854.7, 282.79), snap("2026-11-30", 906.96, 138.4)]
        ca = lambda sym, after, upto: ["BONUS 1:1"] if after < "2026-11-30" <= upto else []
        r = bod_vs_bod(summaries, {"TECHM": {"20261229": 1200}}, ca)["rows"][0]  # lot already doubled to 1200
        self.assertEqual((r["ca"], r["adjFactor"], r["pricePrevRaw"], r["pricePrev"]), ("BONUS 1:1", 2, 1854.7, 927.35))
        self.assertAlmostEqual(r["totalPrev"], 282.79 / 2 * 1200 + 1854.7 / 2 * 0.035 * 1200, places=1)
        self.assertGreater(r["totalChgPct"], -5)  # a real change, not the -51% the bonus would show unadjusted


class NseOnlyStocksTests(unittest.TestCase):
    LOTS = {"CIPLA": {"20270125": 425, "20270223": 425, "JAN-27": 425}}
    IDX = {"NIFTY", "SENSEX"}

    def test_expiry_dates(self):
        cipla = self.LOTS["CIPLA"]
        for pe, nse in (("20261229", True), ("20261231", False), ("20270125", True), ("20270128", False)):
            self.assertIs(is_nse_expiry(pe, cipla), nse, pe)
            self.assertIs(is_nse_expiry(pe, {}), nse, pe)  # no contract file: by weekday

    def test_snapshot(self):
        def und(*pes):
            return {"futures": [{"pe": pe} for pe in pes], "options": [{"pe": pe} for pe in pes]}
        snap = {"underlyings": {"CIPLA": und("20261231", "20270125", "20270128"),
                                "SENSEX": und("20261231", "20270128"), "NIFTY": und("20261231", "20270125"),
                                "BSEONLY": und("20261231")}}
        nse_only_stocks(snap, self.LOTS, self.IDX)
        got = {s: [f["pe"] for f in u["futures"]] for s, u in snap["underlyings"].items()}
        self.assertEqual(got, {"CIPLA": ["20270125"], "SENSEX": ["20261231", "20270128"],
                               "NIFTY": ["20261231", "20270125"]})  # BSEONLY: no NSE futures, removed
        self.assertEqual([o["pe"] for o in snap["underlyings"]["CIPLA"]["options"]], ["20270125"])

    def test_saved_history(self):
        def row(near, by=None):
            return {"spot": 1511, "scanPct": 14.2, "futExpiry": near, "fut": 1513.49, "futScanShort": 213.94,
                    "futScanLong": 215.19, "atmIv": 25.4, "ivExpiry": near, "expPct": 3.5,
                    **({"futuresByExpiry": by} if by else {})}
        by = {"20261231": {"fut": 1513.49, "futScanShort": 213.94}, "20270125": {"fut": 1519.3, "futScanShort": 215.05}}
        s = [{"rows": {"CIPLA": row("20261126")}},  # oldest summaries: the BSE contract only
             {"rows": {"CIPLA": row("20261231", dict(by)), "SENSEX": row("20261231", dict(by)),
                       "DROPPED": row("20261229")}}]
        nse_only_history(s, self.LOTS, self.IDX, {"CIPLA", "SENSEX"})
        self.assertNotIn("DROPPED", s[1]["rows"])
        old, new = s[0]["rows"]["CIPLA"], s[1]["rows"]["CIPLA"]
        self.assertEqual((old["spot"], old["scanPct"]), (1511, 14.2))
        self.assertNotIn("futExpiry", old)
        self.assertEqual((new["futExpiry"], new["fut"], new["futScanShort"]), ("20270125", 1519.3, 215.05))
        self.assertEqual(list(new["futuresByExpiry"]), ["20270125"])
        self.assertNotIn("atmIv", new)
        self.assertEqual(s[1]["rows"]["SENSEX"], row("20261231", by))


class BodContractRollTests(unittest.TestCase):
    def test_same_contract_after_expiry(self):
        """Prev BOD's near-month expired overnight: compare today's contract with the same contract yesterday."""
        prev = {"date": "2026-11-30", "snap": "i1", "created": "", "rows": {"LEADMINI": {
            "spot": 201.7, "scanPct": 6.0, "fut": 201.7, "futExpiry": "20261130", "futScanShort": 12.0,
            "expPct": 1.25, "othPct": 50.02,  # expiring contract: tender + delivery margins
            "futuresByExpiry": {"20261130": {"fut": 201.7, "futScanShort": 12.0, "expPct": 1.25, "othPct": 50.02},
                                "20261231": {"fut": 194.3, "futScanShort": 12.0, "expPct": 1.25, "othPct": 0.0}}}}}
        cur = {"date": "2026-12-01", "snap": "i1", "created": "", "rows": {"LEADMINI": {
            "spot": 194.2, "scanPct": 6.0, "fut": 194.2, "futExpiry": "20261231", "futScanShort": 12.0,
            "expPct": 1.25, "othPct": 0.0}}}
        r = bod_vs_bod([prev, cur], {"LEADMINI": {"20261231": 1000}})["rows"][0]
        self.assertEqual((r["rolledFrom"], r["futExpiryPrev"], r["futExpiry"]), ("20261130", "20261231", "20261231"))
        self.assertAlmostEqual(r["totalPrev"], 12.0 * 1000 + 194.3 * 0.0125 * 1000, places=2)  # 31 Dec contract, no delivery margin
        self.assertGreater(r["totalChgPct"], -1)  # not the -87% from comparing two different contracts

    def test_next_and_far_month(self):
        """The navigator's months: today's k-th future against the same contract in the previous BOD."""
        def day(date, near, nxt):
            return {"date": date, "snap": "i1", "created": "", "rows": {"GOLD": {
                "spot": 100, "scanPct": 6, "fut": near[1], "futExpiry": near[0], "futScanShort": 10, "expPct": 1,
                "futuresByExpiry": {near[0]: {"fut": near[1], "futScanShort": 10, "expPct": 1},
                                    nxt[0]: {"fut": nxt[1], "futScanShort": 12, "expPct": 1}}}}}
        b = bod_vs_bod([day("2026-11-30", ("20261204", 100), ("20270205", 102)),
                        day("2026-12-01", ("20261204", 101), ("20270205", 103))], {"GOLD": {"DEC-26": 1, "FEB-27": 1}})
        self.assertEqual([len(m) for m in b["months"]], [1, 1, 0])
        nxt = b["months"][1][0]
        self.assertEqual((nxt["futExpiryPrev"], nxt["futExpiry"]), ("20270205", "20270205"))
        self.assertAlmostEqual(nxt["totalPrev"], 12 + 102 * 0.01, places=2)  # the Feb contract on both days
        self.assertEqual(b["rows"], b["months"][0])  # rows (CSV) = near month

    def test_contract_scan_pct(self):
        from build import contract_scan_pct
        row = {"futExpiry": "20261228", "fut": 369.3, "futScanShort": 77.0,
               "futuresByExpiry": {"20270125": {"fut": 314.8, "futScanShort": 52.0}}}
        self.assertEqual(contract_scan_pct(row, "20261228"), 20.85)
        self.assertEqual(contract_scan_pct(row, "20270125"), 16.518)
        self.assertIsNone(contract_scan_pct(row, "20270223"))      # no data for that contract
        self.assertIsNone(contract_scan_pct(None, "20261228"))

    def test_mcx_span_pct_is_the_contracts_own(self):
        """MCX: SPAN % and price of the compared future, not the file's underlying-level price scan and spot."""
        def day(date, spot, scan_pct, near, nxt):
            return {"date": date, "snap": "i1", "created": "", "rows": {"NATURALGAS": {
                "spot": spot, "scanPct": scan_pct, "fut": near[1], "futExpiry": "20261228", "futScanShort": near[2],
                "expPct": 1.25, "othPct": 0.0, "futuresByExpiry": {
                    "20261228": {"fut": near[1], "futScanShort": near[2], "expPct": 1.25, "othPct": 0.0},
                    "20270125": {"fut": nxt[1], "futScanShort": nxt[2], "expPct": 1.25, "othPct": 0.0}}}}}
        days = [day("2026-12-10", 342.2, 15.578, (0, 342.2, 60.0), (0, 300.0, 45.0)),
                day("2026-12-11", 369.3, 14.116, (0, 369.3, 77.0), (0, 314.8, 52.0))]
        b = bod_vs_bod(days, {"NATURALGAS": {"20261228": 1250, "20270125": 1250}}, mcx=True)
        near, nxt = b["months"][0][0], b["months"][1][0]
        self.assertEqual((near["spanPctPrev"], near["spanPct"]), (17.534, 20.85))   # up, as MCX's Initial Margin %
        self.assertGreater(near["spanPctChg"], 3)
        self.assertEqual((nxt["pricePrev"], nxt["price"], nxt["spanPct"]), (300.0, 314.8, 16.518))  # January's own
        nse = bod_vs_bod(days, {"NATURALGAS": {"20261228": 1250}})["rows"][0]       # NSE: underlying-level, as before
        self.assertEqual((nse["spanPct"], nse["price"]), (14.116, 369.3))

    def test_no_per_contract_data_is_flagged(self):
        prev = {"date": "2026-11-27", "snap": "i1", "created": "", "rows": {"X": {
            "spot": 100, "fut": 100, "futExpiry": "20261124", "futScanShort": 10, "expPct": 2}}}
        cur = {"date": "2026-11-30", "snap": "i1", "created": "", "rows": {"X": {
            "spot": 100, "fut": 100, "futExpiry": "20261229", "futScanShort": 10, "expPct": 2}}}
        r = bod_vs_bod([prev, cur], {})["rows"][0]
        self.assertTrue(r["contractChanged"])
        self.assertIsNone(r["rolledFrom"])


class ContractElmTests(unittest.TestCase):
    """NSE's contract-wise ELM (F_AEL_OPT_CONTRACTS) replaces the flat rate per contract, the same in both engines."""

    def test_short_option_uses_contract_elm_in_both_engines(self):
        import copy
        from build import compact_contracts
        snap = copy.deepcopy(parse_span(FIXTURE))
        n = snap["underlyings"]["NIFTY"]
        pe = n["options"][0]["pe"]
        opt = next(o for o in n["options"] if o["pe"] == pe and o["o"] == "C")
        legs = [{"u": "NIFTY", "kind": "C", "pe": pe, "k": opt["k"], "qty": -65}]
        flat = portfolio_margin(snap, legs)["exposure"]
        opt["elm"] = 5.0  # e.g. expiry-day / far out-of-the-money rate
        py = portfolio_margin(snap, legs)["exposure"]
        self.assertAlmostEqual(py, flat * 5.0 / 2.0, places=2)  # NIFTY flat index rate is 2%
        if not shutil.which("node"):
            self.skipTest("Node.js not installed")
        tmp = Path(tempfile.mkdtemp())
        try:
            (tmp / "NIFTY.json").write_text(json.dumps(compact_contracts(n)))
            js = f"""
              import {{ expandUnderlying, portfolioMargin }} from {json.dumps((ROOT / "site/js/margin.js").as_uri())};
              import fs from "fs";
              const u = {{ NIFTY: expandUnderlying(JSON.parse(fs.readFileSync({json.dumps(str(tmp / "NIFTY.json"))}))) }};
              console.log(JSON.stringify(portfolioMargin(u, {json.dumps(legs)}, {{}}).exposure));
            """
            out = subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True, text=True, check=True)
        finally:
            shutil.rmtree(tmp)
        self.assertAlmostEqual(float(out.stdout), py, places=2)


class PositionLimitTests(unittest.TestCase):
    """site/js/positionlimit.js: index option position limits, checked against the circulars' own examples."""

    def run_js(self, body):
        if not shutil.which("node"):
            self.skipTest("Node.js not installed")
        js = f'''import * as L from {json.dumps((ROOT / "site/js/positionlimit.js").as_uri())};
          const CR = 1e7, o = (kind, k, qty, lot = 1, pe = "20251028") => ({{ u: "NIFTY", kind, pe, k, qty, lot }});
          {body}'''
        return json.loads(subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True, text=True, check=True).stdout)

    def test_minutes_to_expiry_examples(self):
        # NSE/SURV/70553 annexure 2 (first three) and NSE/SURV/77779 point 2.5 (last two)
        self.assertEqual(self.run_js('''console.log(JSON.stringify([
          L.minutesToExpiry("20250924", 900 + 5 / 60, "20250930"), L.minutesToExpiry("20250930", 900 + 33 / 60, "20250930"),
          L.minutesToExpiry("20250930", 869 + 31 / 60, "20250930"), L.minutesToExpiry("20261201", 840 + 31 / 60, "20261201"),
          L.minutesToExpiry("20261125", 895 + 5 / 60, "20261201")]))'''), [8670, 30, 61, 90, 8675])

    def test_delta(self):
        out = self.run_js('''console.log(JSON.stringify([
          L.circularDelta("C", 100, 100, 0.2, 0.05, 525600), L.circularDelta("P", 100, 100, 0.2, 0.05, 525600),
          L.circularDelta("C", 101, 100, 0.2, 0.05, 0), L.circularDelta("P", 101, 100, 0.2, 0.05, 0), L.circularDelta("P", 99, 100, 0.2, 0.05, 0)]))''')
        for got, want in zip(out, [0.636831, -0.363169, 1, 0, -1]):  # N(0.35)
            self.assertAlmostEqual(got, want, 5)

    def test_circular_worked_example(self):
        # NSE/SURV/70553 3.15.1: net 5,488 (over 5,000), gross long 6,163, gross short 675
        out = self.run_js('''const pos = [o("C", 25000, 1750000, 50), o("C", 24000, -25000, 50), o("P", 26500, 500000, 50), o("P", 27000, -1550000, 50)];
          const d = [0.7, 0.8, -0.5, -0.8], plan = (x) => L.planLimit(pos, d, 25000, L.LIMITS.intraday, x);
          console.log(JSON.stringify({ p: plan({}), aim: plan({ aim: 0.9 }), cash: plan({ cash: 500 * CR }), stock: plan({ stock: 500 * CR }),
            kept: plan({ allowed: () => false }) }))''')
        cr = {c["key"]: int(c["value"] / 1e7 + 0.5) for c in out["p"]["before"]["checks"]}
        self.assertEqual(cr, {"net": 5488, "long": 6163, "short": 675})
        self.assertEqual([c["key"] for c in out["p"]["before"]["checks"] if c["over"]], ["net"])
        # only the sold put is cut: the fewest whole lots that bring the net to 5,000 crore
        self.assertEqual(out["p"]["cut"], [0, 0, 0, 243750])
        self.assertTrue(out["p"]["covered"])
        self.assertLessEqual(out["aim"]["end"]["net"], 4500e7)
        self.assertFalse(out["cash"]["before"]["breach"])   # cash gives room on the long side
        self.assertTrue(out["stock"]["before"]["breach"])   # shares don't
        self.assertFalse(out["kept"]["covered"])

    def test_plan_always_ends_within_limits(self):
        # made-up books of both signs: when everything may be cut, no limit is left exceeded, and nothing is over-cut
        out = self.run_js('''let seed = 7; const rnd = () => (seed = (seed * 16807) % 2147483647) / 2147483647;
          let bad = 0, breached = 0, slow = 0;
          for (let t = 0; t < 400; t++) {
            const pos = [], d = [];
            for (let i = 0; i < 8; i++) {
              const kind = rnd() < 0.5 ? "C" : "P", x = 0.02 + rnd() * 0.95;
              pos.push(o(kind, 25000 + i * 50, (rnd() < 0.5 ? -1 : 1) * 65 * Math.ceil(rnd() * 60000), 65)); d.push(kind === "C" ? x : -x);
            }
            const t0 = Date.now();
            const p = L.planLimit(pos, d, 26000, t % 2 ? L.LIMITS.intraday : L.LIMITS.eod, { sellLongOptions: true, unhedgedFirst: t % 3 > 0, aim: t % 5 ? 0.95 : 1 });
            slow = Math.max(slow, Date.now() - t0);
            if (p.before.breach) breached++;
            if (!p.covered || p.cut.some((c, i) => c < 0 || c > Math.abs(pos[i].qty) || c % 65) || (!p.before.breach && p.cut.some((c) => c))) bad++;
          }
          console.log(JSON.stringify({ bad, breached, slow }))''')
        self.assertEqual(out["bad"], 0)
        self.assertGreater(out["breached"], 100)
        self.assertLess(out["slow"], 500)

    def test_which_contracts_count(self):
        # expired ones don't; on expiry day a contract counts during the day but not at the end of it
        self.assertEqual(self.run_js('''console.log(JSON.stringify([L.counts("20261229", "20261229", 929, false), L.counts("20261229", "20261229", 930, false),
          L.counts("20261229", "20261229", 600, true), L.counts("20261222", "20261229", 600, false), L.counts("20270105", "20261229", 930, true)]))'''),
          [True, False, False, False, True])


class ShortfallTests(unittest.TestCase):
    """site/js/shortfall.js: cuts free at least the shortfall, contracts expiring today go first."""

    def test_plan_cuts_today_first_and_covers(self):
        if not shutil.which("node"):
            self.skipTest("Node.js not installed")
        from build import compact_contracts
        n = parse_span(FIXTURE)["underlyings"]["NIFTY"]
        pes = sorted({o["pe"] for o in n["options"]})
        today, later = pes[0], pes[1]
        k = lambda pe: min((o["k"] for o in n["options"] if o["pe"] == pe), key=lambda x: abs(x - n["spot"]))
        legs = [{"u": "NIFTY", "kind": "C", "pe": later, "k": k(later), "qty": -650, "lot": 65, "lots": 10},
                {"u": "NIFTY", "kind": "P", "pe": today, "k": k(today), "qty": -130, "lot": 65, "lots": 2},
                # a bought option: never sold, even when selling it would bring cash in
                {"u": "NIFTY", "kind": "C", "pe": later, "k": max(o["k"] for o in n["options"] if o["pe"] == later),
                 "qty": 65, "lot": 65, "lots": 1}]
        tmp = Path(tempfile.mkdtemp())
        try:
            (tmp / "NIFTY.json").write_text(json.dumps(compact_contracts(n)))
            js = f"""
              import {{ expandUnderlying, portfolioMargin }} from {json.dumps((ROOT / "site/js/margin.js").as_uri())};
              import {{ planReduction }} from {json.dumps((ROOT / "site/js/shortfall.js").as_uri())};
              import fs from "fs";
              const u = {{ NIFTY: expandUnderlying(JSON.parse(fs.readFileSync({json.dumps(str(tmp / "NIFTY.json"))}))) }};
              const legs = {json.dumps(legs)}, cfg = {{ as_of: {json.dumps(today)}, calendar_spread_index_pct: 1.75 }};
              const need = (l) => {{ const r = portfolioMargin(u, l, cfg); return r.total - r.premiumPaid; }};
              const oneToday = need(legs) - need([legs[0], {{ ...legs[1], qty: -65 }}, legs[2]]);
              const out = {{ oneToday, total: need(legs), plans: [] }};
              for (const t of [oneToday * 0.5, oneToday * 1.5, need(legs) * 0.6, need(legs) * 2])
                out.plans.push(planReduction(u, legs, t, cfg, {{ today: {json.dumps(today)}, cash: true, priceOf: () => 0 }}));
              out.cashy = planReduction(u, legs, 1e12, cfg, {{ today: {json.dumps(today)}, cash: true, priceOf: () => 1000 }});
              out.sellLong = planReduction(u, legs, 1e12, cfg, {{ today: {json.dumps(today)}, cash: true, priceOf: () => 1000, sellLongOptions: true }});
              console.log(JSON.stringify(out));
            """
            out = json.loads(subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True,
                                            text=True, check=True).stdout)
        finally:
            shutil.rmtree(tmp)
        one, total = out.pop("oneToday"), out.pop("total")
        cashy = out.pop("cashy")
        self.assertNotIn(2, [r["i"] for r in cashy["rows"]])  # the bought call is kept by default
        sell_long = out.pop("sellLong")
        self.assertIn(2, [r["i"] for r in sell_long["rows"]])  # ...and sold when allowed (its premium comes in)
        plans = out["plans"]
        # half a lot's worth: one lot of today's contract, nothing else
        self.assertTrue(plans[0]["covered"])
        self.assertEqual([(r["i"], r["cut"]) for r in plans[0]["rows"]], [(1, 65)])
        # 1.5 lots' worth: today's position goes first (both lots), the later one only if still needed
        self.assertTrue(plans[1]["covered"])
        self.assertEqual(plans[1]["rows"][0]["i"], 1)
        today_row = next(r for r in plans[1]["rows"] if r["i"] == 1)
        self.assertEqual(today_row["cut"], 130)
        for plan, target in zip(plans[:3], [one * 0.5, one * 1.5, total * 0.6]):
            self.assertGreaterEqual(plan["freed"] + 0.5, target)
            self.assertAlmostEqual(plan["start"] - plan["end"], plan["released"], places=2)
        # more than everything: closes every short and says it falls short; the bought call stays
        self.assertFalse(plans[3]["covered"])
        self.assertNotIn(2, [r["i"] for r in plans[3]["rows"]])
        self.assertEqual(sorted(r["i"] for r in plans[3]["rows"]), [0, 1])

    def test_unhedged_first_keeps_spread(self):
        """Short put spread + naked short call: by margin alone the spread's sold put frees most (the spread's
        loss sets SPAN); with unhedgedFirst the naked call is cut instead, and the put only once calls run out."""
        if not shutil.which("node"):
            self.skipTest("Node.js not installed")
        from build import compact_contracts
        r = parse_span(FIXTURE)["underlyings"]["RELIANCE"]
        pe = sorted({o["pe"] for o in r["options"]})[0]
        ks = sorted({o["k"] for o in r["options"] if o["pe"] == pe})
        lo, hi = ks[0], ks[-1]
        legs = [{"u": "RELIANCE", "kind": "P", "pe": pe, "k": lo, "qty": 110 * 500, "lot": 500},
                {"u": "RELIANCE", "kind": "C", "pe": pe, "k": hi, "qty": -41 * 500, "lot": 500},
                {"u": "RELIANCE", "kind": "P", "pe": pe, "k": hi, "qty": -110 * 500, "lot": 500}]
        tmp = Path(tempfile.mkdtemp())
        try:
            (tmp / "RELIANCE.json").write_text(json.dumps(compact_contracts(r)))
            js = f"""
              import {{ expandUnderlying, portfolioMargin }} from {json.dumps((ROOT / "site/js/margin.js").as_uri())};
              import {{ planReduction, unhedgedUnits }} from {json.dumps((ROOT / "site/js/shortfall.js").as_uri())};
              import fs from "fs";
              const u = {{ RELIANCE: expandUnderlying(JSON.parse(fs.readFileSync({json.dumps(str(tmp / "RELIANCE.json"))}))) }};
              const legs = {json.dumps(legs)}, cfg = {{ as_of: {json.dumps(pe)}, portfolio_option_value: true }};
              const need = (l) => {{ const r = portfolioMargin(u, l, cfg); return r.total - r.premiumPaid; }};
              const oneCall = need(legs) - need([legs[0], {{ ...legs[1], qty: -40 * 500 }}, legs[2]]);
              const allCalls = need(legs) - need([legs[0], legs[2]]);
              const o = {{ cash: false, priceOf: () => 0 }};
              console.log(JSON.stringify({{ oneCall, allCalls, naked: unhedgedUnits(legs),
                byMargin: planReduction(u, legs, oneCall * 3, cfg, o),
                callsFirst: planReduction(u, legs, oneCall * 3, cfg, {{ ...o, unhedgedFirst: true }}),
                beyond: planReduction(u, legs, allCalls * 1.5, cfg, {{ ...o, unhedgedFirst: true }}) }}));
            """
            out = json.loads(subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True,
                                            text=True, check=True).stdout)
        finally:
            shutil.rmtree(tmp)
        self.assertEqual(out["naked"], [0, 41 * 500, 0])
        self.assertIn(2, [x["i"] for x in out["byMargin"]["rows"]])          # margin alone: the spread's sold put
        calls = out["callsFirst"]
        self.assertTrue(calls["covered"])
        self.assertEqual([x["i"] for x in calls["rows"]], [1])                # unhedged first: only the naked call
        beyond = out["beyond"]                                                # more than all calls free: then the put
        self.assertTrue(beyond["covered"])
        self.assertEqual(sorted(x["i"] for x in beyond["rows"]), [1, 2])
        self.assertEqual(next(x for x in beyond["rows"] if x["i"] == 1)["cut"], 41 * 500)


class PairSidesTests(unittest.TestCase):
    """pairSides: a short strangle is cut on both sides, lot for lot, instead of on one side only."""

    def test_strangle_cut_equally(self):
        if not shutil.which("node"):
            self.skipTest("Node.js not installed")
        from build import compact_contracts
        n = parse_span(FIXTURE)["underlyings"]["NIFTY"]
        near = sorted({o["pe"] for o in n["options"]})[0]
        ks = lambda o: sorted(x["k"] for x in n["options"] if x["pe"] == near and x["o"] == o)
        pk = max(k for k in ks("P") if k < n["spot"]); ck = min(k for k in ks("C") if k > n["spot"])
        legs = [{"u": "NIFTY", "kind": "P", "pe": near, "k": pk, "qty": -65 * 24, "lot": 65},
                {"u": "NIFTY", "kind": "C", "pe": near, "k": ck, "qty": -65 * 10, "lot": 65}]
        tmp = Path(tempfile.mkdtemp())
        try:
            (tmp / "NIFTY.json").write_text(json.dumps(compact_contracts(n)))
            js = f"""
              import {{ expandUnderlying, portfolioMargin }} from {json.dumps((ROOT / "site/js/margin.js").as_uri())};
              import {{ planReduction }} from {json.dumps((ROOT / "site/js/shortfall.js").as_uri())};
              import fs from "fs";
              const u = {{ NIFTY: expandUnderlying(JSON.parse(fs.readFileSync({json.dumps(str(tmp / "NIFTY.json"))}))) }};
              const legs = {json.dumps(legs)}, cfg = {{ as_of: "20261127" }};
              const need = (l) => {{ const r = portfolioMargin(u, l, cfg); return r.total - r.premiumPaid; }};
              const o = {{ cash: false, priceOf: () => 0, order: "ideal" }}, half = (need(legs) - need([])) * 0.4;
              const cut = (p) => Object.fromEntries(p.rows.map((r) => [r.i, r.cut / 65]));
              const all = planReduction(u, legs, 1e12, cfg, {{ ...o, pairSides: true }});
              console.log(JSON.stringify({{ paired: cut(planReduction(u, legs, half, cfg, {{ ...o, pairSides: true }})),
                spare: [0.1, 0.2, 0.3, 0.4, 0.5, 0.6].map((x) => {{
                  const t = (need(legs) - need([])) * x, plan = planReduction(u, legs, t, cfg, {{ ...o, pairSides: true }});
                  const c = legs.map((_, i) => plan.rows.find((r) => r.i === i)?.cut || 0);
                  const freed = (c) => need(legs) - need(legs.map((p, i) => ({{ ...p, qty: p.qty + c[i] }})).filter((p) => p.qty));
                  return {{ t, lots: c.map((q) => q / 65), covered: plan.covered, freed: plan.freed, check: freed(c),
                    oneLess: c.map((q, i) => (q ? freed(c.map((z, j) => (j === i ? z - 65 : z))) : 0)) }};
                }}),
                all: cut(all), allFreed: all.freed, total: need(legs) - need([]) }}));
            """
            out = json.loads(subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True,
                                            text=True, check=True).stdout)
        finally:
            shutil.rmtree(tmp)
        p = out["paired"]
        self.assertLessEqual(abs(p["0"] - p["1"]), 1)              # both sides, the same number of lots (or one apart)
        for x in out["spare"]:
            self.assertTrue(x["covered"])
            self.assertAlmostEqual(x["freed"], x["check"], delta=1)
            if x["lots"][1] < 10:  # the calls (10 lots) aren't used up
                self.assertLessEqual(abs(x["lots"][0] - x["lots"][1]), 1)
            if x["lots"][0] == x["lots"][1]:  # an equal cut only when neither side's last lot is spare
                self.assertLess(max(x["oneLess"]), x["t"])
        self.assertTrue(any(x["lots"][0] != x["lots"][1] for x in out["spare"]))
        self.assertGreater(p["0"], 0)
        self.assertEqual(out["all"], {"0": 24, "1": 10})           # the smaller side runs out, then the other alone
        self.assertAlmostEqual(out["allFreed"], out["total"], delta=1)


class FewContractsTests(unittest.TestCase):
    """Sold options with nearly the same premium left: one contract is finished before the next is started."""

    def test_finishes_one_contract_first(self):
        if not shutil.which("node"):
            self.skipTest("Node.js not installed")
        # made-up underlying at 1000 (a premium within 0.02 counts as equal): risk per unit grows as the price nears the strike
        moves = [0, 0, 1, 1, -1, -1, 2, 2, -2, -2, 3, 3, -3, -3, 6, -6]
        def opt(o, k, prem):
            risk = [-max(0, (30 * m - (k - 1000)) if o == "C" else (-30 * m - (1000 - k))) for m in moves]
            return [o, k, prem, 0.01 if o == "C" else -0.01, 0.2, risk]
        rows = [opt("C", 1040, 0.06), opt("C", 1050, 0.05), opt("C", 1060, 0.05), opt("P", 960, 0.06),
                opt("P", 950, 0.05), opt("P", 940, 0.05), opt("C", 1020, 2.0)]
        under = {"spot": 1000, "priceScan": 90, "volScan": 0.04, "som": 0, "spreads": [], "futures": [], "options": {"20261229": rows}}
        lots = [10, 10, 15, 10, 10, 15, 30]
        legs = [{"u": "TEST", "kind": r[0], "pe": "20261229", "k": r[1], "qty": -50 * n, "lot": 50} for r, n in zip(rows, lots)]
        js = f"""
          import {{ expandUnderlying, portfolioMargin }} from {json.dumps((ROOT / "site/js/margin.js").as_uri())};
          import {{ planReduction }} from {json.dumps((ROOT / "site/js/shortfall.js").as_uri())};
          const u = {{ TEST: expandUnderlying({json.dumps(under)}) }}, legs = {json.dumps(legs)}, cfg = {{ as_of: "20261229" }};
          const need = (l) => {{ const r = portfolioMargin(u, l, cfg); return r.total - r.premiumPaid; }};
          const after = (c) => need(legs) - need(legs.map((p, i) => ({{ ...p, qty: p.qty + 50 * (c[i] || 0) }})));
          const o = {{ cash: false, priceOf: () => 0, order: "ideal", unhedgedFirst: true, pairSides: true }};
          const plan = (t) => {{ const r = planReduction(u, legs, t, cfg, o); return {{ covered: r.covered, cut: Object.fromEntries(r.rows.map((x) => [x.i, x.cut / 50])) }}; }};
          console.log(JSON.stringify([plan(after([0, 0, 8, 0, 0, 8])), plan(after([0, 5, 15, 0, 5, 15]))]));
        """
        few, more = json.loads(subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True,
                                              text=True, check=True).stdout)
        self.assertEqual(few, {"covered": True, "cut": {"2": 8, "5": 8}})  # one call and one put, not a lot from each
        self.assertTrue(more["covered"])
        self.assertEqual((more["cut"]["2"], more["cut"]["5"]), (15, 15))    # both finished before the next ones
        self.assertEqual(len(more["cut"]), 4)
        self.assertNotIn("6", more["cut"])                                  # the dear one (2.00 left) is untouched


class InTheMoneyCutTests(unittest.TestCase):
    """Sold options that are in the money: the ones that cost the least premium to buy back are cut, not the dearest."""

    def test_least_premium_paid(self):
        if not shutil.which("node"):
            self.skipTest("Node.js not installed")
        # made-up underlying at 1000: in-the-money sold calls hedged by a bought call further up
        moves = [0, 0, 1, 1, -1, -1, 2, 2, -2, -2, 3, 3, -3, -3, 6, -6]
        value = lambda k, s: max(0, s - k) + 4
        rows = [["C", k, value(k, 1000), 0.8, 0.2, [value(k, 1000) - value(k, 1000 + 30 * m) for m in moves]] for k in (900, 940, 980, 1060)]
        under = {"spot": 1000, "priceScan": 90, "volScan": 0.04, "som": 0, "spreads": [], "futures": [], "options": {"20261229": rows}}
        lots = [-3, -3, -4, 10]
        legs = [{"u": "TEST", "kind": "C", "pe": "20261229", "k": r[1], "qty": 50 * n, "lot": 50} for r, n in zip(rows, lots)]
        js = f"""
          import {{ expandUnderlying, portfolioMargin }} from {json.dumps((ROOT / "site/js/margin.js").as_uri())};
          import {{ planReduction }} from {json.dumps((ROOT / "site/js/shortfall.js").as_uri())};
          const u = {{ TEST: expandUnderlying({json.dumps(under)}) }}, legs = {json.dumps(legs)}, prem = {json.dumps([r[2] for r in rows])};
          const cfg = {{ as_of: "20261229", portfolio_option_value: true }};
          const need = (l) => {{ const r = portfolioMargin(u, l, cfg); return r.total - r.premiumPaid; }}, start = need(legs);
          const priceOf = (p) => prem[legs.findIndex((x) => x.k === p.k)], mixes = [];
          for (let a = 0; a <= 3; a++) for (let b = 0; b <= 3; b++) for (let c = 0; c <= 4; c++) {{
            const cut = [a, b, c, 0], pay = cut.reduce((t, n, i) => t + n * 50 * prem[i], 0);
            mixes.push({{ cut, pay, freed: start - need(legs.map((p, i) => ({{ ...p, qty: p.qty + 50 * cut[i] }})).filter((p) => p.qty)) - pay }});
          }}
          const t = mixes.find((m) => m.cut.join() === "0,1,4,0").freed;
          const r = planReduction(u, legs, t, cfg, {{ cash: true, priceOf, order: "ideal", unhedgedFirst: true, pairSides: true }});
          console.log(JSON.stringify({{ covered: r.covered, pay: -r.cashFlow, cut: legs.map((_, i) => (r.rows.find((x) => x.i === i)?.cut || 0) / 50),
            least: Math.min(...mixes.filter((m) => m.freed >= t - 0.5).map((m) => m.pay)) }}));
        """
        out = json.loads(subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True,
                                        text=True, check=True).stdout)
        self.assertTrue(out["covered"])
        self.assertEqual(out["cut"], [0, 1, 4, 0])                    # the cheapest call first, the dearest untouched
        self.assertAlmostEqual(out["pay"], out["least"], delta=0.01)  # no other mix that covers it costs less premium


class IdealCutTests(unittest.TestCase):
    """order "ideal": nearest expiry first, out-of-the-money sold options first within it, even if it takes more lots."""

    def test_near_expiry_otm_shorts_first(self):
        if not shutil.which("node"):
            self.skipTest("Node.js not installed")
        from build import compact_contracts
        n = parse_span(FIXTURE)["underlyings"]["NIFTY"]
        near, far = sorted({o["pe"] for o in n["options"]})[:2]
        calls = lambda pe: sorted(o["k"] for o in n["options"] if o["pe"] == pe and o["o"] == "C")
        itm, otm = max(k for k in calls(near) if k < n["spot"]), max(calls(near))
        leg = lambda pe, k, lots: {"u": "NIFTY", "kind": "C", "pe": pe, "k": k, "qty": -65 * lots, "lot": 65, "lots": lots}
        legs = [leg(far, min(calls(far), key=lambda k: abs(k - n["spot"])), 5), leg(near, itm, 3), leg(near, otm, 4)]
        self.assertGreater(otm, n["spot"])
        otm2 = min(k for k in calls(near) if k > n["spot"])  # just out of the money: frees more per lot, costs more to close
        self.assertLess(otm2, otm)
        pair = [leg(near, otm2, 4), leg(near, otm, 4)]
        tmp = Path(tempfile.mkdtemp())
        try:
            (tmp / "NIFTY.json").write_text(json.dumps(compact_contracts(n)))
            js = f"""
              import {{ expandUnderlying, portfolioMargin }} from {json.dumps((ROOT / "site/js/margin.js").as_uri())};
              import {{ planReduction, isOtmShort }} from {json.dumps((ROOT / "site/js/shortfall.js").as_uri())};
              import fs from "fs";
              const u = {{ NIFTY: expandUnderlying(JSON.parse(fs.readFileSync({json.dumps(str(tmp / "NIFTY.json"))}))) }};
              const legs = {json.dumps(legs)}, cfg = {{ as_of: "20261127" }};
              const need = (l) => {{ const r = portfolioMargin(u, l, cfg); return r.total - r.premiumPaid; }};
              const otmAll = need(legs) - need(legs.slice(0, 2)), nearAll = need(legs) - need(legs.slice(0, 1));
              const plan = (t) => planReduction(u, legs, t, cfg, {{ cash: false, priceOf: () => 0, order: "ideal", unhedgedFirst: true }});
              const pair = {json.dumps(pair)}, t = (need(pair) - need([pair[0]])) * 0.9;
              const pairPlan = (order) => planReduction(u, pair, t, cfg, {{ cash: false, priceOf: () => 0, order }}).rows.map((r) => r.i);
              console.log(JSON.stringify({{ ideal: pairPlan("ideal"), fewest: pairPlan("fewest"), otm: legs.map((p) => isOtmShort(u.NIFTY, p)),
                plans: [otmAll * 0.9, (otmAll + nearAll) / 2, nearAll * 1.1].map(plan) }}));
            """
            out = json.loads(subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True,
                                            text=True, check=True).stdout)
        finally:
            shutil.rmtree(tmp)
        self.assertEqual(out["otm"][1:], [False, True])
        self.assertEqual(out["ideal"], [1])     # least premium left first, though it takes more lots...
        self.assertIn(0, out["fewest"])         # ...than the nearer strike, which frees the most per lot
        cuts = [{r["i"]: r["cut"] // 65 for r in p["rows"]} for p in out["plans"]]
        self.assertTrue(all(p["covered"] for p in out["plans"]))
        self.assertEqual(cuts[0], {2: 4})                                   # only the near out-of-the-money short
        self.assertEqual((set(cuts[1]), cuts[1][2]), ({1, 2}, 4))          # then the other near short, not the far one
        self.assertEqual((cuts[2][1], cuts[2][2]), (3, 4))                  # the far one only once both are closed
        self.assertIn(0, cuts[2])


class DeltaPlanTests(unittest.TestCase):
    """planDelta: which positions to cut to bring one underlying's net delta closer to zero."""

    def test_reduces_net_delta_without_passing_zero(self):
        if not shutil.which("node"):
            self.skipTest("Node.js not installed")
        js = f"""
          import {{ planDelta }} from {json.dumps((ROOT / "site/js/shortfall.js").as_uri())};
          const opt = (pe, o, k, p, d) => ({{ pe, o, k, p, d }});
          const u = {{ X: {{ spot: 100, futures: [{{ pe: "20261229", p: 100, d: 1 }}], options: [
            opt("20261229", "P", 90, 1, -0.2), opt("20261229", "P", 110, 11, -0.8), opt("20270125", "P", 90, 2, -0.3), opt("20261229", "C", 100, 4, 0.5)] }},
            Y: {{ spot: 50, futures: [{{ pe: "20261229", p: 50, d: 1 }}], options: [] }} }};
          const leg = (u, kind, pe, k, lots) => ({{ u, kind, pe, k, qty: lots * 10, lot: 10 }});
          const D = (p) => p.kind === "F" ? 1 : u[p.u].options.find((o) => o.pe === p.pe && o.o === p.kind && o.k === p.k)?.d;
          // deltas: OTM put +2 a lot x5, ITM put +8 x2, far OTM put +3 x4, bought call +5 x4, short future -10 x1; another underlying
          const legs = [leg("X", "P", "20261229", 90, -5), leg("X", "P", "20261229", 110, -2), leg("X", "P", "20270125", 90, -4),
            leg("X", "C", "20261229", 100, 4), leg("X", "F", "20261229", null, -1), leg("Y", "F", "20261229", null, 9)];
          const plan = (by, o = {{}}, l = legs) => planDelta(u, l, "X", by, {{ deltaOf: D, order: "ideal", ...o }});
          console.log(JSON.stringify({{ small: plan(6), ideal: plan(12), fewest: plan(12, {{ order: "fewest" }}), all: plan(48), long: plan(48, {{ sellLongOptions: true, order: "fewest" }}),
            keep: plan(6, {{ allowed: (p, i) => i !== 0 }}), short: plan(5, {{}}, [leg("X", "F", "20261229", null, -1), legs[0]].map((p, i) => i ? {{ ...p, qty: -10 }} : p)) }}));
        """
        out = json.loads(subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True,
                                        text=True, check=True).stdout)
        lots = {k: [c // 10 for c in v["cut"]] for k, v in out.items()}
        self.assertAlmostEqual(out["small"]["start"], 10 + 16 + 12 + 20 - 10)
        self.assertEqual(lots["small"], [3, 0, 0, 0, 0, 0])                 # near out-of-the-money shorts first
        self.assertEqual(lots["ideal"], [5, 1, 0, 0, 0, 0])                 # then the other near short
        self.assertEqual(lots["fewest"][1], 2 if lots["fewest"][0] == 0 and lots["fewest"][2] == 0 else 1)
        self.assertLess(sum(lots["fewest"]), sum(lots["ideal"]))
        self.assertEqual(lots["all"], [5, 2, 4, 0, 0, 0])                   # bought call kept, short future and Y untouched
        self.assertFalse(out["all"]["covered"])
        self.assertAlmostEqual(out["all"]["end"], 10)
        self.assertGreater(lots["long"][3], 0)
        self.assertEqual(lots["keep"][0], 0)
        self.assertTrue(out["keep"]["covered"])
        self.assertEqual(lots["short"], [1, 1])                             # net -8: the -10 future alone would pass zero, so with the put
        self.assertTrue(out["short"]["covered"] and out["short"]["together"])
        self.assertFalse(out["small"]["together"])
        for k, r in out.items():
            self.assertGreaterEqual(r["end"] * r["start"], -1e-6, k)

    def test_cuts_a_spread_together(self):
        """Made-up put spread and a leftover call (lot 1000): +5, +200, -30, net +175, to bring to 120 or less."""
        if not shutil.which("node"):
            self.skipTest("Node.js not installed")
        js = f"""
          import {{ planDelta }} from {json.dumps((ROOT / "site/js/shortfall.js").as_uri())};
          const pe = "20261229", opt = (o, k, p, d) => ({{ pe, o, k, p, d }});
          const u = {{ X: {{ spot: 100, futures: [], options: [opt("C", 120, 0.05, 0.005), opt("P", 90, 0.5, -0.2), opt("P", 80, 0.1, -0.03), opt("C", 130, 0.05, 0.000042)] }} }};
          const leg = (kind, k, lots) => ({{ u: "X", kind, pe, k, qty: lots * 1000, lot: 1000 }});
          const D = (p) => u.X.options.find((o) => o.o === p.kind && o.k === p.k).d;
          const plan = (by, l, long) => planDelta(u, l, "X", by, {{ deltaOf: D, order: "ideal", sellLongOptions: long, unhedgedFirst: true }});
          const spread = [leg("C", 120, 1), leg("P", 90, -1), leg("P", 80, 1)];
          console.log(JSON.stringify([plan(55, spread, true), plan(55, spread, false), plan(175, spread, true), plan(2.1, [leg("C", 130, 50)], true)]));
        """
        out = json.loads(subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True,
                                        text=True, check=True).stdout)
        self.assertEqual(out[0]["cut"], [0, 1000, 1000])  # both puts; the sold one alone would leave -25
        self.assertTrue(out[0]["covered"] and out[0]["together"])
        self.assertAlmostEqual(out[0]["end"], 5)
        self.assertFalse(out[1]["covered"])               # bought options kept: can't be done
        self.assertEqual(out[1]["cut"], [0, 0, 0])
        self.assertEqual(out[2]["cut"], [1000, 1000, 1000])
        self.assertAlmostEqual(out[2]["end"], 0)
        self.assertEqual(out[3]["cut"], [50000])          # a tiny delta: every lot goes, none is left on that side
        self.assertAlmostEqual(out[3]["end"], 0)


class DeliveryPeriodTests(unittest.TestCase):
    """History chart (MCX): move to the next contract once tender/delivery margins start on the expiring one."""

    def test_skips_contract_in_delivery_period(self):
        if not shutil.which("node"):
            self.skipTest("Node.js not installed")
        row = lambda date, near, nxt: {"date": date, "futExpiry": "20261204", "fut": 100, "othPct": near, "futuresByExpiry": {
            "20261204": {"fut": 100, "othPct": near}, "20270205": {"fut": 103, "othPct": nxt}}}
        rows = [row("2026-12-01", 0, 0), row("2026-12-02", 33.34, 1), row("2026-12-04", 1, 1),
                row("2026-10-01", 5, 0),                                          # far from expiry: not a delivery margin
                {"date": "2026-12-04", "futExpiry": "20261204", "fut": 100, "othPct": 50}]  # older data: near month only
        js = f"""
          import {{ skipDelivery }} from {json.dumps((ROOT / "site/js/margin.js").as_uri())};
          console.log(JSON.stringify({json.dumps(rows)}.map(skipDelivery)));
        """
        out = json.loads(subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True,
                                        text=True, check=True).stdout)
        self.assertEqual([r["futExpiry"] for r in out], ["20261204", "20270205", "20261204", "20261204", "20261204"])
        self.assertEqual((out[1]["fut"], out[1]["othPct"], out[1]["skipped"]), (103, 1, "20261204"))


class BanTests(unittest.TestCase):
    """F&O ban list: since when a stock is in it, and the deltas it's compared with."""

    def test_list_and_start_of_ban(self):
        from span import ban
        self.assertEqual(ban.parse_ban_list("Securities in Ban For Trade Date 08-DEC-2026:\n1,KAYNES\n2,AMBUJACEM\n"),
                         ("2026-12-08", ["AMBUJACEM", "KAYNES"]))
        self.assertEqual(ban.parse_ban_list("Securities in Ban For Trade Date 09-DEC-2026: NIL\n"), ("2026-12-09", []))
        self.assertIsNone(ban.parse_ban_list("<!DOCTYPE html><html>"))
        lists = {"2026-12-01": ["OLD", "BACK"], "2026-12-02": ["OLD"], "2026-12-03": None,  # 3 Dec: holiday
                 "2026-12-04": ["OLD", "BACK"], "2026-12-07": ["OLD", "BACK", "NEW"]}
        b = ban.current_bans(lists, "2026-12-07")
        got = {s["sym"]: (s["since"], s["sinceKnown"], s["base"], s["prev"]) for s in b["scrips"]}
        self.assertEqual(got, {"OLD": ("2026-12-01", False, None, "2026-12-04"),
                               "BACK": ("2026-12-04", True, "2026-12-02", "2026-12-04"),  # left and came back
                               "NEW": ("2026-12-07", True, "2026-12-04", "2026-12-04")})
        self.assertEqual(ban.needed(b), {"2026-12-02": {"BACK"}, "2026-12-04": {"OLD", "BACK", "NEW"}})
        self.assertEqual(ban.contract_key("C", "20261229", 2750.0), "C|20261229|2750")
        self.assertEqual(ban.contract_key("P", "20261229", 292.5), "P|20261229|292.5")

    def test_2pm_file_for_the_penalty(self):
        from build import pm2_snapshot
        day = lambda *xs: [{"snap": s, "created": c, "date": "20261208"} for s, c in xs]
        got = pm2_snapshot(day(("i1", "202612072118"), ("i3", "202612081232"), ("i4", "202612081403"), ("i5", "202612081532")))
        self.assertEqual(got["snap"], "i4")
        self.assertIsNone(pm2_snapshot(day(("i1", "202612072118"), ("i3", "202612081232"))))  # before 2 PM: none yet
        self.assertIsNone(pm2_snapshot(day(("s", "202612081401"))))  # only intraday files count

    def test_build_writes_delta_comparison(self):
        from span import ban
        tmp = Path(tempfile.mkdtemp())
        try:
            (tmp / "raw").mkdir()
            shutil.copy(FIXTURE, tmp / "raw" / FIXTURE.name)
            rel = parse_span(FIXTURE)["underlyings"]["RELIANCE"]
            was = ban.deltas_of(rel)
            o = rel["options"][0] if rel["options"] else None
            key = ban.contract_key(o["o"], o["pe"], o["k"]) if o else ban.contract_key("F", rel["futures"][0]["pe"])
            was["d"][key] -= 0.1
            ban.save_store(tmp / "store" / "ban.json", {
                "lists": {"2026-11-25": [], "2026-11-26": [], "2026-11-27": ["RELIANCE"]},
                "deltas": {"2026-11-26": {"RELIANCE": was}, "2026-11-20": {"GONE": was}}})
            build(tmp / "raw", api=tmp / "api", store=tmp / "store")
            b = json.loads((tmp / "api" / "ban.json").read_text())
            s = b["scrips"][0]
            self.assertEqual((b["tradeDate"], s["sym"], s["since"], s["base"]["date"], s["prev"]["date"]),
                             ("2026-11-27", "RELIANCE", "2026-11-27", "2026-11-26", "2026-11-26"))
            nse = [c for c in rel["futures"] + rel["options"] if is_nse_expiry(c["pe"], {})]  # not RELIANCE's BSE ones
            self.assertEqual(len(s["deltas"]), len(nse))
            self.assertAlmostEqual(s["deltas"][key][0], was["d"][key])
            self.assertEqual(list(ban.load_store(tmp / "store" / "ban.json")["deltas"]), ["2026-11-26"])  # unneeded day dropped
        finally:
            shutil.rmtree(tmp)


class StampTests(unittest.TestCase):
    def test_every_script_and_style_gets_the_same_version(self):
        import re
        import sys
        sys.path.insert(0, str(ROOT / "tools"))
        from stamp_assets import stamp
        tmp = Path(tempfile.mkdtemp())
        try:
            for d in ("js", "css"):
                shutil.copytree(ROOT / "site" / d, tmp / d)
            shutil.copy(ROOT / "site" / "index.html", tmp)
            v = stamp(tmp)
            self.assertEqual(stamp(tmp), v)  # running it again changes nothing
            html = (tmp / "index.html").read_text(encoding="utf-8")
            for f in ("css/style.css", "js/theme.js", "js/app.js"):
                self.assertIn(f'"{f}?v={v}"', html)
            for p in (tmp / "js").glob("*.js"):
                for imp in re.findall(r'^import .* from "(.*?)"', p.read_text(encoding="utf-8"), re.M):
                    self.assertTrue(imp.endswith(f".js?v={v}"), f"{p.name}: {imp}")
            with open(tmp / "js" / "margin.js", "a", encoding="utf-8") as fh:
                fh.write("// changed")
            self.assertNotEqual(stamp(tmp), v)
        finally:
            shutil.rmtree(tmp)


class MissingSummaryTests(unittest.TestCase):
    def test_file_is_read_again_when_its_summary_is_missing(self):
        """Manifest newer than store/summaries (overlapping updates): the file must not drop out of the history."""
        tmp = Path(tempfile.mkdtemp())
        try:
            (tmp / "raw").mkdir()
            for snap in ("i1", "i2"):
                shutil.copy(FIXTURE, tmp / "raw" / FIXTURE.name.replace("i1", snap))
            args = dict(api=tmp / "api", store=tmp / "store")
            build(tmp / "raw", **args)
            sums = tmp / "store" / "summaries"
            (sums / "2026-11-27_i1.json").unlink()
            build(tmp / "raw", **args)
            self.assertEqual(sorted(p.stem for p in sums.glob("*.json")), ["2026-11-27_i1", "2026-11-27_i2"])
        finally:
            shutil.rmtree(tmp)


class BuildTests(unittest.TestCase):
    def test_build_and_js_engine(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            raw = tmp / "raw"
            raw.mkdir()
            shutil.copy(FIXTURE, raw / FIXTURE.name)
            (raw / "ael_26112026.csv").write_text(   # older file: must be ignored
                "Sr No.,Symbol,Instrument Type,Normal ELM Margin%,Additional ELM%,Total applicable ELM%\n"
                "1,RELIANCE,OTH,3.5,0,3.5\n")
            (raw / "ael_27112026.csv").write_text(
                "Sr No.,Symbol,Instrument Type,Normal ELM Margin%,Additional ELM% for Trade Date 27-Nov-2026,"
                "Total applicable ELM%\n"
                "1,RELIANCE,OTH,3.5,15,18.5\n2,RELIANCE,OTM,5.25,15.75,21\n")
            api = tmp / "api"
            build(raw, api=api, store=tmp / "store")
            meta = json.loads((api / "meta.json").read_text())
            self.assertEqual(meta["latest"]["date"], "2026-11-27")
            self.assertEqual(meta["exposureFile"], "ael_27112026.csv")
            self.assertEqual(meta["config"]["exposure_overrides_pct"]["RELIANCE"], 18.5)  # OTH total, not OTM
            self.assertIs(meta["config"]["portfolio_option_value"], True)  # NSE nets option value across underlyings
            # history carries that day's exposure rate: the file for the SPAN file's own date (27 Nov), not 26 Nov
            rel = json.loads((api / "history" / "RELIANCE.json").read_text())[-1]
            self.assertEqual(rel["expPct"], 18.5)
            self.assertEqual(json.loads((api / "history" / "NIFTY.json").read_text())[-1]["expPct"], 2.0)  # index rate
            for f in ("contracts/NIFTY.json", "history/NIFTY.json", "changes/latest.json",
                      "exports/span_history.csv", "exports/latest_contracts.zip"):
                self.assertTrue((api / f).exists(), f)
            if not shutil.which("node"):
                self.skipTest("Node.js not installed: skipping browser-engine check")
            self._compare_js(api, meta["config"])
        finally:
            shutil.rmtree(tmp)

    def _compare_js(self, api, cfg):
        """The browser engine (site/js/margin.js) must match the Python one to the paisa."""
        snap = parse_span(FIXTURE)
        n = snap["underlyings"]["NIFTY"]
        pe = n["options"][0]["pe"]
        k = n["options"][len(n["options"]) // 2]["k"]
        cases = [
            [{"u": "NIFTY", "kind": "F", "pe": n["futures"][0]["pe"], "qty": -65},
             {"u": "NIFTY", "kind": "F", "pe": n["futures"][1]["pe"], "qty": 65}],
            [{"u": "NIFTY", "kind": "C", "pe": pe, "k": k, "qty": -65},
             {"u": "NIFTY", "kind": "P", "pe": pe, "k": k, "qty": 130},
             {"u": "RELIANCE", "kind": "F", "pe": "20261229", "qty": 500}],
            # deep in-the-money long call: its spare value nets against RELIANCE's SPAN
            [{"u": "NIFTY", "kind": "C", "pe": pe, "k": min(o["k"] for o in n["options"] if o["pe"] == pe), "qty": 65},
             {"u": "RELIANCE", "kind": "F", "pe": "20261229", "qty": -500}],
        ]
        js = f"""
          import {{ expandUnderlying, portfolioMargin }} from {json.dumps((ROOT / "site/js/margin.js").as_uri())};
          import fs from "fs";
          const u = {{}};
          for (const s of ["NIFTY", "RELIANCE"])
            u[s] = expandUnderlying(JSON.parse(fs.readFileSync({json.dumps(str(api / "contracts"))} + "/" + s + ".json")));
          console.log(JSON.stringify({json.dumps(cases)}.map((c) => portfolioMargin(u, c, {json.dumps(cfg)}))));
        """
        out = subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True, text=True, check=True)
        results = json.loads(out.stdout)
        rel = next(r for r in results[1]["byUnderlying"] if r["underlying"] == "RELIANCE")
        self.assertAlmostEqual(rel["exposureRatePct"], 18.5)  # browser uses the exposure-file rate
        for case, j in zip(cases, results):
            p = portfolio_margin(snap, case, cfg)
            for key in ("span", "exposure", "premiumPaid", "total", "optionValueOffset"):
                self.assertAlmostEqual(p[key], j[key], places=2, msg=f"{key} for {case}")


if __name__ == "__main__":
    unittest.main()


class FetchBackfillTests(unittest.TestCase):
    """Backfill skips market holidays and stops for the run as soon as NSE doesn't answer."""

    def run_backfill(self, answer, holidays=()):
        import fetch_nse
        from datetime import date
        from unittest import mock
        asked = []

        def fake_get_any(path, dest, timeout=60):
            asked.append(path)
            return answer(path)

        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            with mock.patch.object(fetch_nse, "get_any", fake_get_any), \
                    mock.patch.object(fetch_nse, "fetch_exposure_day", lambda d, out: True), \
                    mock.patch.object(fetch_nse, "holidays", lambda: set(holidays)), \
                    mock.patch.object(fetch_nse, "SUMMARIES", tmp / "summaries"), \
                    mock.patch.object(fetch_nse, "MISSES", tmp / "misses.json"), \
                    mock.patch.object(fetch_nse.time, "sleep", lambda s: None):
                fetch_nse.backfill(3, tmp, date(2026, 12, 11))  # Friday
        return asked

    def test_stops_after_first_unanswered_request(self):
        asked = self.run_backfill(lambda p: "error: The read operation timed out")
        self.assertEqual(len(asked), 1)

    def test_holidays_are_not_asked_for(self):
        asked = self.run_backfill(lambda p: "HTTP 404", holidays={"2026-12-10"})
        self.assertFalse(any("20261210" in p for p in asked))
        self.assertTrue(any("20261209" in p for p in asked))
