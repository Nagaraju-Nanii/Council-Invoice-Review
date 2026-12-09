from __future__ import annotations

import json
from pathlib import Path

from flask import Flask, jsonify, redirect, render_template, request, url_for
from werkzeug.exceptions import RequestEntityTooLarge

import invoice_logic as inv

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = inv.MAX_FILE_MB * 1024 * 1024

inv.init_db()


@app.template_filter("issues")
def issues_filter(value: str) -> dict:
    try:
        parsed = json.loads(value or "{}")
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


# ---------------------------- Helpers -------------------------------------


def allowed_file(filename: str) -> bool:
    suffix = Path(filename).suffix.lower().lstrip(".")
    return suffix in inv.ALLOWED_EXTENSIONS


def form_number(value: str):
    value = (value or "").strip()
    if value == "":
        return None
    parsed = inv.money(value)
    if parsed is None or parsed == 0:
        return None
    return parsed


def analyse(file_storage) -> dict:
    """Extract, deduplicate and validate one uploaded invoice."""
    filename = (file_storage.filename or "").strip()
    if not filename:
        raise ValueError("No file was supplied.")
    if not allowed_file(filename):
        raise ValueError(
            "Unsupported file type. Allowed: " + ", ".join(sorted(inv.ALLOWED_EXTENSIONS))
        )

    raw = file_storage.read()
    if not raw:
        raise ValueError("The uploaded file is empty.")
    if len(raw) > inv.MAX_FILE_MB * 1024 * 1024:
        raise ValueError(f"File exceeds the {inv.MAX_FILE_MB} MB limit.")

    try:
        text, file_hash = inv.extract_text(filename, raw)
    except Exception as exc:
        raise ValueError(f"Could not read this file: {exc}") from exc

    if not text:
        raise ValueError("No readable text was found. Try a clearer scan or a searchable PDF.")

    fields = inv.extract_fields(text)
    data = {
        "vendor": fields["vendor"],
        "invoice_number": fields["invoice_number"],
        "invoice_date": fields["invoice_date"],
        "due_date": fields["due_date"],
        "currency": fields["currency"],
        "subtotal": fields["subtotal"] or None,
        "tax": fields["tax"] or None,
        "total": fields["total"] or None,
    }
    duplicate_file, duplicate_number = inv.lookup_duplicates(
        file_hash, data["vendor"], data["invoice_number"]
    )
    blockers, flags = inv.validate_invoice(data, fields["items"], duplicate_file, duplicate_number)

    return {
        "filename": filename,
        "sha256": file_hash,
        "text": text,
        "fields": data,
        "line_items": fields["items"],
        "duplicates": {
            "same_file": duplicate_file,
            "same_vendor_and_number": duplicate_number,
        },
        "blockers": blockers,
        "flags": flags,
        "status": inv.status_for(blockers, flags),
    }


def collect_items(form) -> list[dict]:
    descriptions = form.getlist("description")
    quantities = form.getlist("quantity")
    unit_prices = form.getlist("unit_price")
    line_totals = form.getlist("line_total")

    items: list[dict] = []
    for desc, qty, unit, line_total in zip(descriptions, quantities, unit_prices, line_totals):
        desc = (desc or "").strip()
        if not desc and not (qty or unit or line_total):
            continue
        items.append({
            "Description": desc,
            "Quantity": float(qty) if (qty or "").strip() else 0.0,
            "Unit price": float(unit) if (unit or "").strip() else 0.0,
            "Line total": float(line_total) if (line_total or "").strip() else 0.0,
        })
    return items


def json_review(record: dict) -> dict:
    issues = json.loads(record.get("issues_json") or "{}")
    return {
        "id": record["id"],
        "file_sha256": record["file_sha256"],
        "filename": record["filename"],
        "vendor": record["vendor"],
        "invoice_number": record["invoice_number"],
        "invoice_date": record["invoice_date"],
        "due_date": record["due_date"],
        "currency": record["currency"],
        "subtotal": record["subtotal"],
        "tax": record["tax"],
        "total": record["total"],
        "status": record["status"],
        "blockers": issues.get("blockers", []),
        "review_flags": issues.get("review_flags", []),
        "clerk_confirmed": bool(record["clerk_confirmed"]),
        "reviewed_at": record["reviewed_at"],
    }


# ---------------------------- HTML routes ---------------------------------


@app.get("/")
def index():
    return render_template("index.html", reviews=inv.list_reviews(limit=5), max_mb=inv.MAX_FILE_MB)


@app.post("/upload")
def upload():
    uploaded = request.files.get("invoice") or request.files.get("file")
    if uploaded is None or not uploaded.filename:
        return render_template("index.html", reviews=inv.list_reviews(limit=5),
                               max_mb=inv.MAX_FILE_MB, error="Choose an invoice file first."), 400

    try:
        result = analyse(uploaded)
    except ValueError as exc:
        return render_template("index.html", reviews=inv.list_reviews(limit=5),
                               max_mb=inv.MAX_FILE_MB, error=str(exc)), 400

    return render_template("result.html", result=result)


@app.post("/reviews")
def record_review():
    items = collect_items(request.form)
    data = {
        "vendor": request.form.get("vendor", "").strip(),
        "invoice_number": request.form.get("invoice_number", "").strip(),
        "invoice_date": request.form.get("invoice_date", "").strip(),
        "due_date": request.form.get("due_date", "").strip(),
        "currency": request.form.get("currency", "Not identified").strip(),
        "subtotal": form_number(request.form.get("subtotal")),
        "tax": form_number(request.form.get("tax")),
        "total": form_number(request.form.get("total")),
    }
    blockers, flags = inv.validate_invoice(data, items, False, False)
    status = inv.status_for(blockers, flags)
    confirmed = request.form.get("confirmed") == "on"

    review_id = inv.save_review(
        request.form.get("file_sha256", "").strip(),
        request.form.get("filename", "uploaded").strip() or "uploaded",
        data, status, blockers, flags, confirmed,
    )
    return redirect(url_for("history", recorded=review_id))


@app.get("/history")
def history():
    return render_template("history.html", reviews=inv.list_reviews(limit=50),
                           recorded=request.args.get("recorded", type=int))


@app.get("/health")
def health():
    return jsonify({"status": "ok"})


# ---------------------------- JSON API ------------------------------------


@app.post("/api/extract")
def api_extract():
    uploaded = request.files.get("file") or request.files.get("invoice")
    if uploaded is None or not uploaded.filename:
        return jsonify({"error": "Attach an invoice in the 'file' field."}), 400
    try:
        result = analyse(uploaded)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    return jsonify({
        "filename": result["filename"],
        "sha256": result["sha256"],
        "text": result["text"],
        "fields": result["fields"],
        "items": result["line_items"],
        "duplicates": result["duplicates"],
        "blockers": result["blockers"],
        "review_flags": result["flags"],
        "status": result["status"],
    })


@app.post("/api/reviews")
def api_create_review():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Send a JSON object."}), 415

    items = payload.get("items") or []
    if not isinstance(items, list):
        return jsonify({"error": "'items' must be a list."}), 400

    data = {
        "vendor": str(payload.get("vendor") or "").strip(),
        "invoice_number": str(payload.get("invoice_number") or "").strip(),
        "invoice_date": str(payload.get("invoice_date") or "").strip(),
        "due_date": str(payload.get("due_date") or "").strip(),
        "currency": str(payload.get("currency") or "Not identified").strip(),
        "subtotal": inv.money(payload.get("subtotal")),
        "tax": inv.money(payload.get("tax")),
        "total": inv.money(payload.get("total")),
    }
    blockers, flags = inv.validate_invoice(data, items, False, False)
    status = inv.status_for(blockers, flags)
    review_id = inv.save_review(
        str(payload.get("file_sha256") or "").strip(),
        str(payload.get("filename") or "api-review").strip(),
        data, status, blockers, flags, bool(payload.get("clerk_confirmed")),
    )
    record = inv.get_review(review_id)
    return jsonify(json_review(record)), 201


@app.get("/api/reviews")
def api_list_reviews():
    limit = min(max(request.args.get("limit", default=50, type=int), 1), 200)
    return jsonify({"reviews": [json_review(row) for row in inv.list_reviews(limit)], "count": len(inv.list_reviews(limit))})


@app.get("/api/reviews/<int:review_id>")
def api_get_review(review_id: int):
    record = inv.get_review(review_id)
    if record is None:
        return jsonify({"error": f"Review {review_id} not found."}), 404
    return jsonify(json_review(record))


# ---------------------------- Errors --------------------------------------


@app.errorhandler(RequestEntityTooLarge)
def too_large(_exc):
    message = f"File exceeds the {inv.MAX_FILE_MB} MB prototype limit."
    if request.path.startswith("/api/"):
        return jsonify({"error": message}), 413
    return render_template("index.html", reviews=inv.list_reviews(limit=5),
                           max_mb=inv.MAX_FILE_MB, error=message), 413


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
