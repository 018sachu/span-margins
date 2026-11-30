"""
Tests on a small slice of a real NSE Clearing SPAN file (tests/fixtures: NIFTY + RELIANCE only).

    python -m unittest discover tests -v
"""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from build import bod_vs_bod, build, prune_history  # noqa: E402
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

    def test_hedge_reduces_margin(self):
        short = self.m(("NIFTY", "C", self.pe, self.atm, -LOT), ("NIFTY", "P", self.pe, self.atm, -LOT))
        hedged = self.m(("NIFTY", "C", self.pe, self.atm, -LOT), ("NIFTY", "P", self.pe, self.atm, -LOT),
                        ("NIFTY", "C", self.pe, self.otm_call, LOT))
        self.assertLess(hedged["span"], short["span"])

    def test_long_option_pays_premium_only(self):
        r = self.m(("NIFTY", "C", self.pe, self.atm, LOT))
        self.assertEqual(r["span"], 0)
        self.assertEqual(r["exposure"], 0)
        self.assertGreater(r["premiumPaid"], 0)


class HistoryWindowTests(unittest.TestCase):
    def test_prune_keeps_window_and_today_intraday(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            days = ["2026-11-20", "2026-11-23", "2026-11-25", "2026-11-26", "2026-11-27"]
            for d in days:
                for s in ("i1", "i2", "i3", "i4", "i5", "s"):
                    (tmp / f"{d}_{s}.json").write_text("{}")
            dropped = prune_history(tmp, 3)
            left = sorted(p.stem for p in tmp.glob("*.json"))
            self.assertEqual(left, [
                "2026-11-25_i1", "2026-11-25_s",            # earlier days: begin and end of day only
                "2026-11-26_i1", "2026-11-26_s",
                "2026-11-27_i1", "2026-11-27_i2", "2026-11-27_i3",  # latest day: every file
                "2026-11-27_i4", "2026-11-27_i5", "2026-11-27_s",
            ])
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
            for key in ("span", "exposure", "premiumPaid", "total"):
                self.assertAlmostEqual(p[key], j[key], places=2, msg=f"{key} for {case}")


if __name__ == "__main__":
    unittest.main()
