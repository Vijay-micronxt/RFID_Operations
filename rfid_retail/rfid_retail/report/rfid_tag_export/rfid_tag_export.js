frappe.query_reports["RFID Tag Export"] = {
	filters: [
		{ fieldname: "status", label: __("Tag Status"), fieldtype: "Select",
			options: "\nAvailable\nReserved\nAssigned\nSold - Pending Detach\nHold\nDamaged\nLost\nRetired" },
		{ fieldname: "item_code", label: __("Item"), fieldtype: "Link", options: "Item" },
		{ fieldname: "with_item_only", label: __("Only tags on an item"), fieldtype: "Check", default: 1 },
	],
};
