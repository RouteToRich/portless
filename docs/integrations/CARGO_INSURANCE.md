# Cargo insurance

PortLess insures the goods when it sells CIF, CIP, DAP, DPU or DDP. Every such shipment is declared or
insured by itself as soon as it is booked on a ship, always for 110 % of the invoice value and under
Institute Cargo Clauses (A), all risks. Without a certificate the original bill of lading stays with us.

## Which insurer

| Way | Use it | Why |
|---|---|---|
| **Open marine cargo policy from an Indian insurer, through a marine broker** (`INSURANCE_PROVIDER=email`) | Now, for the first trades | One policy covers every shipment of the year. It is an Indian policy, so the legal question below does not arise. None of the Indian insurers we looked at publishes an API for this cover, so PortLess sends each declaration by e-mail and reads the certificate number from the answer. |
| **Redkik** (`INSURANCE_PROVIDER=redkik`) | Recommended for the API, once the question below is answered | Public, current API; cover per shipment, no yearly minimum; licensed insurers and brokers behind it. Connected here and tried on our simulator only. |
| Cargo Insure Online | Worth asking | Has an API for exporters and can keep your own insurer's policy. The description is not public, so it is not connected. |
| Yasmina | No | Needs a Saudi company registration. |

**Ask Redkik before you sign:** does an insurer licensed by India's regulator (IRDAI) stand behind the
policy for an Indian exporter, and is the cover Clauses (A)? Section 2CB of the Insurance Act does not
allow insuring property in India with a foreign insurer without permission; whether export cargo is
excepted is a question for the broker or lawyer. Set `REDKIK_POLICY_CHECKED=true` only with their written
yes. Until then PortLess asks for the price and a person buys.

Cover against a buyer who does not pay is another insurance (ECGC). It has no public API. With the whole
payment in escrow before the goods leave it matters less.

## What happens

1. The goods are booked on a ship (`freight.booked`).
2. **E-mail:** the declaration goes to `INSURER_DECLARATION_EMAIL` with policy, goods, containers, ports,
   ship, invoice value and sum insured. It never names the supplier or our purchase price. The answer on
   the same thread counts only from the insurer's own address, and only when it names a certificate number.
   Anything else goes to a person.
   **Redkik:** quote, comparison with the price of the order, purchase, certificate number. All in one step.
3. The certificate is on the order, on the insurance declaration, and the bill of lading may go out once
   the other conditions are met. With Redkik the real premium replaces the estimate in the books (or enter
   it when you record a certificate by hand).

| Case | What PortLess does |
|---|---|
| The price is above `INSURANCE_MAX_PREMIUM_PCT` of the insured value (default `LANDED_INSURANCE_PCT`, what the order was priced with) | Buys nothing; the daily list shows the price; a money approver can accept it on the deal page |
| The insurer wants changes, offers Clauses (B) or (C), or another currency | Never buys; a person settles it |
| The ship has already left | Redkik: never buys. E-mail: still declares, and asks whether the cover holds |
| The goods are on no list of the insurer | A person; set `REDKIK_COMMODITY_IDS` |
| The insurer does not answer | Tried again every hour, three times, then a person |
| The purchase was cut off in the middle | First asks the insurer whether it went through; never buys twice |
| The insurer must still confirm | Asked every hour |
| The goods move to another booking | The old cover is cancelled and the new ship is declared; the old certificate no longer counts |
| The platform is paused | Nothing is sent or bought |

Staff: card "Cargo insurance" on the deal page. Routes: `GET /deals/{id}/insurance`,
`POST …/insurance/arrange` (`max_premium_usd` = accepted price), `POST …/insurance/declaration`,
`GET …/insurance/certificate`, and the claims.

## Redkik API v2

Read on 2027-01-01 from the published description (`https://sales.app.redkik.com/api/v2/apidoc/`,
QuoteService and UserService).

| Call | Used for |
|---|---|
| `POST /user/oauth/token` `{grant_type: client_credentials, client_id, client_secret}` | Sign-in; renewed once on a 401 |
| `GET /quote/quotes/setup` | The insurer's list of goods |
| `POST /quote/quotes/quote` | The price: goods, insured value, ports (UN/LOCODE), dates, ship, us and the buyer. Amounts come back in cents; `accepted` false with `amendments` means "change this first" |
| `GET /quote/offers/{id}` | The currency of the price |
| `GET /quote/offers/{id}/booking` | Was something already bought on this offer |
| `POST /quote/bookings/purchase` `{offerId}` | The purchase: `reference` (our certificate number) and `status` |
| `GET /quote/bookings/{id}` / `…/certificate` / `PATCH …/cancel` | Later confirmation, the PDF, cancelling |

Not confirmed by the description, to check in the trial: what Redkik counts as the certificate number (we
take `reference`), what it answers when nothing was bought on an offer (we expect 404), how the clauses are
named, and whether `PENDING` means "not insured yet" (we treat it so). No webhook is described.

## Settings

```
INSURANCE_PROVIDER=email            # email | redkik
PORTLESS_MARINE_POLICY / INSURER_DECLARATION_EMAIL
PORTLESS_MARINE_CLAUSES=(A)         # CIF only; changes every paper
REDKIK_CLIENT_ID / REDKIK_CLIENT_SECRET / REDKIK_POLICY_CHECKED / REDKIK_COMMODITY_IDS
REDKIK_POLICY_ID / REDKIK_COVER_TYPE / REDKIK_BASE_URL      # test system: https://staging.app.redkik.com/api/v2
INSURANCE_MAX_PREMIUM_PCT / INSURANCE_DAYS_AFTER_ARRIVAL (30)
INSURANCE_SANDBOX_PROVIDERS / INSURANCE_SANDBOX_URL         # simulator: automation and tests only
```

## Simulator

`services/insurance_sandbox` (`make insurance-sandbox`, port 8017, or in process) answers the calls above
and refuses what the description marks as required. `POST /redkik/_sandbox/play` plays the insurer:
`rate_pct`, `amendments`, `purchase_status`, `clause`, `currency`, `down`, `booking_status`. The automation
worker sets `INSURANCE_SANDBOX_PROVIDERS=redkik`; production readiness fails while it is set.
Code: `shared/orchestration/cargo_cover.py`, `shared/connectors/redkik.py`. Tests: `tests/test_cargo_cover.py`,
cases TC-INS-007 to 009, and the full trade UC-15.
