from __future__ import annotations

import hashlib
import io
import json
import re
import sqlite3
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

import fitz
from PIL import Image

APP_DIR = Path(__file__).resolve().parent
DB_PATH = APP_DIR / "invoice_reviews.sqlite3"
MAX_FILE_MB = 15
ALLOWED_EXTENSIONS = {"pdf", "png", "jpg", "jpeg", "tif", "tiff"}

# ---------------------------- Storage -------------------------------------


def db_connect():
    con = sqlite3.connect(DB_PATH, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    return con


def init_db():
    with db_connect() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS invoice_reviews (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_sha256 TEXT NOT NULL,
                filename TEXT NOT NULL,
                vendor TEXT,
                invoice_number TEXT,
                invoice_date TEXT,
                due_date TEXT,
                currency TEXT,
                subtotal TEXT,
                tax TEXT,
                total TEXT,
                status TEXT NOT NULL,
                issues_json TEXT NOT NULL,
                clerk_confirmed INTEGER NOT NULL DEFAULT 0,
                reviewed_at TEXT NOT NULL
            )
        """)
        con.execute("CREATE INDEX IF NOT EXISTS idx_invoice_key ON invoice_reviews(vendor, invoice_number)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_file_hash ON invoice_reviews(file_sha256)")


# ---------------------------- Extraction ----------------------------------


def run_ocr(image: Image.Image) -> str:
    try:
        import pytesseract
        return pytesseract.image_to_string(image, config="--psm 6")
    except Exception:
        return ""


def extract_text(filename: str, raw: bytes) -> tuple[str, str]:
    """Return extracted text and SHA-256. OCR is a fallback, not a guarantee."""
    suffix = Path(filename).suffix.lower()
    pieces: list[str] = []
    if suffix == ".pdf":
        with fitz.open(stream=raw, filetype="pdf") as pdf:
            for page in pdf:
                page_text = page.get_text("text").strip()
                if len(page_text) < 25:
                    pix = page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
                    page_text = run_ocr(Image.open(io.BytesIO(pix.tobytes("png"))))
                pieces.append(page_text)
    else:
        pieces.append(run_ocr(Image.open(io.BytesIO(raw)).convert("RGB")))
    return "\n".join(pieces).strip(), hashlib.sha256(raw).hexdigest()


def parse_money(value: str) -> Decimal | None:
    cleaned = value.replace(",", "").strip()
    try:
        return Decimal(cleaned).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return None


def find_amount(text: str, labels: list[str]) -> Decimal | None:
    # Match label and amount on the same line; avoid guessing from arbitrary numbers.
    money = r"(?:₹|Rs\.?|INR|USD|\$|GBP|£|EUR|€)?\s*(-?\d[\d,]*(?:\.\d{1,2})?)"
    for label in labels:
        match = re.search(rf"(?im)^\s*(?:{label})\s*[:\-]?\s*{money}\s*$", text)
        if match:
            return parse_money(match.group(1))
    return None


def find_labeled_value(text: str, labels: list[str]) -> str:
    for label in labels:
        match = re.search(rf"(?im)^\s*(?:{label})\s*[:#\-]?\s*([^\n]+?)\s*$", text)
        if match:
            return match.group(1).strip(" :#-")[:120]
    return ""


def parse_invoice_date(value: str) -> date | None:
    formats = (
        "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d/%m/%y",
        "%d-%m-%y", "%Y-%m-%d", "%b %d, %Y", "%B %d, %Y",
        "%d %b %Y", "%d %B %Y",
    )
    for fmt in formats:
        try:
            return datetime.strptime(value.strip(), fmt).date()
        except ValueError:
            continue
    return None


def extract_line_items(lines: list[str]) -> list[dict]:
    """Conservative parser for common rows: qty description unit-price line-total."""
    items = []
    row_pattern = re.compile(
        r"^\s*(\d+(?:\.\d+)?)\s+(.{2,90}?)\s+"
        r"([0-9][0-9,]*\.\d{2})\s+([0-9][0-9,]*\.\d{2})\s*$"
    )
    for line in lines:
        match = row_pattern.match(line)
        if not match:
            continue
        qty = Decimal(match.group(1))
        unit = parse_money(match.group(3))
        line_total = parse_money(match.group(4))
        if unit is None or line_total is None:
            continue
        items.append({
            "Description": match.group(2).strip(),
            "Quantity": float(qty),
            "Unit price": float(unit),
            "Line total": float(line_total),
        })
    return items


def extract_fields(text: str) -> dict:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    vendor = find_labeled_value(text, [r"vendor(?:\s+name)?", r"supplier(?:\s+name)?"])
    if not vendor and lines:
        # First line is only a candidate, never treated as verified vendor identity.
        vendor = lines[0][:120]

    invoice_number = find_labeled_value(
        text, [r"invoice\s*(?:no\.?|number|#)", r"invoice\s*id"]
    )
    invoice_date = find_labeled_value(text, [r"invoice\s+date", r"date"])
    due_date = find_labeled_value(text, [r"due\s+date", r"payment\s+due"])

    date_pattern = re.compile(
        r"\b(?:\d{1,2}[./-]\d{1,2}[./-]\d{2,4}|\d{4}-\d{2}-\d{2}|"
        r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2},?\s+\d{4})\b",
        re.I,
    )
    for key in ("invoice_date", "due_date"):
        value = invoice_date if key == "invoice_date" else due_date
        date_match = date_pattern.search(value)
        if date_match:
            if key == "invoice_date":
                invoice_date = date_match.group(0)
            else:
                due_date = date_match.group(0)

    subtotal = find_amount(text, [r"sub\s*total", r"subtotal", r"net\s+amount"])
    tax = find_amount(text, [r"tax", r"vat", r"gst", r"sales\s+tax"])
    total = find_amount(text, [r"grand\s+total", r"amount\s+due", r"total\s+due", r"invoice\s+total", r"total"])

    return {
        "vendor": vendor,
        "invoice_number": invoice_number,
        "invoice_date": invoice_date,
        "due_date": due_date,
        "currency": "Not identified",
        "subtotal": subtotal,
        "tax": tax,
        "total": total,
        "items": extract_line_items(lines),
    }


# ---------------------------- Validation ----------------------------------


def money(value) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return None


def validate_invoice(data: dict, items: list[dict], duplicate_file: bool, duplicate_number: bool) -> tuple[list[str], list[str]]:
    blockers: list[str] = []
    review_flags: list[str] = []

    required = {
        "Vendor": data.get("vendor"),
        "Invoice number": data.get("invoice_number"),
        "Invoice date": data.get("invoice_date"),
        "Invoice total": data.get("total"),
    }
    for label, value in required.items():
        if value is None or str(value).strip() == "":
            review_flags.append(f"{label} is missing or was not confidently extracted.")

    total = money(data.get("total"))
    subtotal = money(data.get("subtotal"))
    tax = money(data.get("tax"))

    if total is not None and total <= 0:
        blockers.append("Invoice total is zero or negative. Hold this invoice.")

    if subtotal is not None and tax is not None and total is not None:
        calculated = (subtotal + tax).quantize(Decimal("0.01"))
        if abs(calculated - total) > Decimal("0.02"):
            blockers.append(f"Subtotal + tax ({calculated}) does not equal total ({total}).")

    if items:
        item_sum = sum((money(row.get("Line total")) or Decimal("0.00") for row in items), Decimal("0.00"))
        if subtotal is not None and abs(item_sum - subtotal) > Decimal("0.02"):
            blockers.append(f"Line items sum to {item_sum}, but stated subtotal is {subtotal}.")
        for idx, row in enumerate(items, start=1):
            qty = money(row.get("Quantity"))
            unit = money(row.get("Unit price"))
            line_total = money(row.get("Line total"))
            if qty is not None and unit is not None and line_total is not None:
                if abs(qty * unit - line_total) > Decimal("0.02"):
                    blockers.append(f"Line item {idx}: quantity × unit price does not match line total.")
    else:
        review_flags.append("No line items were confidently extracted. Compare them with the source invoice.")

    invoice_date = str(data.get("invoice_date") or "").strip()
    if invoice_date:
        parsed = parse_invoice_date(invoice_date)
        if parsed is None:
            review_flags.append("Invoice date format is not recognized; verify the date manually.")
        elif parsed > date.today():
            blockers.append("Invoice date is in the future. Hold for investigation.")

    due_date = str(data.get("due_date") or "").strip()
    if due_date and parse_invoice_date(due_date) is None:
        review_flags.append("Due date format is not recognized; verify it manually.")

    if duplicate_file:
        blockers.append("This exact document has already been recorded in the review history.")
    elif duplicate_number:
        blockers.append("This vendor and invoice number already exist in the review history.")

    # A supplier master, PO match, budget check and bank-detail verification are unavailable in this prototype.
    review_flags.extend([
        "Supplier identity has not been checked against an approved vendor master.",
        "Purchase order, goods receipt and budget availability have not been checked.",
    ])
    return blockers, review_flags


# ---------------------------- Audit ---------------------------------------


def lookup_duplicates(file_hash: str, vendor: str, invoice_number: str) -> tuple[bool, bool]:
    with db_connect() as con:
        same_file = con.execute(
            "SELECT 1 FROM invoice_reviews WHERE file_sha256 = ? LIMIT 1", (file_hash,)
        ).fetchone() is not None
        same_invoice = False
        if vendor and invoice_number:
            same_invoice = con.execute(
                "SELECT 1 FROM invoice_reviews WHERE lower(trim(vendor)) = lower(trim(?)) "
                "AND lower(trim(invoice_number)) = lower(trim(?)) LIMIT 1",
                (vendor, invoice_number),
            ).fetchone() is not None
    return same_file, same_invoice


def save_review(file_hash: str, filename: str, data: dict, status: str, blockers: list[str], flags: list[str], confirmed: bool) -> int:
    with db_connect() as con:
        cursor = con.execute("""
            INSERT INTO invoice_reviews
            (file_sha256, filename, vendor, invoice_number, invoice_date, due_date, currency,
             subtotal, tax, total, status, issues_json, clerk_confirmed, reviewed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            file_hash, filename, data.get("vendor"), data.get("invoice_number"),
            data.get("invoice_date"), data.get("due_date"), data.get("currency"),
            str(data.get("subtotal") or ""), str(data.get("tax") or ""),
            str(data.get("total") or ""), status,
            json.dumps({"blockers": blockers, "review_flags": flags}),
            int(confirmed), datetime.now().isoformat(timespec="seconds"),
        ))
        return int(cursor.lastrowid)


def list_reviews(limit: int = 50) -> list[dict]:
    with db_connect() as con:
        rows = con.execute(
            "SELECT * FROM invoice_reviews ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(row) for row in rows]


def get_review(review_id: int) -> dict | None:
    with db_connect() as con:
        row = con.execute(
            "SELECT * FROM invoice_reviews WHERE id = ?", (review_id,)
        ).fetchone()
    return dict(row) if row else None


def status_for(blockers: list[str], flags: list[str]) -> str:
    if blockers:
        return "HOLD"
    if flags:
        return "HUMAN REVIEW REQUIRED"
    return "CLERK DECISION REQUIRED"


def to_json(value):
    """Make Decimals, dates and datetimes JSON-friendly."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")
