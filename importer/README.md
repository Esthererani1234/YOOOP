# YOOT catalog importer

This worker consumes already-discovered IDs. It does not harvest feeds. It imports only offers with explicit Choice evidence, provider-confirmed Dollar Express exclusion, a stocked USD SKU, and a current US shipping quote for that same SKU. Missing evidence remains quarantined. Current historical data does **not** establish Dollar Express exclusion or 99% catalog coverage.

## What is implemented

- SQLite consolidation of JSON, JSONL, CSV, ID/URL lists, legacy SQLite and ZIP exports; content hashes, provenance, exact string IDs, provider-backed alias consolidation, and parse-error reporting. Scripts are inventoried, never executed. Secrets and test fixtures are excluded.
- A leased job queue, one process per database, restart recovery, persistent rate-limit cooldown, bounded adaptive pacing, and an authentication/permission circuit breaker.
- Stock and price refresh, per-SKU shipping checks, conservative monetary parsing, configurable decimal pricing, and durable delivery to Supabase.
- An atomic, idempotent Supabase RPC with monotonic revisions. Missing/out-of-stock variants are disabled. Expired products disappear through database read policies even if the worker stops.
- A bounded public catalog endpoint and `/catalog.html` for browsing verified imports. Existing prototype pages and their simulated checkout are not converted into a paid order/fulfillment system by this change.

## Deployment requirements

1. Python 3.12+ on an always-on host with durable local storage. Use one worker per AliExpress account; independent older collectors do not share its cooldown.
2. A **YOOT** Supabase project and server-only service-role key. Apply `supabase/schema.sql` if this is a new project, then `supabase/migrations/20261210_catalog_import.sql`. Do not apply this to an unrelated project. The migration aborts if existing duplicate AliExpress supplier IDs violate uniqueness; resolve those explicitly first.
3. Current AliExpress application key, secret, and access token. Read from environment variables `ALIEXPRESS_APP_KEY`, `ALIEXPRESS_APP_SECRET`, `ALIEXPRESS_ACCESS_TOKEN`, or use `--credentials` with the existing private credentials JSON. An expired token stops API work; replace it through the existing renewal flow, then restart with `--clear-auth-block`. Tokens are never logged or committed.
4. A provider-confirmed Dollar Express field contract. Configure `dollar_express_rule` with a result-relative `path` array, exact typed `yes`/`no` values, and the provider documentation/support reference in `source`. No such mapping has been verified in the saved responses. Do not use `semi_Choice`, feed names, absent properties, or Choice=yes as substitutes.
5. An approved pricing policy. The example rates are placeholders, **not an agreed margin**. Price = ceil-to-cent((supplier cost + quoted one-item shipping + fixed cost) × (1 + markup) / (1 − payment fee rate)). Taxes, returns reserves and other costs must be incorporated in the approved policy. Currency conversion is not guessed.

Set `SUPABASE_URL` and `SUPABASE_SERVICE_ROLE_KEY` only on the worker. Set `SUPABASE_URL` and the public `SUPABASE_ANON_KEY` on the web application. Set `publish: true` only after the field contract, pricing policy and target database are configured. Unknown eligibility cannot be bypassed with this flag.

## Commands

From the repository root on Linux/macOS:

```sh
export PYTHONPATH="$PWD/importer"
python3 -m yoot_importer --db /data/yoot/catalog.sqlite status
python3 -m yoot_importer --db /data/yoot/catalog.sqlite consolidate /data/yoot/existing-exports
python3 -m yoot_importer --db /data/yoot/catalog.sqlite run --config /etc/yoot/config.json
python3 -m yoot_importer --db /data/yoot/catalog.sqlite backup /data/yoot/catalog-backup.sqlite
```

The delivered consolidated database already contains the available exports and pending queue; no need to consolidate them again. `run --once` handles one due job and one outbox delivery. Normal `run` continuously services verification and refresh jobs; it is not a timed experiment. Ctrl+C commits completed work and preserves queued work. Source files and output database must be in separate directories.

After an ingestion parser upgrade, `consolidate --reprocess` re-reads original sources while preserving existing identities, historical evidence and jobs. This supports older plain ID arrays, pasted JSON responses and feed sample plans as well as full response archives.

On Windows, with Python installed, the launcher uses the existing checker credentials without asking you to paste a token into a terminal:

```powershell
.\importer\Start-Importer.ps1 -Database 'C:\YOOT\catalog.sqlite' -Config 'C:\YOOT\config.json'
```

`yoot-importer.service.example` supplies a Linux service template. Keep the database on a local durable filesystem, not a network share. The process lock is released automatically on crash. Backups use SQLite's consistent backup API. A separately scheduled backup job should run while the worker is stopped because the CLI deliberately takes the single-writer process lock.

## Refresh capacity and limits

Verification lasts six hours by default, refresh is due after three hours, and inactive/quarantined detail checks recur after a day. Existing eligible listings and SKU shipping checks take precedence over new candidates. Adjusting cadence does not create API capacity. The available single-account throughput is insufficient to keep a million-item catalog fresh at this cadence; bulk inventory/price updates or a higher provider-approved quota are required. Expired listings are hidden instead of being presented as current stock. US quotes are country-level, quantity-one checks; checkout must revalidate the actual address, quantity, price and supplier availability before payment.

New provider main IDs serve as the unique store key, so separately discovered aliases do not duplicate store products. Historical consolidation reduces only aliases supported by saved provider mappings; unresolved IDs may still refer to the same product. Historical Choice classifications remain historical and never activate a listing.

## Validation

```sh
PYTHONPATH=importer python3 -m unittest discover -s importer/tests -v
npm ci
node tests/catalog-sql.mjs
node tests/catalog-api.cjs
```

Tests cover restart/lease recovery, alias precision, malformed source records, ambiguous Choice and Dollar Express status, same-SKU shipping context, fee units, decimal prices, auth/throttle handling, outbox retry/expiry, stock withdrawal, PostgreSQL transaction/idempotency behavior, stale revisions, anonymous write denial, SKU removal and expiry read policies. PostgreSQL tests use PGlite locally; the migration has not been applied to a live YOOT database.

The archived 100-product eligibility run was also replayed locally: 97 usable priced freight responses, 8 explicit no-delivery responses, 2 throttle responses, 99 Choice products with unknown Dollar Express status, and one without a verified stocked USD SKU. This is replay validation, not a new live catalog run.
