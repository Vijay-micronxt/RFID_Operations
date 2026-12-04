frappe.ui.form.on("RFID Settings", {
	middleware_test(frm) {
		frappe.call({
			method: "rfid_retail.middleware.test_connection",
			args: { url: frm.doc.middleware_url },
			freeze: true,
			freeze_message: __("Testing connection..."),
			callback: (r) => {
				const res = r.message || {};
				frappe.msgprint({
					title: __("Reader middleware"),
					indicator: res.ok ? "green" : "red",
					message: res.message,
				});
			},
		});
	},
});
