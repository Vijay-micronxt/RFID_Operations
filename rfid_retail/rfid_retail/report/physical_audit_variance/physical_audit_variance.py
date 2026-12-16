"""What the physical counts found, in money.

Every item of every count with its difference at the valuation rate. Positive is a shortage (stock the
count could not find), negative a surplus. Use the report's Export to get it as an Excel file.
"""

import frappe
from frappe import _
from frappe.utils import flt


def execute(filters=None):
	filters = frappe._dict(filters or {})
	return _detail_columns(), _rows(filters)


def _rows(filters):
	conditions, values = ["p.docstatus = 1" if filters.status != "All except cancelled" else "p.docstatus < 2"], {}
	if filters.from_date:
		conditions.append("p.audit_date >= %(from_date)s")
		values["from_date"] = filters.from_date
	if filters.to_date:
		conditions.append("p.audit_date <= %(to_date)s")
		values["to_date"] = filters.to_date
	if filters.warehouse:
		conditions.append("p.warehouse = %(warehouse)s")
		values["warehouse"] = filters.warehouse
	return frappe.db.sql(
		f"""select p.name as audit, p.audit_date, p.warehouse, p.operator as auditor,
			coalesce(p.workflow_state, if(p.docstatus = 1, 'Submitted', 'Draft')) as state,
			i.item_code, i.item_name, it.item_group, it.brand, i.system_qty, i.scanned_qty, i.difference,
			i.valuation_rate, i.variance_value, coalesce(i.reason, '') as reason, i.remarks
		from `tabPhysical Audit Item` i
		join `tabPhysical Audit` p on p.name = i.parent
		left join `tabItem` it on it.name = i.item_code
		where {' and '.join(conditions)}
		order by p.audit_date desc, p.name, i.idx""",
		values, as_dict=True)


def _detail_columns():
	return [
		{"fieldname": "audit", "label": _("Count"), "fieldtype": "Link", "options": "Physical Audit", "width": 130},
		{"fieldname": "audit_date", "label": _("Date"), "fieldtype": "Date", "width": 90},
		{"fieldname": "warehouse", "label": _("Warehouse"), "fieldtype": "Link", "options": "Warehouse", "width": 140},
		{"fieldname": "auditor", "label": _("Auditor"), "fieldtype": "Link", "options": "User", "width": 150},
		{"fieldname": "state", "label": _("Approval"), "fieldtype": "Data", "width": 110},
		{"fieldname": "item_code", "label": _("Item"), "fieldtype": "Link", "options": "Item", "width": 130},
		{"fieldname": "item_name", "label": _("Item name"), "fieldtype": "Data", "width": 160},
		{"fieldname": "item_group", "label": _("Item Group"), "fieldtype": "Link", "options": "Item Group", "width": 120},
		{"fieldname": "brand", "label": _("Brand"), "fieldtype": "Link", "options": "Brand", "width": 100},
		{"fieldname": "system_qty", "label": _("System"), "fieldtype": "Int", "width": 80},
		{"fieldname": "scanned_qty", "label": _("Scanned"), "fieldtype": "Int", "width": 80},
		{"fieldname": "difference", "label": _("Difference"), "fieldtype": "Int", "width": 90},
		{"fieldname": "valuation_rate", "label": _("Rate"), "fieldtype": "Currency", "width": 90},
		{"fieldname": "variance_value", "label": _("Variance value"), "fieldtype": "Currency", "width": 110},
		{"fieldname": "reason", "label": _("Reason"), "fieldtype": "Data", "width": 100},
		{"fieldname": "remarks", "label": _("Remarks"), "fieldtype": "Data", "width": 200},
	]
