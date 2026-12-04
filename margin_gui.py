"""
SPAN Margin Checker: a desktop window to load a SPAN file and a positions file and see the SPAN and
exposure margin, overall, per client, per underlying and per position.

    python margin_gui.py        (or double-click "SPAN Margin Checker.bat")

Uses the same engine as the website (span/margin.py) through span/portfolio.py.
"""
from __future__ import annotations

import os
import sys
import threading
import traceback
from pathlib import Path
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

sys.path.insert(0, str(Path(__file__).resolve().parent))
from span.portfolio import companion_files, load_market, read_positions, compute, export_xlsx  # noqa: E402

APP = "SPAN Margin Checker"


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


FILES = [
    ("span", "SPAN file", "NSE nsccl.YYYYMMDD.*.zip / .spn, or MCX MCXRPF-*.spn",
     [("SPAN files", "*.zip *.spn *.xml"), ("All files", "*.*")], True),
    ("positions", "Positions file", "Broker or exchange positions: CSV, TXT or Excel",
     [("Positions", "*.csv *.txt *.xlsx *.xlsm"), ("All files", "*.*")], True),
    ("exposure", "Exposure file", "Optional: ael_DDMMYYYY.csv (stock exposure rates)",
     [("Exposure", "ael_*.csv"), ("CSV", "*.csv"), ("All files", "*.*")], False),
    ("contract_elm", "Contract ELM file", "Optional: F_AEL_OPT_CONTRACTS_DDMMYYYY.csv.gz",
     [("Contract ELM", "F_AEL_OPT_CONTRACTS_*"), ("All files", "*.*")], False),
    ("lots", "Lot size file", "Optional: NSE_FO_contract_DDMMYYYY.csv.gz or fo_mktlots.csv",
     [("Lot files", "NSE_FO_contract_* fo_mktlots*.csv"), ("All files", "*.*")], False),
]


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP)
        self.geometry("1280x800")
        self.minsize(980, 600)
        self._market_key = None
        self._market = None
        self._book = None
        self._result = None
        self.vars = {k: tk.StringVar() for k, *_ in FILES}
        self.netvar = tk.BooleanVar(value=True)
        self.qtyvar = tk.StringVar(value="Auto")
        self.clientvar = tk.StringVar(value="All clients")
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
        st.configure("Treeview", rowheight=22, font=("Segoe UI", 9))
        st.configure("Treeview.Heading", font=("Segoe UI", 9, "bold"))
        st.configure("Go.TButton", font=("Segoe UI", 10, "bold"), padding=(14, 6))

    def _build(self):
        top = ttk.LabelFrame(self, text=" Files ", padding=8)
        top.pack(fill="x", padx=10, pady=(10, 4))
        for r, (key, label, hint, types, req) in enumerate(FILES):
            ttk.Label(top, text=label + (" *" if req else "")).grid(row=r, column=0, sticky="w", padx=(0, 8), pady=2)
            e = ttk.Entry(top, textvariable=self.vars[key])
            e.grid(row=r, column=1, sticky="ew", pady=2)
            ttk.Button(top, text="Browse…", command=lambda k=key, t=types: self._browse(k, t)).grid(row=r, column=2, padx=4)
            ttk.Button(top, text="✕", width=3, command=lambda k=key: self.vars[k].set("")).grid(row=r, column=3)
            ttk.Label(top, text=hint, style="Hint.TLabel").grid(row=r, column=4, sticky="w", padx=8)
        top.columnconfigure(1, weight=1)
        ttk.Label(top, text="When you pick a SPAN file, the exposure, contract ELM and lot files for that date are "
                            "filled in from the same folder if they're there.", style="Hint.TLabel"
                  ).grid(row=len(FILES), column=0, columnspan=5, sticky="w", pady=(4, 0))

        bar = ttk.Frame(self, padding=(10, 4))
        bar.pack(fill="x")
        ttk.Button(bar, text="Calculate margin", style="Go.TButton", command=self.calculate).pack(side="left")
        ttk.Checkbutton(bar, text="Net long option value across underlyings (NSE)", variable=self.netvar,
                        command=self._recompute).pack(side="left", padx=(16, 0))
        ttk.Label(bar, text="Quantity in:").pack(side="left", padx=(16, 4))
        cb = ttk.Combobox(bar, textvariable=self.qtyvar, values=["Auto", "Units", "Lots"], width=7, state="readonly")
        cb.pack(side="left")
        cb.bind("<<ComboboxSelected>>", lambda e: self._book and self.calculate())
        ttk.Label(bar, text="Client:").pack(side="left", padx=(16, 4))
        self.clientcb = ttk.Combobox(bar, textvariable=self.clientvar, values=["All clients"], width=18, state="readonly")
        self.clientcb.pack(side="left")
        self.clientcb.bind("<<ComboboxSelected>>", lambda e: self._show())
        self.exportbtn = ttk.Button(bar, text="Export to Excel…", command=self.export, state="disabled")
        self.exportbtn.pack(side="right")

        # summary cards
        self.cards = {}
        cards = ttk.Frame(self, padding=(10, 6))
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
            ttk.Label(f, textvariable=v, style="Big.TLabel").pack(anchor="w")
            self.cards[key] = (v, f)
            cards.columnconfigure(i, weight=1)
        self.info = tk.StringVar()
        ttk.Label(self, textvariable=self.info, style="Cap.TLabel", padding=(12, 0), wraplength=1200,
                  justify="left").pack(fill="x")

        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True, padx=10, pady=6)
        self.t_clients = self._table("Clients", [
            ("client", "Client", 160, "w"), ("n", "Positions", 80, "e"), ("span", "SPAN", 120, "e"),
            ("exposure", "Exposure", 120, "e"), ("off", "Long option value used", 150, "e"),
            ("prem", "Premium paid", 120, "e"), ("need", "Margin required", 130, "e")])
        self.t_under = self._table("By underlying", [
            ("client", "Client", 90, "w"), ("u", "Underlying", 120, "w"), ("today", "Expiring today", 95, "center"),
            ("scan", "Scan risk", 105, "e"), ("spread", "Calendar spread", 105, "e"), ("som", "Short opt min", 95, "e"),
            ("sov", "Short opt value", 105, "e"), ("lov", "Long opt value", 105, "e"),
            ("span", "SPAN (before netting)", 135, "e"), ("exposure", "Exposure", 105, "e"),
            ("exprate", "Exp. %", 60, "e"), ("prem", "Premium paid", 105, "e")])
        self.t_pos = self._table("Positions", [
            ("client", "Client", 90, "w"), ("c", "Contract", 230, "w"), ("side", "Side", 50, "center"),
            ("qty", "Quantity", 90, "e"), ("lots", "Lots", 70, "e"), ("price", "Price", 90, "e"),
            ("value", "Value", 120, "e")])
        self.t_skip = self._table("Not used (0)", [("raw", "Row in the file", 760, "w"), ("why", "Why", 380, "w")])
        self.t_under.tag_configure("today", background="#fff4d6")
        self.t_pos.tag_configure("buy", foreground="#1b6e2e")
        self.t_pos.tag_configure("sell", foreground="#a3231a")

        self.status = tk.StringVar(value="Pick a SPAN file and a positions file, then Calculate margin.")
        ttk.Label(self, textvariable=self.status, relief="sunken", anchor="w", padding=(8, 2)).pack(fill="x", side="bottom")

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

    # ------------------------------------------------------------ actions
    def _browse(self, key, types):
        cur = self.vars[key].get() or self.vars["span"].get() or self.vars["positions"].get()
        p = filedialog.askopenfilename(title=f"Choose the {dict((k, l) for k, l, *_ in FILES)[key].lower()}",
                                       filetypes=types, initialdir=str(Path(cur).parent) if cur else None)
        if not p:
            return
        self.vars[key].set(os.path.normpath(p))
        if key == "span":
            comp = companion_files(p)
            for k, v in comp.items():
                if v and not self.vars[k].get():
                    self.vars[k].set(str(v))

    def _busy(self, on: bool, msg: str = ""):
        self.config(cursor="watch" if on else "")
        if msg:
            self.status.set(msg)
        self.update_idletasks()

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
        key = (span, os.path.getmtime(span), extra)
        qty = self.qtyvar.get().lower()
        self._busy(True, "Reading the SPAN file…" if key != self._market_key else "Calculating…")

        def work():
            try:
                if key != self._market_key:
                    self._market = load_market(span, *extra)
                    self._market_key = key
                book = read_positions(pos, self._market, qty)
                self.after(0, lambda: self._loaded(book))
            except Exception as e:  # noqa: BLE001
                tb = traceback.format_exc()
                self.after(0, lambda: self._failed(e, tb))
        threading.Thread(target=work, daemon=True).start()

    def _failed(self, e, tb):
        self._busy(False, "Failed: " + str(e))
        messagebox.showerror(APP, f"{e}\n\n{tb[-1500:]}")

    def _loaded(self, book):
        self._book = book
        clients = book["clients"]
        self.clientcb["values"] = ["All clients"] + clients if any(clients) else ["All clients"]
        if self.clientvar.get() not in self.clientcb["values"]:
            self.clientvar.set("All clients")
        self._recompute()
        self._busy(False)

    def _recompute(self):
        if not self._book:
            return
        self._result = compute(self._market, self._book, self.netvar.get())
        self._show()

    def _show(self):
        res, m, book = self._result, self._market, self._book
        if res is None:
            return
        sel = self.clientvar.get()
        clients = [c for c in res["clients"] if sel == "All clients" or c["client"] == sel]
        if sel == "All clients":
            tot = res["total"]
        else:
            r = clients[0]["res"] if clients else {}
            tot = {k: r.get(k, 0.0) for k in res["total"]}
            tot["need"] = clients[0]["need"] if clients else 0.0
        for k, (v, f) in self.cards.items():
            v.set("₹ " + inr(tot.get(k, 0.0)))
        multi = any(c["client"] for c in res["clients"])
        self.cards["otherMargins"][1].grid() if m["exchange"] == "mcx" else self.cards["otherMargins"][1].grid_remove()

        nlegs = sum(len(c["legs"]) for c in res["clients"])
        sn = res["snapshot"] or ""
        snap = {"s": "end of day", "i1": "begin of day"}.get(sn, f"intraday {sn[1:]}" if sn[:1] == "i" else sn)
        self.info.set(
            f"{m['exchange'].upper()} SPAN {res['date']} ({snap}), {m['file']}   •   {book['file']}: {nlegs} positions"
            + (f" across {len(res['clients'])} clients (clients don't offset each other)" if multi else "")
            + f", quantity in {'lots' if book['qtyIsLots'] else 'units'}"
            + (f"   •   {len(res['skipped'])} rows not used" if res["skipped"] else "")
            + "\n" + "   •   ".join(m["notes"])
            + "\nMargin required = SPAN + exposure (+ MCX other margins). Premium on bought options is already paid, "
              "so it's shown but not added.")

        for tv in (self.t_clients, self.t_under, self.t_pos, self.t_skip):
            tv.delete(*tv.get_children())
        for c in res["clients"]:
            r = c["res"]
            self.t_clients.insert("", "end", values=(c["client"] or "(all)", len(c["legs"]), inr(r["span"]),
                                                     inr(r["exposure"]), inr(r["optionValueOffset"]),
                                                     inr(r["premiumPaid"]), inr(c["need"])))
        if multi:
            self.nb.tab(self.t_clients._frame, state="normal")
        else:
            self.nb.tab(self.t_clients._frame, state="hidden")
        for c in clients:
            for u in sorted(c["res"]["byUnderlying"], key=lambda u: -(u["spanRaw"] + u["exposure"])):
                self.t_under.insert("", "end", tags=("today",) if u.get("expiringToday") else (), values=(
                    c["client"], u["underlying"], "yes" if u.get("expiringToday") else "", inr(u["scan"]),
                    inr(u["spread"]), inr(u["som"]), inr(u["premiumReceived"]), inr(u["longOptionValue"]),
                    inr(u["spanRaw"]), inr(u["exposure"]), f"{u['exposureRatePct']:.2f}", inr(u["premiumPaid"])))
            for lg in c["legs"]:
                q = lg["qty"]
                self.t_pos.insert("", "end", tags=("buy" if q > 0 else "sell",), values=(
                    c["client"], lg["label"], "Buy" if q > 0 else "Sell", inr(q),
                    inr(q / lg["lot"], 2).rstrip("0").rstrip(".") if lg.get("lot") else "",
                    inr(lg["price"], 2), inr(lg["value"])))
        for r in res["skipped"]:
            self.t_skip.insert("", "end", values=(r["raw"], r["status"]))
        self.nb.tab(self.t_skip._frame, text=f"Not used ({len(res['skipped'])})")
        self.exportbtn.config(state="normal")
        for tv in (self.t_under, self.t_pos):
            cols = list(tv["columns"])
            tv["displaycolumns"] = cols if multi else cols[1:]
        self.status.set(f"Done. Margin required ₹ {inr(tot['need'])}"
                        + (f" for {sel}" if sel != "All clients" else ""))

    def export(self):
        if not self._result:
            return
        d = self._result["date"] or ""
        p = filedialog.asksaveasfilename(title="Export to Excel", defaultextension=".xlsx",
                                         initialfile=f"margin_{d}.xlsx", filetypes=[("Excel", "*.xlsx")])
        if not p:
            return
        try:
            export_xlsx(self._result, self._market, self._book, p)
        except PermissionError:
            messagebox.showerror(APP, "Couldn't save: is that file open in Excel?")
            return
        self.status.set(f"Saved {p}")
        if messagebox.askyesno(APP, "Saved. Open it now?"):
            os.startfile(p)


def main():
    try:
        from ctypes import windll
        windll.shcore.SetProcessDpiAwareness(1)
    except Exception:  # noqa: BLE001
        pass
    App().mainloop()


if __name__ == "__main__":
    main()
