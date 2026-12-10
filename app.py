from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path
from datetime import datetime, timezone

from flask import Flask, jsonify, redirect, render_template, request, url_for
from werkzeug.exceptions import RequestEntityTooLarge

import invoice_logic as inv

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = inv.MAX_BATCH_TOTAL_MB * 1024 * 1024

inv.init_db()


# ---------------------------- Batch job storage -----------------------------
# In-memory store for batch-processing progress and results. Each job is keyed
# by a batch id and updated by a background thread so the UI can poll progress.
_batch_jobs: dict[str, dict] = {}
_batch_lock = threading.Lock()


def _new_batch_job(batch_id: str, total_files: int) -> dict:
    job = {
        "batch_id": batch_id,
        "total_files": total_files,
        "processed_files": 0,
        "successful_files": 0,
        "failed_files": 0,
        "status": "processing",  # processing | done | failed
        "results": [],
        "classifications": [],
        "summary": {},
        "error": None,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    with _batch_lock:
        _batch_jobs[batch_id] = job
    return job


def _get_batch_job(batch_id: str) -> dict | None:
    with _batch_lock:
        return _batch_jobs.get(batch_id)


def _update_batch_job(batch_id: str, **changes) -> None:
    with _batch_lock:
        job = _batch_jobs.get(batch_id)
        if job is not None:
            job.update(changes)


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
    """Extract, deduplicate and validate one uploaded invoice (single-upload flow).

    Reuses invoice_logic.extract_invoice for extraction so the single and batch
    flows share the same extraction logic.
    """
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
        extracted = inv.extract_invoice(filename, raw)
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"Could not read this file: {exc}") from exc

    fields = extracted["fields"]
    duplicate_file, duplicate_number = inv.lookup_duplicates(
        extracted["sha256"], fields["vendor"], fields["invoice_number"]
    )
    blockers, flags = inv.validate_invoice(
        fields, extracted["line_items"], duplicate_file, duplicate_number
    )

    return {
        "filename": filename,
        "sha256": extracted["sha256"],
        "text": extracted["text"],
        "fields": fields,
        "line_items": extracted["line_items"],
        "duplicates": {
            "same_file": duplicate_file,
            "same_vendor_and_number": duplicate_number,
        },
        "blockers": blockers,
        "flags": flags,
        "status": inv.status_for(blockers, flags),
    }


def process_file_bytes(filename: str, raw: bytes) -> dict:
    """Process one invoice given its name and raw bytes.

    Returns a dict with an ``error`` key when processing fails; otherwise the
    file was successfully extracted and validated. Duplicate classification is
    added later by ``detect_batch_duplicates`` so all batch files are compared
    against each other and against historical records at once.
    """
    filename = (filename or "").strip()
    result: dict = {
        "filename": filename or "(unnamed file)",
        "error": None,
        "fields": {},
        "line_items": [],
        "blockers": [],
        "flags": [],
        "status": None,
    }

    if not filename:
        result["error"] = "No file was supplied."
        return result
    if not allowed_file(filename):
        result["error"] = (
            "Unsupported file type. Allowed: " + ", ".join(sorted(inv.ALLOWED_EXTENSIONS))
        )
        return result

    if not raw:
        result["error"] = "The uploaded file is empty."
        return result
    if len(raw) > inv.MAX_FILE_MB * 1024 * 1024:
        result["error"] = f"File exceeds the {inv.MAX_FILE_MB} MB limit."
        return result

    try:
        extracted = inv.extract_invoice(filename, raw)
    except ValueError as exc:
        result["error"] = str(exc)
        return result
    except Exception as exc:
        # Never expose internal exception details to the user.
        result["error"] = "Could not read this file."
        app.logger.exception("Extraction failed for %s", filename)
        return result

    fields = extracted["fields"]
    blockers, flags = inv.validate_invoice(fields, extracted["line_items"], False, False)

    result.update({
        "sha256": extracted["sha256"],
        "text": extracted["text"],
        "fields": fields,
        "line_items": extracted["line_items"],
        "blockers": blockers,
        "flags": flags,
        "status": inv.status_for(blockers, flags),
    })
    return result


def process_single(file_storage) -> dict:
    """Process one uploaded file for the batch flow (wrapper over bytes)."""
    filename = (getattr(file_storage, "filename", None) or "").strip()
    raw = file_storage.read() if file_storage else b""
    return process_file_bytes(filename, raw)


def save_batch_review(batch_id: str, result: dict) -> int | None:
    """Persist a processed batch invoice to SQLite. Returns the review id."""
    fields = result["fields"]
    classification = result.get("duplicate", {})
    duplicate_of = classification.get("duplicate_of") or {}
    try:
        review_id = inv.save_review(
            result["sha256"],
            result["filename"],
            fields,
            result["status"],
            result.get("blockers", []),
            result.get("flags", []),
            False,
        )
        # Attach batch metadata to the newly created record.
        with inv.db_connect() as con:
            con.execute(
                """
                UPDATE invoice_reviews
                SET batch_id = ?, uploaded_at = ?, duplicate_type = ?,
                    duplicate_reference = ?, processing_error = ?
                WHERE id = ?
                """,
                (
                    batch_id,
                    datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    classification.get("type", inv.DUPLICATE_UNIQUE),
                    classification.get("reference", ""),
                    result.get("error") or "",
                    review_id,
                ),
            )
        return review_id
    except Exception:
        app.logger.exception("Failed to save batch review for %s", result["filename"])
        return None


def process_batch(batch_id: str, items: list[tuple[str, bytes]]) -> None:
    """Background worker: extract, validate and deduplicate every uploaded file.

    One failing invoice never stops the remaining files from being processed.
    Results are written into the in-memory batch job so the UI can poll progress.
    """
    job = _get_batch_job(batch_id)
    if job is None:
        return

    total = len(items)
    processed: list[dict] = []

    for idx, (filename, raw) in enumerate(items, start=1):
        result = process_file_bytes(filename, raw)
        result["index"] = idx - 1
        processed.append(result)

        with _batch_lock:
            job["processed_files"] = idx
            job["successful_files"] = sum(1 for r in processed if not r.get("error"))
            job["failed_files"] = sum(1 for r in processed if r.get("error"))

    # Duplicate detection across the batch and against historical records.
    historical = inv.list_reviews(limit=1000)
    classifications = inv.detect_batch_duplicates(processed, historical)

    # Attach classifications and persist each successfully processed invoice.
    for i, result in enumerate(processed):
        if result.get("error"):
            continue
        result["duplicate"] = classifications[i]
        review_id = save_batch_review(batch_id, result)
        if review_id is not None:
            result["review_id"] = review_id

    summary = _batch_summary(processed, classifications)

    with _batch_lock:
        job["results"] = processed
        job["classifications"] = classifications
        job["summary"] = summary
        job["status"] = "done"


def _batch_summary(processed: list[dict], classifications: list[dict]) -> dict:
    total = len(processed)
    successful = sum(1 for r in processed if not r.get("error"))
    failed = total - successful
    unique = sum(1 for c in classifications if c.get("type") == inv.DUPLICATE_UNIQUE)
    exact = sum(1 for c in classifications if c.get("type") == inv.DUPLICATE_EXACT)
    business = sum(1 for c in classifications if c.get("type") == inv.DUPLICATE_BUSINESS)
    possible = sum(1 for c in classifications if c.get("type") == inv.DUPLICATE_POSSIBLE)
    review_required = sum(
        1 for r in processed
        if not r.get("error") and r.get("status") in ("HOLD", "HUMAN REVIEW REQUIRED")
    )
    return {
        "total": total,
        "successful": successful,
        "failed": failed,
        "unique": unique,
        "exact_duplicates": exact,
        "business_duplicates": business,
        "possible_duplicates": possible,
        "review_required": review_required,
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
    return render_template("index.html", reviews=inv.list_reviews(limit=5),
                           max_mb=inv.MAX_FILE_MB,
                           max_batch_files=inv.MAX_BATCH_FILES)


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


# ---------------------------- Batch upload routes --------------------------


@app.post("/batch-upload")
def batch_upload():
    """Accept multiple PDF files, start background processing, show progress."""
    files = request.files.getlist("invoice")
    if not files or all(not (f.filename or "").strip() for f in files):
        return render_template("index.html", reviews=inv.list_reviews(limit=5),
                               max_mb=inv.MAX_FILE_MB,
                               error="Choose at least one invoice file first."), 400

    # Enforce batch limits before creating the job.
    valid_files = [f for f in files if (f.filename or "").strip()]
    if len(valid_files) > inv.MAX_BATCH_FILES:
        return render_template("index.html", reviews=inv.list_reviews(limit=5),
                               max_mb=inv.MAX_FILE_MB,
                               error=f"Maximum {inv.MAX_BATCH_FILES} files per batch."), 400

    # Read file bytes during the request so the background worker can process
    # them after the request (and the file streams) have closed.
    items = [((f.filename or "").strip(), f.read()) for f in valid_files]

    batch_id = uuid.uuid4().hex
    _new_batch_job(batch_id, len(items))

    thread = threading.Thread(
        target=process_batch, args=(batch_id, items), daemon=True
    )
    thread.start()

    return redirect(url_for("batch_results", batch_id=batch_id))


@app.get("/batch/<batch_id>")
def batch_results(batch_id: str):
    job = _get_batch_job(batch_id)
    if job is None:
        return render_template("index.html", reviews=inv.list_reviews(limit=5),
                               max_mb=inv.MAX_FILE_MB,
                               error="Batch not found."), 404

    filter_ = request.args.get("filter", "all")
    results = job.get("results", []) or []
    if filter_ != "all":
        filtered = []
        for result in results:
            classification = result.get("duplicate", {}) or {}
            ctype = classification.get("type")
            if filter_ == "unique" and not result.get("error") and ctype == inv.DUPLICATE_UNIQUE:
                filtered.append(result)
            elif filter_ == "exact" and not result.get("error") and ctype == inv.DUPLICATE_EXACT:
                filtered.append(result)
            elif filter_ == "business" and not result.get("error") and ctype == inv.DUPLICATE_BUSINESS:
                filtered.append(result)
            elif filter_ == "possible" and not result.get("error") and ctype == inv.DUPLICATE_POSSIBLE:
                filtered.append(result)
            elif filter_ == "failed" and result.get("error"):
                filtered.append(result)
            elif filter_ == "hold" and not result.get("error") and result.get("status") == "HOLD":
                filtered.append(result)
            elif filter_ == "human" and not result.get("error") and result.get("status") == "HUMAN REVIEW REQUIRED":
                filtered.append(result)
        results = filtered

    job = dict(job)
    job["results"] = results
    job["active_filter"] = filter_
    return render_template("batch_results.html", job=job)


@app.get("/batch/<batch_id>/review/<int:review_id>")
def batch_review(batch_id: str, review_id: int):
    """Open an individual invoice result from a batch."""
    job = _get_batch_job(batch_id)
    if job is None:
        return render_template("index.html", reviews=inv.list_reviews(limit=5),
                               max_mb=inv.MAX_FILE_MB, error="Batch not found."), 404

    result = next((r for r in job.get("results", []) if r.get("review_id") == review_id), None)
    if result is None:
        return render_template("index.html", reviews=inv.list_reviews(limit=5),
                               max_mb=inv.MAX_FILE_MB, error="Invoice not found in batch."), 404

    return render_template("result.html", result=result, batch_id=batch_id)


@app.get("/batch/<batch_id>/compare/<int:index_a>/<int:index_b>")
def batch_compare(batch_id: str, index_a: int, index_b: int):
    """Side-by-side duplicate comparison for two invoices in a batch."""
    job = _get_batch_job(batch_id)
    if job is None:
        return render_template("index.html", reviews=inv.list_reviews(limit=5),
                               max_mb=inv.MAX_FILE_MB, error="Batch not found."), 404

    results = job.get("results", [])
    if index_a < 0 or index_a >= len(results) or index_b < 0 or index_b >= len(results):
        return render_template("index.html", reviews=inv.list_reviews(limit=5),
                               max_mb=inv.MAX_FILE_MB, error="Invoice not found in batch."), 404

    original = results[index_a]
    duplicate = results[index_b]

    if original.get("error") or duplicate.get("error"):
        return render_template("index.html", reviews=inv.list_reviews(limit=5),
                               max_mb=inv.MAX_FILE_MB, error="Cannot compare invoices that failed processing."), 400

    fields = ["vendor", "invoice_number", "invoice_date", "due_date", "currency", "subtotal", "tax", "total"]
    comparison = []
    for field in fields:
        comparison.append({
            "field": field.replace("_", " ").title(),
            "original": original["fields"].get(field),
            "duplicate": duplicate["fields"].get(field),
        })

    classification = duplicate.get("duplicate", {})
    return render_template("duplicate_compare.html", job=job, original=original,
                           duplicate=duplicate, comparison=comparison, classification=classification)


@app.get("/api/batch/<batch_id>/progress")
def batch_progress(batch_id: str):
    job = _get_batch_job(batch_id)
    if job is None:
        return jsonify({"error": "Batch not found."}), 404
    with _batch_lock:
        return jsonify({
            "batch_id": job["batch_id"],
            "status": job["status"],
            "total_files": job["total_files"],
            "processed_files": job["processed_files"],
            "successful_files": job["successful_files"],
            "failed_files": job["failed_files"],
        })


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


@app.post("/api/batch-extract")
def api_batch_extract():
    """Bulk extraction endpoint. Accepts multiple PDF files via multipart/form-data."""
    files = request.files.getlist("file")
    if not files or all(not (f.filename or "").strip() for f in files):
        return jsonify({"error": "Attach one or more invoices in the 'file' field."}), 400

    valid_files = [f for f in files if (f.filename or "").strip()]
    if len(valid_files) > inv.MAX_BATCH_FILES:
        return jsonify({"error": f"Maximum {inv.MAX_BATCH_FILES} files per batch."}), 400

    batch_id = uuid.uuid4().hex
    _new_batch_job(batch_id, len(valid_files))
    # Read file bytes now so the synchronous processing can use them.
    items = [((f.filename or "").strip(), f.read()) for f in valid_files]
    # Process synchronously for the API so the response contains full results.
    process_batch(batch_id, items)

    job = _get_batch_job(batch_id)
    summaries = []
    for result in job.get("results", []):
        classification = result.get("duplicate", {})
        summaries.append({
            "filename": result.get("filename"),
            "sha256": result.get("sha256"),
            "review_id": result.get("review_id"),
            "error": result.get("error"),
            "status": result.get("status"),
            "fields": result.get("fields"),
            "items": result.get("line_items"),
            "blockers": result.get("blockers", []),
            "review_flags": result.get("flags", []),
            "duplicate_type": classification.get("type"),
            "duplicate_reference": classification.get("reference"),
            "duplicate_reason": classification.get("reason"),
            "duplicate_of": classification.get("duplicate_of"),
        })

    return jsonify({
        "batch_id": batch_id,
        "total_files": job.get("summary", {}).get("total", 0),
        "successful_files": job.get("summary", {}).get("successful", 0),
        "failed_files": job.get("summary", {}).get("failed", 0),
        "invoices": summaries,
        "summary": job.get("summary", {}),
    }), 200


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
