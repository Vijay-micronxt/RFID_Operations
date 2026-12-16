// Send tags to the reader middleware: the selected ones, or all of them when none is selected
(function () {
	const settings = (frappe.listview_settings["RFID Tag"] = frappe.listview_settings["RFID Tag"] || {});
	const previous = settings.onload;
	settings.onload = function (listview) {
		if (previous) previous(listview);
		listview.page.add_menu_item(__("Export for Middleware"), () =>
			frappe.set_route("query-report", "RFID Tag Export")
		);
		listview.page.add_menu_item(__("Send to Middleware"), () => {
			const epcs = listview.get_checked_items(true);
			const send = () =>
				frappe.call({
					method: "rfid_retail.middleware.send_tags",
					args: { epcs: epcs.length ? epcs : null },
					freeze: true,
					freeze_message: __("Sending tags to the reader middleware..."),
					callback: (r) => {
						const res = r.message || {};
						frappe.msgprint({
							title: __("Reader middleware"),
							indicator: res.failed ? "orange" : "green",
							message: __("{0} tag(s) sent, {1} failed.", [res.sent || 0, res.failed || 0]) +
								(res.failed ? " " + __("See RFID Exception > Middleware Sync Failed.") : ""),
						});
					},
				});
			if (epcs.length) send();
			else frappe.confirm(__("No tag selected. Send all tags to the middleware?"), send);
		});
	};
})();
