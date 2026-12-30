# Apify actors still to build

Instructions only; whether to build one is decided in [TRACKER.md](../../TRACKER.md) (C28 to C30). Every other actor of the old list (A.1 to A.40) exists in the `apify-actors` workspace; its specification is in the git history (`git show a6a7d75:todo`, section "Apify actors"). Numbers such as 17.1 are sections of that old list.

**Contract every PortLess actor keeps** (so the connector, the cost guards and the tests need nothing special per actor):
- **Plan.** Runs on the `rich_minds` plan: no third-party Store actors and no Apify model proxy (both refused today). Plain HTTP + parsing (Crawlee Cheerio; Playwright only where the page needs JavaScript). Deterministic rules decide every field; `enableAi` stays an optional extra that defaults to false.
- **Common input.** `sourceMode` (`live` | `list` | `dataset`), `enableAi` (false), `maxQualified` (row cap), `maxDiscoveryChargeUsd` (spend cap per run), `dedupeAcrossRuns` (PortLess sends false), `goalDescription` (optional). Countries are ISO-2 codes. HS codes are strings without dots, 6 or 8 digits, and an 8-digit code also matches its 6-digit heading. Dates are ISO 8601.
- **Every row** carries `source` (short id), `sourceUrl`, `fetchedAt` (UTC) and `flags[]` (quality warnings). An unknown value is `null`, never a guess. Free text is trimmed to 2,000 characters. A stable `rowId` (hash of source + natural key) lets PortLess upsert.
- **OUTPUT record** `{ "ok": bool, "rows": n, "refused": [{ "source", "reason" }], "queries": [...], "costUsd": n, "dataPeriod"?: "YYYY-MM" }`. A source that blocked, changed layout or timed out gives `ok: false` with the source listed in `refused`. PortLess then shows `source_refused`, never a silent empty result. Parse failures are listed, not swallowed.
- **Law and manners.** Public pages only. Keep each site's terms and robots rules. Polite rate: at most one request per second per host unless the site allows more, with backoff on 429 / 503. No captcha solving. No personal social-media scraping (no LinkedIn profiles). No sign-in walls, except PortLess's own account where the terms allow it. Personal data is kept to business contact fields (DPDP, 3.7).
- **Pricing.** Pay-per-event per row (`/actor-pricing`); the first run of a mode is measured with PortLess's scan cost meter (16.3) before it is turned on for every scan. PortLess's daily budgets (`APIFY_MAX_RUNS_PER_DAY`, `APIFY_MAX_USD_PER_DAY`) and result cache (`APIFY_CACHE_HOURS_<KEY>`) apply.
- **Done when** (every actor): unit tests on saved pages for each source, input schema ⇄ RunConfig ⇄ dataset schema in sync, README listing every input and row field below, a live smoke run on the platform, and 5–10 real rows saved for PortLess as `tests/fixtures/apify/<slug>.json` (the normaliser tests run on them).
- **PortLess side** (each its own item): actor key + `default_slug` + `quote()` + normaliser in `shared/connectors/apify.py`, a row in `GET /trade-min/sources`, a readiness warning while not configured, and tests on the recorded rows.

## A.2 US import records (new, only if decision 12 picks our own actor) — who in the US actually imports the product, from public bill-of-lading data.

- **Why**: a buyer that has imported the product in the last 12 months is far more likely to close. It also gives real lot sizes and frequency for the volume band (15.4).
- **Source**: public US Customs manifest data (CBP AMS releases as republished on public sites). Decision 12 chooses between this actor and a paid data provider (ImportGenius / Panjiva / ImportYeti-style). Check each site's terms first.
- **Input**: `products[]` (keywords), `hsCodes[]`, `originCountries[]` (default IN), `months` (default 12), `excludeForwarders` (default true), `maxConsignees`.
- **Row**: `consigneeName`, `consigneeAddress`, `consigneeCountry` (US), `website` (when published), `shipments12m`, `totalMt12m`, `typicalShipmentMt`, `frequencyDays`, `lastShipmentDate`, `origins[]` (ISO-2 with share), `topShippers[]` (names), `products[]` (bill-of-lading descriptions), `isForwarder` (bool).
- **Rules**: NVOCC / forwarder consignees are flagged and dropped by default. Weights are converted to MT. Shipper names are kept as published; they are the competing origin's exporters.
- **Done when**: a known US importer of basmati appears with its last shipment date.
- **PortLess side**: 15.4 volume band, 21.3 directory buyers (source `us_customs`), the radar's buyer quality.

## A.18 `competitor-clients-ai` (new) — whom the competing exporters sell to.

- **Input**: `exporters[]` (sites of the main exporters from the radar's `competitors` origin) or `country` + `products[]` to find them.
- **Row**: `exporterName`, `exporterCountry`, `clientName`, `clientCountry`, `evidenceUrl`, `evidenceText`.
- **PortLess side**: 21.3 buyer candidates with `buys_from_competitor` (the introduction can lead with India's price advantage).

## A.24 `counterparty-check-ai` — India's own lists (change) — closes the `DgftConnector.book` known gap.

- **Source**: DGFT Denied Entity List (fetched and cached; replaces the manual CSV upload), MHA banned organisations (UAPA First Schedule), RBI caution list, SEBI debarred entities, and the list of entities barred under PMLA / FIU-IND where published.
- **Input**: as today (name, country, IEC, GSTIN, PAN optional). Add `iec` / `gstin` / `pan` per item.
- **Row**: `listsChecked` gets one entry per list: `{ list, publishedOn, checkedAt, hit (bool), matchedName, matchScore, matchedId (IEC / PAN), sourceUrl }`; an IEC or PAN match → `verdict: block`, a name-only match ≥ score → `review`.
- **Rules**: each list is cached with its publication date. A list that cannot be read appears in `listsChecked` with `unavailable: true`, which keeps the verdict at `review` (PortLess already does that).
- **Done when**: a known DGFT-listed IEC is blocked, and the publication date is shown.
- **PortLess side**: compliance reads the actor's DGFT entry instead of `COMPLIANCE_DGFT_LIST` / the CSV. Remove the known gap from CLAUDE.md.

## A.39 `trade-map-ai` (new — only if ITC's terms allow automated reading; otherwise staff import the Trade Map exports, see 17.1) — ITC Trade Map data that Comtrade lacks.

- **Why**: monthly / quarterly figures for many reporters, mirror data for markets that report late (Gulf, Africa), unit values per partner, India's competitors per market, and lists of importing companies by product and country.
- **Source**: trademap.org (ITC; free registration, free for users in developing countries such as India). Uses PortLess's own account.
- **Input**: `hsCodes[]` (6 digits; national 8 / 10 where shown), `countries[]`, `view` (`imports_by_partner` | `monthly` | `companies`), `periods`.
- **Row** (trade): `reporter`, `partner`, `hsCode`, `period`, `valueUsd`, `quantity`, `unit`, `unitValueUsdPerMt`, `mirror` (bool). Row (companies): `companyName`, `country`, `city`, `website`, `products[]`, `role` (importer / exporter), `employees`.
- **PortLess side**: 17.1 "ITC Trade Map as a source".
