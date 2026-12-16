# Copyright (c) 2026, MicroNXT Solutions Pvt. Ltd. and contributors
# For license information, please see license.txt

"""A physical count sent from the handheld app.

It is a record of what the phone saw: the items with their system and scanned quantities, and the
tags found, missing or not expected. Drafting or submitting it changes no stock and no tag.

Once submitted, `make_stock_reconciliation` can turn its differences into a DRAFT Stock
Reconciliation. Only submitting that draft changes stock.
"""

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt, nowdate, nowtime


class PhysicalAudit(Document):
	def before_insert(self):
		self.operator = self.operator or frappe.session.user
		self.sent_at = self.sent_at or frappe.utils.now_datetime()
		self.workflow_state = self.workflow_state or "Draft"

	def validate(self):
		self._check_items_exist()
		seen = set()
		for row in self.items:
			if row.item_code in seen:
				frappe.throw(_("Row {0}: {1} is listed twice.").format(row.idx, row.item_code))
			seen.add(row.item_code)
			if cint(row.system_qty) < 0 or cint(row.scanned_qty) < 0:
				frappe.throw(_("Row {0}: quantities cannot be negative.").format(row.idx))
			# Always worked out here, so an edited row cannot disagree with its own numbers.
			row.difference = cint(row.system_qty) - cint(row.scanned_qty)

		if self.is_new():
			self._classify_tags()
			self._flag_pending_transactions()
		self._value_items()
		self._check_reasons()

		self.expected_units = sum(cint(r.system_qty) for r in self.items)
		self.scanned_units = sum(cint(r.scanned_qty) for r in self.items)
		self.difference_units = self.expected_units - self.scanned_units
		self.missing_tags = sum(1 for t in self.tags if t.result == "Missing")
		self.unknown_tags = sum(1 for t in self.tags if t.result == "Unknown")
		self.extra_tags = sum(1 for t in self.tags if t.result == "Extra")

	def _check_items_exist(self):
		"""Frappe does not check Link fields inside child rows here, so a typo or a deleted item would be saved."""
		codes = {r.item_code for r in self.items if r.item_code} | {t.item_code for t in self.tags if t.item_code}
		if not codes:
			return
		missing = sorted(codes - set(frappe.get_all("Item", {"name": ["in", list(codes)]}, pluck="name")))
		if missing:
			shown = ", ".join(missing[:10]) + (" ..." if len(missing) > 10 else "")
			frappe.throw(_("Item not found: {0}").format(shown))

	def _flag_pending_transactions(self):
		"""Notes, per item, what has not reached the ERP's stock yet, so its difference is not read as a loss.

		A transfer still in transit may already be on the shelves (extra pieces). The ERP does not record where a
		transfer is heading, so it is shown for the item whatever the warehouse; only transfers that left this
		warehouse itself are left out. A POS sale that is not posted yet has already left the shelves while the ERP
		still counts it (missing pieces). Only reads."""
		codes = sorted({r.item_code for r in self.items if r.item_code})
		if not codes:
			return
		args = {"wh": self.warehouse, "codes": codes}
		transit = {r.item_code: r for r in frappe.db.sql(
			"""select d.item_code, sum(d.qty * (100 - ifnull(se.per_transferred, 0)) / 100) as qty,
				group_concat(distinct se.name separator ', ') as refs
			from `tabStock Entry` se join `tabStock Entry Detail` d on d.parent = se.name
			where se.docstatus = 1 and se.add_to_transit = 1 and ifnull(se.per_transferred, 0) < 100
				and ifnull(d.s_warehouse, '') != %(wh)s and d.item_code in %(codes)s
			group by d.item_code""", args, as_dict=True)}
		pos = {r.item_code: r for r in frappe.db.sql(
			"""select d.item_code, sum(d.qty) as qty, group_concat(distinct p.name separator ', ') as refs
			from `tabPOS Invoice` p join `tabPOS Invoice Item` d on d.parent = p.name
			where p.docstatus = 1 and ifnull(p.consolidated_invoice, '') = '' and p.status != 'Consolidated'
				and coalesce(nullif(d.warehouse, ''), p.set_warehouse) = %(wh)s and d.item_code in %(codes)s
			group by d.item_code""", args, as_dict=True)}

		flagged = 0
		for row in self.items:
			notes = []
			t, p = transit.get(row.item_code), pos.get(row.item_code)
			row.in_transit_qty = flt(t.qty) if t else 0
			row.unposted_pos_qty = flt(p.qty) if p else 0
			if t and flt(t.qty):
				notes.append(_("{0} in transit between warehouses, not received yet ({1}). If they have arrived here, they explain extra pieces.").format(
					f"{flt(t.qty):g}", t.refs))
			if p and flt(p.qty):
				if flt(p.qty) > 0:
					notes.append(_("{0} sold on a POS invoice that is not posted to stock yet ({1}). They explain missing pieces.").format(
						f"{flt(p.qty):g}", p.refs))
				else:
					notes.append(_("{0} returned on a POS invoice that is not posted to stock yet ({1}). They explain extra pieces.").format(
						f"{-flt(p.qty):g}", p.refs))
			row.pending_note = "\n".join(notes) or None
			flagged += 1 if notes else 0
		self.pending_items = flagged

	def _value_items(self):
		"""Each row's difference at the item's valuation rate: positive is a shortage, negative a surplus."""
		total = 0.0
		for row in self.items:
			rate = _valuation_rate(row.item_code, self.warehouse)
			row.valuation_rate = rate
			row.variance_value = flt(row.difference) * rate
			total += row.variance_value
		self.variance_value = total

	def _check_reasons(self):
		"""A count goes to approval with a reason for every difference, so the approver knows why."""
		if self.workflow_state != "Pending Approval":
			return
		missing = [r.item_code for r in self.items if cint(r.difference) != 0 and not r.reason]
		if missing:
			shown = ", ".join(missing[:10]) + (" ..." if len(missing) > 10 else "")
			frappe.throw(_("Give a reason for every item that differs before sending for approval: {0}").format(shown))

	def _classify_tags(self):
		"""Work out, from the ERP's own records at the time the count arrives, what each tag the phone could not
		place really is.

		- A tag the phone called Unknown but that the ERP has on stock in ANOTHER warehouse is Extra.
		- A Missing tag gets what the ERP knows about it: whether it moved or sold after the download (then the
		  stock was already lowered, so it must not be lowered again), the last stock entry and invoice for its
		  item here, and where it was last seen."""
		from rfid_retail import rfid

		in_stock = rfid.IN_STOCK_TAG
		for t in self.tags:
			epc = rfid.normalize(t.epc)
			info = frappe.db.get_value("RFID Tag", epc, ["status", "item_code", "warehouse"], as_dict=True)
			if t.result == "Unknown" and info and info.item_code and info.status in in_stock \
					and info.warehouse and info.warehouse != self.warehouse:
				t.result = "Extra"
				t.item_code = info.item_code
				t.belongs_to = info.warehouse
			elif t.result == "Missing":
				t.item_code = t.item_code or (info and info.item_code)
				self._trace_missing(t, epc, info, in_stock)

	def _trace_missing(self, t, epc, info, in_stock):
		note = None
		if self.downloaded_at:
			after = frappe.get_all(
				"RFID Tag Event",
				{"tag": epc, "event_time": [">", self.downloaded_at]},
				["action", "event_time", "reference_doctype", "reference_name"],
				order_by="event_time desc", limit=1)
			if after:
				e = after[0]
				ref = f" ({e.reference_doctype} {e.reference_name})" if e.reference_name else ""
				note = _("{0} at {1}{2}").format(e.action, str(e.event_time)[:16], ref)
		if not note and info and (info.status not in in_stock or (info.warehouse and info.warehouse != self.warehouse)):
			note = _("The ERP now has this tag as {0} in {1}.").format(info.status, info.warehouse or "-")
		if note:
			t.changed_after_count = 1
			t.changed_note = note

		if t.item_code:
			def last(extra=None):
				filters = {"item_code": t.item_code, "warehouse": self.warehouse, "is_cancelled": 0, **(extra or {})}
				rows = frappe.get_all("Stock Ledger Entry", filters,
					["voucher_type", "voucher_no", "posting_date", "actual_qty"],
					order_by="posting_date desc, posting_time desc, creation desc", limit=1)
				return rows[0] if rows else None

			entry = last()
			if entry:
				t.last_stock_entry = f"{entry.voucher_type} {entry.voucher_no}, {entry.posting_date} ({flt(entry.actual_qty):+g})"
			invoice = last({"voucher_type": ["in", ["Sales Invoice", "POS Invoice"]]})
			if invoice:
				t.last_invoice = f"{invoice.voucher_type} {invoice.voucher_no}, {invoice.posting_date}"

		seen = _last_seen(epc, self.name)
		if seen:
			t.last_seen = seen


def _valuation_rate(item_code, warehouse):
	"""What one piece is worth: the warehouse's own rate for it, else the item's valuation, purchase or standard rate."""
	rate = flt(frappe.db.get_value("Bin", {"item_code": item_code, "warehouse": warehouse}, "valuation_rate"))
	if rate:
		return rate
	item = frappe.get_cached_value("Item", item_code, ["valuation_rate", "last_purchase_rate", "standard_rate"], as_dict=True)
	return flt(item and (item.valuation_rate or item.last_purchase_rate or item.standard_rate))


def _last_seen(epc, this_audit=None):
	"""Where and when this tag was last seen: found in an earlier count, or its latest tag event, whichever is newer."""
	found = frappe.db.sql(
		"""select p.name, p.warehouse, p.sent_at from `tabPhysical Audit Tag` t
		join `tabPhysical Audit` p on p.name = t.parent
		where t.epc = %s and t.result = 'Matched' and p.docstatus < 2 and p.name != %s
		order by p.sent_at desc limit 1""", (epc, this_audit or ""), as_dict=True)
	event = frappe.get_all("RFID Tag Event", {"tag": epc}, ["action", "event_time", "warehouse"],
		order_by="event_time desc", limit=1)
	options = []
	if found:
		options.append((found[0].sent_at, _("Found in {0} on {1} (count {2})").format(
			found[0].warehouse, str(found[0].sent_at)[:16], found[0].name)))
	if event:
		options.append((event[0].event_time, _("{0} on {1}{2}").format(
			event[0].action, str(event[0].event_time)[:16], f" in {event[0].warehouse}" if event[0].warehouse else "")))
	return max(options, key=lambda o: o[0] or "")[1] if options else None


def release_reconciliation(doc, method=None):
	"""A Stock Reconciliation made from a Physical Audit was deleted or cancelled: the audit forgets it, so the
	Create Stock Reconciliation button is offered again (and the draft can be made afresh)."""
	frappe.db.set_value("Physical Audit", {"stock_reconciliation": doc.name}, "stock_reconciliation", None,
		update_modified=False)


def close_missing_tags(doc, method=None):
	"""Stock Reconciliation submitted (on_submit): the pieces it took off the stock are lost, so their tags are
	marked Lost. Without this the tags stay in stock, the next audit expects them again, finds nothing, and
	takes the same pieces off the stock a second time.

	Only as many tags per item as the stock actually went down by. A tag that is no longer in stock is skipped.
	Cancelling the reconciliation does not bring them back: a found tag is marked Found on the tag screen."""
	from rfid_retail import rfid

	audit_name = doc.get("custom_physical_audit")
	if not audit_name or not frappe.db.exists("Physical Audit", audit_name):
		return
	audit = frappe.get_doc("Physical Audit", audit_name)
	lowered = {}
	for row in doc.items:
		down = cint(row.get("current_qty")) - cint(row.get("qty"))
		if down > 0:
			lowered[row.item_code] = lowered.get(row.item_code, 0) + down

	done, failed = [], []
	for t in audit.tags:
		if t.result != "Missing" or lowered.get(t.item_code, 0) < 1:
			continue
		if frappe.db.get_value("RFID Tag", t.epc, "status") not in rfid.IN_STOCK_TAG:
			continue
		lowered[t.item_code] -= 1
		try:
			rfid.set_tag_condition(t.epc, rfid.TAG_LOST,
				_("Not found in Physical Audit {0} (Stock Reconciliation {1})").format(audit.name, doc.name))
			done.append(t.epc)
		except Exception:
			frappe.log_error(title="Physical Audit: tag not marked lost")
			failed.append(t.epc)
	if done or failed:
		text = _("Stock Reconciliation {0} submitted: {1} missing tag(s) marked Lost.").format(doc.name, len(done))
		if failed:
			text += " " + _("Not marked (check them): {0}.").format(", ".join(failed))
		audit.add_comment("Info", text)


@frappe.whitelist(methods=["POST"])
def make_stock_reconciliation(name):
	"""Makes a DRAFT Stock Reconciliation from a submitted Physical Audit. Nothing is submitted: stock only
	changes when someone submits that draft.

	The audit's Difference (system minus scanned) is applied to the item's current ERPNext stock, both ways:
	  - Difference above 0: pieces were not found, so the stock goes DOWN by that much (never below zero);
	  - Difference below 0: more were found than the system knew, so the stock goes UP by that much.
	Only the pieces the audit knows about (tagged ones) are touched, so untagged stock stays as it is.
	Serial and batch items are left out (their rows need a serial or batch list). A raise needs a cost per piece:
	the item's current rate, else its valuation / last purchase / standard rate; rows with none are still put in
	the draft, listed in `no_rate`, for someone to fill in before submitting. Pressing it again returns the draft
	already made.
	"""
	from erpnext.stock.doctype.stock_reconciliation.stock_reconciliation import get_stock_balance_for

	doc = frappe.get_doc("Physical Audit", name, for_update=True)
	doc.check_permission("read")
	if doc.docstatus != 1:
		frappe.throw(_("Submit the Physical Audit first."))
	frappe.has_permission("Stock Reconciliation", "create", throw=True)

	if doc.stock_reconciliation:
		state = frappe.db.get_value("Stock Reconciliation", doc.stock_reconciliation, "docstatus")
		if state in (0, 1):
			return {"name": doc.stock_reconciliation, "created": False, "skipped": [], "no_rate": []}

	posting_date, posting_time = nowdate(), nowtime()
	rows, skipped, no_rate = [], [], []
	for row in doc.items:
		# Positive raises the stock, negative lowers it.
		change = -cint(row.difference)
		if change == 0:
			continue
		item = frappe.get_cached_value(
			"Item", row.item_code,
			["has_serial_no", "has_batch_no", "valuation_rate", "last_purchase_rate", "standard_rate"], as_dict=True)
		if not item or item.has_serial_no or item.has_batch_no:
			skipped.append(row.item_code)
			continue
		balance = get_stock_balance_for(row.item_code, doc.warehouse, posting_date, posting_time, company=doc.company)
		current = flt(balance.get("qty"))
		counted = max(current + change, 0)
		if counted == current:
			continue  # nothing in stock to take off
		# The current rate, so only the quantity changes; a raise of an item with no stock yet has to find one.
		rate = flt(balance.get("rate")) or flt(item.valuation_rate) or flt(item.last_purchase_rate) or flt(item.standard_rate)
		if counted > current and not rate:
			no_rate.append(row.item_code)
		rows.append({"item_code": row.item_code, "warehouse": doc.warehouse, "qty": counted, "valuation_rate": rate})

	if not rows:
		why = _("Nothing to reconcile: no item has a difference that changes the stock.")
		if skipped:
			why += " " + _("Left out (serial or batch items): {0}.").format(", ".join(skipped))
		frappe.throw(why)

	reconciliation = frappe.get_doc({
		"doctype": "Stock Reconciliation",
		"purpose": "Stock Reconciliation",
		"company": doc.company,
		"posting_date": posting_date,
		"posting_time": posting_time,
		"set_warehouse": doc.warehouse,
		"custom_physical_audit": doc.name,
		"items": rows,
	})
	reconciliation.insert()  # as the caller; the difference account comes from the company's default

	frappe.db.set_value("Physical Audit", doc.name, "stock_reconciliation", reconciliation.name, update_modified=False)
	doc.add_comment("Info", _("Draft Stock Reconciliation {0} created.").format(reconciliation.name))
	return {"name": reconciliation.name, "created": True, "skipped": skipped, "no_rate": no_rate}
