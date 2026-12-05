# Financial Agents

Personal finance dashboard for INR spending, portfolio risk and Indian income tax preparation. The React dashboard uses Supabase Auth. FastAPI imports statements, stores encrypted credentials and runs a daily or on-demand email digest. GitHub Actions can run the same pipeline while the dashboard is offline.

## Local setup

1. Create a Supabase project and run [supabase/schema.sql](supabase/schema.sql) in its SQL editor. Run [supabase/price_watch.sql](supabase/price_watch.sql) to enable product tracking. Both scripts use row-level security. Vault rows can only be accessed through the backend service role.
2. Copy [.env.example](.env.example) to `.env` at the repository root. Set `SUPABASE_URL`, `SUPABASE_PUBLIC_KEY` to the publishable or legacy anon key, and `SUPABASE_SERVICE_KEY` to the secret or legacy service-role key. Generate `MASTER_KEK_HEX` with `python -c "import secrets; print(secrets.token_hex(32))"`. Retain the same master key for the application and its scheduled runner. Changing it makes existing encrypted values unreadable until users save them again. [Supabase API keys](https://supabase.com/docs/guides/getting-started/api-keys)
3. Add `http://localhost:5173` for Vite development or `http://127.0.0.1:8000` for the built app to your Auth redirect URLs. Set your actual app URL as the Supabase Auth Site URL for deployment. For public email confirmation, configure a custom Auth SMTP provider. For personal testing, the default SMTP can send confirmation messages to Supabase project team addresses. [Supabase Auth SMTP](https://supabase.com/docs/guides/auth/auth-smtp)
4. From the repository root, use Python 3.11 or 3.12 and Node 22.12+ to build and serve the app.

   ```shell
   python -m venv .venv
   # Windows PowerShell: .\.venv\Scripts\Activate.ps1
   # macOS/Linux: source .venv/bin/activate
   python -m pip install -r backend/requirements.txt
   npm --prefix frontend ci
   npm --prefix frontend run build
   python -m uvicorn backend.app.main:app
   ```

   Open `http://127.0.0.1:8000`. For frontend development, run `npm --prefix frontend run dev` in another terminal and open `http://localhost:5173`. Vite proxies `/api` to FastAPI. API documentation is available at `/docs` on FastAPI.

## Gmail and daily digests

1. In **Vault**, save your BYOK model provider key. The app sends digests to the verified email on your sign-in account. **Run digest** starts one run for the signed-in user.
2. For app-managed delivery, set `SMTP_HOST`, `SMTP_PORT`, `SMTP_FROM_EMAIL`, `SMTP_USERNAME`, and `SMTP_PASSWORD` in `.env` using your email provider's SMTP settings. Port 465 uses implicit TLS. Port 587 uses STARTTLS. With the app sender configured, users can receive digests with their uploaded data and keep their Gmail inbox disconnected.
3. To import from Gmail, label the bank and CAS messages you want to import with `FinAlerts`. Generate an App Password with Google 2-Step Verification enabled, then save it under **Connect Gmail** in **Vault**. Enter a Gmail address if the inbox differs from your sign-in address. Enter a CAS password if the emailed PDFs require one. When the app sender is unavailable, a connected Gmail account can send the digest. Recognized alerts and readable CAS attachments are marked read after the database accepts the import. [Gmail filters](https://support.google.com/mail/answer/6579) · [Google App Passwords](https://support.google.com/accounts/answer/185833)
4. Add `SUPABASE_URL`, `SUPABASE_SERVICE_KEY` and `MASTER_KEK_HEX` as GitHub Actions repository secrets. For app-managed delivery add `SMTP_PASSWORD` as a secret and `SMTP_HOST`, `SMTP_PORT`, `SMTP_FROM_EMAIL` and `SMTP_USERNAME` as repository variables. Put the [workflow](.github/workflows/daily_pipeline.yml) on the default branch and enable scheduled digests in **Vault**. The workflow targets 7:00 AM IST and also supports **Run workflow** on demand. [GitHub schedule](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)

The pipeline permits one confirmed digest per account per IST day. It retries after a definite processing or SMTP rejection. If the SMTP connection drops during the send and delivery is uncertain, it waits until the next day before another attempt. Failed imports can be retried safely because database writes use stable source IDs.

To connect INDmoney or INDstocks, run the updated [Supabase schema](supabase/schema.sql) and add an access token under **Vault → INDmoney portfolio**. A complete sync saves one US and Indian holdings snapshot per IST day. The scheduled 7:00 AM IST digest needs a token generated that morning because tokens expire at 7:00 AM IST the day after generation. Unavailable or expired broker access falls back to imported holdings. US prices and costs remain in USD in the snapshot metadata. Portfolio values and reduction thresholds use INR. [INDmoney authentication](https://api-docs.indstocks.com/global/authentication/)

## Ask agents

Apply the updated [Supabase schema](supabase/schema.sql) for saved chat history. Open **Ask agents** and choose **Budget**, **Portfolio**, or **ITR**. Each tab has starter questions about your records and its own **Clear chat** control. Answers use the model API key saved in **Vault**. Portfolio weights are calculated separately for uploaded and synced snapshots because the two sources can overlap.

The dashboard can run locally while the scheduled job uses GitHub-hosted runners. Costs depend on Supabase quotas, Actions minutes and the model key’s plan. Supabase Free includes 500 MB of database storage and 50,000 monthly active users and may pause after a week of inactivity. Gemini 3.5 Flash-Lite has a free standard tier. Review the provider’s data-use terms before enabling summaries for financial data. [Supabase pricing](https://supabase.com/pricing) · [GitHub Actions billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions) · [Gemini pricing and data use](https://aistudio.google.com/docs/pricing#gemini-3.5-flash-lite)

## Statement formats

CSV uses UTF-8, comma-separated headers, ISO dates and INR values. The **Statements** screen offers a template. API uploads accept the raw file as the request body, up to 8 MB and 5,000 normalized rows. For encrypted PDF uploads, pass the URL-encoded password in `X-Statement-Password`. Raw files and upload-only PDF passwords are processed in memory.

Bank statements can use separate debit and credit columns or a single amount column with a debit/credit indicator or signed amounts. Import verifies extracted PDF amounts against the running balance when it recognizes the table. If an opened PDF needs verification, **Import statement** opens a local review using the same PDF.

The upload screen recognizes PDF, XLSX, XLS, CSV, TSV, delimited text, OFX/QFX, and PNG, JPEG, TIFF and WebP images. The review shows extracted text and lets you enter or correct transactions. Scans are read locally using OCR. Choose **Extract with AI** to send filtered transaction text to your saved model provider. Check dates, amounts and debit or credit direction before choosing **Import reviewed transactions**.

| Field | Use |
| --- | --- |
| `txn_date`, `entry_type`, `symbol_or_merchant`, `amount` | Required. Types are `expense`, `income`, `holding`, and `trade`. Trade amounts are total buy cost or sale proceeds. Holding amounts are total valuation. |
| `category`, `deduction` | Optional expense fields. Use `80C` or `80D` to include an expense in the corresponding reported total. |
| `account`, `external_id` | Optional stable broker or bank aliases and transaction IDs. Use one account alias consistently for trade history. |
| `side`, `units`, `asset_type`, `sequence` | Enter `buy` or `sell` and positive units for trades. Mark eligible assets `listed_equity` or `equity_fund`. Optional `sequence` records same-day execution order. |
| `market_symbol`, `source` | Optional holding price lookup for an NSE or BSE Yahoo symbol such as `INFY.NS`, with `units`. Use `source=kite` for normalized Kite exports. |

CAMS/KFintech detailed CAS can supply fund lots and valuations. NSDL/CDSL depository CAS can supply reported equity and fund holdings. Import a broker trade export in the CSV format to supply cost basis when the CAS contains holdings only. Transactions are deduplicated within a source. An overlapping CSV and Gmail alert or broker and CAS export can still count the same transaction twice. Replace a position with a zero-value snapshot when it closes if the next statement omits it.

## Calculations and agent scope

- **Budget** uses month-to-date category totals, income and a configurable spending limit. The model receives only the monthly category totals and Budget rules.
- **Portfolio** uses the last two completed INR closes when a Yahoo ticker and quantity are available. Otherwise it compares the latest two imported snapshots. The digest sends the model only flagged drawdowns, large recent outflows and Portfolio rules. Dashboard values use the imported snapshots.
- **ITR preparation** uses FIFO purchase lots and the April–March financial year. Supported listed equity and equity-oriented fund sales past the 12-month anniversary enter the LTCG bucket. The figures retain gains and losses, omit unmatched quantities and exclude unclassified sales. Users tag deduction amounts. The model receives these totals and ITR rules. Corporate actions, statutory adjustments, deduction eligibility checks and tax payable are outside these calculations. [Income Tax Department ITR-2 guidance](https://www.incometax.gov.in/iec/foportal/help/all-topics/e-filing-services/itr-2/itr-2-faqs)

## Portfolio risk chat and news

In **Overview**, select an imported holding or look up a public company by name or ticker. Google News headlines cover the previous seven days. The panel checks for newer articles every three minutes while its tab is visible and when you return to it. Each chat question triggers its own fresh check, with article links included alongside any source citations.

News lookups send the public issuer name to Google News. The app uses the saved model key for risk chat, with the selected company's imported snapshots, its share of the tracked portfolio, portfolio rules and current headlines. A public company lookup can be used without imported holdings. The chat history lives in the current browser view.

## Spending review

Import a bank statement under **Statements**, then open **Spending review** and choose **Analyze spending**. Leaving the month blank selects the latest month with an imported debit. The app separates credits, debits, recognized transfers, and spending categories. It computes the totals from the ledger with decimal arithmetic. The categorization model receives sanitized descriptions for unresolved merchants. The suggestion model receives category totals and your Budget rules. AI categories apply to the review and preserve your imported ledger labels. Unresolved transactions appear under **Uncategorized**.

## Amazon India and Flipkart price alerts

Apply [supabase/price_watch.sql](supabase/price_watch.sql) once per Supabase project. The upgrade preserves existing watches and alerts. In **Price watch**, paste an Amazon India or Flipkart product URL. The app reads prices directly from the store. If automatic checks are blocked, enter the price on the watch card. An explicit target in INR sends an alert on each crossing. A blank target sends an alert whenever a recorded price is lower than the previous one.

The [Price Watch workflow](.github/workflows/price_watch.yml) checks every six hours and supports manual dispatch. You can also run `python -m backend.app.price_watch` from the repository root. Price alerts go from the app's designated `SMTP_FROM_EMAIL` to the user's confirmed sign-in email. An alert remains queued when the app sender is unavailable. The daily digest lists products at or below their targets, including manually entered prices when the automatic check fails.

## Verification

Run `python -m unittest discover -s backend/tests -v` and `npm --prefix frontend run build`.
