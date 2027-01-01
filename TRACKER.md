# PortLess tracker

**Goal: a trade that runs almost by itself, from finding the opportunity to the money in the bank. People only decide on payments, legal questions and new partners.**

This is the only task list. `TRACKER.html` shows the same tasks as a page with filters and tick boxes. How to keep both up to date is at the end.

## Phases: what to focus on

Work on one phase at a time. The only exception: start phase 2 now, next to phase 1, because offices and banks take their time. You can trade for real when phases 1 to 4 are finished. Phases 5 and 6 can wait.

| Phase | What you have when it is finished | How ready PortLess is | Focus on first | Your tasks | Claude's tasks |
|---|---|---|---|---|---|
| 1. PortLess can talk | It writes to buyers and suppliers, reads the replies and warns you on your phone | Built and live. Gmail refuses the sign-in, so no reply is read | Y01, Y03, Y06 | Y01 to Y08, Y45 | C01 to C04, C11, C37 |
| 2. A company that may export | A registered company with a bank account, licences and checked contracts | Nothing to build. Invoices stay marked DRAFT until the company details are entered | Y20, Y09, Y12 | Y09 to Y16, Y20 to Y37 | C14 |
| 3. Real partners | Escrow, inspection, shipping and supplier payment work with your own accounts | Built, but tried only on our own simulators. Supplier payment in rupees is not built: it waits for your decision | Y38, Y39, Y44 | Y38 to Y44, Y46, Y47 | C05 to C10, C12, C39 |
| 4. First real trade | One small order, paid, with the profit in your bank | The safety checks are done. Your real products and the order itself are missing | Y52, Y53, Y60 | Y52 to Y56, Y58, Y60 to Y64 | C15 to C21, C38 |
| 5. Hands off | PortLess does more steps alone and repeats good orders | Mostly built and switched off on purpose until the first trade has worked | Y65, Y66, Y69 | Y17 to Y19, Y48, Y49, Y51, Y57, Y59, Y65 to Y70 | C13, C22 to C29, C33, C35 |
| 6. Grow | More partners, more income ideas, more currencies | Ideas for later | Y71, Y72 | Y50, Y71 to Y76 | C30 to C32, C34, C36, C40, C41 |

## How ready is each step for a real trade

<!-- ready:start -->
**Of 12 steps** · works today: 1, works in part: 1, needs your setup: 4, needs a real trial: 3, needs your decision: 2, after the first trade: 1.
<!-- ready:end -->

| Step of a trade | Ready for a real trade | What is missing | What stays with a person |
|---|---|---|---|
| Find products and markets that pay | Works today | Your real products instead of samples (Y52) | Nothing |
| Check buyers and suppliers | Works in part | Sanctions and e-mail checks run. The GST number of a supplier is not checked yet (Y43, C09) | A possible sanctions match |
| Write to buyers, ask suppliers for prices | Needs your setup | Mailbox (Y01), own domain (Y29) | Nothing |
| Negotiate and agree a price | Needs your setup | Mailbox (Y01) | The final yes, until you allow more |
| Invoice and contract | Needs your setup | Company details (Y32), a lawyer reads the texts (Y35) | A compliance question |
| Buyer pays into escrow | Needs a real trial | Tazapay account (Y38), then the trial (C06) | Nothing |
| Order from the supplier | Needs your decision | Rupees or dollars (Y12), then the order in rupees (C05) | The first orders, until you set limits (Y65) |
| Inspect the goods | Needs a real trial | QIMA account (Y39), then the trial (C07) | A failed inspection |
| Ship | Needs a real trial | Maersk account or forwarder (Y40, Y41), then the trial (C08). An open insurance policy (Y34) | The booking, until you set limits (Y65) |
| Customs | Needs your setup | A customs agent who files (Y33, Y42). PortLess compares the papers | Approving the agent's checklist |
| Pay the supplier | Needs your decision | Payment route (Y12, Y44), then the connection (C10). Until then pay from the bank and record it in the console | Every payment, until you set a payment limit (Y65) |
| Repeat orders | After the first trade | A first finished trade (Y63) | Nothing, inside your limits |

## Where we stand

Last checked: 2027-01-01

- **The software is built and live.** Every step from the market scan to the last payment works on test systems. 7,000 automatic tests pass.
- **No real trade has run yet.** It waits for things only you can do: the mailbox, the company, and accounts with the escrow, inspection and shipping firms.
- **E-mail is the first blocker.** Gmail refused PortLess's sign-in again on 2027-01-01, so no reply can be read.
- **The live app's own readiness check shows 3 failures and 10 warnings.** System Health in the console names each one.
- **Claude cannot see your accounts or your Vercel settings.** If you have already done one of your tasks, tick it.

<!-- counts:start -->
**31 of 117 tasks done.** Still open:

| When | You | Claude |
|---|---:|---:|
| Now | 6 | 0 |
| Before the first real trade | 46 | 8 |
| After the first trades | 17 | 4 |
| Later | 4 | 1 |
<!-- counts:end -->

# Your tasks

## 1. Do these first

- [ ] **Y01 · Make the PortLess mailbox work** `now` `setting`
  - Why: without it no buyer or supplier can be written to and no reply is read. Nothing else matters until this works.
  - Do: Google refuses the password that is set now. In the Google account of the mailbox, switch on 2-step verification and create a new app password. In Vercel set `IMAP_USER`, `IMAP_PASSWORD`, `GMAIL_SENDER_ADDRESS` and `GMAIL_APP_PASSWORD` (no spaces), then redeploy.
  - Done when: System Health shows "inbound mail" as running and a test e-mail arrives.
- [ ] **Y02 · Close the code and change old keys** `now` `account`
  - Why: both GitHub repositories are public, so anyone can read how you trade.
  - Do: first check your Vercel plan: its free plan is not meant for business use and may refuse private repositories of a GitHub organisation. Then set portless and portless-ui to private on GitHub. Change the MongoDB password and the other service keys, set the new ones in Vercel, redeploy.
  - Done when: both repositories say "Private", the live app still deploys, and the old keys no longer work.
- [x] **Y03 · Set up a reliable 10-minute timer** `now` `account`
  - Why: GitHub starts our timers hours late or not at all, so replies and deadlines can wait overnight. This one address starts everything, the market scans too.
  - Do: create a random text of 32 characters or more, set it in Vercel as `SCHEDULER_SECRET`, redeploy. At a cron service such as cron-job.org, call `POST https://portless-five.vercel.app/scheduled/timer` every 10 minutes with the header `Authorization: Bearer <that text>`.
  - Done when: System Health shows every watcher running after a night with the console closed.
  - Result: set up on 2027-01-01. The live app was called at 06:10 and 06:20 UTC without the console or GitHub, and every watcher runs except the mailbox (Y01). One full night with the console closed is still to be looked at.
- [x] **Y04 · Create the Telegram bot** `now` `account`
  - Why: approvals, warnings and the daily list reach your phone.
  - Do: create a bot with @BotFather. Set `HITL_TELEGRAM_BOT_TOKEN` and `HITL_TELEGRAM_CHAT_ID` in Vercel, redeploy. In the console open System Health, press Connect, then Link my Telegram.
  - Done when: the Test button sends you a message and one approval works from the phone.
  - Result: set up on 2027-01-01. The live app is connected to the bot and one person is linked. The first approval from the phone is still to be tried, as part of C11.
- [ ] **Y05 · Give the GitHub checks their keys** `now` `setting`
  - Why: the uptime and after-deploy checks work already. The nightly test run has no keys, so it shows red, and no check can warn you on Telegram.
  - Do: on GitHub, in the repository's Settings, Secrets, Actions, add `HITL_TELEGRAM_BOT_TOKEN`, `HITL_TELEGRAM_CHAT_ID`, `MONGO_URI`, `LLM_GATEWAY_URL`, `LLM_GATEWAY_EMAIL`, `LLM_GATEWAY_PASSWORD` and `LLM_GATEWAY_ACCOUNT_ID`.
  - Done when: the nightly job sends its summary to Telegram.
  - After: Y02, Y04
- [ ] **Y06 · Set the public address and signing keys** `now` `setting`
  - Why: links in e-mails (private pages, request page, unsubscribe, proof for the escrow firm) need them. Bank details are stored encrypted only with the last key.
  - Do: in Vercel set `PORTLESS_PUBLIC_BASE_URL` to the backend address. Set `ESCROW_PROOF_LINK_SECRET` to a random text. Set `FIELD_ENCRYPTION_KEY` to what this prints, and keep a safe copy: `python -c "import os,base64;print(base64.b64encode(os.urandom(32)).decode())"`.
  - Done when: the readiness list on System Health shows no warning for these.
- [ ] **Y07 · Check who may sign in** `now` `setting`
  - Why: only your people may reach the console, and tokens from other apps must be refused.
  - Do: in Vercel check `AUTH_GATEWAY_URL`, `AUTH_PORTLESS_EMAILS` (staff list), `FRONTEND_URL` and `PORTLESS_ACCOUNT_ID` (ask the RouteToRich sign-in administrator for the id).
  - Done when: a staff member can sign in and any other account is refused.
- [ ] **Y08 · Check whether the RoDTEP export refund goes on** `now` `check`
  - Why: the notified rates ran out on 2026-12-31. If they were extended, the refund adds to your margin; if not, it must not be counted.
  - Do: ask your accountant or read the DGFT notice. Then press "Refresh prices" on the radar and confirm the rates you may claim.
  - Done when: the radar shows confirmed rates, or none.

## 2. Decisions only you can take

- [ ] **Y09 · Legal form and state of the company** `first trade` `decision`
  - Why: every registration, account and contract is made in this name.
  - Do: talk to a chartered accountant. Recommended: private limited (needs two people). If you are alone: a One Person Company. A sole proprietorship is quicker but escrow firms and foreign buyers trust it less.
- [ ] **Y10 · Which products first** `first trade` `decision`
  - Why: it decides which export board you join and which licences you need.
  - Do: choose one or two product lines, for example basmati (APEDA) or spices (Spices Board).
- [ ] **Y11 · Which countries first** `first trade` `decision`
  - Why: fewer countries mean fewer rules and safer payments.
  - Do: pick three to five with low payment risk and low duty for your product. The country profiles in the console help. Look again twice a year.
- [ ] **Y12 · How suppliers are paid, and in which currency** `first trade` `decision`
  - Why: today PortLess would pay Indian suppliers in dollars through Payoneer. Buying from an Indian supplier is normally a rupee purchase with GST, so this may not be allowed.
  - Do: ask your accountant and lawyer. Decide the payment route (Indian bank transfer or payment gateway) and whether the purchase order is written in rupees.
- [ ] **Y13 · Who approves money, and your limits** `first trade` `decision`
  - Why: these limits are what lets PortLess act alone safely.
  - Do: name who approves payments, who handles compliance and who stands in. Choose the amount above which two people must approve (suggested 25,000 USD) and the most you will risk per buyer, country and in total. Set `FOUR_EYES_THRESHOLD_USD`, `AUTH_MONEY_APPROVER_EMAILS`, `AUTH_COMPLIANCE_OFFICER_EMAILS` and `EXPOSURE_MAX_*_USD` in Vercel. Leave `AUTONOMY_MONEY_CEILING` at L1.
- [ ] **Y14 · Who brings goods to the port** `first trade` `decision`
  - Why: if you buy at the mill, you need a truck, real truck rates and an e-way bill.
  - Do: recommended at the start: buy only "FOB", so the supplier delivers to the port.
- [x] **Y15 · Rules for unusual cases** `first trade` `decision`
  - Why: PortLess needs your rule before it can handle these alone.
  - Result: decided on 2026-12-31 and built so far: when less is loaded than ordered, the buyer gets the difference back and the supplier is paid for what was loaded. When part of the goods is bad, PortLess asks for photos and offers part of the money back. You approve each payment. Decided on 2027-01-01 and built (C14): a failed inspection during production, a second failed one, late clearance by the buyer, and when ship space is booked.
- [ ] **Y16 · Careful or wide start** `first trade` `decision`
  - Why: these switches are built but wait for your choice.
  - Do: suggested: write only to checked buyers (`OUTREACH_VERIFIED_ONLY`), ask all suppliers, close untouched prospects after 60 days (`PROSPECT_CLEANUP_ENABLED`), aim for a 12 % margin and never below 8 %, first orders up to 150,000 USD.
- [ ] **Y17 · Other ways to pay and other currencies** `grow` `decision`
  - Why: many larger buyers pay only by letter of credit, or want prices in their own currency.
  - Do: decide after the first trades whether to accept a bank-confirmed letter of credit, and which currencies.
- [ ] **Y18 · Pay for proof that a buyer imports the product** `grow` `decision`
  - Why: a proven importer closes more often. The upload is built: Buyers & Suppliers, tab Buyers, "Import customs records".
  - Do: try it with one export or a table from a free company page. If it brings good buyers, choose a paid data service or a bigger Apify plan, which would remove the upload by hand.
- [ ] **Y19 · Rules when several suppliers fill one order** `grow` `decision`
  - Why: the feature is ready and switched off.
  - Do: with your lawyer: how long a firm offer binds, what the buyer is told, one or several Shipping Bills. Suggested: at most two suppliers, same grade.

## 3. Company, licences and bank

- [ ] **Y20 · Hire a chartered accountant** `first trade` `paper`
  - Why: this person does most of this section for you.
  - Do: ask for company formation, GST, IEC, export refunds, books and tax. Add a company secretary for the yearly filings.
- [ ] **Y21 · Register the company** `first trade` `paper`
  - Why: escrow firms, banks and inspectors only accept a registered business.
  - Do: digital signatures for every director, name check, then the MCA form SPICe+. You receive the certificate, PAN and TAN. After that: auditor within 30 days, start-of-business declaration within 180 days. With partners, also sign a founders' agreement.
  - After: Y09, Y20
- [ ] **Y22 · Registered office** `first trade` `paper`
  - Why: the address is on every document, and a GST officer may visit.
  - Do: rental agreement or proof of ownership, owner's consent, a recent bill, a name board. Ask whether the state needs a shop licence and professional tax.
- [ ] **Y23 · GST number and the yearly LUT** `first trade` `paper`
  - Why: with the LUT you export without paying GST first. It must be renewed every April.
  - After: Y21, Y22
- [ ] **Y24 · IEC, the export licence number** `first trade` `paper`
  - Why: no export without it. It must be confirmed every year between April and June.
  - Do: apply on dgft.gov.in with the company PAN.
  - After: Y21
- [ ] **Y25 · Company bank account for foreign money** `first trade` `account`
  - Why: export money must arrive at a bank licensed for foreign exchange.
  - Do: open a current account and a dollar (EEFC) account at such a bank. Ask for the AD code, SWIFT details, export credit and a way to fix the exchange rate.
  - After: Y21, Y23, Y24
- [ ] **Y26 · Customs registration at the ports** `first trade` `paper`
  - Why: without the bank's AD code at the port, no Shipping Bill can be filed.
  - Do: register on icegate.gov.in and have the AD code recorded at each port you use.
  - After: Y24, Y25
- [ ] **Y27 · Export board and product licences** `first trade` `paper`
  - Why: spices need the Spices Board, basmati and farm products need APEDA. Food needs an FSSAI licence, and plants a quarantine registration.
  - Do: join the board for your products (Y10). Ask the accountant which FSSAI licence a trading exporter needs. Udyam (MSME) registration is free, do it at the same time.
  - After: Y10, Y24
- [ ] **Y28 · Legal opinion on the money route** `first trade` `check`
  - Why: export money through Tazapay or Escrow.com must follow the foreign-exchange rules, and the bank must issue its proof for each shipment.
  - Do: ask the bank and a lawyer about receipts and refunds. Ask the accountant about the 0.1 % GST rate for exporters, tax deducted on supplier payments, and invoice numbering.
- [ ] **Y29 · Own domain and business e-mail** `first trade` `account`
  - Why: first e-mails from a private Gmail land in spam and look unserious.
  - Do: buy the domain, open mailboxes for trade, accounts and inspections, set SPF, DKIM and DMARC. Then set `PORTLESS_EMAIL_DOMAIN` and move the mail settings of Y01 to the new address.
- [ ] **Y30 · Website** `first trade` `account`
  - Why: escrow firms, banks and buyers look at it before they answer.
  - Do: who you are, products, how an order works, address, registration numbers, privacy policy, terms. Link the PortLess request page on it.
  - After: Y29
- [ ] **Y31 · Business phone and WhatsApp number** `first trade` `account`
  - Why: many suppliers answer only there. Use a number that is not yet in WhatsApp if PortLess will send from it (Y49).
- [ ] **Y32 · Enter the company details in PortLess** `first trade` `setting`
  - Why: until then invoices, contracts and customs papers are marked DRAFT.
  - Do: in Vercel fill the `PORTLESS_*` settings listed in `.env.example`: legal name, address, IEC, GSTIN, PAN, LUT, AD code, who signs, website, phone, contract law. Then record IEC and LUT with their expiry dates in the console.
  - Done when: a test invoice shows no DRAFT banner.
  - After: Y21, Y23, Y24, Y25
- [ ] **Y33 · Customs agent under contract** `first trade` `account`
  - Why: the agent files the Shipping Bill. PortLess already sends the papers and gives the agent a page of its own.
  - Do: choose a licensed agent at your port. Enter the firm, e-mail, port, licence and expiry date in the console on the page Customs & Freight.
- [ ] **Y34 · Insurance** `first trade` `account`
  - Why: goods can be lost at sea, and a buyer can fail to pay.
  - Do: ask a marine insurance broker for an open cargo policy from an Indian insurer: all risks (Institute Cargo Clauses A), war and strikes, 110 % of the invoice value, sea and the road to the port. Ask who receives the declaration of each shipment. Put the policy number in `PORTLESS_MARINE_POLICY` and that e-mail address in `INSURER_DECLARATION_EMAIL` in Vercel. Ask the broker about ECGC cover too. Give Claude the real premium rates.
  - Done when: System Health shows "The insurer is told about every shipment" in green.
- [ ] **Y73 · Ask Redkik about insurance without e-mails** `grow` `account`
  - Why: Redkik sells cover per shipment through its system, so the certificate arrives without anybody writing. PortLess is connected to it, tried on our simulator only.
  - Do: ask them for written answers to two questions. Does an insurer licensed in India stand behind the policy for an Indian exporter? Is the cover Institute Cargo Clauses (A)? Show the answers to your broker or lawyer. With two yes, ask for test keys and put them in Vercel yourself, never in the chat: `REDKIK_CLIENT_ID` and `REDKIK_CLIENT_SECRET`. Then tell Claude to start the trial (C40). After the trial, ask for live keys and replace the test keys in Vercel. Remove `REDKIK_BASE_URL` if it was set for the trial. Set `REDKIK_POLICY_CHECKED` to `true` and `INSURANCE_PROVIDER` to `redkik`, then redeploy. Until then the e-mail way (Y34) stays on.
  - Done when: System Health shows Redkik connected and the first shipment has a certificate from Redkik.
- [ ] **Y74 · Free tracking keys of Hapag-Lloyd and CMA CGM** `grow` `account`
  - Why: with them PortLess follows these containers by itself and the buyer hears about every step.
  - Do: register for free at `api-portal.hlag.com` and `api-portal.cma-cgm.com` and ask for the container tracking product. Put the keys in Vercel yourself, never in the chat: `HAPAG_LLOYD_CLIENT_ID`, `HAPAG_LLOYD_CLIENT_SECRET` and `CMA_CGM_API_KEY`. Then redeploy. Only needed when a forwarder ships with one of these lines.
  - Done when: System Health names both lines as tracked automatically.
- [ ] **Y75 · Free key of the courier you send samples with** `grow` `account`
  - Why: PortLess then sees by itself when a sample has arrived and asks the buyer at the right moment.
  - Do: register for free at `developer.dhl.com` and ask for "Shipment Tracking - Unified". Put the key in Vercel yourself, never in the chat: `DHL_API_KEY`. For FedEx use `FEDEX_API_KEY` and `FEDEX_API_SECRET`, for UPS `UPS_CLIENT_ID` and `UPS_CLIENT_SECRET`. Then redeploy. India Post, Blue Dart and DTDC cannot be read.
  - Done when: a sent sample shows where it is.
- [ ] **Y76 · Set up the test system** `later` `setting`
  - Why: a new version or a new person can be tried without touching real orders. It is free.
  - Do: follow the four steps in `docs/operations/TEST_SYSTEM.md` (about 20 minutes in Vercel and MongoDB Atlas). PortLess refuses to start there when a real key or the live database is entered.
  - Done when: the second console shows the yellow line "Test system".
- [ ] **Y35 · Lawyer reads the contracts and rules** `first trade` `check`
  - Why: these texts bind you.
  - Do: sales contract, supplier terms, yearly agreement, privacy policy, customer checks (KYC and anti-money-laundering), blocked-country lists, how long records are kept, and which countries allow a first e-mail to a company you do not know. Ask that the inspection result is final for the payment stages. Ask the bank whether our sanctions check is enough for it.
- [ ] **Y36 · Calendar of yearly duties** `first trade` `paper`
  - Why: a missed renewal stops exports.
  - Do: with the accountant, one calendar with an owner per date: GST returns, LUT, IEC, board membership, company filings, tax, insurance, digital signatures.
- [ ] **Y37 · Accounting software** `first trade` `account`
  - Why: PortLess can export its books to Tally or Zoho.
  - Do: open it with your accountant and agree the account names.

## 4. Accounts with partners

After each one: put the keys in Vercel, redeploy, and press "Check sign-in" on System Health. Then tell Claude, who runs the trial.

- [ ] **Y38 · Tazapay (escrow)** `first trade` `account`
  - Why: it holds the buyer's money until each step is proven. This is the heart of a safe trade.
  - Do: open a business account. Start with the test keys: `TAZAPAY_API_KEY`, `TAZAPAY_API_SECRET`, `TAZAPAY_WEBHOOK_SECRET`, `TAZAPAY_ENV=sandbox`. Ask Tazapay: can one escrow pay out in four stages, who starts each payout, what the events are called, fees, and which proof they accept. Until Escrow.com is open, set `ESCROW_PROVIDERS_ENABLED=tazapay`.
  - After: Y21, Y30
- [ ] **Y39 · QIMA (inspection)** `first trade` `account`
  - Why: an independent inspector is what releases most of the money.
  - Do: open a client account with API access. Set `QIMA_API_ACCESS_TOKEN`, `QIMA_ACCOUNT` and `QIMA_PASSWORD`. Ask for the product numbers, the right sampling level for your goods, and the number for an inspection before customs (`QIMA_SERVICE_TYPE_PEO`).
  - After: Y21
- [ ] **Y40 · Maersk (shipping)** `first trade` `account`
  - Why: PortLess books, tracks and reads the bill of lading there.
  - Do: customer account plus an app on developer.maersk.com. Set the `MAERSK_*` keys, contract number and service code. Ask for the sign-in fields, the message format and how shipping instructions are sent.
  - After: Y21
- [ ] **Y41 · One freight forwarder** `first trade` `account`
  - Why: for other shipping lines and to compare prices. Forwarders can answer by e-mail or on their own page; no API is needed.
  - Do: choose one or two forwarders and ask for rates on your first routes. Enter their names, e-mails and routes in the console on the page Customs & Freight. The sea-freight estimates are too low today. A Cogoport or Freightos key is optional.
- [ ] **Y42 · Customs filing: agent or direct** `first trade` `decision`
  - Why: direct filing (ICEGATE) needs special access.
  - Do: suggested: the agent files, and you leave `ICEGATE_API_KEY` empty.
  - After: Y33
- [ ] **Y43 · API Setu (company registry checks)** `first trade` `account`
  - Why: it answers whether a supplier's GST number is real. Until then every supplier shows "unchecked".
  - Do: subscribe to the GSTN taxpayer service on apisetu.gov.in, set `API_SETU_KEY`, and send Claude the exact web address from its page (not the key).
- [ ] **Y44 · Supplier payment account** `first trade` `account`
  - Why: the last step of every trade.
  - Do: open what you decided in Y12. Until it is connected, pay from the bank and use "Record payment" in the console.
  - After: Y12, Y25
- [ ] **Y45 · Google Drive for documents** `first trade` `account`
  - Why: a safe, readable place for invoices and certificates. Until then they are kept in the database.
  - Do: create an OAuth client in Google Cloud, run `python scripts/google_drive_authorize.py` once, set the three `GOOGLE_DRIVE_*` keys.
- [ ] **Y46 · Database backup and model budget** `first trade` `setting`
  - Why: the database holds every deal and payment.
  - Do: in MongoDB Atlas switch on continuous backup. This week, do one practice restore: the short steps are in `docs/operations/DISASTER_RECOVERY.md` under "Practice restore". Set a monthly budget and warning for the shared model gateway.
- [ ] **Y47 · Free data keys** `first trade` `account`
  - Why: better prices on the radar before anyone has quoted.
  - Do: `DATA_GOV_IN_API_KEY` (Indian market prices, the most useful), `COMTRADE_SUBSCRIPTION_KEY`, `CENSUS_API_KEY`, `MACMAP_API_KEY`, `TAVILY_API_KEY`. `.env.example` says where to get each.
- [ ] **Y48 · Apify budget** `grow` `setting`
  - Why: one full scan uses up the 40 runs a day, so company checks wait until tomorrow. A full day has cost well under one US dollar.
  - Do: raise `APIFY_MAX_RUNS_PER_DAY` and keep a daily money limit in `APIFY_MAX_USD_PER_DAY`.
- [ ] **Y49 · WhatsApp Business** `grow` `account`
  - Why: buyers and suppliers get news where they read it.
  - Do: follow the four steps in `docs/operations/OPERATOR_GUIDE.md` (verify the business at Meta, number, message template per language, keys).
  - After: Y21, Y31
- [ ] **Y50 · Escrow.com and more inspectors** `later` `account`
  - Why: more choice for the buyer.
  - Do: only when a buyer asks: `ESCROW_COM_*` keys, or the booking addresses of SGS and Bureau Veritas.
- [ ] **Y51 · Government and trade portals** `grow` `account`
  - Why: free enquiries from buyers.
  - Do: register on trade.gov.in and indianbusinessportal.in, list your products and give the trade mailbox. IndiaMART, TradeIndia and Alibaba are optional.
  - After: Y24, Y29

## 5. Your products and prices

- [ ] **Y52 · Enter your real products** `first trade` `data`
  - Why: scans, e-mails and the request page all use this list. It is empty on the live app, so the scanner works with samples.
  - Do: on the Catalogue page add product, HS code, countries, usual quantity, container size, packing, quality and QIMA product number.
  - After: Y10, Y11
- [ ] **Y53 · Confirm that each product may be exported** `first trade` `check`
  - Why: rules change often. Every code shows "unconfirmed" today.
  - Do: check each HS code against the DGFT list with your customs agent and confirm it on the radar. Name one person who looks at new notices every week. DGFT has no list of blocked exporters to download: before an order goes to a supplier, look up its exporter code on the DGFT site and press "Record a look-up" on System Health.
- [ ] **Y54 · What each country asks for** `first trade` `data`
  - Why: goods without the right paper are stopped at the port.
  - Do: check what PortLess has collected per product and country (health certificate, pesticide limits, halal, food registration) with your agent and buyer.
- [ ] **Y55 · Confirm the export refunds you may claim** `first trade` `check`
  - Why: refunds count as income only after you confirm them.
  - Do: go through the proposed RoDTEP and drawback rates with your accountant.
- [ ] **Y56 · Clean the company list** `first trade` `data`
  - Why: wrong or double companies cost time and look bad.
  - Do: on Buyers & Suppliers press "Clean directory" once, merge the duplicates it shows, and check companies before use. Close one of any two prospects for the same product and country.
- [ ] **Y57 · Give PortLess first real prices** `grow` `data`
  - Why: the first estimates are better with a few true prices.
  - Do: enter a few supplier quotes and buyer prices you already know.
- [ ] **Y58 · A native speaker reads each language** `first trade` `check`
  - Why: Claude wrote the Arabic, Hindi and Tamil pages.
  - Do: one person per language opens the request page and one buyer page and notes what sounds wrong.
- [ ] **Y59 · Show that you exist** `grow` `account`
  - Why: buyers look you up before the first reply.
  - Do: LinkedIn page, Google Business Profile, a one-page company profile, letterhead and stamp, a D-U-N-S number (free).

## 6. The first real trade

- [ ] **Y60 · People and practice** `first trade` `check`
  - Why: the first problem should not be the first practice.
  - Do: everyone who approves plays through one test deal, reads `docs/operations/OPERATOR_GUIDE.md` and tries the Kill Switch once. Repeat the Kill Switch test every month.
  - After: Y13
- [ ] **Y61 · Your check before each order** `first trade` `check`
  - Why: five minutes that protect the whole amount.
  - Do: before you approve a purchase order: both sides checked, export allowed, address complete, inspection agreed, money in escrow, margin above your floor.
- [ ] **Y62 · Switch to production** `first trade` `setting`
  - Why: PortLess then refuses to start with a missing safety setting.
  - Do: when the readiness list on System Health shows no red line, set `ENV_PROFILE=production` and the providers to their live keys.
  - After: Y32, Y38, Y39, Y40, Y44, C06
- [ ] **Y63 · One small real order** `first trade` `check`
  - Why: only a real trade shows what is still missing.
  - Do: a small lot, a buyer and a supplier you know, every step approved by hand. Write down each time you had to step in.
  - Done when: the supplier is paid and your profit is in the bank.
  - After: Y53, Y61, Y62
- [ ] **Y64 · Go through the notes with Claude** `first trade` `check`
  - Why: each note becomes a fix or an automatic step.
  - After: Y63

## 7. Let PortLess do more

Do these one by one, each after a few trades without a surprise.

- [ ] **Y65 · Set limits on a deal** `grow` `setting`
  - Why: inside your limits PortLess goes ahead; outside it asks.
  - Do: on the deal page, "Deal limits": lowest margin, highest cost, and later the highest single payment.
  - After: Y64
- [ ] **Y66 · Say yes when PortLess asks to do a step alone** `grow` `decision`
  - Why: after 20 unchanged approvals on 3 deals it offers this, on Telegram and on Autonomy Settings. It never offers payments or legal questions.
- [ ] **Y67 · Read a sample of its e-mails every week** `grow` `check`
  - Why: you see early when wording or prices drift.
- [ ] **Y68 · Let good opportunities start by themselves** `grow` `setting`
  - Why: today a person presses "Start prospect".
  - Do: set `AUTO_DEAL_FROM_OPPORTUNITY_ENABLED=true` with a high minimum score.
  - After: Y48, Y64
- [ ] **Y69 · Standing orders and yearly agreements** `grow` `setting`
  - Why: repeat trades with known partners need the least work.
  - Do: on a finished deal choose "Standing order" or "Yearly agreement".
  - After: Y35, Y63
- [ ] **Y70 · Several suppliers for one order** `grow` `setting`
  - Why: larger orders than one mill can fill.
  - Do: switch it on at a prospect.
  - After: Y19, Y64
- [ ] **Y71 · Use good results to win buyers** `later` `account`
  - Do: short case studies with written consent, trade fairs, quality certificates, trademark, start-up and state support, liability insurance, courier account for samples.
- [ ] **Y72 · New income ideas** `later` `decision`
  - Do: consider paid-later finance with a partner, insurance commission, a discount for paying suppliers early, combining small orders, referral fees.

# Claude's tasks

## A. Can start now

- [x] **C01 · Make the GitHub checks honest** `now` `build`
  - Why: a check without keys must turn red, not green. The sign-in token they expect also expires within the hour.
  - Do: fail when a key is missing; sign in the way the scheduled scans do, without a stored token.
  - Done when: a broken app turns the check red and sends a Telegram message.
- [x] **C02 · Let the timer of Y03 start the scans too** `now` `build`
  - Why: the scans have a GitHub timer that has not fired yet; the one run so far was started by hand. Private repositories also have limited free GitHub minutes.
  - Do: accept the timer's key for scans, then run the GitHub timers less often.
- [x] **C03 · Decide how events survive a crash on Vercel** `now` `check`
  - Why: the old plan (NATS) needs a server that runs all the time; Vercel does not have one. A recovery job already picks up most half-done work.
  - Do: test a crash at each step. Then either drop NATS from the readiness list or propose a small server. The live approval updates get the same test.
- [x] **C04 · Replay all 15 full test trades with the model** `now` `test`
  - Why: only two of them ran after the latest large changes. Include the two where a supplier is replaced.
- [x] **C37 · A screen for customs agents and forwarders** `now` `build`
  - Why: their pages work, but the console has no place to add these companies. Without one, nobody gets a link.
  - Do: add, change and remove both on one page, with licence dates and routes.

## B. After your part

- [ ] **C05 · Purchase order and payment in rupees** `first trade` `build`
  - Why: follows your decision on supplier payment. Includes the exchange-rate rule on the documents.
  - After: Y12
- [ ] **C06 · Trial with Tazapay's test system** `first trade` `test`
  - Why: our simulator follows their public papers; only their system shows the truth.
  - Do: open, pay, pay too little, prove each stage, pay out, refund, expire, signed messages.
  - After: Y38
- [ ] **C07 · Trial with QIMA** `first trade` `test`
  - Do: book, inspect, read the report, cancel.
  - After: Y39
- [ ] **C08 · Trial with Maersk** `first trade` `test`
  - Do: check sign-in, booking fields, messages, tracking and shipping instructions. Send the instructions automatically if Maersk allows it.
  - After: Y40
- [ ] **C09 · Connect the GST check for real** `first trade` `build`
  - Why: the address in the code is a guess.
  - After: Y43
- [ ] **C10 · Connect the supplier payment route** `first trade` `build`
  - After: Y12, Y44
- [ ] **C11 · Try mail, Telegram, Drive and sign-in live** `first trade` `test`
  - Do: send, reply, attachment, Arabic text, unsubscribe; approve from the phone; store a document; refuse a wrong account.
  - After: Y01, Y04
- [ ] **C12 · Check the new price sources on live data** `first trade` `test`
  - Do: Indian market prices, trade statistics and freight quotes, once the keys are set. Replace the freight, truck and insurance estimates with your real rates.
  - After: Y41, Y47
- [ ] **C13 · Trial of WhatsApp and Escrow.com** `grow` `test`
  - After: Y49, Y50
- [x] **C14 · Set your rules in the code** `first trade` `build`
  - Why: PortLess then handles these cases by your rules of 2027-01-01.
  - Do: (1) An inspection during production fails: the supplier corrects the goods and pays for one extra inspection; the final inspection is booked only after it passes. (2) The final inspection fails a second time: the buyer chooses a lower price, another supplier, or cancelling with the money in escrow returned; no answer in 7 days means cancel and refund; you approve first. (3) The buyer clears late: the buyer pays all fees, written in the invoice and contract; it is reminded before the free days end; you are alerted 7 days after they end. (4) Ship space is reserved once the ready date is known, with your approval; the goods leave only after the inspection passes.
  - Result: all four rules work in the app and on the pages of the buyer and the supplier, next to the earlier ones (money back when less is loaded or part of the goods is bad). Another supplier is offered only when one with a price keeps your lowest margin and the first one was not paid yet. Money already paid out of the escrow is returned by bank and stays listed until then. Orders with several suppliers still go to you after a second failed inspection. Your lawyer should read the sentence about late fees in the invoice and contract.
  - After: Y15
- [x] **C15 · Track the last paper certificates** `first trade` `build`
  - Do: insurance and fumigation certificates, e-way bill, and who hands over the original bill of lading and when.
  - Result: each paper is on the deal page with its number, date and end date. The bill of lading is handed over only when the buyer's whole payment is in escrow.
- [x] **C39 · Tell the insurer about every shipment** `first trade` `build`
  - Why: an uninsured shipment was noticed only when somebody read the daily list.
  - Result: as soon as a ship is booked for an order we insure, the insurer gets the declaration by e-mail and its certificate number is recorded from the answer. The original bill of lading waits for the certificate. Invoices and contracts now promise all-risks cover (Clauses A) for CIF too. Redkik is connected as the way without e-mails; PortLess buys there by itself only up to what the order was priced with, and asks you above that. All of it is tried on simulators only.
- [ ] **C40 · Trial with Redkik's test system** `grow` `test`
  - Do: sign-in, price, purchase, certificate, cancelling, and the points the public description leaves open (`docs/integrations/CARGO_INSURANCE.md`). Use the test address in `REDKIK_BASE_URL` (in the same guide) and correct whatever differs from our simulator. No live order is insured during the trial. Starts as soon as the test keys of Y73 are in Vercel.
  - After: Y73
- [x] **C16 · India's official warning lists** `first trade` `build`
  - Why: PortLess answers for whom it buys from and sells to; the lists were loaded by hand.
  - Result: the Home Ministry's lists (banned organisations, unlawful associations, listed persons) are read every day and every company is compared with them. DGFT no longer publishes its denied list as a file. It answers one exporter code at a time, behind a picture code, so a person looks it up and records the answer (System Health, "Record a look-up"). The SEBI list refuses programs and is left out.

## C. Safety before real money

- [x] **C17 · Finish the automatic test cases** `first trade` `test`
  - Why: 216 of 1,076 test runs still had a step nobody had automated, 56 of them forms of the console.
  - Result: every case now runs by itself on each change. Along the way more than 30 faults were fixed, among them: prices per kilo or in dirhams read wrongly, a refund and a payment at the same moment counting the same money, and money for a cancelled order that nobody sent back.
- [x] **C18 · Run the browser tests on every change** `first trade` `test`
  - Why: a page that breaks was only noticed when somebody started the test by hand.
  - Result: every browser case runs on GitHub on each change of the app or the console, including the private pages, Today, requests, agreements and several suppliers. Cases whose form has no step yet are part of C17.
- [x] **C19 · Security test** `first trade` `test`
  - Do: sign-in bypass, one company reading another's deal, forged messages, tricks hidden in e-mails and files, limits against floods.
  - Result: every address of the app is tried as a stranger and as another company on each change. Found and closed: one small PDF could keep the server busy, a spreadsheet export could carry a formula, and a few doors were compared only by the end of their address.
- [x] **C20 · Tests on a real database, under load and during failures** `first trade` `test`
  - Do: many deals at once, two people on one approval, a provider that is down or answers twice, long waits, restore from backup.
  - Result: runs on each change with four copies of the app on a real test database. It found what the older tests hid: an inspection ordered twice, running costs never booked, and lists that took 16 seconds with 300 deals (now 1 to 2). A practice restore of your real backup is still yours to start: the steps are in `docs/operations/DISASTER_RECOVERY.md`.
- [x] **C21 · Fixed samples of every document and e-mail** `first trade` `test`
  - Why: any change to an invoice or contract is then seen before it goes out. Includes how e-mails look in Gmail and Outlook.
  - Result: 15 documents and every order e-mail are stored as samples; a changed word stops the change until somebody has read it. Our e-mails are plain text, so every mail program shows the same words.
- [x] **C38 · Protect the other records when two jobs save at once** `first trade` `build`
  - Why: an old copy of an escrow could undo a paid stage. Escrows and deals are fixed; supplier payments, inspection and shipping orders, negotiations, approvals, compliance and supplier confirmations still save the old way.
  - Do: use the same save for them, with a test of two jobs at once for each.

## D. Make it more automatic and more profitable

- [ ] **C22 · Turn the notes of the first trade into automatic steps** `grow` `build`
  - After: Y64
- [x] **C23 · Several products in one order** `grow` `build`
  - Why: buyers often order a list, such as two rice grades and three pack sizes. Price, papers, inspection and containers per line.
  - Result: paste the buyer's and the supplier's price list into "Trade with several products", and it becomes one order of up to 12 products. Each product has its own price, profit, export check, certificates, inspection entry and line on every paper. The money stays simple: one escrow and one total. If less of one product is loaded, the buyer gets back exactly that product's price. It works for one known buyer and one known supplier; the radar does not find lists by itself, and a list cannot run as a standing order. Tested from the escrow to the last payment on the simulators, not with real companies yet.
- [x] **C24 · Better view of orders with several suppliers** `grow` `build`
  - Do: status per supplier on the deal board and in the evidence file; cheapest container choice per supplier; sell one supplier's extra stock to a second buyer.
  - Result: built. The deal board and the evidence file show each supplier and where it stands. Each supplier gets its own cheapest containers. One button offers a supplier's remaining tonnes to a second buyer. Four faults are repaired: the deal board, the profit table, the evidence file and the repeat order counted only one supplier's purchase, so the profit looked too high. Not tried with real suppliers yet.
- [x] **C25 · Container tracking for more shipping lines** `grow` `build`
  - Why: only Maersk is tracked automatically. Our Apify tracker can now use free carrier keys, but the app still treats it as refused.
  - Do: pass the free keys for Hapag-Lloyd and CMA CGM, try real containers, switch it on and note which lines still need another way.
  - Result: switched on. MSC answered in a live try without a key. Hapag-Lloyd and CMA CGM start by themselves as soon as their free keys are in Vercel (Y74); they are not tried with a key yet. Maersk bookings are tracked by Maersk itself. For COSCO, ONE and the other lines staff still enter the milestones, and the order now says so instead of staying silent.
- [ ] **C41 · Follow a real moving container** `grow` `test`
  - Why: only an old MSC container could be tried. It shows that the line answers, not that every step on the way is read correctly.
  - Do: follow one moving container each of MSC, Hapag-Lloyd and CMA CGM until delivery, correct what is read wrongly, and teach our reader the COSCO answer.
  - After: Y74
- [x] **C26 · Phone and keyboard check of the whole console** `grow` `build`
  - Why: the new pages work on the phone; the older ones were made for a desktop.
  - Result: 14 pages are checked in a real browser at phone size and with the keyboard only, at every change from now on. 10 of them had parts outside the phone screen; all are repaired. Deals and opportunities can now be opened with the keyboard. The search at the top and the button "New Deal" did nothing; the search now works and the button is replaced by one that does. A test on a real phone in your hand is still useful.
- [x] **C27 · Check the improved buyer search on live results** `grow` `test`
  - Why: contact persons, product range, legal-notice page, local-language search and the country filter are built in our reader and in the app. Nobody has checked yet how good the results are.
  - Do: one scan for two products in three countries, then read 20 companies by hand and repair what is wrong or missing.
  - Result: the buyers and suppliers our last live scans had found were read by hand and the faults repaired. The worst one: the radar compared the price of mannitol with glycerine companies, because the scan list held the wrong code; garlic was searched as onions and coriander as cumin. Now every code has its own search word. Trade fairs, portals and magazines are no longer taken for buyers, page titles no longer for company names, page words no longer for contact persons, and made-up phone numbers and mailboxes of other departments are dropped. Indian exporters found abroad are marked. The product range of a company, which stayed empty before, is now read. Companies already stored are cleaned when they are shown.
- [x] **C28 · Use the last risk facts per company** `grow` `build`
  - Why: company age, bad press and foreign registers are already used in the check. Refused shipments and export-board registration are read by our reader, but the app does not use them.
  - Result: each supplier check now looks for shipments refused abroad in the last two years and, for farm products, whether the supplier is on APEDA's exporter list. Refusals lower the supplier's score and show as a warning before you confirm a match. Today the refusals come from Japan only (31 lots from India in 12 months); the American list needs its address in `FDA_REFUSALS_URL`. The Spices Board and other boards are not read.
- [x] **C29 · Fresher market numbers** `grow` `build`
  - Do: use the lower duty India pays under trade agreements for every market, add Dubai customs data, and ITC Trade Map if its terms allow it.
  - Result: PortLess knows India's 17 agreements in force, with their first day, and the one with the European Union, which is signed but not in force. New since last year: Oman (1 June 2026), the United Kingdom (15 July 2026), New Zealand (20 October 2026). Only an agreement in force lowers the duty in the profit; before, a rate for the European Union would have been believed too early. The papers of an order ask for the right certificate of origin, and the first e-mail tells the buyer the duty it saves when both rates are known. When the European Union's agreement starts, set TRADE_AGREEMENT_IN_FORCE_EU to the date. Left out on purpose: Dubai customs publishes only lists of codes, no import numbers (the United Nations numbers we use cover the Emirates), and the terms of ITC Trade Map forbid use in another program.
- [x] **C30 · Repair or retire weak data readers** `later` `build`
  - Do: importer lists, business directories, local business, food tenders, mandi traders, customs agents, sample couriers.
  - Result: each was tried with real questions. Customs agents: repaired and switched on. Once a week PortLess reads what the customs offices of Mumbai (with Nhava Sheva) and Kolkata publish about the licences of your agents; a suspended agent gets no order and you are told on Telegram. Other ports are not published in a readable way. Sample couriers: repaired; they work as soon as the courier's free key is set (Y75), and until then the sample says what to do. The other five brought nothing useful and are removed. A slow reader whose server stops in the middle is now picked up again instead of being paid for twice.
- [x] **C31 · Combine shipments** `later` `build`
  - Do: orders with the same route and week in one booking; shared containers only after legal advice.
  - Result: orders with the same ports whose ships are wanted within 7 days are found by themselves, and your forwarders are asked once for one price for all of them. Customs & Freight shows that price next to what the orders cost alone, and the Today page tells you when it saves money. One click gives all orders to that forwarder. Every order keeps its own containers, bill of lading and costs. News of the ship reaches all of them; a delivery counts only for its own order. Two buyers never share a container: that stays out until a lawyer has looked at it. It works with forwarders by e-mail, so it needs at least one forwarder on the list; a booking directly with Maersk stays one per order.
- [ ] **C32 · Prices in the buyer's currency** `later` `build`
  - After: Y17
- [x] **C33 · Example trades with real numbers** `grow` `test`
  - Why: five worked trades, used for training, tests and the pilot.
  - Result: docs/operations/EXAMPLE_TRADES.md. Rice, turmeric, shrimp, groundnuts from two suppliers and psyllium husk, each with all costs, the lowest price and what is left for you. Purchase prices follow published price levels of December 2026. Buyer prices are assumptions and freight is an estimate. A test sends the money of each trade through the escrow to the end. Writing them showed a costly fault, now repaired: freight for light goods was estimated too low (about 80 USD per tonne for psyllium to the US), so our lowest price was too low. Enter in the Catalogue how many tonnes of a light product fit in a 20-foot box.
- [x] **C34 · Keep the code healthy** `later` `test`
  - Do: test coverage back to 95 %, type checks on the money parts, tests that the tests catch mistakes, a test system next to the live one, a short report per release, a test for every bug fixed.
  - Result: the tests now run 97 % of the code (it was 93 %; the goal was 95 %), and a change that lowers it below 96 % is stopped. The types of the 39 files that handle money are checked at every change. Once a week the computer puts small mistakes into the money code, and the tests must notice at least 80 % of them: the first try noticed only 46 %. After leaving out places where a mistake changes nothing and writing about 110 exact tests it is 85 %. Each release gets a short report of what changed, on the page of its check in GitHub. Writing the tests showed 14 faults. All are repaired and each has its own test. The costly ones: a refusal ("we regret we can not go ahead", "not accepted") could be read as a yes, "not delivered" could be read as delivered, and with several suppliers the bank account check was missing. The second copy of the app for trying things out is prepared, but it runs only after you set it up (Y76).
- [x] **C35 · One view of errors** `grow` `build`
  - Why: warnings reach Telegram, but there is no picture of error rates per partner.
  - Result: System Health has a card "Calls that failed". It shows each partner, how many calls failed in 24 hours, the last 7 days and the last error. Telegram tells you once a day when a partner you need fails most of the time. Counting started with this version, so the card fills up over the first days.
- [x] **C36 · Better knowledge search** `later` `build`
  - Do: let the shared knowledge service find relations between companies and products with the model instead of fixed patterns.
  - Result: every reply of a company in your directory, and every note you write about one, is now read once by the model: what it buys, sells, makes or has stopped, whom it supplies and which certificates it holds. Only what really stands in the text is kept, with its sentence, under "In its own words" on the company's profile. A new product is added to the company, so the next search for that product finds it at no cost, and the profile proposes the next order. The same sentences go to the shared knowledge service, which connects companies and products. Prices, approvals and payments never use it. Tried with the real model on made-up e-mails.

# Already built

- **Finding trades:** scans, a radar ranked by expected profit with real prices, company checks, buyer and supplier list, prospect desk.
- **Selling and buying:** first e-mails, price requests, negotiation with a price floor, matching, several suppliers per order, reorders, standing orders, yearly agreements.
- **Papers:** invoice, purchase order and 13 trade documents on one design, compared with each other and with the files partners send.
- **Money:** staged escrow, two-person approval, payout limits, part of the money back when less is loaded or part of the goods is bad, books in Tally and Zoho layout, daily comparison with the providers.
- **Goods:** inspection, booking, tracking, customs hand-over, insurance of every shipment, demurrage warnings.
- **Rules:** export policy, blocked countries, sanctions, country profiles, watch on new notices.
- **People:** console, Today page, Telegram approvals, limits per deal, private pages for buyers, suppliers, customs agents and forwarders, request page, three more languages.
- **Safety:** Kill Switch, audit log, recovery of half-done work, warnings, rate limits, 7,000 automatic tests.

# Apify actors in PortLess

Every Apify actor the app knows, what it is for, and whether it runs. All belong to our own Apify account (`rich_minds`). Checked on 2027-01-01 against the code; `tests/test_actor_list.py` fails when this list and the code differ.

| Group | Actors |
|---|---:|
| Switched on | 20 |
| Connected, but refused by the Apify plan | 1 |
| **Total** | **21** |

"Switched on" means the app starts it by itself when `APIFY_TOKEN` is set, inside the daily limits (`APIFY_MAX_RUNS_PER_DAY`, `APIFY_MAX_USD_PER_DAY`).

## Switched on

| Actor | What it brings | Step of the trade | Code name |
|---|---|---|---|
| `export-market-finder-ai` | Demand per market and the price paid there (UN Comtrade) | Find markets that pay | `EXPORT_MARKET_FINDER` |
| `company-contact-finder-ai` | Buyers and suppliers by web search; website, checked e-mail and phone of a company | Find buyers and suppliers | `COMPANY_CONTACT_FINDER` |
| `india-b2b-suppliers-ai` | Indian suppliers with asking prices | Find suppliers, real buying price | `INDIA_B2B_SUPPLIERS` |
| `india-exporter-registries-ai` | Exporters in the official Indian registers; also checks one registration | Find and check suppliers | `INDIA_EXPORTER_REGISTRIES`, `INDIA_EXPORTER_REGISTRIES_LIST` |
| `trade-association-members-ai` | Members of trade associations | Find buyers and suppliers | `TRADE_ASSOCIATION_MEMBERS` |
| `trade-fair-exhibitors-ai` | Exhibitors of trade fairs | Find buyers and suppliers | `TRADE_FAIR_EXHIBITORS` |
| `buy-leads-ai` | Open buying requests | Find buyers | `BUY_LEADS` |
| `customs-broker-directory-ai` | Notices of the customs offices of Mumbai and Kolkata about a customs agent's licence, by licence number, once a week | Check your customs agents | `CUSTOMS_BROKERS` |
| `counterparty-check-ai` | Sanctions lists, company number (LEI), EU VAT number | Check a company | `COUNTERPARTY_CHECK` |
| `email-list-qualifier-ai` | Whether an e-mail address can receive mail | Check a company | `EMAIL_LIST_QUALIFIER` |
| `country-risk-feed-ai` | Country risk rating, where the escrow firms work, document rules | Check a country | `COUNTRY_RISK_FEED` |
| `india-export-stats-ai` | What India exports, where to and at what price | Profit on the radar | `INDIA_EXPORT_STATS` |
| `export-incentives-ai` | RoDTEP and duty drawback per HS code | Profit on the radar | `EXPORT_INCENTIVES` |
| `import-tariff-lookup-ai` | US import duty on Indian goods | Profit on the radar | `IMPORT_TARIFF_LOOKUP` |
| `india-trade-portal-ai` | Import duty, trade agreements and rules per market | Profit and rules | `INDIA_TRADE_PORTAL` |
| `freight-rate-index-ai` | Weekly container price index per region | Profit on the radar | `FREIGHT_RATE_INDEX` |
| `destination-rule-watch-ai` | Food and import rules of the buyer's country | Legal checks | `DESTINATION_RULE_WATCH` |
| `import-refusals-ai` | Shipments refused at the border, by product and exporter | Legal and quality checks | `IMPORT_REFUSALS` |
| `trade-regulation-watch-ai` | New notices of DGFT and Indian customs | Legal checks | `TRADE_REGULATION_WATCH` |
| `import-records-analyzer-ai` | Real US importers from an uploaded customs file: yearly tonnes, last arrival, and the exporters they buy from now. Starts only when you upload a file (Buyers & Suppliers, "Import customs records") | Find buyers | `IMPORT_RECORDS_ANALYZER` |

## Connected, but refused by the Apify plan

| Actor | What it brings | What is missing | Code name |
|---|---|---|---|
| `multi-carrier-tracking-ai` | Where a container or a sample parcel is | MSC works without a key; Hapag-Lloyd and CMA CGM need their free keys (Y74). Maersk bookings are tracked by Maersk itself; for other lines staff enter the milestones. Sample parcels need the free key of DHL, FedEx or UPS (Y75) | `CARRIER_TRACKING`, `COURIER_TRACKING` |

Five actors were tried live on 2027-01-01 and taken out, because they bring no buyer or supplier you could write to: importer lists (words of a web page such as "Card Payments" instead of companies), business directories (Austria only, no product filter), local business (beauty and leather wholesalers), food tenders (orders already given to somebody else) and mandi traders (needs a list that must be bought).

Three older actors (US importers, Alibaba buying requests, Indian supplier finder) were replaced by `company-contact-finder-ai`; their code was removed on 2026-12-31. The two planned actors for US import records and competitor customers are not needed any more: `import-records-analyzer-ai` does both.

# How to keep this up to date

- **You:** open `TRACKER.html` in a browser and tick what is done. The ticks stay in that browser. Press "Copy my changes" and paste them to Claude, who updates both files.
- **Claude:** `python -X utf8 scripts/tracker.py done Y01 C03` marks tasks and rebuilds the page, `open Y01` takes a mark back, `build` rebuilds after an edit. A test fails when the page and this file differ.
- **Old lists:** `todo`, `todo1.txt`, `needed/todo` and `PRODUCTION_TRACKER.md` were merged here on 2026-12-31. Their full wording is in the git history: `git show a6a7d75:todo`. Detailed instructions for the data readers that are still missing are in `docs/integrations/APIFY_ACTORS_TO_BUILD.md`.
