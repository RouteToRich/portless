# Operator guide

For the trade desk using the PortLess console. One section per screen: what each number means,
where it comes from, and what to do next. Every number is either **firm** (a written quote, a
PI / PO, a settlement) or an **estimate** — the screen says which.

**New here?** Read `EXAMPLE_TRADES.md`: five trades with every cost, the lowest price and what is left.

**Search** at the top of every page: type a product, a company or a deal number and press Enter. On a phone use the
search of the Deal Board. Every page also works on a phone and with the keyboard alone (Tab to move, Enter to open).

## Opportunity Radar

**What it is:** product × market corridors worth trading, ranked by expected profit.

| Number | Means | Comes from |
|---|---|---|
| Expected profit | margin per MT × lot × chance of closing | buyer price − landed cost (supplier FOB + freight + inspection + insurance + escrow fee) |
| Buyer price | what the market pays | buyer quote → price book → national monthly statistics / UN Comtrade (the source and month are shown) |
| Supplier price | what an Indian supplier charges | supplier quote → price book → mandi price + markup → India's export average |
| Chance of closing | how likely a deal is | best pair score, verified buyers, the corridor's own signed / failed record |
| Found by | how the opportunity was found | market statistics, national statistics, directory |
| Flags | data warnings | `price_check_needed` (gap too large to be real), `sources_disagree`, quality flags |

**Next step:** *Rescore* checks the best pairs (costs Apify runs); *Start prospect* opens a deal.
Before spending, look at `GET /trade-min/scan/plan` — which corridors are worth a scan today.

## Prospects desk

**What it is:** every open prospect, what it is worth and whose move it is.

- **Waiting on**: us / buyers / buyer / suppliers, with idle days. *Stalled* after
  `PROSPECT_STALL_DAYS` (5); the sourcing agent then asks more suppliers by itself.
- **Next moves** are ranked: confirm a match, send an offer, push the supplier toward the
  walk-away price, best and final, reconfirm an expiring quote, contact buyers, chase quotes.
- **Match board** per prospect: every buyer × supplier pair with margin, chance and blockers. A
  *specification mismatch* blocks a pair when the buyer and supplier name different values of a
  key attribute (variety, size, packing).
- **Supplier steps**: `GET /deals/{id}/supplier-steps` shows each supplier step done by e-mail
  or by your relay, and whether the relay has evidence attached.

**Next step:** work the top move; park a prospect you are waiting on for a known reason; drop one
that is dead (reason required).

## Buyers & Suppliers

**What it is:** the trading book — every company a scan or a person found.

| Field | Means |
|---|---|
| Stage | new → contacted → replied → interested → quoted → in deal → traded (or declined / do not contact) |
| Score | 0–100 with its reasons: check status, usable e-mail, engagement, past deals, QC record, sources, certificates |
| Check | verified / unverified / failed — sanctions, e-mail, GST / IEC; existence evidence (LEI, VIES, CIN) |
| Products | per product what the company wants / supplies, each fact with its source and date; open questions |
| Volume | "Buys ~X MT/yr" when recorded; otherwise a size band, which is only an estimate |

**Next step:** *Add to prospect*; enter what you heard by phone on the company's products
(staff entries are never overwritten); attach a supplier's papers and mark the bank account
verified before its first payout.

## Deal page

**What it is:** one deal from negotiation to PAID.

- **Money**: sell (PI), buy (PO), profit (realised once settled); the escrow ledger shows funded,
  released, fees, payouts and the supplier's balance.
- **QC / freight / escrow status** columns come only from the provider or your relay.
- **E-mails**: every message to and from both sides with its delivery outcome.
- **Claims**: `GET /deals/{id}/claim-options` after a failed QC or complaint — options with what
  each costs PortLess and the supplier.
- **Documents check**: paste the text of a certificate / invoice / draft B/L to compare it with
  the deal (`POST /deals/{id}/documents/check`).

- **The inspector came for nothing**: record it (`POST /shield-link/qc/{tpo}/not-ready`, with the fee and a new
  date if known). The visit stays in the costs and the next one is booked for the new date.
- **An approval says the deal moved on** (cancelled, refunded, disputed): reject it, or resolve the deal first.
- **The buyer paid too much**: a refund of only the excess is waiting for your approval; the order goes on.
- **Less was loaded than ordered**: PortLess works out the difference from the inspector's weight and asks you once. Approve,
  and the escrow company returns it to the buyer. The supplier is owed only for what was loaded, and both are told.
- **Part of the goods is bad**: the buyer reports it on its page or by e-mail. The rest of the money is held, the buyer is asked
  for the quantity and photos, then you approve an offer. If the buyer agrees, that part goes back and the rest is released. If it
  refuses, is silent for 7 days, or sends no photos within 3 days, it becomes a full dispute. The escrow card of the deal shows it: there you can change the
  quantity, the amount and the supplier's share, or write down what was said on the phone.
- **The inspection during production fails**: the supplier is asked to correct the goods and to name a new date. One more inspection
  is booked for that date and taken off the supplier's payment. The final inspection is booked only after it passes. If it fails
  again, a person decides.
- **The final inspection fails a second time**: you approve what the buyer is offered; the approval names the money that was already
  paid out. The buyer then chooses on its page: these goods for a lower price, goods from another supplier (only when one can take
  over), or cancel. No answer in 7 days is a cancel. A cancel asks you to approve the refund. Money that was paid out before stays
  on the escrow card as "still owed to the buyer" until you record the bank transfer.
- **The buyer clears late**: the invoice and the contract say that the buyer pays these charges. It is reminded before the free days
  end. 7 days after they ended, the order is on your daily list: call the buyer.
- **Ship space**: once the inspection date is fixed you are asked to reserve space. The goods are loaded only after they pass. A
  failed inspection gives the space back; enter the carrier's fee on the card "Ship space before loading".
- **Escrow.com cannot return a part**: pay the buyer from the bank, then record the bank reference on the same card.

- **Several suppliers in one order**: the deal board card lists each supplier with its tonnes and where it stands. Buy price and
  profit count all of them. The card "Several suppliers" on the deal page shows the containers of each supplier. When a
  supplier offered more than this order takes, "Sell the other N MT" opens a prospect for a second buyer. The supplier is asked
  for its price again before anything is promised.

- **Several products in one order**: when you know the buyer and the supplier, press "Trade with several products" on Prospects or
  the Deal Board and paste both price lists. The offers use one average price, and every e-mail says what it means for each
  product. The card "Products in this order" shows what each product earns. Change the list there before the first offer waits for
  your approval. When the goods are loaded, enter the tonnes of every product: the invoice and the customs papers need them, and if
  one product is short, the buyer gets back that product's own price. If a buyer answers with a price for only one product, you read
  the e-mail yourself. An order with a list has one supplier and cannot run as a standing order; "Reorder" repeats it.

**Never** release money outside its approval; if something looks wrong, pause with the Kill
Switch first (see `RUNBOOKS.md`).

## Fewer clicks

- **Deal limits** (deal page). Set a lowest margin and a highest total cost once. PortLess then takes the steps that fit and
  asks only when one does not; the approval says why. Leave the payment limit empty and every payment still asks. Compliance,
  refunds, the buyer's acceptance and anything with a warning always wait for a person. Approvals already waiting when the
  limits are set still need a decision.
- **Standing order** (completed deal, Logistics tab). Pick the rhythm and the next date; the list is on Prospects. Without
  limits each new order still asks at every step. A problem is shown there and sent to Telegram.
- **Colours on System Health.** Green: it has really worked (a real order went through, or the mailbox opens). Amber: set up but
  not proven, or only tried on a test system. Red: refused or down. Trials on our simulators never count.
- **Approve from Telegram** (System Health). Connect the bot once, then each person clicks "Link my Telegram" and presses Start.
  Each press is confirmed with a second one. A lost phone: "Unlink" next to the name.
- **Calls that failed** (System Health). Each partner PortLess talks to, how many calls failed in the last 24 hours and the last
  7 days, and the last error. A partner marked "failing now" needs a look; Telegram tells you once a day.
- **Containers of other shipping lines.** MSC is followed automatically, Hapag-Lloyd and CMA CGM once their free keys are set.
  For any other line the order says that you must enter the milestones yourself.
- **Refused abroad** (Buyers & Suppliers, red mark). A shipment of this supplier was refused at a foreign border in the last two
  years. Ask the supplier what happened before you confirm a match.
- **Connections** (System Health). What is missing for each provider, a check that only signs in, and the webhook address to
  give them.
- **Private pages** (deal page). Every order e-mail carries a link to that company's own page. The buyer reads and accepts the
  invoice, chooses who holds the payment, pays, follows the shipment and accepts the goods. The supplier confirms the order,
  accepts the purchase order, gives the ready date and address, and sends photos and PDFs. An answer there is exact, so the deal
  goes on without you, unless that step is set to "always ask" on Autonomy Settings, limits are exceeded or a compliance
  question is open. Accepted goods still ask you before the last payment. The link is the key: if it went to the wrong person,
  click "New link". Files come from outside: scan a download before you open it.
- **Automation that grows** (Autonomy Settings). After 20 unchanged approvals of the same step on 3 deals, PortLess asks once, on
  Telegram and there, whether it may do that step by itself. Payments and compliance are never offered. One rejection or one
  failure and it asks again.

- **Today** (first page in the menu). Everything that waits for you, the most money first, with a suggestion and an Open button.
  The same list comes with the morning Telegram message, or write `today` to the bot. The suggestion comes from fixed rules; you
  decide. If a part could not be read, the page says which.
- **Files from the other side.** A PDF is compared with the order when it arrives. Only a difference needs you: "Ask to correct
  it" or "Fine as it is". A scan or a photo cannot be compared; look at a scan yourself.
- **Customs agent and forwarders.** Each gets its own link in our e-mail. The agent enters the checklist, the Shipping Bill and the
  clearance; you approve the checklist before it files. Forwarders enter rates; after the inspection, "Take this quote" on the
  deal page asks that one to book.
- **Orders in one booking** (Customs & Freight page). Orders with the same ports whose ships are wanted in the same week are
  priced together by your forwarders; the Today page says so when it saves money. "Take it for all" gives every order to that
  forwarder. Each order keeps its own containers and bill of lading. When one of them fails its inspection afterwards, ask the
  forwarder to take out its containers and whether the price of the others stays. To record a delivery, use the order's own
  container number, because the booking number belongs to several orders.
- **Lower import duty.** India has trade agreements with many countries. An order to one of them needs the certificate of origin
  of that agreement (deal page, papers), or the buyer pays the full duty. With the United Kingdom and Switzerland, Norway and
  Iceland we may declare the origin ourselves.
- **Cargo insurance** (deal page). When we sell CIF, CIP or to the buyer's door, PortLess tells your insurer about the shipment as
  soon as the ship is booked and records the certificate number from the answer. The original bill of lading waits for it. If the
  insurer asks more than the order was priced with, you see the price and decide. Setup and which insurer:
  `docs/integrations/CARGO_INSURANCE.md`.
- **Requests from buyers** (Prospects). Put the page address on your website, signature and business card. A company must confirm
  its mailbox first. A company whose checks are clear becomes a prospect by itself; the rest wait for "Start prospect" or "Refuse".
- **Yearly agreement** (completed deal, Logistics tab). Quantity, rhythm, period and price rule; read the document, then Send. The
  buyer accepts on its page. With a named index, enter its new value before each delivery ("New value"), or the next order waits.
  Have a lawyer read the first one.
- **Languages.** Buyers and suppliers can switch their page to Arabic, Hindi or Tamil; our order e-mails then follow. Invoices and
  agreements stay in English, and the English text counts. Have a native speaker read each language once.

## WhatsApp (optional)

Buyers and suppliers can ask for WhatsApp news on their private page. The message says there is news and carries the link to the
page, no price. Setup, once:

1. At business.facebook.com open a business account and verify it; at developers.facebook.com create an app with WhatsApp and add
   a phone number that is not used in the WhatsApp app.
2. Create a message template named `order_update`, category Utility, language English (`en`), with this body:
   `News on your order {{1}}: {{2}}. Your private page: {{3}} . Reply STOP to get no more messages.`
   Sample values: `DEAL-1234`, `your invoice is ready to read and accept`, and a page link. Wait for Meta's approval.
   For Arabic, Hindi or Tamil add the same template in that language and list the approved ones in `WHATSAPP_TEMPLATE_LANGUAGES`.
3. Create a system user with a permanent token for `whatsapp_business_messaging`. Set `WHATSAPP_ACCESS_TOKEN`,
   `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_APP_SECRET` and a long random `WHATSAPP_VERIFY_TOKEN` on the server and redeploy.
4. System Health > Connections > WhatsApp shows the webhook address. Enter it with the verify token in the app's WhatsApp
   configuration and subscribe to "messages". Then click "Check sign-in".

What people write on WhatsApp arrives as an approval to read; it never accepts anything by itself.
