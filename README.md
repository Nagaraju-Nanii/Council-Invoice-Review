# Council Invoice Review: Nagaraju Kondala

A Flask-based prototype that helps a reviewer check supplier invoices faster and more consistently. It extracts invoice details, runs basic validation and duplicate checks, and flags anything that needs a person's attention. **It supports the reviewer; it never approves or authorises payment.**

## The problem, in my words

Invoice processing requires checking important details such as vendor information, invoice numbers, dates, subtotal, tax, and total amounts. Doing this by hand is slow, and it is easy to miss inconsistencies (for example, a total that does not match its subtotal and tax) or to pay the same invoice twice.

I built this project to organise that first-pass review. The application:

- extracts information from an uploaded invoice,
- performs basic validation checks on the amounts and dates,
- identifies potential duplicate submissions, and
- highlights records that need human attention.

The final decision always stays with a person. The tool is deliberately conservative: when it is unsure, it asks for review instead of guessing.

## Questions I asked (and the answers), and questions I'd still ask

### Questions I asked

**1. How can information be extracted from an invoice PDF?**
The application uses PyMuPDF to extract embedded text from PDFs. For scanned or image-based content, it falls back to OCR using Tesseract (with Pillow for image handling).

**2. How can the application identify important invoice fields?**
It uses text-processing logic and regular expressions to find fields such as vendor details, invoice number, dates, and monetary values.

**3. How can basic financial inconsistencies be detected?**
It compares the extracted subtotal, tax, and total amounts and flags arithmetic inconsistencies.

**4. How can possible duplicate invoices be identified?**
It uses file-level hashing (to catch the exact same file) together with extracted invoice information (to catch likely re-submissions).

**5. What should happen when the extracted information is incomplete or uncertain?**
The invoice is flagged for human review. It is never treated as automatically approved.

### Questions I'd still ask

- How should vendor details be verified against an authoritative supplier database?
- Should invoices be matched with purchase orders and goods-received records (three-way matching)?
- What review roles and permissions are required?
- What audit history must be retained for compliance, and for how long?
- How should the system handle different invoice layouts, languages, and poor-quality scans?
- What file types and file sizes should be accepted, and how should uploaded files be stored and retained?

## Assumptions I made

- Uploaded files are intended to be invoices.
- Invoices may contain selectable PDF text or scanned/image-based content.
- Automatically extracted information may be incomplete or incorrect.
- Financial checks can identify some inconsistencies, but they cannot establish that an invoice is legitimate.
- Duplicate detection depends on the available file and extracted invoice information.
- Uncertain cases should be reviewed by a person.
- This project is a prototype. It does not authorise payments or replace an organisation's approval process.

## What I built and how to run it

### What I built

A web-based invoice review prototype using:

| Technology | Purpose |
| --- | --- |
| Python | Application logic |
| Flask | Web application and routes |
| HTML and CSS | User interface |
| SQLite | Storing invoice review records |
| PyMuPDF | Extracting text from PDFs |
| Tesseract OCR | Recognising text in scanned documents |
| Pillow | Image processing |
| Regular expressions / text processing | Identifying invoice fields |

### Main workflow

1. Upload one or more invoice documents (PDF, PNG, JPG/JPEG, TIFF).
2. Extract available text and invoice information from every file.
3. Check relevant financial and date fields.
4. Check for potential duplicate submissions — within the batch and against previously saved records.
5. Display the review outcome for each file in a consolidated batch dashboard.
6. Store the review record so it can be viewed in the history page.

### Bulk Upload and Batch Processing

You can select and upload multiple invoice documents at once using drag-and-drop or the file picker.

Each invoice is processed independently, so one corrupted or unreadable file does not stop the others.

After processing, a consolidated batch dashboard displays:

- Summary of total uploaded, succeeded, failed, unique, exact duplicates, business duplicates, possible duplicates, and items requiring human review.
- Results table showing filename, vendor, invoice number, date, total, duplicate status, review status, and an option to open individual invoices.
- Filters for unique invoices, duplicates, failures, HOLD, and human review required.
- Search by filename, vendor, or invoice number.
- Duplicate comparison showing the original and duplicate side by side, including the reason for the match.

### Duplicate Detection

Duplicates are detected at two levels: within the current batch and against previously saved SQLite records.

| Classification | Meaning |
|---|---|
| EXACT DUPLICATE | Identical PDF content (SHA-256 file hashes match), even if filenames differ. |
| BUSINESS DUPLICATE | Same normalized vendor name and invoice number, even if PDF files differ. |
| POSSIBLE DUPLICATE | Same vendor and total amount, but invoice numbers differ or one is missing — requires manual verification. |
| UNIQUE | No duplicate detected. |

Vendor names and invoice numbers are normalized (whitespace collapsed, case-insensitive) before comparison.

Missing vendor names or invoice numbers are never treated as a valid match. Similar amounts or vendor names alone are never enough to classify an automatic duplicate.

Duplicate relationships are reported once only, and duplicate files are never automatically deleted or discarded.

### Review Outcomes

| Outcome | Meaning |
|---|---|
| HOLD | A duplicate, or a financial/date validation failure, was detected. |
| HUMAN REVIEW REQUIRED | Information is missing, uncertain, or needs verification. |
| No detected arithmetic issue | Arithmetic checks did not find a problem. This does not mean the invoice has been officially approved. |

### Database

Invoice records are stored in a local SQLite database (`invoice_reviews.sqlite3`).

The schema was extended in place with a safe migration (no data is deleted or recreated) to support batch processing:

- `batch_id` — associates invoices with a batch.
- `uploaded_at` — when the invoice was uploaded.
- `duplicate_type` — UNIQUE / EXACT DUPLICATE / BUSINESS DUPLICATE / POSSIBLE DUPLICATE.
- `duplicate_reference` — the duplicate it references (filename).
- `processing_error` — any error encountered while processing the file.

Existing review records are preserved. All queries use parameterized SQL.

### API

The existing single-invoice endpoint `POST /api/extract` is preserved.

A new bulk endpoint `POST /api/batch-extract` accepts multiple PDF files via `multipart/form-data` and returns a structured JSON response containing:

- Batch ID.
- Processing totals.
- Extracted invoice fields.
- Duplicate classifications.
- Duplicate references.
- Review statuses.

### Testing

Automated tests cover:

- Single invoice upload.
- Multiple unique invoices.
- Identical PDFs with different filenames.
- Business-level duplicates.
- Duplicates against historical records.
- Duplicates within a batch.
- Mixed batches.
- Corrupted PDFs alongside valid ones.
- Unsupported file types.
- Empty batches.
- Missing vendor/invoice numbers.
- Existing review and history functionality.

Run the test suite using:

```bash
python -m pytest
```
### How to run the project

#### Prerequisites

- Python 3.9 or later
- Git
- Tesseract OCR (installed separately, see step 6)

The commands below are for **Windows**.

**1. Clone the repository**

```bash
git clone https://github.com/Nagaraju-Nanii/Council-Invoice-Review.git
```

**2. Open the project folder**

```bash
cd Council-Invoice-Review
```

**3. Create a virtual environment**

```bash
python -m venv venv
```

**4. Activate the virtual environment**

```bash
venv\Scripts\activate
```

**5. Install the Python dependencies**

```bash
python -m pip install -r requirements.txt
```

**6. Install Tesseract OCR separately**

Install Tesseract OCR for Windows and make sure its executable is available through your system `PATH`. If the application requires an explicit executable path, configure it in the relevant project code.

You can confirm the installation with:

```bash
tesseract --version
```

**7. Run the Flask application**

```bash
python app.py
```

**8. Open the application in your browser**

```text
http://127.0.0.1:5000/
```

#### Troubleshooting

- **`tesseract` is not recognised:** Tesseract is not on your `PATH`. Add its install folder to `PATH`, or set the executable path in the project code, then restart the terminal.
- **`ModuleNotFoundError`:** The virtual environment is not active, or dependencies are not installed. Re-run steps 4 and 5.
- **Port 5000 already in use:** Stop the other process using the port, or change the port in `app.py`.

## How I checked it works

I ran the Flask application locally and confirmed that the web interface and its main pages loaded.

I then used sample invoice documents to exercise the upload and review workflow. The checks included:

- Uploading an invoice document.
- Checking the extracted invoice information.
- Reviewing the financial validation result.
- Checking the displayed review outcome.
- Submitting the same sample again to examine duplicate handling.
- Viewing saved records in the review history.

These are prototype-level manual checks. They are not a complete automated test suite and do not prove production readiness. Reviewers should test with their own sample documents and verify the extracted values.

## How I used AI tools

I used AI-assisted development tools during this project. I used Claude to help create and refine prompts, and OpenAI tools to assist with implementation, code explanations, and troubleshooting.

I worked through the project in smaller tasks, used prompts to guide development, ran the application locally, and fixed issues I met while setting up and testing it.

I understand that AI-generated code can contain mistakes or make assumptions that do not fit the actual requirements. I take responsibility for the code I submit and for being able to explain, test, and improve the resulting application.

For me, AI was a development aid, not a substitute for responsibility for the final result.

## What I'd do next with more time

- Improve extraction accuracy across different invoice layouts and scan qualities.
- Add stronger validation and verification against trusted vendor information.
- Support matching invoices against purchase orders and goods-received records.
- Add authentication and role-based access for reviewers.
- Add a detailed audit trail for review actions and corrections.
- Consider PostgreSQL or another production database for a larger deployment.
- Add automated unit and integration tests for extraction, validation, duplicate detection, and routes.
- Deploy the application securely with appropriate file handling, access controls, and monitoring.

## Demo: <link to a 3–5 minute video>

## Demo Video
[Watch the Council Invoice Review Demo](https://drive.google.com/file/d/1xoh7GX0onxDuxJVBdYnmhMZDuJ_TXOSK/view?usp=sharing)

