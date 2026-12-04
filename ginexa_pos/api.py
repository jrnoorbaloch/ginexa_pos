"""Sync API for the Ginexa POS desktop app.

Two kinds of callers:

* An ERPNext user logged in with email + password (session cookie). Only used on first
  start of a PC: ``get_pos_profiles`` and ``register_device``.
* A registered device, authenticated with ``Authorization: token <api_key>:<api_secret>``
  of its own device user. Used by the background sync every minute.

Every write is idempotent: the desktop app generates a GUID (``offline_id``) for each
sale / shift, and a retry of an upload that already reached the server returns the
existing document instead of creating a duplicate.
"""

import json
from datetime import timedelta

import frappe
from frappe import _
from frappe.utils import cint, flt, get_datetime, now_datetime
from frappe.utils.nestedset import get_descendants_of

API_VERSION = 1
# Pulls overlap the previous one by this much so records committed late are not missed.
PULL_OVERLAP = timedelta(minutes=2)
MANAGER_ROLES = {"System Manager", "Accounts Manager", "Sales Manager"}
DEVICE_ROLES = ["Accounts User", "Sales User", "Stock User"]


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _parse(value):
    if isinstance(value, str):
        return json.loads(value) if value else None
    return value


def _require_login():
    if frappe.session.user == "Guest":
        frappe.throw(_("Please login first"), frappe.AuthenticationError)


def _allowed_profiles(user):
    profiles = frappe.get_all(
        "POS Profile",
        filters={"disabled": 0},
        fields=["name", "company", "warehouse", "currency", "selling_price_list"],
        order_by="name asc",
    )
    if MANAGER_ROLES & set(frappe.get_roles(user)):
        return profiles
    allowed = set(frappe.get_all("POS Profile User", filters={"user": user}, pluck="parent"))
    return [p for p in profiles if p.name in allowed]


def _get_device():
    _require_login()
    device = frappe.db.get_value(
        "POS Device",
        {"device_user": frappe.session.user},
        ["name", "device_name", "pos_profile", "enabled", "device_user"],
        as_dict=True,
    )
    if not device:
        frappe.throw(_("This user is not a registered POS device"), frappe.PermissionError)
    if not device.enabled:
        frappe.throw(_("This POS device has been disabled in ERPNext"), frappe.PermissionError)
    return device


def _touch(device):
    frappe.db.set_value("POS Device", device.name, "last_sync", now_datetime(), update_modified=False)


def _split_datetime(value):
    dt = get_datetime(value)
    return dt.date(), dt.time().replace(microsecond=0)


# ---------------------------------------------------------------------------
# first-time setup (called with the ERPNext user's own session)
# ---------------------------------------------------------------------------


@frappe.whitelist()
def get_pos_profiles():
    _require_login()
    user = frappe.session.user
    return {
        "api_version": API_VERSION,
        "user": user,
        "full_name": frappe.utils.get_fullname(user),
        "profiles": _allowed_profiles(user),
    }


@frappe.whitelist(methods=["POST"])
def register_device(device_id, device_name, pos_profile, app_version=None):
    _require_login()
    caller = frappe.session.user
    # registering creates a user with API keys, so only managers may do it (not every cashier on the profile)
    if not MANAGER_ROLES & set(frappe.get_roles(caller)):
        frappe.throw(_("Only a System Manager, Accounts Manager or Sales Manager can register a POS device"), frappe.PermissionError)
    if pos_profile not in {p.name for p in _allowed_profiles(caller)}:
        frappe.throw(_("You are not allowed to use POS Profile {0}").format(pos_profile), frappe.PermissionError)

    device_id = (device_id or "").strip().lower()
    if len(device_id) < 8:
        frappe.throw(_("Invalid device id"))

    profile = frappe.get_doc("POS Profile", pos_profile)
    email = f"pos-{device_id.replace('-', '')[:16]}@ginexa.device"

    # 1. dedicated ERPNext user for this PC
    if frappe.db.exists("User", email):
        user = frappe.get_doc("User", email)
    else:
        user = frappe.new_doc("User")
        user.email = email
        user.first_name = f"POS {device_name}"[:140]
        user.user_type = "System User"
        user.send_welcome_email = 0
        user.flags.no_welcome_mail = True
    user.enabled = 1
    existing_roles = {r.role for r in user.get("roles")}
    for role in DEVICE_ROLES:
        if role not in existing_roles and frappe.db.exists("Role", role):
            user.append("roles", {"role": role})
    api_secret = frappe.generate_hash(length=24)
    user.api_key = user.api_key or frappe.generate_hash(length=15)
    user.api_secret = api_secret
    user.flags.ignore_permissions = True
    user.save() if not user.is_new() else user.insert()

    # 2. device user must be allowed on the POS Profile
    if email not in {u.user for u in profile.get("applicable_for_users")}:
        profile.append("applicable_for_users", {"user": email, "default": 1})
        profile.flags.ignore_permissions = True
        profile.save()

    # 3. device record
    if frappe.db.exists("POS Device", device_id):
        device = frappe.get_doc("POS Device", device_id)
    else:
        device = frappe.new_doc("POS Device")
        device.device_id = device_id
    device.device_name = device_name
    device.pos_profile = pos_profile
    device.device_user = email
    device.registered_by = caller
    device.app_version = app_version
    device.enabled = 1
    device.flags.ignore_permissions = True
    device.save()

    frappe.db.commit()
    return {
        "device_id": device_id,
        "device_user": email,
        "api_key": user.api_key,
        "api_secret": api_secret,
        "pos_profile": pos_profile,
        "company": profile.company,
        "server_time": str(now_datetime()),
    }


# ---------------------------------------------------------------------------
# device calls (token auth)
# ---------------------------------------------------------------------------


@frappe.whitelist()
def ping():
    device = _get_device()
    return {"server_time": str(now_datetime()), "device": device.name, "pos_profile": device.pos_profile, "api_version": API_VERSION}


@frappe.whitelist()
def pull(since=None):
    """Return everything the POS needs, changed since ``since`` (full data when empty)."""
    device = _get_device()
    profile = frappe.get_doc("POS Profile", device.pos_profile)
    server_time = now_datetime()
    since_dt = get_datetime(since) - PULL_OVERLAP if since else None

    def modified_filter(filters):
        if since_dt:
            filters["modified"] = [">=", since_dt]
        return filters

    # item groups allowed by the profile (with all their children)
    allowed_groups = None
    if profile.get("item_groups"):
        allowed_groups = set()
        for row in profile.item_groups:
            allowed_groups.add(row.item_group)
            allowed_groups.update(get_descendants_of("Item Group", row.item_group) or [])

    group_filters = {}
    if allowed_groups is not None:
        group_filters["name"] = ["in", list(allowed_groups)]
    item_groups = frappe.get_all(
        "Item Group",
        filters=modified_filter(group_filters),
        fields=["name", "parent_item_group", "is_group"],
        order_by="lft asc",
    )

    item_filters = {"is_sales_item": 1, "has_variants": 0}
    if allowed_groups is not None:
        item_filters["item_group"] = ["in", list(allowed_groups)]
    items = frappe.get_all(
        "Item",
        filters=modified_filter(item_filters),
        fields=["name as item_code", "item_name", "item_group", "stock_uom", "image", "disabled", "is_stock_item", "description",
                "has_batch_no", "has_serial_no", "has_expiry_date"],
        order_by="item_name asc",
    )

    item_codes = [i.item_code for i in items]
    barcodes = []
    if item_codes:
        barcodes = frappe.get_all(
            "Item Barcode",
            filters={"parent": ["in", item_codes], "parenttype": "Item"},
            fields=["parent as item_code", "barcode", "uom"],
        )

    price_list = profile.selling_price_list or frappe.db.get_single_value("Selling Settings", "selling_price_list")
    prices = []
    if price_list:
        price_filters = {"price_list": price_list, "customer": ["is", "not set"]}
        if allowed_groups is not None and not since_dt:
            # full pull: only prices of items this profile can sell
            price_filters["item_code"] = ["in", item_codes or [""]]
        prices = frappe.get_all(
            "Item Price",
            filters=modified_filter(price_filters),
            fields=["item_code", "uom", "price_list_rate", "valid_from", "valid_upto"],
        )

    customer_filters = {}
    if profile.get("customer_groups"):
        groups = set()
        for row in profile.customer_groups:
            groups.add(row.customer_group)
            groups.update(get_descendants_of("Customer Group", row.customer_group) or [])
        customer_filters["customer_group"] = ["in", list(groups)]
    customers = frappe.get_all(
        "Customer",
        filters=modified_filter(customer_filters),
        fields=["name", "customer_name", "customer_group", "mobile_no", "email_id", "disabled"],
    )

    payments = []
    for row in profile.get("payments"):
        payments.append(
            {
                "mode_of_payment": row.mode_of_payment,
                "default": cint(row.default),
                "type": frappe.db.get_value("Mode of Payment", row.mode_of_payment, "type") or "General",
                "idx": row.idx,
            }
        )

    taxes = []
    if profile.get("taxes_and_charges"):
        template = frappe.get_doc("Sales Taxes and Charges Template", profile.taxes_and_charges)
        for row in template.taxes:
            taxes.append(
                {
                    "idx": row.idx,
                    "charge_type": row.charge_type,
                    "account_head": row.account_head,
                    "description": row.description,
                    "rate": flt(row.rate),
                    "included_in_print_rate": cint(row.included_in_print_rate),
                }
            )

    deleted = []
    if since_dt:
        deleted = frappe.get_all(
            "Deleted Document",
            filters={"deleted_doctype": ["in", ["Item", "Item Price", "Customer", "Item Group"]], "creation": [">=", since_dt]},
            fields=["deleted_doctype as doctype", "deleted_name as name", "data"],
        )
        for d in deleted:
            # Item Price is named by hash; give the client item_code + uom to remove it.
            if d.doctype == "Item Price":
                try:
                    data = json.loads(d.data or "{}")
                    if data.get("price_list") != price_list:
                        d.doctype = None
                    d.item_code = data.get("item_code")
                    d.uom = data.get("uom")
                except Exception:
                    d.doctype = None
            d.pop("data", None)
        deleted = [d for d in deleted if d.doctype]

    # deals / combos: Product Bundles of items this profile sells (small list, always sent in full)
    bundles = []
    bundle_filters = {"disabled": 0}
    if allowed_groups is not None:
        allowed_items = frappe.get_all("Item", filters={"item_group": ["in", list(allowed_groups)]}, pluck="name")
        bundle_filters["new_item_code"] = ["in", allowed_items or [""]]
    for b in frappe.get_all("Product Bundle", filters=bundle_filters, fields=["name", "new_item_code"]):
        rows = frappe.get_all(
            "Product Bundle Item",
            filters={"parent": b.name, "parenttype": "Product Bundle"},
            fields=["item_code", "qty", "description"],
            order_by="idx asc",
        )
        bundles.append({
            "item_code": b.new_item_code,
            "items": [{"item_code": r.item_code, "item_name": frappe.get_cached_value("Item", r.item_code, "item_name"), "qty": flt(r.qty)} for r in rows],
        })

    stock, batches, serials, stock_items = _stock(profile, since_dt)

    company = frappe.get_cached_doc("Company", profile.company)
    settings = {
        "pos_profile": profile.name,
        "company": profile.company,
        "company_name": company.company_name,
        "company_tax_id": company.tax_id,
        "currency": profile.currency or company.default_currency,
        "currency_symbol": frappe.db.get_value("Currency", profile.currency or company.default_currency, "symbol"),
        "warehouse": profile.warehouse,
        "price_list": price_list,
        "default_customer": profile.customer,
        "update_stock": cint(profile.update_stock),
        "disable_rounded_total": cint(profile.disable_rounded_total),
        "allow_discount_change": cint(profile.allow_discount_change),
        "allow_rate_change": cint(profile.allow_rate_change),
        "taxes_and_charges": profile.taxes_and_charges,
        "device_name": device.device_name,
        "allow_partial_payment": cint(profile.get("allow_partial_payment")),
        "company_address": _company_address(profile.company),
        "company_phone": company.get("phone_no"),
        "company_email": company.get("email"),
    }

    _touch(device)
    frappe.db.commit()
    return {
        "api_version": API_VERSION,
        "server_time": str(server_time),
        "full": not since_dt,
        "settings": settings,
        "item_groups": item_groups,
        "items": items,
        "barcodes": barcodes,
        "prices": prices,
        "customers": customers,
        "payments": payments,
        "taxes": taxes,
        "deleted": deleted,
        "stock": stock,
        "batches": batches,
        "serials": serials,
        # incremental pull: the items whose stock / batches / serials are sent (the client replaces only those)
        "stock_items": None if not since_dt else stock_items,
        "bundles": bundles,
    }


@frappe.whitelist(methods=["POST"])
def open_shift(offline_id, opening_amount=0, period_start=None, cashier=None):
    device = _get_device()
    existing = frappe.db.get_value("POS Opening Entry", {"ginexa_offline_id": offline_id}, "name")
    if existing:
        return {"name": existing, "offline_id": offline_id, "existing": True}

    profile = frappe.get_doc("POS Profile", device.pos_profile)
    start = get_datetime(period_start) if period_start else now_datetime()
    cash_mode = _cash_mode(profile)

    doc = frappe.new_doc("POS Opening Entry")
    doc.period_start_date = start
    doc.posting_date = start.date()
    doc.company = profile.company
    doc.pos_profile = profile.name
    doc.user = frappe.session.user
    doc.ginexa_offline_id = offline_id
    doc.ginexa_device = device.name
    doc.ginexa_cashier = cashier
    for row in profile.payments:
        doc.append(
            "balance_details",
            {"mode_of_payment": row.mode_of_payment, "opening_amount": flt(opening_amount) if row.mode_of_payment == cash_mode else 0},
        )
    doc.flags.ignore_permissions = True
    doc.insert()
    doc.submit()
    frappe.db.commit()
    return {"name": doc.name, "offline_id": offline_id, "existing": False}


@frappe.whitelist(methods=["POST"])
def push_invoices(invoices):
    """Create + submit POS Invoices. Returns one result per invoice; never fails the whole batch."""
    device = _get_device()
    invoices = _parse(invoices) or []
    profile = frappe.get_doc("POS Profile", device.pos_profile)
    results = []
    for inv in invoices:
        offline_id = inv.get("offline_id")
        try:
            existing = frappe.db.get_value("POS Invoice", {"ginexa_offline_id": offline_id}, ["name", "docstatus"], as_dict=True)
            if existing and existing.docstatus == 1:
                results.append({"offline_id": offline_id, "ok": True, "name": existing.name, "existing": True})
                continue
            if existing and existing.docstatus == 0:
                # a previous attempt inserted but failed to submit
                frappe.delete_doc("POS Invoice", existing.name, ignore_permissions=True, force=True)

            frappe.db.savepoint("ginexa_invoice")
            name = _create_invoice(inv, profile, device)
            frappe.db.commit()
            results.append({"offline_id": offline_id, "ok": True, "name": name, "existing": False})
        except Exception as e:
            error = _clean_error(e)
            traceback = frappe.get_traceback()
            frappe.db.rollback(save_point="ginexa_invoice")
            frappe.clear_messages()
            frappe.log_error(title=f"Ginexa POS invoice {offline_id}", message=traceback)
            results.append({"offline_id": offline_id, "ok": False, "error": error})
    _touch(device)
    frappe.db.commit()
    return {"results": results, "server_time": str(now_datetime())}


@frappe.whitelist(methods=["POST"])
def close_shift(offline_id, opening_offline_id, closing_amounts=None, cashier=None):
    device = _get_device()
    existing = frappe.db.get_value("POS Closing Entry", {"ginexa_offline_id": offline_id, "docstatus": 1}, "name")
    if existing:
        return {"name": existing, "offline_id": offline_id, "existing": True}

    opening_name = frappe.db.get_value("POS Opening Entry", {"ginexa_offline_id": opening_offline_id}, "name")
    if not opening_name:
        frappe.throw(_("Opening entry for shift {0} has not been synced yet").format(opening_offline_id))
    opening = frappe.get_doc("POS Opening Entry", opening_name)
    if opening.status != "Open":
        closed = frappe.db.get_value("POS Closing Entry", {"pos_opening_entry": opening_name, "docstatus": 1}, "name")
        return {"name": closed, "offline_id": offline_id, "existing": True}

    from erpnext.accounts.doctype.pos_closing_entry.pos_closing_entry import make_closing_entry_from_opening

    closing = make_closing_entry_from_opening(opening)
    amounts = {row.get("mode_of_payment"): flt(row.get("closing_amount")) for row in (_parse(closing_amounts) or [])}
    for row in closing.payment_reconciliation:
        if row.mode_of_payment in amounts:
            row.closing_amount = amounts[row.mode_of_payment]
        else:
            row.closing_amount = row.expected_amount
        row.difference = flt(row.closing_amount) - flt(row.expected_amount)
    closing.ginexa_offline_id = offline_id
    closing.ginexa_device = device.name
    closing.ginexa_cashier = cashier
    closing.flags.ignore_permissions = True
    closing.insert()
    closing.submit()
    frappe.db.commit()
    return {"name": closing.name, "offline_id": offline_id, "existing": False}


# ---------------------------------------------------------------------------
# invoice building
# ---------------------------------------------------------------------------


def _cash_mode(profile):
    for row in profile.payments:
        if frappe.db.get_value("Mode of Payment", row.mode_of_payment, "type") == "Cash":
            return row.mode_of_payment
    return profile.payments[0].mode_of_payment if profile.payments else None


def _create_invoice(inv, profile, device):
    posting_date, posting_time = _split_datetime(inv.get("posting_datetime"))

    doc = frappe.new_doc("POS Invoice")
    doc.pos_profile = profile.name
    doc.company = profile.company
    doc.customer = inv.get("customer") or profile.customer
    doc.set_posting_time = 1
    doc.posting_date = posting_date
    doc.posting_time = posting_time
    doc.is_pos = 1
    doc.update_stock = cint(profile.update_stock)
    doc.ignore_pricing_rule = 1
    doc.ginexa_offline_id = inv.get("offline_id")
    doc.ginexa_device = device.name
    doc.ginexa_cashier = inv.get("cashier")
    if inv.get("remarks"):
        doc.remarks = inv.get("remarks")
    doc.ginexa_order_type = inv.get("order_type")
    doc.ginexa_table = inv.get("table_no")
    doc.ginexa_guests = cint(inv.get("guests"))
    doc.ginexa_delivery_address = inv.get("delivery_address")
    doc.ginexa_delivery_phone = inv.get("delivery_phone")
    doc.ginexa_rider = inv.get("rider")

    is_return = cint(inv.get("is_return"))
    if is_return:
        doc.is_return = 1
        against = frappe.db.get_value("POS Invoice", {"ginexa_offline_id": inv.get("return_against")}, "name")
        if against:
            doc.return_against = against

    rows = inv.get("items") or []
    if not is_return:
        _check_tickets(rows)
    for row in rows:
        rate = flt(row.get("rate"))
        line = {
            "item_code": row.get("item_code"),
            "qty": flt(row.get("qty")),
            "uom": row.get("uom"),
            "price_list_rate": flt(row.get("price_list_rate")) or rate,
            "discount_percentage": flt(row.get("discount_percentage")),
            "rate": rate,
            "warehouse": profile.warehouse,
            "ginexa_ticket_no": row.get("ticket_no"),
        }
        if row.get("batch_no") or row.get("serial_no"):
            # ERPNext v15 makes the Serial and Batch Bundle from these fields
            line["use_serial_batch_fields"] = 1
            line["batch_no"] = row.get("batch_no")
            line["serial_no"] = row.get("serial_no")
        if row.get("description"):
            line["description"] = row.get("description")
        doc.append("items", line)

    if flt(inv.get("discount_amount")):
        doc.apply_discount_on = "Net Total"
        doc.discount_amount = flt(inv.get("discount_amount"))

    # fills customer details, taxes template, payment rows (with accounts) from the profile
    doc.set_missing_values()
    for item, src in zip(doc.items, rows):
        # set_missing_values may refetch prices; the POS price at sale time wins
        item.rate = flt(src.get("rate"))
        item.price_list_rate = flt(src.get("price_list_rate")) or item.rate
        item.discount_percentage = flt(src.get("discount_percentage"))
        if src.get("description"):
            item.description = src.get("description")
    doc.calculate_taxes_and_totals()

    _apply_payments(doc, inv.get("payments") or [], profile, is_credit=cint(inv.get("is_credit")))

    doc.flags.ignore_permissions = True
    doc.insert()
    doc.submit()
    if doc.flags.ginexa_total_diff:
        doc.add_comment("Comment", _("Ginexa POS total differed from ERPNext total by {0}").format(doc.flags.ginexa_total_diff))
    return doc.name


def _stock(profile, since_dt):
    """
    Stock of the profile warehouse for the POS: quantity per item (minus what submitted POS invoices not yet
    consolidated have sold, when the profile updates stock), batches with expiry and quantity, and active serial
    numbers. A full pull sends everything; an incremental pull only the items whose stock moved since.
    """
    warehouse = profile.warehouse
    if not warehouse:
        return [], [], [], []

    bin_filters = {"warehouse": warehouse}
    if since_dt:
        changed = set(frappe.get_all("Bin", filters={"warehouse": warehouse, "modified": [">=", since_dt]}, pluck="item_code"))
        changed.update(frappe.db.sql_list(
            """SELECT DISTINCT it.item_code FROM `tabPOS Invoice Item` it
               JOIN `tabPOS Invoice` inv ON inv.name = it.parent
               WHERE inv.modified >= %s AND it.warehouse = %s""", (since_dt, warehouse)))
        if not changed:
            return [], [], [], []
        bin_filters["item_code"] = ["in", list(changed)]
    bins = frappe.get_all("Bin", filters=bin_filters, fields=["item_code", "actual_qty"])
    codes = [b.item_code for b in bins]
    if not codes:
        return [], [], [], []

    reserved = {}
    if cint(profile.update_stock):
        for code, qty in frappe.db.sql(
            """SELECT it.item_code, SUM(it.stock_qty) FROM `tabPOS Invoice Item` it
               JOIN `tabPOS Invoice` inv ON inv.name = it.parent
               WHERE inv.docstatus = 1 AND IFNULL(inv.consolidated_invoice, '') = ''
                 AND it.warehouse = %s AND it.item_code IN %s
               GROUP BY it.item_code""", (warehouse, tuple(codes))):
            reserved[code] = flt(qty)
    stock = [{"item_code": b.item_code, "qty": flt(b.actual_qty) - reserved.get(b.item_code, 0)} for b in bins]

    flags = frappe.get_all("Item", filters={"name": ["in", codes]}, fields=["name", "has_batch_no", "has_serial_no"])
    batch_items = [f.name for f in flags if cint(f.has_batch_no)]
    serial_items = [f.name for f in flags if cint(f.has_serial_no)]

    batches = []
    if batch_items:
        qtys = _batch_qtys(warehouse, batch_items)
        if qtys:
            for b in frappe.get_all("Batch", filters={"name": ["in", list(qtys)], "disabled": 0},
                                    fields=["name", "item", "expiry_date"]):
                batches.append({"batch_no": b.name, "item_code": b.item,
                                "expiry_date": str(b.expiry_date) if b.expiry_date else None, "qty": qtys[b.name]})

    serials = []
    if serial_items:
        serials = frappe.get_all("Serial No",
                                 filters={"warehouse": warehouse, "item_code": ["in", serial_items], "status": "Active"},
                                 fields=["name as serial_no", "item_code"])
    return stock, batches, serials, codes


def _batch_qtys(warehouse, item_codes):
    """Batch quantity in the warehouse (> 0 only): v15 Serial and Batch Bundles plus older batch stock ledger rows."""
    args = {"warehouse": warehouse, "items": tuple(item_codes)}
    legacy = """SELECT sle.batch_no, sle.actual_qty AS qty FROM `tabStock Ledger Entry` sle
                WHERE sle.is_cancelled = 0 AND sle.warehouse = %(warehouse)s AND sle.item_code IN %(items)s
                  AND IFNULL(sle.batch_no, '') != ''{no_bundle}"""
    bundles = """SELECT sbe.batch_no, sbe.qty FROM `tabSerial and Batch Entry` sbe
                 JOIN `tabSerial and Batch Bundle` sbb ON sbb.name = sbe.parent
                 WHERE sbb.docstatus = 1 AND sbb.is_cancelled = 0 AND sbb.warehouse = %(warehouse)s
                   AND sbb.item_code IN %(items)s AND IFNULL(sbe.batch_no, '') != ''"""
    try:
        rows = frappe.db.sql(
            f"""SELECT batch_no, SUM(qty) FROM ({bundles} UNION ALL {legacy.format(no_bundle=" AND IFNULL(sle.serial_and_batch_bundle, '') = ''")}) t
                GROUP BY batch_no HAVING SUM(qty) > 0""", args)
    except Exception:
        # before v15 there are no bundles
        rows = frappe.db.sql(
            f"""SELECT batch_no, SUM(qty) FROM ({legacy.format(no_bundle="")}) t GROUP BY batch_no HAVING SUM(qty) > 0""", args)
    return {r[0]: flt(r[1]) for r in rows}


def _check_tickets(rows):
    """Ticket mode: a pre-printed ticket may be sold only once (net of refunds), on any POS of the site."""
    for row in rows:
        ticket = row.get("ticket_no")
        if not ticket or flt(row.get("qty")) <= 0:
            continue
        sold = frappe.db.sql(
            """
            SELECT COALESCE(SUM(item.qty), 0)
              FROM `tabPOS Invoice Item` item JOIN `tabPOS Invoice` inv ON inv.name = item.parent
             WHERE item.ginexa_ticket_no = %s AND inv.docstatus = 1
            """,
            ticket,
        )[0][0]
        if flt(sold) > 0:
            frappe.throw(_("Ticket {0} was already sold").format(ticket))


def _apply_payments(doc, payments, profile, is_credit=0):
    from erpnext.accounts.doctype.sales_invoice.sales_invoice import get_bank_cash_account

    for row in doc.payments:
        row.amount = 0
        row.base_amount = 0

    for p in payments:
        mode = p.get("mode_of_payment")
        amount = flt(p.get("amount"))
        row = next((r for r in doc.payments if r.mode_of_payment == mode), None)
        if not row:
            account = get_bank_cash_account(mode, doc.company).get("account")
            row = doc.append("payments", {"mode_of_payment": mode, "account": account})
        row.amount = flt(row.amount) + amount

    # The POS computed totals offline; small rounding / tax differences against ERPNext's own
    # calculation must not block the upload, so the cash (or first) payment absorbs them.
    due = flt(doc.rounded_total) if not cint(doc.disable_rounded_total) and doc.rounded_total else flt(doc.grand_total)
    paid = sum(flt(r.amount) for r in doc.payments)
    diff = flt(due - paid, doc.precision("grand_total"))
    if is_credit and diff > 0:
        # credit sale: the unpaid part stays outstanding on the customer (POS Profile must allow partial payment)
        diff = 0
    if diff:
        cash = _cash_mode(profile)
        target = next((r for r in doc.payments if r.mode_of_payment == cash and flt(r.amount)), None) or next(
            (r for r in doc.payments if flt(r.amount)), doc.payments[0] if doc.payments else None
        )
        if target is None:
            frappe.throw(_("No payment rows on invoice"))
        target.amount = flt(target.amount) + diff
        if abs(diff) > 1:
            doc.flags.ginexa_total_diff = diff

    for row in doc.payments:
        row.base_amount = flt(row.amount) * flt(doc.conversion_rate or 1)
    # keep only used payment rows
    doc.set("payments", [r for r in doc.payments if flt(r.amount)] or doc.payments[:1])
    doc.calculate_taxes_and_totals()


def _company_address(company):
    try:
        from frappe.contacts.doctype.address.address import get_address_display, get_company_address

        addr = get_company_address(company)
        name = addr.get("company_address") if isinstance(addr, dict) else getattr(addr, "company_address", None)
        if name:
            return frappe.utils.strip_html(get_address_display(name) or "").strip()
    except Exception:
        pass
    return None


# ---------------------------------------------------------------------------
# credit sales: customer balance + payments received at the POS
# ---------------------------------------------------------------------------


@frappe.whitelist()
def customer_balance(customer):
    """Receivable balance of a customer and the documents that are still unpaid.

    POS Invoices become part of a consolidated Sales Invoice when the POS Closing Entry is submitted;
    until then they are listed themselves (and are not in the ledger yet, so they are added to the balance).
    """
    device = _get_device()
    profile = frappe.get_cached_doc("POS Profile", device.pos_profile)
    from erpnext.accounts.utils import get_balance_on

    balance = flt(get_balance_on(party_type="Customer", party=customer, company=profile.company))
    unpaid = frappe.get_all(
        "Sales Invoice",
        filters={"customer": customer, "company": profile.company, "docstatus": 1, "outstanding_amount": [">", 0]},
        fields=["'Sales Invoice' as doctype", "name", "posting_date", "owner", "grand_total", "rounded_total", "outstanding_amount", "remarks"],
        order_by="posting_date, posting_time, name",
        limit_page_length=500,
    )
    pos = frappe.get_all(
        "POS Invoice",
        filters={
            "customer": customer, "company": profile.company, "docstatus": 1, "is_return": 0,
            "status": ["not in", ["Consolidated", "Paid"]], "outstanding_amount": [">", 0],
        },
        fields=["'POS Invoice' as doctype", "name", "posting_date", "owner", "grand_total", "rounded_total", "outstanding_amount", "remarks",
                "ginexa_offline_id as offline_id", "ginexa_cashier as cashier"],
        order_by="posting_date, posting_time, name",
        limit_page_length=500,
    )
    for d in unpaid + pos:
        d.posting_date = str(d.posting_date) if d.posting_date else None
        d.grand_total = flt(d.rounded_total) or flt(d.grand_total)
        d.pop("rounded_total", None)
    balance += sum(flt(d.outstanding_amount) for d in pos)
    _touch(device)
    frappe.db.commit()
    return {"customer": customer, "balance": balance, "unpaid": unpaid + pos}


@frappe.whitelist(methods=["POST"])
def receive_payments(payments):
    """Payments taken at the POS against credit sales → submitted Payment Entries (idempotent by offline id)."""
    device = _get_device()
    payments = _parse(payments) or []
    profile = frappe.get_doc("POS Profile", device.pos_profile)
    results = []
    for p in payments:
        offline_id = p.get("offline_id")
        try:
            existing = frappe.db.get_value("Payment Entry", {"ginexa_offline_id": offline_id, "docstatus": 1}, "name")
            if existing:
                results.append({"offline_id": offline_id, "ok": True, "name": existing, "existing": True})
                continue
            frappe.db.savepoint("ginexa_payment")
            name = _create_payment(p, profile, device)
            frappe.db.commit()
            results.append({"offline_id": offline_id, "ok": True, "name": name, "existing": False})
        except Exception as e:
            error = _clean_error(e)
            traceback = frappe.get_traceback()
            frappe.db.rollback(save_point="ginexa_payment")
            frappe.clear_messages()
            frappe.log_error(title=f"Ginexa POS payment {offline_id}", message=traceback)
            results.append({"offline_id": offline_id, "ok": False, "error": error})
    _touch(device)
    frappe.db.commit()
    return {"results": results, "server_time": str(now_datetime())}


def _sales_invoice_for(alloc):
    """Allocation target as a Sales Invoice name (POS Invoices are paid through their consolidated invoice)."""
    doctype, name, offline_id = alloc.get("doctype"), alloc.get("name"), alloc.get("offline_id")
    if doctype == "Sales Invoice" and name:
        return name
    pos_name = name if doctype == "POS Invoice" and name else None
    if not pos_name and offline_id:
        pos_name = frappe.db.get_value("POS Invoice", {"ginexa_offline_id": offline_id}, "name")
    if pos_name:
        return frappe.db.get_value("POS Invoice", pos_name, "consolidated_invoice")
    return None


def _create_payment(p, profile, device):
    from erpnext.accounts.doctype.sales_invoice.sales_invoice import get_bank_cash_account
    from erpnext.accounts.party import get_party_account

    customer = p.get("customer")
    amount = flt(p.get("amount"))
    company = profile.company
    posting_date, _time = _split_datetime(p.get("posting_datetime"))

    name = None
    if amount > 0:
        mode = p.get("mode_of_payment")
        receivable = get_party_account("Customer", customer, company)
        paid_to = get_bank_cash_account(mode, company).get("account")
        currency = frappe.get_cached_value("Company", company, "default_currency")

        pe = frappe.new_doc("Payment Entry")
        pe.payment_type = "Receive"
        pe.company = company
        pe.posting_date = posting_date
        pe.mode_of_payment = mode
        pe.party_type = "Customer"
        pe.party = customer
        pe.paid_from = receivable
        pe.paid_to = paid_to
        pe.paid_from_account_currency = currency
        pe.paid_to_account_currency = frappe.get_cached_value("Account", paid_to, "account_currency") or currency
        pe.paid_amount = amount
        pe.received_amount = amount
        pe.source_exchange_rate = 1
        pe.target_exchange_rate = 1
        pe.reference_no = p.get("offline_id")
        pe.reference_date = posting_date
        pe.remarks = " ".join(x for x in [_("Received at Ginexa POS by {0}.").format(p.get("cashier") or "-"), p.get("note") or ""] if x)
        pe.ginexa_offline_id = p.get("offline_id")
        pe.ginexa_device = device.name
        pe.ginexa_cashier = p.get("cashier")

        left = amount
        targets = []
        if cint(p.get("auto_allocate")):
            for si in frappe.get_all(
                "Sales Invoice",
                filters={"customer": customer, "company": company, "docstatus": 1, "outstanding_amount": [">", 0]},
                fields=["name"],
                order_by="posting_date, posting_time, name",
            ):
                targets.append((si.name, None))
        else:
            for a in p.get("allocations") or []:
                si = _sales_invoice_for(a)
                if si:
                    targets.append((si, flt(a.get("amount"))))
        seen = set()
        for si_name, wanted in targets:
            if left <= 0 or si_name in seen:
                continue
            seen.add(si_name)
            si = frappe.db.get_value("Sales Invoice", si_name, ["outstanding_amount", "grand_total", "rounded_total", "docstatus"], as_dict=True)
            if not si or si.docstatus != 1 or flt(si.outstanding_amount) <= 0:
                continue
            alloc = min(left, flt(si.outstanding_amount), wanted if wanted else left)
            if alloc <= 0:
                continue
            pe.append("references", {
                "reference_doctype": "Sales Invoice",
                "reference_name": si_name,
                "total_amount": flt(si.rounded_total) or flt(si.grand_total),
                "outstanding_amount": flt(si.outstanding_amount),
                "allocated_amount": alloc,
            })
            left -= alloc
        # whatever is not allocated stays as an advance on the customer (reconciled later)
        pe.setup_party_account_field()
        pe.set_missing_values()
        pe.set_amounts()
        pe.flags.ignore_permissions = True
        pe.insert()
        pe.submit()
        name = pe.name

    if cint(p.get("use_balance")):
        _reconcile_customer(customer, company)
    return name or _("Reconciled")


def _reconcile_customer(customer, company):
    """Uses the customer's advances / unallocated payments against unpaid invoices (Payment Reconciliation)."""
    from erpnext.accounts.party import get_party_account

    try:
        pr = frappe.get_doc("Payment Reconciliation")
        pr.company = company
        pr.party_type = "Customer"
        pr.party = customer
        pr.receivable_payable_account = get_party_account("Customer", customer, company)
        pr.get_unreconciled_entries()
        if not pr.invoices or not pr.payments:
            return
        pr.allocate_entries(frappe._dict(
            invoices=[i.as_dict() for i in pr.invoices],
            payments=[x.as_dict() for x in pr.payments],
        ))
        if pr.allocation:
            pr.reconcile()
    except Exception:
        frappe.log_error(title=f"Ginexa POS reconcile {customer}", message=frappe.get_traceback())


def _clean_error(e):
    msg = str(e) or e.__class__.__name__
    try:
        parts = []
        for m in frappe.local.message_log or []:
            if isinstance(m, str):
                m = json.loads(m)
            parts.append(m.get("message", "") if isinstance(m, dict) else str(m))
        msg = "; ".join(p for p in parts if p) or msg
    except Exception:
        pass
    return frappe.utils.strip_html(msg)[:1000]
