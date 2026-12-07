# Dealer Quote Parsing: backend

The API, extraction pipeline and database. The dashboard is a separate repo, **adi-frontend**.

Pulls invoices and quotations from Outlook, decides how hard each one is to extract, and sends it to the
**cheapest engine that can handle it**. Easy and medium documents are handled locally for free. Azure AI
Document Intelligence, the only paid service, is called only when the local engines can't produce a
result that passes validation. Whatever still fails goes to a person for review. The output is standardized
financial data in PostgreSQL, available through a REST API and a Vue dashboard.

```
Outlook ──Graph──▶ identify ──▶ classify complexity ──▶ route ──▶ validate ──▶ PostgreSQL ──▶ API / dashboard
                  (invoice?      (easy/medium/          │            │  fail
                   quotation?)    difficult)            ▼            ▼
                                             ┌── T1 rules on PDF text layer ─────── free (local)
                                             ├── T2 Tesseract OCR + rules ───────── free (local)
                                             ├── T3 Azure DI prebuilt-read + rules ─ cheapest Azure call
                                             ├── T4 Azure DI prebuilt-invoice
                                             └── T5 prebuilt-invoice + high-res OCR, merged with T1-T4
                                                        │ still failing
                                                        ▼
                                                  human review queue
```

## How routing works

| Complexity | Typical document | First engine | Escalates to |
|---|---|---|---|
| Easy | Digital PDF with a text layer, HTML email body | `rules`: label patterns + pdfplumber tables, $0 | T2 → T3 → T4 → T5 |
| Medium | Clean scan or photo, long digital docs | `local_ocr`: Tesseract text → rules, $0 | T3 → T4 → T5 |
| Difficult | Handwriting, poor scans, low OCR confidence, unsupported formats | `azure_invoice`: Azure's prebuilt invoice model | T5 |

- **The complexity score is explainable.** [complexity.py](app/pipeline/complexity.py) adds points for
  features it measures locally: no text layer, OCR confidence, garbled-token ratio, page count, tables, and
  image coverage. Each point is stored with its reason and shown on the dashboard.
- **Validation decides acceptance, not the engine's own confidence.** [validation.py](app/pipeline/validation.py)
  checks required fields, ISO dates, qty × price = amount, line sum = subtotal, and
  subtotal − discount + tax + fees − trade-in − down payment = total. Every check can be switched off, given another
  severity or edited on the Settings page (Checks), and new formula checks can be added; each save is a version.
  A result is accepted only with no critical or error issues (warnings are allowed) and a score ≥
  `ADI_ACCEPT_CONFIDENCE` (0.85).
- **Azure output is combined with local rules.** Azure's invoice model has no quotation validity date, fees or
  dealer-quote fields. The system runs its rules over the text Azure recognised and fills those gaps at no extra cost. The tier-5 fallback also merges in whatever tiers 1–4 got right.
- **Spend is capped.** Escalation stops at `ADI_MAX_COST_PER_DOCUMENT_USD`, and every attempt's cost is recorded.
  Azure per-page prices are settings (`ADI_AZURE_DI_*_COST_PER_PAGE`). The defaults are placeholders, so set them
  from your Azure pricing.
- **Without Azure configured**, tiers 3–5 are skipped and anything the local engines can't validate goes to review.
- **Dedupe.** Files are deduplicated by SHA-256. A document with the same vendor and number as an earlier one
  (and the same total or date) gets the status `duplicate`, with the document it repeats as the reason.

## Extracted fields

Every document is stored in one standard shape (`app/schemas.py`):

- **Quote / invoice header:** type, number, date, due date, valid until, PO number, currency, vendor and buyer
  (name, address, state, phone, email, website), payment terms, **Comment / Notes**
- **Per line item (one per quoted machine):** description, **Series**, **Model**, stock and serial number, quantity, **Base Price**
  (the machine alone), MSRP when printed, **Options** (the machine's listed features, plus separately priced
  attachments with their prices), unit price, tax rate, amount, **Margin By**, **Margin By %**
- **Totals:** subtotal, discount and incentives, sales tax, fees (doc, title,
  UCC, processing…), trade-in allowance, down payment, grand total, **Margin By**, **Margin By %**, and where the margin came from

**How margin is defined.** *Margin By* = selling price − dealer cost. *Margin By %* = that margin ÷ selling price
(margin on sale, not markup on cost). Dealer quotes don't print a margin, so it is calculated from the **dealer cost
price file** uploaded on the *Price files* page (CSV or Excel with "Model / Part #" and "Dealer Cost / Dealer Net"
columns, optional "MSRP"; PDF best-effort; template: [docs/price-file-template.csv](docs/price-file-template.csv)). The newest active file is used, matched by model or part number while
ignoring case and separators. Priced options are included when all of them have a cost; otherwise the margin covers
the machine alone. Uploading a new file recalculates unverified records. A margin printed on the document is never
overwritten, and approved records are left alone. A reviewer can clear both margin fields to recalculate.

The selling price is the unit's pre-tax price (base price + priced options, × quantity); for the whole quote, it is the
sum of those line prices (or the subtotal). When a document does print one of the two margin values, the other is
calculated from it. The same applies when a reviewer types one of them. Validation also accepts a percentage of the base price
alone, and flags margins outside 0–100%, a margin larger than the quote total, and base price + options that don't add
up to the unit price.

**Where the values come from.** Labelled values (`Series:`, `Model:`, `Base Price:`, `Dealer Margin:`, `Margin %:`),
an `Options` / `Optional Equipment` / `Accessories` list, `Remarks` / `Notes` / `Comments` sections, or table columns
with those headings. A single-unit quote written as labels rather than a table gets its line item built from the labels.

**Series** is Kubota's series name: the one printed on the document ("S Series SVL75-3HFWVRCC"), else mapped from
the model prefix (SVL/SSV → S Series, KX → K Series, U → U Series, B/BX/L/LX/MX tractors). Models without a
reliable mapping (SCL, R, RTV, M62) are left blank for a reviewer.

### US dealer quotes

US dealer quotes (Kubota quote tool, sales agreements, wholegood sales orders, Word/Excel quote forms) are read by
patterns rather than per-dealer templates (`app/pipeline/engines/us_quote.py`):

- **Money lines:** a description plus `$` amounts, with the quantity just before the first amount.
- **Machines:** recognised by Kubota model number. The unpriced lines below a machine are its options, and priced
  attachments (buckets, forks, mulchers) become priced options of that machine.
- **Charges:** fees, trade-ins, incentives and discounts are separated from equipment.
- **Totals:** US labels (Invoice Total, Total Selling Price, Finance Subtotal, Sales Tax…), reconciled as
  subtotal + tax + fees − trade-in − incentives.
- **Dates:** month-first.
- **Dealer name:** taken from the header, matched against the dealer's website. Names that only appear in a logo are
  left empty, so the document escalates to Azure (which reads logos) or review rather than taking the customer's
  name.
- **Fillable PDF forms and Excel quotes:** values are read from form fields and from visible, currency-formatted
  cells.

### Merged PDFs (several quotes in one file)

Dealers often send one PDF holding many quotes: digital quotes, scans, terms pages and finance worksheets
stapled together. Every PDF of two or more pages is checked first (`app/pipeline/split.py`):

1. Each page's text is read: the text layer, or OCR for scanned pages. The OCR text is reused when the quote is
   extracted, so scans aren't read twice.
2. A new quote starts on evidence, strongest first: a "Page 1 of N" marker, a different quote/order number, a
   new letterhead after the previous quote reached its total, or a quote page after a terms-and-conditions page.
   Terms, warranty and blank pages stay with the quote before them. With no evidence, a page stays with the
   current quote, because merging two quotes is caught by validation, while a quote cut in half is not.
3. Each quote becomes its own document (`<file> (p4-6).pdf`) and goes through the normal routing and validation.
   The merged PDF is shown as **merged PDF**, with a table of every quote found: pages, status, dealer, number,
   date, total, and the **reason** for any quote that failed or needs review.
4. **Duplicates** are listed too, with status `duplicate` and which document they repeat: the same pages appearing
   twice in the file, or a quote already extracted from another document (same dealer and number, plus the same
   total or date). Duplicates go to the review queue, and a reviewer can still approve one.

Reprocessing a merged PDF splits it again but keeps quotes that were already approved or rejected.

### Azure OpenAI (LLM extraction)

Dealers word and lay out quotes differently ("Total Cash Price", "Unit Customer Discount Price",
"Deal #", handwritten deal sheets), so rules alone keep missing the long tail. Tier 4 sends the
quote's OCR text, plus page images for scans and handwriting, to your Azure OpenAI deployment and gets
back JSON in a strict schema. It is checked, not trusted:

- **Grounding.** The total, base price and quote number must appear in the source text. A value the
  model can't point to is an error, so the quote goes to review instead of being auto-accepted.
- **The same validation as every engine.** Arithmetic and required fields decide acceptance.
- **Retries and pacing.** Calls retry on 429, 5xx and dropped connections, and stay under
  `ADI_AOAI_REQUESTS_PER_MINUTE`.

Setup:
1. In the Azure portal, create an **Azure OpenAI** resource in the same region as Document
   Intelligence.
2. In Azure AI Foundry, deploy **gpt-4o** or **gpt-4.1** (both read images).
3. Set `ADI_AOAI_ENDPOINT`, `ADI_AOAI_KEY` and `ADI_AOAI_DEPLOYMENT` in `.env`.
4. Run `docker compose up -d backend`.

### KTC CE Quotes export

`GET /api/export/quotes.xlsx` returns the CE team's quote table, one row per quoted machine, in their
column order: Quote Date, Series, Model, Options, Base Price, Discount, Subtotal, Sales Tax / Fee,
Total Price, Margin by $, Margin by %, CEBDM, Dealer Name, Customer Name, Customer State, Sales Region,
Attachment URL, Comments/Notes. Machine Price and Options Total are added at the end.

- **Base Price** is the machine plus priced options before quote-level discounts, so
  Base − Discount = Subtotal. Machine Price is the machine alone.
- **Discount** is every reduction printed on the quote (discount, rebate, cash discount, promo), always a
  positive amount that is subtracted. All these notations are read as reductions: `($1,000.00)`,
  `-$1,000`, `$-1,000`, `1000.00-`, `<1000>`, and quantity −1 lines. Trade-ins and down payments are
  kept separate.
- **Zero-value lines** ($0.00, "Included", "N/C", "$ -") are kept as options at price 0.
- **Margin by $** = Base Price − the Pricebook dealer net for the model, and **Margin by %** = margin ÷
  Base Price. When the model isn't in the active price file, it shows "MODEL NOT FOUND". Upload the
  Pricebook (two-row headers are fine) with `POST /api/price-files`.
- **Series** is the team's code: SVL → S, SCL → SC, KX/K/U → K, R → R, SSV → SL.
- **CEBDM and Sales Region** come from the dealer list (`PUT /api/dealers` with `region` and `cebdm`).
- Two identical units are reported per unit (totals divided by the quantity), as the team does.

Inputs: PDF (digital, scanned, merged packets), photos, Excel (.xlsx/.xlsm), Word (.docx), HTML email.
Legacy .xls files go to review with "save as .xlsx". Empty or damaged files fail at once with a plain
reason and are not retried.

### Safeguards against confidently wrong results

A wrong record that is auto-accepted is worse than one sent to review. So acceptance needs more than
"the engine is confident":

- **Validation.** Arithmetic (lines, subtotal, tax, fees, trade-in and total must reconcile) and the
  required fields.
- **Grounding.** For LLM results, the total, base price and quote number must appear in the
  document's text.
- **Second opinion.** A rules/OCR result covering 2 or more pages (`ADI_CROSS_CHECK_MIN_PAGES`) is
  re-read by the LLM. It goes to review if the two disagree on the total or quote number, or if the
  LLM says the pages hold several documents (a missed split) or aren't a quote at all (a finance
  contract, warranty or terms page).
- **Known dealers** (`/api/dealers`). Dealers are recognised by letterhead phone, web domain or a
  known alias, so a logo that OCR can't read still gives the right dealer. A clearly printed
  different company name is never overwritten. Approved quotes teach the list new phones and
  domains, and a reviewer's correction of the dealer name is kept as an alias.
- **No over-long value can fail a save.** Text fields are clipped to their column size, and the full
  value stays in the record's JSON.

### Job queue and fault tolerance

Processing runs on a job queue stored in PostgreSQL (`jobs` table), not in memory:

- **Restarts.** A restart or crash loses nothing. Unfinished documents are re-queued on startup, and
  a job whose worker died is taken over once its lease (`ADI_JOB_LEASE_SECONDS`) expires.
- **Retries.** A crash while processing is retried with backoff (30 s, 60 s, ...) up to
  `ADI_JOB_MAX_ATTEMPTS`. After the last attempt the document shows as failed, with the error.
- **Scaling.** `ADI_WORKER_THREADS` sets the workers per container. Several backend containers can
  share the database, because claims use `SELECT ... FOR UPDATE SKIP LOCKED`.
- **Monitoring.** `GET /api/queue` shows live workers and jobs by status.

### Measuring accuracy

`scripts/run_packet.py` runs a PDF through the real pipeline into a separate database.
`scripts/evaluate.py` scores the result against hand-made labels: split precision and recall,
per-field accuracy, and the auto-accept error rate. Keep labels and customer PDFs outside the repo.

### Rejections, settings and versions

- **Reject asks why.** The reviewer picks a reason (the list is editable in Settings) and can add a note; "Other"
  needs a note. The **Rejected quotes** page lists them with counts by reason and downloads as Excel.
- **Settings page.** Every field on the review form has its rules, grouped like the form
  (`app/pipeline/field_rules.py`):
  - **AI rule**: that field's part of the prompt. The prompt is put back together from the general instructions
    and the field rules in the original order, so the built-in rules give exactly the original prompt.
  - **Label words**: the label patterns the rules engine uses (quote number, dates, PO, payment terms, notes,
    subtotal, tax, discount, shipping, fees, trade-in, round-off, total, customer, options, stock and serial numbers).
  - **Column headings**: the words that identify item code, description, quantity, price, options and margin
    columns in tables.
  - Fields the AI didn't read before (due date, PO number, payment terms, shipping, round-off, margin) are added
    to its answer format as soon as they have a rule or label words.
  - Series maps, thresholds and rejection reasons are editable too. The values written in code are version 1
    (`app/tuning.py`; `tests/test_tuning.py` checks they match the original rules exactly).
- **Custom fields.** Add a field for the whole quote or for each machine line: text, number, date or yes/no, with an
  AI rule and label words. The AI reads it, label words also find quote-level values locally, and a required field
  that's missing sends the quote to review. Custom fields show on the review form, in before/after and trial
  results, and as extra columns in the Financial records CSV (not in the fixed-format KTC export).
- **Versions.** Every save is a new version with who, when and a note. Drafts are not used until activated. Going
  back to an older version saves it again as a new version ("Revert to v3"), so history is never lost. Compare shows
  the differences, line by line for the prompt.
- **Test before using.** Run a version on recently rejected quotes (optionally one reason): it shows which would now
  pass and what would change, without saving anything to them. It calls Azure like a normal extraction.
- **Reprocess with latest settings.** Each quote records the version that extracted it. Reprocessing keeps the
  previous extraction, and the quote's page shows the fields that changed. Bulk reprocess (Rejected quotes page)
  skips approved quotes and shows a cost estimate first; reprocessing an approved quote on its own asks first.

## Run it

**With Docker** (PostgreSQL + API at http://localhost:8000, interactive docs at http://localhost:8000/docs):

```bash
cp .env.example .env   # add the Azure keys and the ADI_GRAPH_* values
docker compose up -d --build
```

Then start the dashboard from the **adi-frontend** repo; it calls this API on port 8000.

**Local dev** (SQLite, no Docker needed):

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
ADI_DATABASE_URL=sqlite:///./adi-dev.db .venv/bin/uvicorn app.api.main:app --port 8000
```

Generate sample documents to upload (digital invoice, quotation, scanned invoice, a non-financial letter, an HTML email invoice):

```bash
.venv/bin/python -m tests.samples ../samples
```

Tests (no paid API calls; Azure's REST API is mocked):

```bash
.venv/bin/python -m pytest -q
```

## Outlook through Power Automate (no Graph registration)

When an Entra ID app registration isn't possible, a Power Automate flow saves the quotes instead. It only uses
standard connectors (Outlook, SharePoint), so it runs on a Microsoft 365 licence without a premium plan.

1. **SharePoint:** on a team site, create the folder `ADI Inbox` in **Documents**.
2. **Flow** (make.powerautomate.com → Create → Automated cloud flow):
   - Trigger **Office 365 Outlook → When a new email arrives (V3)** (or *in a shared mailbox (V2)*): Include
     Attachments = Yes, Only with Attachments = Yes.
   - **Apply to each** over **Attachments** → **Condition**: *Attachments Is Inline* is equal to `false` (fx).
   - **True** branch → **SharePoint → Create file**: the site, folder `/Shared Documents/ADI Inbox`, file name (fx)
     `concat(formatDateTime(triggerOutputs()?['body/receivedDateTime'],'yyyyMMdd-HHmmss'),'_',items('Apply_to_each')?['name'])`,
     file content **Attachments Content**.
   - Optional second **Create file** named `<same name>.json` with
     `{"from":"@{triggerOutputs()?['body/from']}","subject":"@{triggerOutputs()?['body/subject']}","received":"@{triggerOutputs()?['body/receivedDateTime']}"}`
     so each quote shows who sent it.
3. **Sync** the library to the machine running Docker (**Sync** in SharePoint) and set the folder to
   **Always keep on this device**.
4. **`.env`:** `ADI_INBOX_HOST_DIR=<path of the synced ADI Inbox>`, `ADI_INBOX_DIR=/inbox`, then
   `docker compose up -d backend`.

The app checks the folder every `ADI_INBOX_POLL_SECONDS` (60) and when **Fetch from Outlook** is clicked. Files still
syncing are left until they settle; each file is read once (same file = same quote) and moved to `processed`
(other file types to `unsupported`). The app can't start the flow itself: that would need the premium HTTP trigger,
and the flow already runs on every new email.

## Outlook setup (Microsoft Graph)

1. Entra ID → App registrations → New registration.
2. API permissions → Microsoft Graph → **Application** permission `Mail.Read` → Grant admin consent.
   Restrict it to the accounts mailbox with an Exchange
   [application access policy](https://learn.microsoft.com/graph/auth-limit-mailbox-access).
3. Certificates & secrets → create a client secret.
4. Set `ADI_GRAPH_TENANT_ID`, `ADI_GRAPH_CLIENT_ID`, `ADI_GRAPH_CLIENT_SECRET`, and `ADI_GRAPH_MAILBOX`. Then set
   `ADI_GRAPH_POLL_ENABLED=true` to poll, or use **Fetch from Outlook** on the dashboard.

Ingestion keeps a `receivedDateTime` watermark, skips messages it has already seen, ignores small inline
images (logos and signatures), and treats a financial-looking email body as a document when it has no attachment.

## API

| Method | Path | |
|---|---|---|
| GET | `/api/stats` | routing mix, per-engine runs/acceptance/spend, straight-through rate |
| GET | `/api/documents?status=&complexity=&doc_type=&q=&parent_id=` | document list (`parent_id`: the quotes of one merged PDF) |
| GET | `/api/documents/{id}` | detail: features, complexity reasons, every attempt with validation, review history; for a merged PDF, its quotes (`children`, `packet`) |
| GET | `/api/documents/{id}/file` | original file |
| POST | `/api/documents/upload` | multipart `files` (manual intake) |
| POST | `/api/documents/{id}/reprocess` | run the pipeline again |
| POST | `/api/documents/{id}/review` | `{action: approve\|reject\|correct, reviewer, comment, data?}` |
| GET | `/api/review-queue` | needs_review + failed + duplicate |
| GET | `/api/records?vendor=&doc_type=&date_from=&date_to=&verified_only=` | standardized output for ERP/accounting |
| POST | `/api/ingest/run` | pull Outlook now |
| GET | `/api/rejected?reason=&q=&date_from=&date_to=` | rejected quotes with reason, note, who and when, plus counts by reason |
| GET | `/api/rejected.xlsx?…` | the same list as Excel |
| DELETE | `/api/documents/{id}` | delete a quote, its data and its file (a merged PDF takes its quotes with it) |
| POST | `/api/reprocess` | `{document_ids? \| status, reason?, dry_run?}`: reprocess several with the active settings (approved skipped); `dry_run` returns count + cost estimate |
| GET | `/api/settings` | active settings version, all versions, field labels, built-in defaults |
| POST | `/api/settings/versions` | save edited settings as a new version (`activate` to use it now) |
| POST | `/api/settings/versions/{v}/activate` | use a version; an older one is saved again as a new version (revert) |
| GET | `/api/settings/compare?a=&b=` | what changed between two versions |
| POST | `/api/settings/versions/{v}/tests` | trial run on recently rejected quotes, nothing saved; poll `GET /api/settings/tests/{id}` |

Interactive docs are at `/docs`.

## Layout

```
app/
  ingestion/      graph.py (Graph client, throttling, large attachments), service.py (email → documents)
  pipeline/       preprocess.py (text layer, OCR, features), identify.py, complexity.py,
                  engines/{rules,azure_di}.py, merge.py, validation.py, orchestrator.py
  service.py      persistence: store, process, review, duplicate detection
  api/main.py     FastAPI
```

## Known limits / next steps

- Tables are created with `create_all` on startup, and new nullable columns are added to existing databases
  automatically (`add_missing_columns` in `db.py`). Anything beyond adding columns (renames, type changes) needs
  Alembic, which should be adopted before production.
- Processing runs on an in-process thread pool. Move it to a real queue (Celery, RQ, or Arq) to run several API replicas.
- Word (.docx) attachments aren't parsed yet. They're skipped at ingestion. Excel (.xlsx / .xlsm) quotes are supported.
- Rules-engine heuristics are tuned for US dealer quotes (dollar amounts, month-first dates, sales tax).
- Azure's invoice model doesn't document support for quotations. They're sent with a quotation hint, and local
  rules fill the quotation-only fields, but check accuracy on your own quotations.
- Local OCR quality on handwriting is low. Handwritten documents are classified Difficult and go straight to Azure.
- Thresholds in `complexity.py` and `ADI_ACCEPT_CONFIDENCE` should be calibrated on a labelled set of your real documents.
