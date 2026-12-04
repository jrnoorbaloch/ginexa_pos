import frappe
from frappe.model.document import Document


class POSDevice(Document):
    def on_update(self):
        # Disabling a device also disables its ERPNext user so its API token stops working.
        if self.device_user and frappe.db.exists("User", self.device_user):
            frappe.db.set_value("User", self.device_user, "enabled", 1 if self.enabled else 0)
