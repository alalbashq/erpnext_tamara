import frappe

TAMARA_MANAGER_ROLE = "Tamara Manager"

_STATUS_FIELDS = [
	{
		"fieldname": "custom_tamara_status",
		"label": "Tamara Status",
		"fieldtype": "Data",
		"read_only": 1,
		"no_copy": 1,
		"allow_on_submit": 1,
		"print_hide": 1,
	},
	{
		"fieldname": "custom_tamara_order_id",
		"label": "Tamara Order ID",
		"fieldtype": "Data",
		"read_only": 1,
		"no_copy": 1,
		"allow_on_submit": 1,
		"print_hide": 1,
		"insert_after": "custom_tamara_status",
	},
]

# Where the Tamara status sits on each document (first field; the second follows it).
CUSTOM_FIELDS = {
	"Sales Invoice": "payments_section",
	"Sales Order": "payment_schedule_section",
}


# The branch of a POS Profile, which picks the Tamara store code. The tabby app adds the very same
# field: keep the two definitions identical so neither app changes the other's.
POS_PROFILE_BRANCH = {
	"fieldname": "branch",
	"fieldtype": "Link",
	"options": "Branch",
	"label": "Branch",
	"insert_after": "company",
}


def after_install():
	ensure_roles()
	ensure_custom_fields()
	ensure_branch_field()
	ensure_settings_defaults()


def after_migrate():
	ensure_roles()
	ensure_custom_fields()
	ensure_branch_field()
	ensure_settings_defaults()


def ensure_roles():
	if not frappe.db.exists("Role", TAMARA_MANAGER_ROLE):
		frappe.get_doc({"doctype": "Role", "role_name": TAMARA_MANAGER_ROLE, "desk_access": 1}).insert(
			ignore_permissions=True
		)


def ensure_custom_fields():
	"""Added in code instead of a `custom/*.json` sync, for the same reason as mysys_tabby: a broken
	field left by another app makes the customization sync throw, which would block every migrate."""
	for doctype, first_after in CUSTOM_FIELDS.items():
		for index, definition in enumerate(_STATUS_FIELDS):
			if frappe.db.exists("Custom Field", {"dt": doctype, "fieldname": definition["fieldname"]}):
				continue
			field = frappe.get_doc(
				{
					"doctype": "Custom Field",
					"dt": doctype,
					"module": "Tamara",
					**definition,
					"insert_after": definition.get("insert_after") if index else first_after,
				}
			)
			field.flags.ignore_validate = True
			try:
				field.insert(ignore_permissions=True)
			except Exception:
				frappe.log_error(title=f"Tamara: could not add {definition['fieldname']} to {doctype}")


def ensure_branch_field():
	"""Add `branch` to POS Profile unless the site already has a field of that name. One that links to
	Branch is reused as it is; any other is left alone, and Tamara then ignores branches."""
	if not frappe.db.exists("DocType", "Branch") or frappe.get_meta("POS Profile").get_field("branch"):
		return
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

	try:
		create_custom_fields({"POS Profile": [dict(POS_PROFILE_BRANCH)]}, update=False)
	except Exception:
		frappe.log_error(title="Tamara: could not add branch to POS Profile")


def ensure_settings_defaults():
	try:
		settings = frappe.get_single("Tamara Settings")
		if settings.fill_defaults():
			settings.flags.ignore_mandatory = True
			settings.save(ignore_permissions=True)
	except Exception:
		frappe.log_error(title="Tamara: could not fill default settings")
