// Tamara payment dialog for desk (Sales Invoice, Sales Order).
//
//   mysys_tamara.pay({ reference_doctype, reference_name, phone?, amount? })
//     .then(({ outcome, payment }) => ...)   // outcome: paid | cancelled | failed | error
//
// QR: shown on the screen for the customer to scan. SMS: Tamara texts the link to the customer.
// Polled every 5 s. Closing the dialog keeps a sent SMS alive but ends a QR nobody scanned.

frappe.provide("mysys_tamara");

mysys_tamara.poll_ms = () => Math.max(Number(mysys_tamara.config().poll_seconds) || 5, 3) * 1000;
mysys_tamara.EVENT = "tamara_payment_update";

mysys_tamara.is_enabled = () => !!(frappe.boot.tamara && frappe.boot.tamara.enabled);
mysys_tamara.config = () => frappe.boot.tamara || {};
mysys_tamara.label = () => __("Pay with Tamara");
mysys_tamara.method = (name) => `tamara.payments.api.${name}`;
mysys_tamara.supports_currency = (currency) =>
	(mysys_tamara.config().currencies || ["SAR", "AED"]).includes((currency || "").toUpperCase());

// Empty values are left out: form-encoded null becomes "", which typed (float) arguments reject.
mysys_tamara.call = (name, args) =>
	frappe.xcall(
		mysys_tamara.method(name),
		Object.fromEntries(
			Object.entries(args || {}).filter(([, value]) => value !== null && value !== undefined && value !== "")
		)
	);

mysys_tamara.pay = (opts) =>
	new Promise((resolve) => {
		new mysys_tamara.PaymentDialog(opts || {}, resolve).show();
	});

mysys_tamara.inject_styles = () => {
	if (document.getElementById("mysys-tamara-styles")) return;
	const style = document.createElement("style");
	style.id = "mysys-tamara-styles";
	style.textContent = `
		.tamara-box { display:flex; flex-direction:column; align-items:center; gap:14px; padding:8px 4px 4px; text-align:center; }
		.tamara-amount { font-size:20px; font-weight:600; }
		.tamara-qr { background:#fff; padding:10px; border-radius:10px; border:1px solid var(--border-color); }
		.tamara-qr img { width:200px; height:200px; image-rendering:pixelated; display:block; }
		.tamara-muted { color:var(--text-muted); font-size:12px; }
		.tamara-countdown { font-variant-numeric:tabular-nums; font-weight:600; }
		.tamara-actions { display:flex; gap:8px; flex-wrap:wrap; justify-content:center; width:100%; }
		.tamara-actions .btn { min-width:120px; }
		.tamara-icon { font-size:42px; line-height:1; }
		.tamara-test { background:var(--yellow-100, #fff5d6); color:var(--yellow-800, #7a5a00); border-radius:6px; padding:2px 8px; font-size:11px; }
		.tamara-phone { width:100%; }
	`;
	document.head.appendChild(style);
};

mysys_tamara.PaymentDialog = class PaymentDialog {
	constructor(opts, resolve) {
		this.opts = opts;
		this.resolve = resolve;
		this.resolved = false;
		this.payment = null;
		mysys_tamara.inject_styles();

		this.dialog = new frappe.ui.Dialog({
			title: mysys_tamara.label(),
			size: "small",
			fields: [{ fieldtype: "HTML", fieldname: "body" }],
		});
		this.$body = this.dialog.fields_dict.body.$wrapper;
		this.dialog.onhide = () => this.on_hide();

		this.on_realtime = (data) => {
			if (data && this.payment && data.name === this.payment.name) this.update(data);
		};
		frappe.realtime.on(mysys_tamara.EVENT, this.on_realtime);
	}

	show() {
		this.dialog.show();
		this.render_choice();
	}

	header() {
		const test = mysys_tamara.config().test_mode
			? `<span class="tamara-test">${__("Test mode")}</span>`
			: "";
		const logo = mysys_tamara.config().logo;
		return `${logo ? `<img src="${frappe.utils.escape_html(logo)}" alt="${__("Tamara")}" style="height:40px;border-radius:9px">` : `<b>${__("Tamara")}</b>`}${test}`;
	}

	amount_html() {
		if (!this.payment) return "";
		return `<div class="tamara-amount">${format_currency(this.payment.amount, this.payment.currency)}</div>`;
	}

	render(html) {
		this.$body.html(`<div class="tamara-box">${html}</div>`);
	}

	render_choice() {
		const config = mysys_tamara.config();
		this.render(`
			${this.header()}
			<div class="tamara-muted">${__("How will the customer pay?")}</div>
			<div class="tamara-actions">
				${config.enable_qr ? `<button class="btn btn-primary btn-sm" data-channel="In-store QR">${__("Show QR code")}</button>` : ""}
				${config.enable_sms ? `<button class="btn btn-default btn-sm" data-channel="In-store SMS">${__("Send link by SMS")}</button>` : ""}
			</div>
			${config.enable_sms ? `<input class="form-control tamara-phone" type="tel" placeholder="${__("Customer mobile")}"
				value="${frappe.utils.escape_html(this.opts.phone || "")}">` : ""}
		`);
		this.$body.find("[data-channel]").on("click", (e) => {
			const channel = $(e.currentTarget).attr("data-channel");
			const phone = this.$body.find(".tamara-phone").val();
			if (channel === "In-store SMS" && !phone) {
				frappe.show_alert({ message: __("Enter the customer mobile number"), indicator: "orange" });
				return;
			}
			this.opts.phone = phone;
			this.start(channel);
		});
	}

	render_loading(text) {
		this.render(`${this.header()}<div class="text-muted">${text}</div><div class="tamara-icon">⏳</div>`);
	}

	start(channel) {
		this.stop_timers();
		this.rendered_waiting_for = null;
		this.render_loading(__("Creating Tamara session…"));
		mysys_tamara
			.call("start_payment", {
				reference_doctype: this.opts.reference_doctype,
				reference_name: this.opts.reference_name,
				channel,
				phone: channel === "In-store SMS" ? this.opts.phone : null,
				amount: this.opts.amount || null,
				lang: frappe.boot.lang,
			})
			.then((payment) => {
				this.started_at = Date.now();
				this.update(payment);
			})
			.catch(() => this.render_error());
	}

	update(payment) {
		if (!payment) return;
		this.payment = payment;
		if (payment.outcome === "pending") {
			this.render_waiting();
			this.start_timers();
		} else {
			this.finish();
		}
	}

	render_waiting() {
		const p = this.payment;
		if (this.rendered_waiting_for === p.name) return;
		this.rendered_waiting_for = p.name;
		const qr = p.qr_code
			? `<div class="tamara-qr"><img src="${frappe.utils.escape_html(p.qr_code)}" alt="QR"></div>`
			: "";
		this.render(`
			${this.header()}
			${this.amount_html()}
			${qr}
			${p.unverified ? `<div class="text-warning">${frappe.utils.escape_html(p.message || "")}</div>` : ""}
			${p.channel === "In-store SMS"
				? `<div>${__("Payment link sent to")} <b>${frappe.utils.escape_html(p.buyer_phone || "")}</b></div>
				   <div>${__("Time left")}: <span class="tamara-countdown">--:--</span></div>`
				: `<div class="tamara-muted">${__("Ask the customer to scan the QR code with the Tamara app.")}</div>`}
			<div class="tamara-actions">
				<button class="btn btn-primary btn-sm" data-action="check">${__("Check status")}</button>
				<button class="btn btn-default btn-sm" data-action="cancel">${__("Cancel")}</button>
			</div>
		`);
		this.$body.find('[data-action="check"]').on("click", () => this.poll(true));
		this.$body.find('[data-action="cancel"]').on("click", () => this.cancel());
	}

	start_timers() {
		if (!this.poll_timer) {
			this.poll_timer = setInterval(() => this.poll(false), mysys_tamara.poll_ms());
		}
		if (!this.countdown_timer && this.payment.timeout_seconds) {
			this.countdown_timer = setInterval(() => this.tick(), 1000);
			this.tick();
		}
	}

	stop_timers() {
		clearInterval(this.poll_timer);
		clearInterval(this.countdown_timer);
		this.poll_timer = this.countdown_timer = null;
	}

	tick() {
		const timeout = (this.payment && this.payment.timeout_seconds) || 900;
		const left = Math.max(0, timeout - Math.floor((Date.now() - (this.started_at || Date.now())) / 1000));
		const mm = String(Math.floor(left / 60)).padStart(2, "0");
		const ss = String(left % 60).padStart(2, "0");
		this.$body.find(".tamara-countdown").text(`${mm}:${ss}`);
		if (left === 0) this.cancel();
	}

	poll(manual) {
		if (!this.payment || this.polling) return;
		this.polling = true;
		mysys_tamara
			.call("get_payment_status", { tamara_payment: this.payment.name })
			.then((data) => {
				this.update(data);
				if (manual && data && data.outcome === "pending") {
					frappe.show_alert({ message: data.message, indicator: "blue" });
				}
			})
			.finally(() => (this.polling = false));
	}

	cancel() {
		if (!this.payment || this.cancelling) return Promise.resolve();
		this.cancelling = true;
		this.stop_timers();
		this.render_loading(__("Cancelling…"));
		return mysys_tamara
			.call("cancel_payment", { tamara_payment: this.payment.name })
			.then((data) => this.update(data))
			.catch(() => this.render_error())
			.finally(() => (this.cancelling = false));
	}

	finish() {
		this.stop_timers();
		const p = this.payment;
		const icon = { paid: "✅", failed: "⛔", cancelled: "↩️" }[p.outcome] || "ℹ️";
		const retry =
			p.outcome === "paid"
				? ""
				: `<button class="btn btn-default btn-sm" data-action="retry">${__("Try again")}</button>`;
		this.render(`
			${this.header()}
			<div class="tamara-icon">${icon}</div>
			${this.amount_html()}
			<div>${frappe.utils.escape_html(p.message || "")}</div>
			<div class="tamara-muted">${__("Tamara Order ID")}: ${frappe.utils.escape_html(p.order_id || "")}</div>
			<div class="tamara-actions">
				${retry}
				<button class="btn btn-primary btn-sm" data-action="done">${p.outcome === "paid" ? __("Done") : __("Close")}</button>
			</div>
		`);
		this.$body.find('[data-action="done"]').on("click", () => this.dialog.hide());
		this.$body.find('[data-action="retry"]').on("click", () => this.render_choice());
	}

	render_error() {
		this.stop_timers();
		this.render(`
			${this.header()}
			<div class="tamara-icon">⚠️</div>
			<div>${__("Tamara is currently unavailable. Please choose another payment method.")}</div>
			<div class="tamara-actions">
				<button class="btn btn-default btn-sm" data-action="retry">${__("Try again")}</button>
				<button class="btn btn-primary btn-sm" data-action="done">${__("Close")}</button>
			</div>
		`);
		this.outcome_override = "error";
		this.$body.find('[data-action="done"]').on("click", () => this.dialog.hide());
		this.$body.find('[data-action="retry"]').on("click", () => {
			this.outcome_override = null;
			this.render_choice();
		});
	}

	async on_hide() {
		this.stop_timers();
		frappe.realtime.off(mysys_tamara.EVENT, this.on_realtime);
		// A QR nobody scanned is ended, so it cannot be paid unnoticed. A sent SMS stays valid.
		if (this.payment && this.payment.channel === "In-store QR" && this.payment.status === "new" && !this.payment.unverified) {
			try {
				const data = await mysys_tamara.call("cancel_payment", { tamara_payment: this.payment.name });
				if (data) this.payment = data;
			} catch (e) {
				// keep the last known state
			}
		}
		this.settle();
	}

	settle() {
		if (this.resolved) return;
		this.resolved = true;
		const outcome = this.outcome_override || (this.payment ? this.payment.outcome : "cancelled");
		this.resolve({ outcome, payment: this.payment });
	}
};

// Refund a captured Tamara order from a credit note.
mysys_tamara.refund_credit_note = (frm) => {
	const amount = Math.abs(frm.doc.rounded_total || frm.doc.grand_total || 0);
	frappe.prompt(
		[
			{ fieldname: "amount", fieldtype: "Currency", label: __("Amount"), default: amount, reqd: 1 },
			{ fieldname: "reason", fieldtype: "Data", label: __("Reason") },
		],
		(values) =>
			frappe
				.call({
					method: mysys_tamara.method("refund_payment"),
					args: { credit_note: frm.doc.name, amount: values.amount, reason: values.reason },
					freeze: true,
					freeze_message: __("Refunding through Tamara…"),
				})
				.then(({ message }) => {
					// Sent at once, or waiting for approval: the server decides by the company's rules.
					frappe.show_alert({ message: (message && message.request && message.message) || __("Refund sent to Tamara"), indicator: "green" });
					frm.reload_doc();
				}),
		__("Refund through Tamara"),
		__("Refund")
	);
};

// Shared form buttons for invoices and orders. `pay` overrides the default click handler.
mysys_tamara.setup_form = (frm, { can_pay, pay }) => {
	if (!mysys_tamara.is_enabled() || frm.is_new()) return;
	if (can_pay && mysys_tamara.supports_currency(frm.doc.currency)) {
		const default_pay = () =>
			mysys_tamara
				.pay({
					reference_doctype: frm.doctype,
					reference_name: frm.doc.name,
					phone: frm.doc.contact_mobile || "",
				})
				.then(({ outcome }) => {
					if (outcome === "paid") frm.reload_doc();
				});
		frm.add_custom_button(mysys_tamara.label(), pay || default_pay);
	}
	if (frm.doc.custom_tamara_status || frm.doc.custom_tamara_order_id) {
		frm.add_custom_button(
			__("Tamara payments"),
			() =>
				frappe.set_route("List", "Tamara Payment", {
					reference_doctype: frm.doctype,
					reference_name: frm.doc.name,
				}),
			__("View")
		);
	}
	if (frm.doc.custom_tamara_status) {
		const colors = {
			fully_captured: "green",
			authorised: "blue",
			partially_captured: "blue",
			new: "orange",
			approved: "orange",
			fully_refunded: "grey",
			partially_refunded: "yellow",
		};
		frm.dashboard.add_indicator(
			`${__("Tamara")}: ${__(frm.doc.custom_tamara_status)}`,
			colors[frm.doc.custom_tamara_status] || "red"
		);
	}
};
