# ginexa_pos (Frappe app for ERPNext v15)

Server side companion for the **Ginexa POS** Windows app. The POS works offline and uploads its work to
ERPNext as ERPNext's own POS documents.

| On the POS PC | In ERPNext |
|---|---|
| Counter open (opening cash) | **POS Opening Entry** (submitted) |
| Sale | **POS Invoice** (submitted) – customer, items, discounts, taxes, payments |
| Credit sale | POS Invoice with the unpaid part outstanding on the customer |
| Refund | Return **POS Invoice** against the original |
| End of Day › Close register | **POS Closing Entry** (submitted) with the counted amounts; ERPNext consolidates the POS Invoices into a Sales Invoice |
| Credit payments | **Payment Entry** |
| Stock | taken from the POS Profile warehouse when the profile has *Update Stock* |

Cash in / out, cashier cash outs, cash denominations and the POS app's own reports stay on the PC
(cash in / out is part of the counted cash of the closing entry).

## Requirements

* Frappe / ERPNext **v15** (`frappe >=15,<16`, `erpnext >=15,<16`).
* A bench with the site already running ERPNext.

## Install

```bash
# copy the folder to the server (or use a git URL), then:
cd ~/frappe-bench
bench get-app /home/frappe/ginexa_pos          # path to this folder (it is a git repository)
bench --site your.site install-app ginexa_pos
bench --site your.site migrate
bench restart                                  # or: sudo supervisorctl restart all
```

Update later: copy the new version over the folder (or `git pull`), then
`bench --site your.site migrate` and `bench restart`.

## ERPNext setup (once)

1. **POS Profile** (Accounts › POS Profile) for the counter:
   company, warehouse, price list, customer (walk-in), write-off account / cost center,
   **Payment Methods** (e.g. Cash – one set as default; Card …), sales taxes template if you use tax.
   Tick *Update Stock* if the sale should reduce stock. Tick *Allow Partial Payment* for credit sales.
2. Each **Mode of Payment** needs an account for the profile's company.
3. The ERPNext user who registers a PC must be **System Manager**, **Accounts Manager** or **Sales Manager**
   (only these may create device users). The device user gets the roles Accounts User, Sales User and Stock User.
4. On the POS PC: first start (or Settings › General › *Change ERPNext user*) → server URL
   (e.g. `https://erp.example.com`), that user's email and password, choose the POS Profile.
   The password is used once; the PC then gets its own device user and API key.

## What it adds

* **POS Device** doctype – one row per POS PC. Each device gets its own ERPNext system user
  (`pos-<id>@ginexa.device`) with API key/secret, added to the chosen POS Profile.
  To block a PC, untick *Enabled* (its API key stops working).
* Custom fields (created on install / migrate): `ginexa_offline_id`, `ginexa_device`, `ginexa_cashier` on
  POS Invoice, POS Opening Entry, POS Closing Entry and Payment Entry; restaurant fields (order type, table,
  guests, delivery phone / address, rider) on POS Invoice; `ginexa_ticket_no` on POS / Sales Invoice Item.
  The offline id makes every upload idempotent: a document is never created twice.

## API (`ginexa_pos.api`)

| Method | Auth | Purpose |
|---|---|---|
| `get_pos_profiles` | ERPNext user session | POS Profiles the user may use |
| `register_device` | ERPNext user session | Create / refresh the device user and its API keys |
| `ping` | device token | Health check and server time |
| `pull` | device token | Delta download: items, groups, prices, barcodes, bundles, customers, payment methods, taxes, settings, stock / batches / serials |
| `open_shift` | device token | POS Opening Entry (idempotent) |
| `push_invoices` | device token | POS Invoices incl. returns and credit sales (idempotent by offline id) |
| `close_shift` | device token | POS Closing Entry with counted amounts (idempotent) |
| `customer_balance` | device token | Customer ledger balance and unpaid invoices |
| `receive_payments` | device token | Payment Entries for credit payments (idempotent) |

## Troubleshooting

* POS shows *Cannot reach ERPNext server*: check the URL (https), firewall, and that the site answers
  `https://your.site/api/method/ginexa_pos.api.ping` (it answers *not permitted* without a device token – that is fine).
* A sale stays *Error* in the POS Sales History: the error text comes from ERPNext (e.g. missing account on a
  Mode of Payment, item without price, negative stock not allowed). Fix it in ERPNext, then *Retry* in the POS.
* Closing entry waits: it is sent only after every invoice of the day is in ERPNext.
