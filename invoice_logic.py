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

# Batch-processing limits (configurable safeguards).
MAX_BATCH_FILES = 20
MAX_BATCH_TOTAL_MB = 100

# Duplicate classification labels.
DUPLICATE_UNIQUE = "UNIQUE"
DUPLICATE_EXACT = "EXACT DUPLICATE"
DUPLICATE_BUSINESS = "BUSINESS DUPLICATE"
DUPLICATE_POSSIBLE = "POSSIBLE DUPLICATE"

# ---------------------------- Storage -------------------------------------


def db_connect():
    con = sqlite3.connect(DB_PATH, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    return con


def _column_exists(con: sqlite3.Connection, table: str, column: str) -> bool:
    return any(row[1] == column for row in con.execute(f"PRAGMA table_info({table})"))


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
        # Safe schema upgrade for bulk/batch processing. Existing databases are
        # altered in place; no data is deleted or recreated.
        for column, definition in (
            ("batch_id", "TEXT"),
            ("uploaded_at", "TEXT"),
            ("duplicate_type", "TEXT DEFAULT 'UNIQUE'"),
            ("duplicate_reference", "TEXT DEFAULT ''"),
            ("processing_error", "TEXT DEFAULT ''"),
        ):
            if not _column_exists(con, "invoice_reviews", column):
                con.execute(f"ALTER TABLE invoice_reviews ADD COLUMN {column} {definition}")
        con.execute("CREATE INDEX IF NOT EXISTS idx_invoice_key ON invoice_reviews(vendor, invoice_number)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_file_hash ON invoice_reviews(file_sha256)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_batch_id ON invoice_reviews(batch_id)")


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


def extract_invoice(filename: str, raw: bytes) -> dict:
    """Extract text, invoice fields, line items and SHA-256 hash from one file.

    Reused by both the single-upload and batch-processing flows. Raises
    ValueError for empty, invalid, oversized or unreadable files. Does NOT touch
    the database, so the caller controls when (and whether) a record is saved.
    """
    filename = (filename or "").strip()
    if not filename:
        raise ValueError("No file was supplied.")

    suffix = Path(filename).suffix.lower().lstrip(".")
    if suffix not in ALLOWED_EXTENSIONS:
        raise ValueError(
            "Unsupported file type. Allowed: " + ", ".join(sorted(ALLOWED_EXTENSIONS))
        )

    if not raw:
        raise ValueError("The uploaded file is empty.")
    if len(raw) > MAX_FILE_MB * 1024 * 1024:
        raise ValueError(f"File exceeds the {MAX_FILE_MB} MB limit.")

    try:
        text, file_hash = extract_text(filename, raw)
    except Exception as exc:
        raise ValueError(f"Could not read this file: {exc}") from exc

    if not text:
        raise ValueError("No readable text was found. Try a clearer scan or a searchable PDF.")

    fields = extract_fields(text)
    return {
        "filename": filename,
        "sha256": file_hash,
        "text": text,
        "fields": {
            "vendor": fields["vendor"],
            "invoice_number": fields["invoice_number"],
            "invoice_date": fields["invoice_date"],
            "due_date": fields["due_date"],
            "currency": fields["currency"],
            "subtotal": fields["subtotal"] or None,
            "tax": fields["tax"] or None,
            "total": fields["total"] or None,
        },
        "line_items": fields["items"],
    }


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


# ---------------------------- Duplicate detection ---------------------------


def normalize_value(value) -> str:
    """Normalize a value for duplicate comparison.

    Collapses whitespace, trims, and lower-cases. Missing/empty values become
    an empty string so they are never mistaken for a real match.
    """
    if value is None:
        return ""
    return " ".join(str(value).split()).strip().lower()


def _money_decimal(value):
    try:
        return money(value)
    except Exception:
        return None


def find_historical_duplicate(file_hash: str, vendor: str, invoice_number: str):
    """Return (record, match_type) for a previously saved invoice, or None.

    match_type is "file" for an identical PDF (SHA-256) or "business" for the
    same normalized vendor name and invoice number. Missing vendor or invoice
    number is never treated as a valid business match.
    """
    with db_connect() as con:
        row = con.execute(
            "SELECT * FROM invoice_reviews WHERE file_sha256 = ? LIMIT 1", (file_hash,)
        ).fetchone()
        if row is not None:
            return dict(row), "file"

        norm_vendor = normalize_value(vendor)
        norm_number = normalize_value(invoice_number)
        if not norm_vendor or not norm_number:
            return None

        rows = con.execute(
            "SELECT * FROM invoice_reviews WHERE vendor IS NOT NULL AND invoice_number IS NOT NULL"
        ).fetchall()
        for row in rows:
            if (
                normalize_value(row["vendor"]) == norm_vendor
                and normalize_value(row["invoice_number"]) == norm_number
            ):
                return dict(row), "business"
    return None


def detect_batch_duplicates(processed: list[dict], historical: list[dict]) -> list[dict]:
    """Classify every successfully processed invoice in a batch.

    `processed` is the list of per-file result dicts (failed entries carry an
    "error" key and are skipped for duplicate purposes). `historical` is the
    list of previously saved review records.

    Returns a parallel list of classification dicts:
        {"type", "reference", "reason", "duplicate_of"}

    Relationships are reported once only: within a group of duplicates the
    first-seen file is treated as the original and later files reference it.
    """
    precedence = {
        DUPLICATE_UNIQUE: 0,
        DUPLICATE_POSSIBLE: 1,
        DUPLICATE_BUSINESS: 2,
        DUPLICATE_EXACT: 3,
    }

    classifications = [
        {
            "type": DUPLICATE_UNIQUE,
            "reference": "",
            "reason": "No duplicate detected.",
            "duplicate_of": None,
        }
        for _ in processed
    ]

    def _better(current: str, candidate: str) -> bool:
        return precedence[candidate] > precedence[current]

    def _duplicate_of(rec: dict, record_id: int | None, original_index: int | None = None) -> dict | None:
        return {
            "filename": rec.get("filename"),
            "vendor": rec.get("fields", {}).get("vendor"),
            "invoice_number": rec.get("fields", {}).get("invoice_number"),
            "invoice_date": rec.get("fields", {}).get("invoice_date"),
            "total": rec.get("fields", {}).get("total"),
            "record_id": record_id,
            "original_index": original_index,
        }

    def mark(index: int, dtype: str, reason: str, reference: str, duplicate_of: dict | None) -> None:
        if _better(classifications[index]["type"], dtype):
            classifications[index] = {
                "type": dtype,
                "reference": reference,
                "reason": reason,
                "duplicate_of": duplicate_of,
            }

    # Only successfully extracted invoices participate in duplicate detection.
    valid_indices = [i for i, rec in enumerate(processed) if not rec.get("error")]

    # --- A. Exact file duplicates within the batch (SHA-256) -----------------
    hash_groups: dict[str, list[int]] = {}
    for i in valid_indices:
        hash_groups.setdefault(processed[i]["sha256"], []).append(i)
    for indices in hash_groups.values():
        if len(indices) > 1:
            original = indices[0]
            for dup in indices[1:]:
                rec = processed[dup]
                orig = processed[original]
                mark(
                    dup,
                    DUPLICATE_EXACT,
                    "Identical PDF content (SHA-256 hashes match) with "
                    f"'{orig['filename']}'.",
                    orig["filename"],
                    _duplicate_of(orig, None, original_index=original),
                )

    # --- B. Business-level duplicates within the batch -----------------------
    business_groups: dict[tuple[str, str], list[int]] = {}
    for i in valid_indices:
        fields = processed[i]["fields"]
        vendor = normalize_value(fields.get("vendor"))
        number = normalize_value(fields.get("invoice_number"))
        if vendor and number:
            business_groups.setdefault((vendor, number), []).append(i)
    for indices in business_groups.values():
        if len(indices) > 1:
            original = indices[0]
            for dup in indices[1:]:
                rec = processed[dup]
                orig = processed[original]
                mark(
                    dup,
                    DUPLICATE_BUSINESS,
                    "Same normalized vendor name and invoice number as "
                    f"'{orig['filename']}'.",
                    orig["filename"],
                    _duplicate_of(orig, None, original_index=original),
                )

    # --- C/D. Duplicates against previously saved historical records ---------
    for i in valid_indices:
        rec = processed[i]
        match = find_historical_duplicate(
            rec["sha256"], rec["fields"].get("vendor"), rec["fields"].get("invoice_number")
        )
        if match is None:
            continue
        record, match_type = match
        if match_type == "file":
            mark(
                i,
                DUPLICATE_EXACT,
                "Identical PDF content (SHA-256 hash matches a previously "
                f"recorded file '{record['filename']}').",
                record["filename"],
                _duplicate_of(rec, record["id"]),
            )
        else:
            mark(
                i,
                DUPLICATE_BUSINESS,
                "Same normalized vendor name and invoice number as a previously "
                f"recorded invoice '{record['filename']}'.",
                record["filename"],
                _duplicate_of(rec, record["id"]),
            )

    # --- Possible duplicates (conservative, manual verification) -------------
    # Same normalized vendor and same non-zero total, but the invoice numbers
    # differ or one is missing. Amounts/vendor names alone are never enough for
    # an automatic business-duplicate classification, so this is flagged as
    # POSSIBLE DUPLICATE and requires human review.
    for x in range(len(valid_indices)):
        ix = valid_indices[x]
        rx = processed[ix]
        if rx.get("error"):
            continue
        fx = rx["fields"]
        vx = normalize_value(fx.get("vendor"))
        tx = _money_decimal(fx.get("total"))
        nx = normalize_value(fx.get("invoice_number"))
        if not vx or tx is None or tx <= 0:
            continue
        for y in range(x + 1, len(valid_indices)):
            iy = valid_indices[y]
            ry = processed[iy]
            if ry.get("error"):
                continue
            fy = ry["fields"]
            vy = normalize_value(fy.get("vendor"))
            ty = _money_decimal(fy.get("total"))
            ny = normalize_value(fy.get("invoice_number"))
            if not vy or ty is None or ty <= 0:
                continue
            if vx != vy or tx != ty:
                continue
            # Numbers must actually differ (or one missing) to flag as possible.
            if nx and ny and nx == ny:
                continue
            mark(
                iy,
                DUPLICATE_POSSIBLE,
                f"Same vendor and total amount as '{rx['filename']}', but the "
                "invoice numbers differ or one is missing. Verify manually.",
                rx["filename"],
                _duplicate_of(rx, None, original_index=ix),
            )

    return classifications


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
