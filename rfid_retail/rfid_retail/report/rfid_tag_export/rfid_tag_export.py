"""Tag list for the reader middleware's Excel import: one row per tag."""

import frappe
from frappe import _


def execute(filters=None):
	filters = frappe._dict(filters or {})
	columns = [
		{"fieldname": "item_name", "label": _("Item name"), "fieldtype": "Data", "width": 220},
		{"fieldname": "epc", "label": _("Serial number"), "fieldtype": "Data", "width": 220},
		{"fieldname": "barcode", "label": _("Barcode"), "fieldtype": "Data", "width": 140},
		{"fieldname": "rfid_reusable", "label": _("rfid_reusable"), "fieldtype": "Int", "width": 110},
		{"fieldname": "status", "label": _("Tag status"), "fieldtype": "Data", "width": 140},
	]
	where, values = [], {}
	if filters.status:
		where.append("t.status = %(status)s")
		values["status"] = filters.status
	if filters.item_code:
		where.append("t.item_code = %(item_code)s")
		values["item_code"] = filters.item_code
	if filters.with_item_only:
		where.append("t.item_code is not null and t.item_code != ''")
	data = frappe.db.sql(
		f"""
		select i.item_name, t.name as epc,
			(select b.barcode from `tabItem Barcode` b where b.parent = t.item_code and b.parenttype = 'Item'
				order by b.idx limit 1) as barcode,
			t.rfid_reusable, t.status
		from `tabRFID Tag` t left join `tabItem` i on i.name = t.item_code
		{"where " + " and ".join(where) if where else ""}
		order by i.item_name, t.name
		""",
		values,
		as_dict=True,
	)
	return columns, data
