from frappe.custom.doctype.custom_field.custom_field import create_custom_fields


def _fields():
    offline_id = {
        "fieldname": "ginexa_offline_id",
        "label": "Ginexa Offline ID",
        "fieldtype": "Data",
        "unique": 1,
        "read_only": 1,
        "no_copy": 1,
        "print_hide": 1,
        "insert_after": "pos_profile",
    }
    device = {
        "fieldname": "ginexa_device",
        "label": "Ginexa POS Device",
        "fieldtype": "Link",
        "options": "POS Device",
        "read_only": 1,
        "no_copy": 1,
        "print_hide": 1,
        "insert_after": "ginexa_offline_id",
    }
    cashier = {
        "fieldname": "ginexa_cashier",
        "label": "Ginexa Cashier",
        "fieldtype": "Data",
        "read_only": 1,
        "no_copy": 1,
        "insert_after": "ginexa_device",
    }
    order_type = {
        "fieldname": "ginexa_order_type",
        "label": "Order Type",
        "fieldtype": "Select",
        "options": "\nDine-in\nTakeaway\nDelivery",
        "read_only": 1,
        "no_copy": 1,
        "insert_after": "ginexa_cashier",
    }
    restaurant = [
        order_type,
        {"fieldname": "ginexa_table", "label": "Table", "fieldtype": "Data", "read_only": 1, "no_copy": 1, "insert_after": "ginexa_order_type"},
        {"fieldname": "ginexa_guests", "label": "Guests", "fieldtype": "Int", "read_only": 1, "no_copy": 1, "insert_after": "ginexa_table"},
        {"fieldname": "ginexa_delivery_phone", "label": "Delivery Phone", "fieldtype": "Data", "read_only": 1, "no_copy": 1, "insert_after": "ginexa_guests"},
        {"fieldname": "ginexa_delivery_address", "label": "Delivery Address", "fieldtype": "Small Text", "read_only": 1, "no_copy": 1, "insert_after": "ginexa_delivery_phone"},
        {"fieldname": "ginexa_rider", "label": "Rider", "fieldtype": "Data", "read_only": 1, "no_copy": 1, "insert_after": "ginexa_delivery_address"},
    ]
    ticket = {
        "fieldname": "ginexa_ticket_no",
        "label": "Ticket No",
        "fieldtype": "Data",
        "read_only": 1,
        "no_copy": 1,
        "search_index": 1,
        "insert_after": "item_name",
    }
    return {
        "POS Invoice": [offline_id, device, cashier] + restaurant,
        "POS Invoice Item": [ticket],
        "Sales Invoice Item": [ticket],
        "POS Opening Entry": [offline_id, device, cashier],
        "POS Closing Entry": [offline_id, device, cashier],
        "Payment Entry": [dict(offline_id, insert_after="mode_of_payment"), device, cashier],
    }


def after_install():
    create_custom_fields(_fields(), update=True)


def after_migrate():
    create_custom_fields(_fields(), update=True)
