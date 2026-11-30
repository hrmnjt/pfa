"""Synthetic statements, for trying the app and for the tests. No real data.

The generator simulates two years of one household across the five statement
sources and writes the files a bank would: PDFs for the Emirates NBD account
and cards, CSV exports for the rest. Every statement is internally consistent,
so the import pipeline's arithmetic checks run for real.

The layouts are plausible, not copies of the real ones. Real statements need
their layout calibrated in pfa.toml.
"""

from __future__ import annotations

import calendar
import csv
import io
import random
import zlib
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from .journal import atomic_write
from .scaffold import init_home

D = Decimal


def _money(value: float | Decimal) -> Decimal:
    return D(str(value)).quantize(D("0.01"))


@dataclass
class Row:
    date: date
    description: str
    amount: Decimal  # journal sign: money into the account is positive
    post: date | None = None

    @property
    def booked(self) -> date:
        return self.post or self.date


@dataclass
class Account:
    name: str
    currency: str
    opening: Decimal = D(0)
    rows: list[Row] = field(default_factory=list)

    def add(self, on: date, description: str, amount, post: date | None = None) -> None:
        self.rows.append(Row(on, description, _money(amount), post))

    def balance(self, as_of: date) -> Decimal:
        return self.opening + sum((r.amount for r in self.rows if r.booked <= as_of), D(0))

    def between(self, start: date, end: date) -> list[Row]:
        return sorted((r for r in self.rows if start <= r.booked <= end), key=lambda r: (r.booked, r.date))


RULES = {
    "enbd-current": [
        ("SALARY TRANSFER", "income:salary"),
        ("RENT PAYMENT", "expenses:housing:rent"),
        ("ADDC BILL", "expenses:housing:utilities"),
        ("ETISALAT", "expenses:housing:telecom"),
        ("CREDIT CARD PAYMENT 5239XXXXXXXX2610", "liabilities:cc:enbd:share2610"),
        ("CREDIT CARD PAYMENT 5239XXXXXXXX4581", "liabilities:cc:enbd:platinum4581"),
        ("EMIRATES ISLAMIC CARD PAYMENT", "liabilities:cc:ei:amazon3257"),
        ("REMITTANCE TO HDFC", "assets:ind:nro:hdfc"),
        ("ATM CASH WITHDRAWAL", "assets:uae:cash:self"),
        ("SALIK", "expenses:transport"),
    ],
    "enbd-card": [
        ("PAYMENT RECEIVED", "assets:uae:current:enbd"),
        ("CARREFOUR", "expenses:groceries"),
        ("LULU HYPERMARKET", "expenses:groceries"),
        ("SPINNEYS", "expenses:groceries"),
        ("TALABAT", "expenses:dining"),
        ("ADNOC", "expenses:transport:fuel"),
        ("CAREEM", "expenses:transport"),
        ("/NETFLIX|SPOTIFY|APPLE\\.COM/", "expenses:subscriptions"),
        ("ASTER PHARMACY", "expenses:health"),
        ("EMIRATES AIRLINE", "expenses:travel"),
        ("ANNUAL MEMBERSHIP FEE", "expenses:fees"),
    ],
    "ei-card": [
        ("PAYMENT RECEIVED", "assets:uae:current:enbd"),
        ("AMAZON.AE", "expenses:shopping"),
    ],
    "wio": [
        ("INTEREST EARNED", "income:interest"),
        ("TO SAVING SPACE CAR", "assets:uae:savingspace:car"),
        ("TO SAVING SPACE EMERGENCY", "assets:uae:savingspace:emergency"),
        ("TO SAVING SPACE SUFI", "assets:uae:savingspace:sufi"),
        ("FROM CURRENT ACCOUNT", "assets:uae:current:wio"),
    ],
    "hdfc-nro": [
        ("EMIRATES NBD-REMITTANCE", "assets:uae:current:enbd"),
        ("PPFAS MUTUAL FUND", "assets:ind:invest:ppfas"),
        ("INTEREST PAID", "income:interest"),
        ("UPI-BIGBASKET", "expenses:groceries"),
        ("UPI-SWIGGY", "expenses:dining"),
        ("LIC OF INDIA", "expenses:family"),
    ],
}

GROCERS = ["CARREFOUR HYPERMARKET YAS MALL ABU DHABI", "LULU HYPERMARKET AL WAHDA", "SPINNEYS KHALIFA CITY"]
DINERS = ["TALABAT.COM DUBAI", "ZUMA ABU DHABI", "SHAKE SHACK YAS MALL", "ARABICA COFFEE AL MARYAH"]
SHOPS = ["NOON.COM DUBAI", "IKEA YAS ISLAND", "DECATHLON YAS MALL", "VIRGIN MEGASTORE"]


def _month_end(y: int, m: int) -> date:
    return date(y, m, calendar.monthrange(y, m)[1])


def _months(start: date, count: int) -> list[tuple[int, int]]:
    y, m, out = start.year, start.month, []
    for _ in range(count):
        out.append((y, m))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def simulate(months: int = 24, end: date | None = None, seed: int = 7) -> tuple[dict[str, Account], list[tuple[int, int]]]:
    """Run the household forward and return every account's rows."""
    rng = random.Random(seed)
    end = end or date(2026, 11, 30)
    first = date(end.year, end.month, 1)
    for _ in range(months - 1):
        first = (first - timedelta(days=1)).replace(day=1)
    span = _months(first, months)

    acc = {
        "enbd": Account("assets:uae:current:enbd", "AED", D("18450.75")),
        "2610": Account("liabilities:cc:enbd:share2610", "AED", D("-3120.40")),
        "4581": Account("liabilities:cc:enbd:platinum4581", "AED", D("-640.00")),
        "ei": Account("liabilities:cc:ei:amazon3257", "AED", D("0")),
        "wio": Account("assets:uae:current:wio", "AED", D("2200.00")),
        "car": Account("assets:uae:savingspace:car", "AED", D("12000.00")),
        "emergency": Account("assets:uae:savingspace:emergency", "AED", D("30000.00")),
        "sufi": Account("assets:uae:savingspace:sufi", "AED", D("4500.00")),
        "hdfc": Account("assets:ind:nro:hdfc", "INR", D("184300.50")),
    }
    rate = 22.9

    def card(key: str, on: date, description: str, amount) -> None:
        acc[key].add(on, description, amount, on + timedelta(days=rng.choice([0, 1, 1, 2])))

    for y, m in span:
        last = _month_end(y, m)

        def day(n: int, last: date = last) -> date:
            return last.replace(day=min(n, last.day))

        prev_end = date(y, m, 1) - timedelta(days=1)

        # --- Emirates NBD current account ---------------------------------
        enbd = acc["enbd"]
        enbd.add(day(1), "RENT PAYMENT AL REEF PROPERTIES LLC REF 88213", -7500)
        enbd.add(day(rng.randint(3, 6)), "ADDC BILL PAYMENT 1000482211", -rng.uniform(280, 620))
        enbd.add(day(8), "E& ETISALAT POSTPAID 0501234567", -399)
        enbd.add(day(26), "SALARY TRANSFER ACME TECHNOLOGIES FZ LLC", 28500)
        enbd.add(day(12), "ATM CASH WITHDRAWAL ENBD ATM MARINA MALL", -rng.choice([300, 500, 500, 800]))
        for n in rng.sample(range(2, 27), 3):
            enbd.add(day(n), "SALIK TOLL RECHARGE 50012345", -50)
        if rng.random() < 0.4:
            enbd.add(day(rng.randint(14, 22)), "DUBAI DUTY FREE TERMINAL 3", -rng.uniform(120, 480))

        # Card bills: last month's statement balance, paid in full on the 15th.
        for key, label in (("2610", "CREDIT CARD PAYMENT 5239XXXXXXXX2610"), ("4581", "CREDIT CARD PAYMENT 5239XXXXXXXX4581")):
            owed = -acc[key].balance(prev_end)
            if owed > 0:
                enbd.add(day(15), label, -owed)
                acc[key].add(day(15), "PAYMENT RECEIVED - THANK YOU", owed, day(16))
        owed = -acc["ei"].balance(prev_end)
        if owed > 0:
            enbd.add(day(20), "EMIRATES ISLAMIC CARD PAYMENT 3257", -owed)
            acc["ei"].add(day(20), "PAYMENT RECEIVED THANK YOU", owed, day(21))

        # The monthly remittance: AED out, rupees in a day later at the real rate.
        rate = max(21.8, min(24.2, rate + rng.uniform(-0.25, 0.3)))
        sent = D(5000)
        received = _money(float(sent) * rate * 0.994 - 250)  # spread and a flat fee
        enbd.add(day(5), f"REMITTANCE TO HDFC BANK INDIA REF {rng.randint(1000000, 9999999)}", -sent)
        acc["hdfc"].add(day(6), f"NEFT CR-EBIL0000001-EMIRATES NBD-REMITTANCE-SELF-N{rng.randint(10**8, 10**9)}", received)

        # To Wio, then on into the saving spaces. No rule pairs the first hop,
        # so it shows up on the review screen as a possible transfer.
        enbd.add(day(27), "TRANSFER TO WIO BANK PJSC AE070860000009876543210", -3000)
        acc["wio"].add(day(27), "Transfer from EMIRATES NBD BANK PJSC", 3000)
        for space, amount in (("car", 1000), ("emergency", 500), ("sufi", 300)):
            acc["wio"].add(day(28), f"To Saving Space {space.title()}", -amount)
            acc[space].add(day(28), "From Current account", amount)
            acc[space].add(last, "Interest earned", float(acc[space].balance(last)) * 0.04 / 12)
        for _ in range(rng.randint(2, 4)):
            acc["wio"].add(day(rng.randint(1, 26)), rng.choice(["KIBSONS INTERNATIONAL", "FRESH TO HOME UAE", "SMILES GROCERY"]), -rng.uniform(40, 260))

        # --- cards ----------------------------------------------------------
        for _ in range(rng.randint(6, 9)):
            card("2610", day(rng.randint(1, 28)), f"{rng.choice(GROCERS)} AE", -rng.uniform(60, 520))
        for _ in range(rng.randint(4, 7)):
            card("2610", day(rng.randint(1, 28)), f"{rng.choice(DINERS)} AE", -rng.uniform(25, 310))
        for _ in range(3):
            card("2610", day(rng.randint(1, 28)), f"ADNOC STATION {rng.randint(100, 999)} ABU DHABI AE", -rng.uniform(90, 190))
        for _ in range(rng.randint(2, 5)):
            card("2610", day(rng.randint(1, 28)), "CAREEM RIDE DUBAI AE", -rng.uniform(18, 75))
        card("2610", day(4), "NETFLIX.COM AMSTERDAM NL", -39)
        card("2610", day(11), "SPOTIFY AB STOCKHOLM SE", -21.99)
        card("2610", day(19), "APPLE.COM/BILL ITUNES.COM IE", -3.67)
        if rng.random() < 0.5:
            card("2610", day(rng.randint(1, 28)), "ASTER PHARMACY 142 ABU DHABI AE", -rng.uniform(30, 160))
        for _ in range(rng.randint(1, 3)):
            card("4581", day(rng.randint(1, 28)), f"{rng.choice(SHOPS)} AE", -rng.uniform(80, 900))
        if m in (3, 9):
            card("4581", day(9), "EMIRATES AIRLINE DUBAI AE TKT 1762345678901", -rng.uniform(1800, 3400))
        if m == 1:
            card("4581", day(2), "ANNUAL MEMBERSHIP FEE", -735)
        for _ in range(rng.randint(2, 5)):
            card("ei", day(rng.randint(1, 28)), f"AMAZON.AE {rng.randint(100, 999)}-{rng.randint(1000000, 9999999)}", -rng.uniform(35, 640))
        if rng.random() < 0.15:
            card("ei", day(rng.randint(5, 25)), "AMAZON.AE REFUND", rng.uniform(40, 200))

        # --- HDFC NRO, in rupees --------------------------------------------
        hdfc = acc["hdfc"]
        hdfc.add(day(10), f"ACH D- PPFAS MUTUAL FUND-SIP{rng.randint(10**6, 10**7)}", -20000)
        for _ in range(rng.randint(3, 6)):
            hdfc.add(day(rng.randint(1, 28)), f"UPI-BIGBASKET-bigbasket@ybl-YESB0000001-{rng.randint(10**11, 10**12)}-GROCERY", -rng.uniform(800, 4200))
        for _ in range(rng.randint(2, 5)):
            hdfc.add(day(rng.randint(1, 28)), f"UPI-SWIGGY-swiggy@icici-ICIC0000001-{rng.randint(10**11, 10**12)}-FOOD", -rng.uniform(250, 1400))
        if m % 3 == 0:
            hdfc.add(last, "INTEREST PAID TILL " + last.strftime("%d-%b-%Y").upper(), float(hdfc.balance(last)) * 0.03 / 4)
        if m == 2:
            hdfc.add(day(18), "LIC OF INDIA PREMIUM 482910384", -42350)
        if rng.random() < 0.3:
            hdfc.add(day(rng.randint(8, 24)), f"POS 4375XXXXXXXX1290 CROMA ELECTRONICS POS DEBIT {rng.randint(1000, 9999)}", -rng.uniform(1500, 18000))
    return acc, span


# ---- file writers --------------------------------------------------------------


def _fmt(value: Decimal) -> str:
    return f"{abs(value):,.2f}"


def _pdf_current(path: Path, a: Account, start: date, end: date) -> None:
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    rows = a.between(start, end)
    opening = a.balance(start - timedelta(days=1))
    c = canvas.Canvas(str(path), pagesize=A4)
    width, height = A4
    per_page = 34
    pages = max(1, -(-len(rows) // per_page))
    balance = opening
    for page in range(pages):
        y = height - 50
        c.setFont("Helvetica-Bold", 14)
        c.drawString(40, y, "Emirates NBD")
        c.setFont("Helvetica", 9)
        c.drawRightString(width - 40, y, "Account Statement")
        y -= 16
        c.drawString(40, y, "Account Number: 101-4823xxxx-01   Currency: AED")
        y -= 12
        c.drawString(40, y, f"Statement Period: {start:%d %b %Y} to {end:%d %b %Y}")
        y -= 24
        c.setFont("Helvetica-Bold", 9)
        c.drawString(40, y, "Date")
        c.drawString(110, y, "Description")
        c.drawRightString(400, y, "Debit")
        c.drawRightString(475, y, "Credit")
        c.drawRightString(555, y, "Balance")
        c.line(40, y - 3, 555, y - 3)
        y -= 16
        c.setFont("Helvetica", 9)
        if page == 0:
            c.drawString(40, y, f"{start:%d %b %Y}")
            c.drawString(110, y, "Balance Brought Forward")
            c.drawRightString(555, y, _fmt(opening))
            y -= 14
        for r in rows[page * per_page : (page + 1) * per_page]:
            balance += r.amount
            words = r.description.split()
            first, rest = " ".join(words[:5]), " ".join(words[5:])
            c.drawString(40, y, f"{r.date:%d %b %Y}")
            c.drawString(110, y, first)
            if r.amount < 0:
                c.drawRightString(400, y, _fmt(r.amount))
            else:
                c.drawRightString(475, y, _fmt(r.amount))
            c.drawRightString(555, y, _fmt(balance))
            y -= 11
            if rest:  # bank descriptions wrap onto a second line
                c.drawString(110, y, rest)
                y -= 11
            y -= 3
        if page == pages - 1:
            y -= 6
            c.setFont("Helvetica-Bold", 9)
            c.drawString(110, y, "Closing Balance")
            c.drawRightString(555, y, _fmt(balance))
        c.setFont("Helvetica", 7)
        c.drawString(40, 40, "This is a computer generated statement and does not require a signature.")
        c.drawRightString(width - 40, 40, f"Page {page + 1} of {pages}")
        c.showPage()
    c.save()


def _pdf_card(path: Path, a: Account, last4: str, start: date, end: date) -> None:
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    rows = a.between(start, end)
    previous = -a.balance(start - timedelta(days=1))  # printed as the amount owed
    payments = sum((r.amount for r in rows if r.amount > 0), D(0))
    purchases = -sum((r.amount for r in rows if r.amount < 0), D(0))
    new_balance = previous + purchases - payments

    def owed(value: Decimal) -> str:
        return _fmt(value) + ("CR" if value < 0 else "")

    c = canvas.Canvas(str(path), pagesize=A4)
    width, height = A4
    per_page = 36
    pages = max(1, -(-len(rows) // per_page))
    for page in range(pages):
        y = height - 50
        c.setFont("Helvetica-Bold", 14)
        c.drawString(40, y, "Emirates NBD")
        c.setFont("Helvetica", 9)
        c.drawRightString(width - 40, y, "Credit Card Statement")
        y -= 16
        c.drawString(40, y, f"Card Number: 5239 XXXX XXXX {last4}")
        y -= 12
        c.drawString(40, y, f"Statement Period: {start:%d %b %Y} to {end:%d %b %Y}")
        y -= 22
        if page == 0:
            # A summary box: a row of labels above a row of values.
            c.setFont("Helvetica-Bold", 8)
            for x, label in ((40, "Previous Balance"), (190, "Payments"), (320, "Purchases"), (450, "New Balance")):
                c.drawString(x, y, label)
            y -= 12
            c.setFont("Helvetica", 9)
            for x, value in ((40, owed(previous)), (190, _fmt(payments)), (320, _fmt(purchases)), (450, owed(new_balance))):
                c.drawString(x, y, value)
            y -= 24
        c.setFont("Helvetica-Bold", 9)
        c.drawString(40, y, "Transaction Date")
        c.drawString(130, y, "Posting Date")
        c.drawString(215, y, "Description")
        c.drawString(490, y, "Amount (AED)")  # left-aligned over a right-aligned column
        c.line(40, y - 3, 555, y - 3)
        y -= 16
        c.setFont("Helvetica", 9)
        for r in rows[page * per_page : (page + 1) * per_page]:
            c.drawString(40, y, f"{r.date:%d/%m/%Y}")
            c.drawString(130, y, f"{r.booked:%d/%m/%Y}")
            c.drawString(215, y, r.description)
            c.drawRightString(555, y, _fmt(r.amount) + ("CR" if r.amount > 0 else ""))
            y -= 14
        c.setFont("Helvetica", 7)
        c.drawString(40, 40, "Please pay the total amount due by the payment due date to avoid finance charges.")
        c.drawRightString(width - 40, 40, f"Page {page + 1} of {pages}")
        c.showPage()
    c.save()


def _csv(path: Path, header: list[str], rows: list[list[str]], preamble: list[str] | None = None) -> None:
    buf = io.StringIO()
    for line in preamble or []:
        buf.write(line + "\n")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(rows)
    atomic_write(path, buf.getvalue())


def _csv_wio(path: Path, a: Account, start: date, end: date) -> None:
    balance = a.balance(start - timedelta(days=1))
    out = []
    for r in a.between(start, end):
        balance += r.amount
        out.append([f"{r.date:%d/%m/%Y}", f"WIO{zlib.crc32(f'{r.date}{r.description}{r.amount}'.encode()) % 10**9:09d}", r.description, f"{r.amount:.2f}", f"{balance:.2f}"])
    out.reverse()  # the export lists the newest row first
    _csv(path, ["Date", "Ref. number", "Description", "Amount", "Balance"], out)


def _csv_hdfc(path: Path, a: Account, start: date, end: date) -> None:
    balance = a.balance(start - timedelta(days=1))
    out = []
    for r in a.between(start, end):
        balance += r.amount
        debit = f"{-r.amount:.2f}" if r.amount < 0 else "0.00"
        credit = f"{r.amount:.2f}" if r.amount > 0 else "0.00"
        out.append([f"{r.date:%d/%m/%y}", r.description.ljust(60), f"{r.date:%d/%m/%y}", debit.rjust(14), credit.rjust(14), f"{zlib.crc32(r.description.encode()) % 10**12:012d}", f"{balance:.2f}".rjust(14)])
    header = ["  Date     ", "Narration".ljust(60), "Value Dat", "Debit Amount  ", "Credit Amount ", "Chq/Ref Number   ", "Closing Balance"]
    _csv(path, header, out)


def _csv_ei(path: Path, a: Account, start: date, end: date) -> None:
    out = [
        [f"{r.date:%d/%m/%Y}", f"{r.booked:%d/%m/%Y}", r.description, f"{-r.amount:.2f}"]
        for r in a.between(start, end)
    ]
    _csv(path, ["Transaction Date", "Posting Date", "Description", "Amount"], out,
         preamble=["Emirates Islamic,Card ending 3257,,", ",,,"])  # fmt: skip


def write_statements(home: Path, acc: dict[str, Account], span: list[tuple[int, int]]) -> list[Path]:
    """Write every statement file into the inbox and return the paths."""
    inbox = home / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []

    def out(name: str) -> Path:
        path = inbox / name
        written.append(path)
        return path

    for y, m in span:
        start, end = date(y, m, 1), _month_end(y, m)
        tag = f"{y}-{m:02d}"
        _pdf_current(out(f"enbd-current-{tag}.pdf"), acc["enbd"], start, end)
        _pdf_card(out(f"enbd-card-2610-{tag}.pdf"), acc["2610"], "2610", start, end)
        _pdf_card(out(f"enbd-card-4581-{tag}.pdf"), acc["4581"], "4581", start, end)
        _csv_ei(out(f"ei-card-3257-{tag}.csv"), acc["ei"], start, end)

    quarters: dict[tuple[int, int], list[tuple[int, int]]] = defaultdict(list)
    for y, m in span:
        quarters[(y, (m - 1) // 3 + 1)].append((y, m))
    for (y, q), members in sorted(quarters.items()):
        start = date(members[0][0], members[0][1], 1)
        end = _month_end(*members[-1])
        tag = f"{y}-q{q}"
        for key in ("wio", "car", "emergency", "sufi"):
            label = "current" if key == "wio" else key
            _csv_wio(out(f"wio-{label}-{tag}.csv"), acc[key], start, end)
        _csv_hdfc(out(f"hdfc-nro-{tag}.csv"), acc["hdfc"], start, end)
    return written


def write_rules(home: Path) -> None:
    for source, rules in RULES.items():
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow(["pattern", "account", "comment"])
        for pattern, account in rules:
            writer.writerow([pattern, account, ""])
        atomic_write(home / "rules" / f"{source}.csv", buf.getvalue())


def build_demo(home: Path, months: int = 24, end: date | None = None, seed: int = 7) -> dict:
    """Create a demo finance directory with statements waiting in its inbox."""
    home = home.expanduser().resolve()
    acc, span = simulate(months, end, seed)
    init_home(home, years=sorted({y for y, _ in span}))
    accounts = home / "accounts.journal"
    text = accounts.read_text(encoding="utf-8")
    if "assets:ind:invest:ppfas" not in text:
        atomic_write(accounts, text + "account assets:ind:invest:ppfas\n")
    write_rules(home)
    files = write_statements(home, acc, span)
    return {"home": home, "files": files, "accounts": acc, "span": span}
