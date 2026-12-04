"""
SPAN Margin Checker: a desktop window to load a SPAN file and a positions file and see the SPAN and
exposure margin, overall, per client, per underlying and per position.

    python margin_gui.py        (or double-click "SPAN Margin Checker.bat")

Positions files: NSE Clearing's member position file (Position_NCL_FO_0_TM_<member>_<date>_F_0000.csv.gz,
hundreds of thousands of clients), a broker export, or the website's template. Uses the same engine as the
website (span/margin.py) through span/portfolio.py.
"""
from __future__ import annotations

import os
import sys
import threading
import time
import traceback
from pathlib import Path
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

sys.path.insert(0, str(Path(__file__).resolve().parent))
from span.portfolio import (companion_files, load_market, read_positions, compute, client_detail,  # noqa: E402
                            export_xlsx, read_mg13, compare_mg13, find_mg13)

APP = "SPAN Margin Checker"
TOP_CLIENTS = 1000      # rows shown in the Clients tab (all of them go to the export)
TOP_CONTRACTS = 3000    # rows shown in the Positions tab for all clients


def inr(x: float | None, dec: int = 0) -> str:
    """Indian grouping: 26,74,983."""
    if x is None:
        return ""
    neg = x < 0
    s = f"{abs(x):.{dec}f}"
    whole, _, frac = s.partition(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        whole = ",".join(parts) + "," + tail
    return ("-" if neg else "") + whole + ("." + frac if frac else "")


def crore(x: float) -> str:
    return f"₹ {x / 1e7:,.2f} Cr" if abs(x) >= 1e7 else "₹ " + inr(x)


def qty_str(q: float) -> str:
    return inr(q) if float(q).is_integer() else inr(q, 2)


FILES = [
    ("span", "SPAN file", "NSE nsccl.YYYYMMDD.*.zip / .spn, or MCX MCXRPF-*.spn",
     [("SPAN files", "*.zip *.spn *.xml"), ("All files", "*.*")], True),
    ("positions", "Positions file", "Exchange position file (Position_NCL_FO_*.csv.gz), or a broker CSV / Excel",
     [("Positions", "*.csv *.gz *.zip *.txt *.xlsx *.xlsm"), ("All files", "*.*")], True),
    ("exposure", "Exposure file", "Optional: ael_DDMMYYYY.csv (stock exposure rates)",
     [("Exposure", "ael_*.csv"), ("CSV", "*.csv"), ("All files", "*.*")], False),
    ("contract_elm", "Contract ELM file", "Optional: F_AEL_OPT_CONTRACTS_DDMMYYYY.csv.gz",
     [("Contract ELM", "F_AEL_OPT_CONTRACTS_*"), ("All files", "*.*")], False),
    ("lots", "Lot size file", "Optional: NSE_FO_contract_DDMMYYYY.csv.gz or fo_mktlots.csv",
     [("Lot files", "NSE_FO_contract_* fo_mktlots*.csv"), ("All files", "*.*")], False),
    ("mg13", "NCL margin file", "Optional: Margin_NCL_FO_0_CM_<member>_YYYYMMDD_F_0000.csv(.gz) (or F_MG13_*.lis), "
     "to compare with NSE Clearing's margins",
     [("NCL margin / MG13", "Margin_NCL_* F_MG13_*"), ("All files", "*.*")], False),
]


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP)
        self.geometry("1320x840")
        self.minsize(1000, 620)
        self._market_key = None
        self._market = None
        self._book = None
        self._book_key = None
        self._result = None
        self._client = None          # None = all clients
        self._busy_flag = False
        self.vars = {k: tk.StringVar() for k, *_ in FILES}
        self.netvar = tk.BooleanVar(value=True)
        self.qtyvar = tk.StringVar(value="Auto")
        self.findvar = tk.StringVar()
        self._style()
        self._build()

    # ------------------------------------------------------------ layout
    def _style(self):
        st = ttk.Style(self)
        if "vista" in st.theme_names():
            st.theme_use("vista")
        st.configure("Big.TLabel", font=("Segoe UI", 15, "bold"))
        st.configure("Cap.TLabel", font=("Segoe UI", 9), foreground="#666")
        st.configure("Hint.TLabel", font=("Segoe UI", 8), foreground="#888")
        st.configure("Who.TLabel", font=("Segoe UI", 10, "bold"), foreground="#1a4f9c")
        st.configure("Treeview", rowheight=22, font=("Segoe UI", 9))
        st.configure("Treeview.Heading", font=("Segoe UI", 9, "bold"))
        st.configure("Go.TButton", font=("Segoe UI", 10, "bold"), padding=(14, 6))

    def _build(self):
        top = ttk.LabelFrame(self, text=" Files ", padding=8)
        top.pack(fill="x", padx=10, pady=(10, 4))
        for r, (key, label, hint, types, req) in enumerate(FILES):
            ttk.Label(top, text=label + (" *" if req else "")).grid(row=r, column=0, sticky="w", padx=(0, 8), pady=2)
            ttk.Entry(top, textvariable=self.vars[key]).grid(row=r, column=1, sticky="ew", pady=2)
            ttk.Button(top, text="Browse…", command=lambda k=key, t=types: self._browse(k, t)).grid(row=r, column=2, padx=4)
            ttk.Button(top, text="✕", width=3, command=lambda k=key: self.vars[k].set("")).grid(row=r, column=3)
            ttk.Label(top, text=hint, style="Hint.TLabel").grid(row=r, column=4, sticky="w", padx=8)
        top.columnconfigure(1, weight=1)
        ttk.Label(top, text="Picking a SPAN file fills in that date's exposure, contract ELM and lot files from the same "
                            "folder; picking a position file fills in its NCL margin file. With the end-of-day SPAN file "
                            "(nsccl.YYYYMMDD.s) the app is checked against SPANMrgn / LossMrgn (margin at actual "
                            "parameters); with the begin-of-day file (i1) against SPANMrgnMin / XtrmLossMrgnMin (= MG13).",
                  style="Hint.TLabel").grid(row=len(FILES), column=0, columnspan=5, sticky="w", pady=(4, 0))

        bar = ttk.Frame(self, padding=(10, 4))
        bar.pack(fill="x")
        self.gobtn = ttk.Button(bar, text="Calculate margin", style="Go.TButton", command=self.calculate)
        self.gobtn.pack(side="left")
        ttk.Checkbutton(bar, text="Net long option value across underlyings (NSE)", variable=self.netvar,
                        command=self._recompute).pack(side="left", padx=(16, 0))
        ttk.Label(bar, text="Quantity in:").pack(side="left", padx=(16, 4))
        cb = ttk.Combobox(bar, textvariable=self.qtyvar, values=["Auto", "Units", "Lots"], width=7, state="readonly")
        cb.pack(side="left")
        cb.bind("<<ComboboxSelected>>", lambda e: self._book and self.calculate())
        self.exportbtn = ttk.Button(bar, text="Export to Excel…", command=self.export, state="disabled")
        self.exportbtn.pack(side="right")

        who = ttk.Frame(self, padding=(10, 2))
        who.pack(fill="x")
        self.whovar = tk.StringVar(value="")
        ttk.Label(who, textvariable=self.whovar, style="Who.TLabel").pack(side="left")
        self.allbtn = ttk.Button(who, text="◀ Back to all clients", command=lambda: self.show_client(None))
        ttk.Button(who, text="Show", command=self._find).pack(side="right", padx=(4, 0))
        fe = ttk.Entry(who, textvariable=self.findvar, width=18)
        fe.pack(side="right")
        fe.bind("<Return>", lambda e: self._find())
        ttk.Label(who, text="Find client (ID or part of it):").pack(side="right", padx=(0, 4))

        self.cards = {}
        cards = ttk.Frame(self, padding=(10, 4))
        cards.pack(fill="x")
        for i, (key, cap) in enumerate([("need", "Margin required"), ("span", "SPAN"), ("exposure", "Exposure"),
                                        ("optionValueOffset", "Long option value used"),
                                        ("premiumReceived", "Premium received"),
                                        ("premiumPaid", "Premium paid (already paid)"),
                                        ("otherMargins", "Other margins (MCX)")]):
            f = ttk.Frame(cards, padding=(10, 6), relief="groove", borderwidth=1)
            f.grid(row=0, column=i, sticky="nsew", padx=3)
            ttk.Label(f, text=cap, style="Cap.TLabel").pack(anchor="w")
            v = tk.StringVar(value="–")
            lab = ttk.Label(f, textvariable=v, style="Big.TLabel")
            lab.pack(anchor="w")
            self.cards[key] = (v, f, lab)
            cards.columnconfigure(i, weight=1)
        self.info = tk.StringVar()
        ttk.Label(self, textvariable=self.info, style="Cap.TLabel", padding=(12, 0), wraplength=1280,
                  justify="left").pack(fill="x")

        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True, padx=10, pady=6)
        self.t_clients = self._table("Clients", [
            ("rank", "#", 50, "e"), ("client", "Client", 140, "w"), ("n", "Positions", 75, "e"),
            ("span", "SPAN", 130, "e"), ("exposure", "Exposure", 130, "e"), ("off", "Long option value used", 150, "e"),
            ("prem", "Premium paid", 120, "e"), ("recv", "Premium received", 130, "e"),
            ("need", "Margin required", 140, "e")])
        self.t_clients.bind("<Double-1>", self._client_clicked)
        self.t_clients.bind("<Return>", self._client_clicked)
        self.t_under = self._table("By underlying", [
            ("u", "Underlying", 120, "w"), ("today", "Expiring today", 95, "center"), ("nc", "Clients", 70, "e"),
            ("scan", "Scan risk", 115, "e"), ("spread", "Calendar spread", 110, "e"), ("som", "Short opt min", 100, "e"),
            ("sov", "Short opt value", 115, "e"), ("lov", "Long opt value", 115, "e"),
            ("span", "SPAN (before netting)", 140, "e"), ("exposure", "Exposure", 115, "e"),
            ("exprate", "Exp. %", 60, "e"), ("prem", "Premium paid", 115, "e")])
        self.t_pos = self._table("Positions", [
            ("c", "Contract", 240, "w"), ("a", "", 110, "e"), ("b", "", 110, "e"), ("q", "", 110, "e"),
            ("lots", "Lots", 80, "e"), ("nc", "", 70, "e"), ("price", "Price", 100, "e"), ("value", "Value", 130, "e")])
        self.mg_frame = ttk.Frame(self.nb)
        self.mg_info = tk.StringVar()
        ttk.Label(self.mg_frame, textvariable=self.mg_info, justify="left", padding=(8, 6),
                  wraplength=1250).pack(fill="x")
        inner = ttk.Frame(self.mg_frame)
        inner.pack(fill="both", expand=True)
        self.t_mg = ttk.Treeview(inner, columns=("client", "as", "ms", "ae", "me", "d"), show="headings")
        for key, head, w in (("client", "Client", 140), ("as", "App SPAN", 140), ("ms", "NCL SPAN", 140),
                             ("ae", "App exposure", 140), ("me", "NCL exposure", 140),
                             ("d", "Difference (SPAN + exposure)", 190)):
            self.t_mg.heading(key, text=head, command=lambda k=key: self._sort(self.t_mg, k))
            self.t_mg.column(key, width=w, anchor="w" if key == "client" else "e", stretch=key == "client")
        ys = ttk.Scrollbar(inner, orient="vertical", command=self.t_mg.yview)
        self.t_mg.configure(yscrollcommand=ys.set)
        self.t_mg.pack(side="left", fill="both", expand=True)
        ys.pack(side="right", fill="y")
        self.t_mg.bind("<Double-1>", lambda e: self.t_mg.selection() and self.show_client(
            self.t_mg.set(self.t_mg.selection()[0], "client")))
        self.nb.add(self.mg_frame, text="NCL check", state="hidden")
        self.t_skip = self._table("Not used (0)", [("raw", "Row / contract", 700, "w"), ("why", "Why", 420, "w"),
                                                   ("rows", "Rows", 80, "e")])
        self.t_under.tag_configure("today", background="#fff4d6")
        self.t_pos.tag_configure("buy", foreground="#1b6e2e")
        self.t_pos.tag_configure("sell", foreground="#a3231a")

        sb = ttk.Frame(self, relief="sunken", padding=(8, 2))
        sb.pack(fill="x", side="bottom")
        self.status = tk.StringVar(value="Pick a SPAN file and a positions file, then Calculate margin.")
        ttk.Label(sb, textvariable=self.status, anchor="w").pack(side="left", fill="x", expand=True)
        self.pbar = ttk.Progressbar(sb, length=260, mode="determinate", maximum=1.0)

    def _table(self, title, cols):
        f = ttk.Frame(self.nb)
        tv = ttk.Treeview(f, columns=[c[0] for c in cols], show="headings")
        for key, head, w, anchor in cols:
            tv.heading(key, text=head, command=lambda k=key, t=tv: self._sort(t, k))
            tv.column(key, width=w, anchor=anchor, stretch=key in ("c", "raw", "why", "client", "u"))
        ys = ttk.Scrollbar(f, orient="vertical", command=tv.yview)
        xs = ttk.Scrollbar(f, orient="horizontal", command=tv.xview)
        tv.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
        tv.grid(row=0, column=0, sticky="nsew")
        ys.grid(row=0, column=1, sticky="ns")
        xs.grid(row=1, column=0, sticky="ew")
        f.rowconfigure(0, weight=1)
        f.columnconfigure(0, weight=1)
        self.nb.add(f, text=title)
        tv._frame = f
        return tv

    def _sort(self, tv, key):
        rows = [(tv.set(i, key), i) for i in tv.get_children("")]

        def k(v):
            try:
                return (0, float(v[0].replace(",", "")))
            except ValueError:
                return (1, v[0])
        desc = getattr(tv, "_desc", {}).get(key, False)
        rows.sort(key=k, reverse=not desc)
        for n, (_, i) in enumerate(rows):
            tv.move(i, "", n)
        tv._desc = {key: not desc}

    # ------------------------------------------------------------ background work with progress
    def _progress(self, label, frac, n):
        def ui():
            if frac is None:
                self.pbar.config(mode="indeterminate")
                self.pbar.start(12)
            else:
                self.pbar.stop()
                self.pbar.config(mode="determinate", value=frac)
            self.status.set(f"{label}… {n:,}")
        self.after(0, ui)

    def _run(self, msg, work, done):
        if self._busy_flag:
            return
        self._busy_flag = True
        self.config(cursor="watch")
        self.gobtn.config(state="disabled")
        self.exportbtn.config(state="disabled")
        self.status.set(msg)
        self.pbar.pack(side="right")
        self.pbar.config(mode="indeterminate")
        self.pbar.start(12)
        t0 = time.time()

        def finish(ok, val):
            self._busy_flag = False
            self.pbar.stop()
            self.pbar.pack_forget()
            self.config(cursor="")
            self.gobtn.config(state="normal")
            self.exportbtn.config(state="normal" if self._result else "disabled")
            if ok:
                done(val, time.time() - t0)
            else:
                e, tb = val
                self.status.set("Failed: " + str(e))
                messagebox.showerror(APP, f"{e}\n\n{tb[-1500:]}")

        def target():
            try:
                val = work()
                self.after(0, lambda: finish(True, val))
            except Exception as e:  # noqa: BLE001
                tb = traceback.format_exc()
                self.after(0, lambda: finish(False, (e, tb)))
        threading.Thread(target=target, daemon=True).start()

    # ------------------------------------------------------------ actions
    def _browse(self, key, types):
        cur = self.vars[key].get() or self.vars["span"].get() or self.vars["positions"].get()
        p = filedialog.askopenfilename(title=f"Choose the {dict((k, l) for k, l, *_ in FILES)[key].lower()}",
                                       filetypes=types, initialdir=str(Path(cur).parent) if cur else None)
        if not p:
            return
        self.vars[key].set(os.path.normpath(p))
        if key == "span":
            for k, v in companion_files(p).items():
                if v and not self.vars[k].get():
                    self.vars[k].set(str(v))
        if key == "positions" and not self.vars["mg13"].get():
            mg = find_mg13(p)
            if mg:
                self.vars["mg13"].set(str(mg))

    def calculate(self):
        span, pos = self.vars["span"].get().strip(), self.vars["positions"].get().strip()
        if not span or not pos:
            messagebox.showwarning(APP, "Choose a SPAN file and a positions file first.")
            return
        for k, *_ in FILES:
            v = self.vars[k].get().strip()
            if v and not Path(v).exists():
                messagebox.showerror(APP, f"File not found:\n{v}")
                return
        extra = tuple(self.vars[k].get().strip() or None for k in ("exposure", "contract_elm", "lots"))
        mgp = self.vars["mg13"].get().strip() or None
        mkey = (span, os.path.getmtime(span), extra)
        bkey = (mkey, pos, os.path.getmtime(pos), self.qtyvar.get())
        net = self.netvar.get()

        def work():
            if mkey != self._market_key:
                self._progress("Reading the SPAN file", None, 0)
                self._market, self._market_key, self._book_key = load_market(span, *extra), mkey, None
            if bkey != self._book_key:
                self._book = read_positions(pos, self._market, self.qtyvar.get().lower(), progress=self._progress)
                self._book_key = bkey
            res = compute(self._market, self._book, net, progress=self._progress)
            if mgp:
                self._progress("Comparing with NSE Clearing margins", None, 0)
                res["mg13"] = compare_mg13(res, read_mg13(mgp))
            return res

        def done(res, secs):
            self._result = res
            self._client = None
            self._show()
            self.status.set(self.status.get() + f"   ({secs:.0f} s)")
        self._run("Working…", work, done)

    def _recompute(self):
        if not self._book or self._busy_flag:
            return
        net = self.netvar.get()

        mgp = self.vars["mg13"].get().strip() or None

        def work():
            res = compute(self._market, self._book, net, progress=self._progress)
            if mgp:
                res["mg13"] = compare_mg13(res, read_mg13(mgp))
            return res

        def done(res, secs):
            self._result = res
            self._show()
        self._run("Recalculating…", work, done)

    def _find(self):
        if not self._result:
            return
        q = self.findvar.get().strip()
        if not q:
            return self.show_client(None)
        if q in self._book["groups"]:
            return self.show_client(q)
        ql = q.lower()
        hits = [c for c in self._result["clients"] if ql in c[0].lower()]
        if len(hits) == 1:
            return self.show_client(hits[0][0])
        self._client = None
        self._show(filter_text=ql)
        self.nb.select(self.t_clients._frame)
        self.status.set(f"{len(hits):,} clients match “{q}”" + (" (double-click one)" if hits else ""))

    def _client_clicked(self, _e=None):
        sel = self.t_clients.selection()
        if sel:
            self.show_client(self.t_clients.set(sel[0], "client"))

    def show_client(self, client):
        self._client = client
        self._show()
        if client:
            self.nb.select(self.t_under._frame)

    # ------------------------------------------------------------ display
    def _cards(self, tot):
        for k, (v, f, lab) in self.cards.items():
            v.set(crore(tot.get(k, 0.0)))
        mcx = self._market["exchange"] == "mcx"
        self.cards["otherMargins"][1].grid() if mcx else self.cards["otherMargins"][1].grid_remove()

    def _show(self, filter_text: str | None = None):
        res, m, book = self._result, self._market, self._book
        if res is None:
            return
        for tv in (self.t_clients, self.t_under, self.t_pos, self.t_skip):
            tv.delete(*tv.get_children())
        multi = res["multi"]
        sn = res["snapshot"] or ""
        snap = {"s": "end of day", "i1": "begin of day"}.get(sn, f"intraday {sn[1:]}" if sn[:1] == "i" else sn)
        skipped_rows = sum(r.get("rows", 1) for r in res["skipped"])
        self.info.set(
            f"{m['exchange'].upper()} SPAN {res['date']} ({snap}), {m['file']}   •   {book['file']}: "
            f"{book['rowsRead']:,} rows, {book['legs']:,} open positions"
            + (f" of {len(res['clients']):,} clients (each margined on its own; the total is their sum)" if multi else "")
            + ("" if book["format"] == "ncl" else f", quantity in {'lots' if book['qtyIsLots'] else 'units'}")
            + (f"   •   {skipped_rows:,} rows not used" if skipped_rows else "")
            + "\n" + "   •   ".join(m["notes"])
            + "\nMargin required = SPAN + exposure (+ MCX other margins). Premium on bought options is already paid, "
              "so it's shown but not added.")

        # clients
        if multi:
            self.nb.tab(self.t_clients._frame, state="normal")
            rows = res["clients"] if not filter_text else [c for c in res["clients"] if filter_text in c[0].lower()]
            for i, c in enumerate(rows[:TOP_CLIENTS], 1):
                self.t_clients.insert("", "end", values=(i, c[0], c[1], inr(c[2]), inr(c[3]), inr(c[4]), inr(c[5]),
                                                         inr(c[6]), inr(c[9])))
            shown = min(len(rows), TOP_CLIENTS)
            self.nb.tab(self.t_clients._frame, text=f"Clients ({shown:,} of {len(res['clients']):,} shown)"
                        if len(res["clients"]) > shown else f"Clients ({len(res['clients']):,})")
        else:
            self.nb.tab(self.t_clients._frame, state="hidden")

        if self._client is None:
            self.whovar.set("All clients" if multi else "")
            self.allbtn.pack_forget()
            self._cards(res["total"])
            self._show_all()
            msg = f"Done. Margin required {crore(res['total']['need'])}"
            if multi:
                msg += f" across {len(res['clients']):,} clients. Double-click a client (or Find client) for their breakdown."
        else:
            d = client_detail(m, book, self._client, self.netvar.get())
            r = d["res"]
            self.whovar.set(f"Client {self._client}: {len(d['legs'])} positions")
            self.allbtn.pack(side="left", padx=12)
            self._cards({**{k: r[k] for k in ("span", "exposure", "optionValueOffset", "premiumReceived",
                                              "premiumPaid", "otherMargins")}, "need": d["need"]})
            self._show_one(d)
            rank = next((i for i, c in enumerate(res["clients"], 1) if c[0] == self._client), None)
            msg = f"Client {self._client}: margin required ₹ {inr(d['need'])}" + (
                f" (#{rank:,} of {len(res['clients']):,} by margin)" if rank else "")
        self._show_mg13()
        for r in res["skipped"]:
            self.t_skip.insert("", "end", values=(r["raw"], r["status"], f"{r.get('rows', 1):,}"))
        self.nb.tab(self.t_skip._frame, text=f"Not used ({skipped_rows:,} rows)")
        self.exportbtn.config(state="normal")
        self.status.set(msg)

    def _show_mg13(self):
        mg = self._result.get("mg13")
        self.t_mg.delete(*self.t_mg.get_children())
        if not mg:
            self.nb.tab(self.mg_frame, state="hidden")
            return
        self.nb.tab(self.mg_frame, state="normal")
        b = mg["bands"]
        n = len(mg["rows"])
        sn = self._result["snapshot"] or ""
        lb = mg.get("label", "MG13")
        warn = ""
        if sn not in (("s", "i1") if mg.get("kind") == "ncl" else ("i1",)):
            warn = (f"\nNote: NSE Clearing's figures use the end-of-day (.s) or begin-of-day (i1) SPAN file of the "
                    f"position date; this run used '{sn}', so differences are expected.")
        pct = lambda k: f"{b[k]:,} ({b[k] / n:.1%})" if n else "0"  # noqa: E731
        self.mg_info.set(
            f"{mg['file']} ({mg['date']}), compared with {mg.get('basis', 'MG13')}: {n:,} clients with SPAN or exposure on either side.   "
            f"Within ₹1: {pct('within ₹1')}   •   within ₹100: {pct('within ₹100')}   •   within 1%: "
            f"{pct('within 1%')}   •   more than 1%: {pct('more than 1%')}"
            f"\nSPAN: app ₹ {inr(mg['appSpan'])}  vs  {lb} ₹ {inr(mg['mgSpan'])} (difference ₹ {inr(mg['appSpan'] - mg['mgSpan'])})"
            f"     Exposure: app ₹ {inr(mg['appExp'])}  vs  {lb} ₹ {inr(mg['mgExp'])} "
            f"(difference ₹ {inr(mg['appExp'] - mg['mgExp'])})"
            + (f"\nOnly in the app: {mg['onlyApp']:,} clients   •   only in {lb}: {mg['onlyMg']:,} clients"
               if mg["onlyApp"] or mg["onlyMg"] else "")
            + warn + "\nLargest differences first (top 1,000); double-click a client for their breakdown.")
        for r in mg["rows"][:1000]:
            self.t_mg.insert("", "end", values=(r[0], inr(r[1]), inr(r[2]), inr(r[3]), inr(r[4]), inr(r[5])))
        far = b["within 1%"] + b["more than 1%"]
        self.nb.tab(self.mg_frame, text=f"{lb} check ({'all match' if not far else f'{far:,} differ'})")

    def _pos_headers(self, all_clients: bool):
        heads = (("Long qty", "Short qty", "Net qty", "Clients") if all_clients else ("Side", "", "Quantity", ""))
        for col, h in zip(("a", "b", "q", "nc"), heads):
            self.t_pos.heading(col, text=h)
        self.t_pos["displaycolumns"] = (["c", "a", "b", "q", "lots", "nc", "price"] if all_clients
                                        else ["c", "a", "q", "lots", "price", "value"])

    def _show_all(self):
        res = self._result
        for u in sorted(res["byUnderlying"], key=lambda u: -(u["spanRaw"] + u["exposure"])):
            self.t_under.insert("", "end", tags=("today",) if u["expiringToday"] else (), values=(
                u["underlying"], "yes" if u["expiringToday"] else "", f"{u['clients']:,}", inr(u["scan"]),
                inr(u["spread"]), inr(u["som"]), inr(u["premiumReceived"]), inr(u["longOptionValue"]),
                inr(u["spanRaw"]), inr(u["exposure"]), "", inr(u["premiumPaid"])))
        self.t_under["displaycolumns"] = [c for c in self.t_under["columns"] if c != "exprate"]
        self._pos_headers(True)
        cons = sorted(res["contracts"], key=lambda c: -c["clients"])
        for c in cons[:TOP_CONTRACTS]:
            lot = c["lot"]
            self.t_pos.insert("", "end", tags=("buy" if c["net"] > 0 else "sell",), values=(
                c["label"], qty_str(c["long"]), qty_str(c["short"]), qty_str(c["net"]),
                qty_str(c["net"] / lot) if lot else "", f"{c['clients']:,}", inr(c["price"], 2), ""))
        n = len(cons)
        self.nb.tab(self.t_pos._frame, text=f"Contracts ({min(n, TOP_CONTRACTS):,} of {n:,} shown)"
                    if n > TOP_CONTRACTS else f"Contracts ({n:,})")

    def _show_one(self, d):
        for u in sorted(d["res"]["byUnderlying"], key=lambda u: -(u["spanRaw"] + u["exposure"])):
            self.t_under.insert("", "end", tags=("today",) if u.get("expiringToday") else (), values=(
                u["underlying"], "yes" if u.get("expiringToday") else "", "", inr(u["scan"]), inr(u["spread"]),
                inr(u["som"]), inr(u["premiumReceived"]), inr(u["longOptionValue"]), inr(u["spanRaw"]),
                inr(u["exposure"]), f"{u['exposureRatePct']:.2f}", inr(u["premiumPaid"])))
        self.t_under["displaycolumns"] = [c for c in self.t_under["columns"] if c != "nc"]
        self._pos_headers(False)
        for lg in d["legs"]:
            q = lg["qty"]
            self.t_pos.insert("", "end", tags=("buy" if q > 0 else "sell",), values=(
                lg["label"], "Buy" if q > 0 else "Sell", "", qty_str(q),
                qty_str(q / lg["lot"]) if lg.get("lot") else "", "", inr(lg["price"], 2), inr(lg["value"])))
        self.nb.tab(self.t_pos._frame, text=f"Positions ({len(d['legs'])})")

    def export(self):
        if not self._result or self._busy_flag:
            return
        d = self._result["date"] or ""
        p = filedialog.asksaveasfilename(title="Export to Excel", defaultextension=".xlsx",
                                         initialfile=f"margin_{d}.xlsx", filetypes=[("Excel", "*.xlsx")])
        if not p:
            return

        def work():
            export_xlsx(self._result, self._market, self._book, p, progress=self._progress)
            return p

        def done(path, secs):
            self.status.set(f"Saved {path} ({secs:.0f} s)")
            if messagebox.askyesno(APP, "Saved. Open it now?"):
                os.startfile(path)
        self._run("Writing Excel…", work, done)


def self_check(argv: list[str]) -> int:
    """--check SPAN POSITIONS [MG13] OUT.txt: run the whole pipeline without the window (tests the .exe)."""
    *files, out = argv
    span, pos, mg13 = files[0], files[1], (files[2] if len(files) > 2 else None)
    lines = []
    try:
        m = load_market(span, *companion_files(span).values())
        b = read_positions(pos, m)
        r = compute(m, b)
        t = r["total"]
        lines += [f"clients {len(r['clients'])} legs {b['legs']}", f"span {t['span']:.2f}", f"exposure {t['exposure']:.2f}",
                  f"need {t['need']:.2f}", *m["notes"]]
        if mg13:
            r["mg13"] = c = compare_mg13(r, read_mg13(mg13))
            lines.append(f"mg13 {c['bands']} span diff {c['appSpan'] - c['mgSpan']:.2f} exp diff {c['appExp'] - c['mgExp']:.2f}")
        xl = str(Path(out).with_suffix(".xlsx"))
        export_xlsx(r, m, b, xl)
        lines.append(f"excel {xl} {Path(xl).stat().st_size} bytes")
        code = 0
    except Exception:  # noqa: BLE001
        lines.append(traceback.format_exc())
        code = 1
    Path(out).write_text(chr(10).join(lines) + chr(10), encoding="utf-8")
    return code


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--check":
        sys.exit(self_check(sys.argv[2:]))
    try:
        from ctypes import windll
        windll.shcore.SetProcessDpiAwareness(1)
    except Exception:  # noqa: BLE001
        pass
    App().mainloop()


if __name__ == "__main__":
    main()
