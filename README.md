# Council Invoice Review — Flask version

Flask port of the Streamlit proof of concept. Same extraction, validation and local SQLite audit history, delivered as server-rendered pages plus a JSON API.

## Run locally

Requirements: Python 3.10+; Tesseract OCR on `PATH` for scanned PDFs and images.

```bash
python -m venv .venv
# Windows PowerShell: .venv\Scripts\Activate.ps1
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

Open http://127.0.0.1:5000.

## Pages

- `/` — upload form and recent reviews.
- `POST /upload` — analyse one invoice and show editable fields, line items, findings and source text.
- `POST /reviews` — record the clerk-confirmed review in SQLite.
- `/history` — last 50 records.

## JSON API

### `POST /api/extract`

Multipart upload with the file in `file` (or `invoice`).

```bash
curl -F "file=@invoice.pdf" http://127.0.0.1:5000/api/extract
```

Response:

```json
{
  "filename": "invoice.pdf",
  "sha256": "…",
  "text": "…",
  "fields": {
    "vendor": "…",
    "invoice_number": "…",
    "invoice_date": "…",
    "due_date": "…",
    "currency": "Not identified",
    "subtotal": "1000.00",
    "tax": "180.00",
    "total": "1180.00"
  },
  "items": [
    {"Description": "…", "Quantity": 1.0, "Unit price": 100.0, "Line total": 100.0}
  ],
  "duplicates": {"same_file": false, "same_vendor_and_number": false},
  "blockers": [],
  "review_flags": ["…"],
  "status": "HUMAN REVIEW REQUIRED"
}
```

`status` is one of `HOLD`, `HUMAN REVIEW REQUIRED`, `CLERK DECISION REQUIRED`.

### `POST /api/reviews`

```bash
curl -X POST http://127.0.0.1:5000/api/reviews \
  -H "Content-Type: application/json" \
  -d '{"vendor":"Acme","invoice_number":"INV-1","invoice_date":"05/12/2026","subtotal":1000,"tax":180,"total":1180,"currency":"INR","items":[],"clerk_confirmed":true}'
```

Returns `201` with the saved record.

### `GET /api/reviews?limit=50`

Returns `{"reviews": [...], "count": n}`.

### `GET /api/reviews/<id>`

Returns one record or `404`.

### `GET /health`

Returns `{"status": "ok"}`.

## Explicit limitations

This prototype uses deterministic text patterns and OCR; it does not use a trained AI model. It does not verify supplier identity against an approved vendor master, match a purchase order, confirm goods receipt, check budgets, validate tax compliance, inspect bank-account changes, or authorize payments. A result with no configured validation failures is **not** an approval or payment instruction.

The SQLite database (`invoice_reviews.sqlite3`) is local to the app directory. Do not upload real council invoices to a public demo. Production use requires approved hosting, authentication, role-based access, encrypted storage, a managed database, audit logging, retention controls, backups, monitoring, malware scanning, and security/privacy review.

## Notes

- Currency is always reported as `Not identified`; the clerk sets it manually.
- Dates are interpreted primarily as day/month/year; ambiguous dates must be confirmed.
- Duplicate checks use the file SHA-256 and case-insensitive vendor + invoice number already stored by this app.
