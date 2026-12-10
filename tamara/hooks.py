app_name = "tamara"
app_title = "Tamara"
app_publisher = "Albashq Alshwmy"
app_description = "Tamara buy-now-pay-later payments for ERPNext"
app_email = "al.alshwmy@gmail.com"
app_license = "mit"

app_include_js = ["/assets/tamara/js/tamara_desk.js"]
doctype_js = {
	"Sales Invoice": "public/js/sales_invoice_tamara.js",
	"Sales Order": "public/js/sales_order_tamara.js",
}

boot_session = "tamara.payments.utils.boot_session"

before_install = "tamara.install.ensure_roles"
after_install = "tamara.install.after_install"
before_migrate = "tamara.install.ensure_roles"
after_migrate = "tamara.install.after_migrate"

# Tamara signs webhooks with `Authorization: Bearer <jwt>`. Frappe rejects an unknown bearer token
# before the handler runs, so the signature is checked in an auth hook (webhook path only).
auth_hooks = ["tamara.payments.webhook.authenticate_webhook"]

_tamara_invoice_events = {
	"before_submit": "tamara.payments.validations.validate_tamara_payment_rows",
	"on_submit": [
		"tamara.payments.validations.mark_settled_in_invoice",
		"tamara.payments.validations.follow_amendment",
		"tamara.payments.validations.sync_tamara_after_submit",
	],
}
doc_events = {
	"Sales Invoice": _tamara_invoice_events,
	"POS Invoice": _tamara_invoice_events,
	"Sales Order": {"on_submit": "tamara.payments.validations.follow_amendment"},
	"POS Profile": {"validate": "tamara.payments.validations.validate_pos_profile_branch"},
}

scheduler_events = {
	"cron": {
		"*/5 * * * *": ["tamara.payments.tasks.poll_pending"],
	},
	"daily": ["tamara.payments.tasks.notify_unsettled"],
}
