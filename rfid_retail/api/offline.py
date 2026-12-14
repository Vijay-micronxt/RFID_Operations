"""Billing at an RFID counter while the counter has no connection.

1. While online the counter downloads offline_snapshot(): every tag and label it may
   sell from its warehouse, the pieces of each set, and how many pieces of each item
   carry no tag. With no connection the counter reads the tray against this list.
2. The offline bill keeps the codes read (and any "tag will not read" approvals the
   cashier gave themselves). When the bill syncs, build_offline_basket() turns those
   reads into a real RFID Basket with the same checks as an online read. The bill's
   normal submit checks then run against that basket.
3. A piece that is no longer free to sell (sold on another counter meanwhile, tag
   retired, moved out of the warehouse) stops the whole bill: nothing is saved, the
   counter keeps the bill with the reason, and a manager decides. A piece is never
   sold twice and stock never goes wrong.
"""

import frappe
from frappe import _
from frappe.utils import cint, flt, now_datetime

from rfid_retail import rfid, unread
from rfid_retail.api.pos import (
	_claim,
	_claim_tag,
	_load,
	_reject_reason,
	_unclaim,
	_unread_basket,
	add_unread_approval,
	counter_config,
)
from rfid_retail.settings import get as setting, is_enabled, offline_billing, require_station


@frappe.whitelist()
def offline_snapshot(pos_profile):
	"""What the counter needs to read tags with no connection. {"enabled": False} when it is no RFID
	counter or offline billing is switched off in RFID Settings."""
	config = counter_config(pos_profile)
	if not config.get("enabled") or not offline_billing():
		return {"enabled": False}
	require_station("Billing")
	warehouse = frappe.db.get_value("POS Profile", pos_profile, "warehouse")
	out = {"enabled": True, "config": config, "pos_profile": pos_profile, "warehouse": warehouse,
		"built_at": str(now_datetime()), "tags": {}, "serials": {}, "components": {}, "items": {},
		"hand_pick": {}}
	if not warehouse:
		return out

	# Tags of items without serial numbers: the tag is the unit
	for epc, item_code in frappe.db.sql("""
		select name, item_code from `tabRFID Tag`
		where status = %s and warehouse = %s and ifnull(serial_no, '') = ''
			and ifnull(item_code, '') != '' and ifnull(current_assignment, '') != ''""",
		(rfid.TAG_ASSIGNED, warehouse)):
		out["tags"][epc] = [item_code, None, None]

	# Units with serial numbers released for sale in this warehouse
	serials = frappe.db.sql("""
		select name, item_code, item_name, custom_is_garment_set from `tabSerial No`
		where warehouse = %s and custom_rfid_status = %s""", (warehouse, rfid.READY), as_dict=True)
	for s in serials:
		out["serials"][s.name] = [s.item_code, cint(s.custom_is_garment_set)]
		out["items"][s.item_code] = s.item_name
	if serials:
		names = [s.name for s in serials]
		for chunk in _chunks(names):
			for epc, serial_no, component in frappe.db.sql("""
				select name, serial_no, component from `tabRFID Tag`
				where serial_no in %(serials)s and ifnull(current_assignment, '') != ''
					and status not in %(skip)s""",
				{"serials": chunk, "skip": (*rfid.UNUSABLE, rfid.TAG_SOLD)}):
				out["tags"][epc] = [out["serials"][serial_no][0], serial_no, component or None]
			for name, serial_no, role in frappe.db.sql("""
				select name, serial_no, role from `tabGarment Component` where serial_no in %(serials)s
				order by name""", {"serials": chunk}):
				out["components"][name] = [serial_no, role]

	# Pieces of each item without serial numbers picked by hand: same count as manual_add_check
	for r in frappe.db.sql("""
		select b.item_code, b.actual_qty,
			(select count(*) from `tabRFID Tag` t where t.item_code = b.item_code and t.warehouse = b.warehouse
				and t.status in %(statuses)s and ifnull(t.serial_no, '') = '') as tagged,
			(select ifnull(sum(greatest(u.qty - ifnull(u.settled_qty, 0), 0)), 0) from `tabRFID Unread Sale` u
				where u.item_code = b.item_code and u.warehouse = b.warehouse and u.status = 'Open') as ghost
		from `tabBin` b join `tabItem` i on i.name = b.item_code
		where i.custom_rfid_tracked = 1 and i.has_serial_no = 0 and b.warehouse = %(warehouse)s
			and b.actual_qty > 0""", {"statuses": rfid.IN_STOCK_TAG, "warehouse": warehouse}, as_dict=True):
		actual = cint(flt(r.actual_qty))
		tagged = min(max(cint(r.tagged) - cint(r.ghost), 0), actual)
		out["hand_pick"][r.item_code] = [tagged, actual - tagged]
	return out


def _chunks(values, size=500):
	for i in range(0, len(values), size):
		yield values[i : i + size]


def build_offline_basket(pos_profile, codes, unread_rows=None, from_basket=None):
	"""Turn the reads of a bill made offline into an RFID Basket. Returns its name, or None when RFID is off.

	from_basket: the counter's basket when the connection went, if the bill was started online. Its
	approvals come over and it is closed; its reads are in `codes` already.
	Throws (and the caller's transaction rolls back) when any piece cannot be sold."""
	if not is_enabled():
		return None
	require_station("Billing")
	codes = list(dict.fromkeys(c for c in (rfid.normalize(x) for x in _load(codes)) if c))
	unread_rows = unread_rows or []
	if not codes and not unread_rows and not from_basket:
		return None

	doc = frappe.get_doc({"doctype": "RFID Basket", "pos_profile": pos_profile, "cashier": frappe.session.user,
		"status": "Open"}).insert(ignore_permissions=True)
	old = _take_from_basket(doc, from_basket, pos_profile)
	_release_stale_claims(doc, codes, pos_profile)

	problems = []
	for code in codes:
		res = rfid.resolve_code(code)
		problem = _reject_reason(doc, res)
		if not problem and res.kind == "serial" and cint(
			frappe.db.get_value("Serial No", res.serial_no, "custom_is_garment_set")):
			problem = ("Incomplete Set", "Medium", _("{0} is a set label. Each piece has to be read.").format(code))
		if not problem and res.kind in ("component", "serial") and not cint(setting("allow_label_fallback")):
			problem = ("Barcode Fallback", "Medium",
				_("{0} is a printed label. Label fallback is switched off.").format(code))
		if problem:
			event_type, severity, msg = problem
			msg = _sold_since(code, res) or msg
			rfid.log_exception_on_failure(event_type, _("Offline bill: {0}").format(msg), severity=severity,
				epc=code if res.kind == "tag" else None, serial_no=res.serial_no, pos_profile=pos_profile)
			problems.append(msg)
			continue
		if res.serial_no:
			_claim(doc, res.serial_no)
		else:
			_claim_tag(doc, code)
		doc.append("reads", {"epc": code, "source": "RFID" if res.kind == "tag" else "Barcode",
			"serial_no": res.serial_no, "component": res.component, "item_code": res.item_code,
			"read_at": now_datetime(), "read_by": frappe.session.user})
	if problems:
		frappe.throw("<br>".join(problems), title=_("Pieces on this offline bill are no longer free to sell"))

	missing = _incomplete_sets(doc)
	if missing:
		frappe.throw("<br>".join(missing), title=_("Incomplete set on this offline bill"))
	doc.save(ignore_permissions=True)

	if old:
		for u in old.get("unread") or []:
			doc.append("unread", {k: u.get(k) for k in ("item_code", "qty", "reason", "note", "approved_by",
				"approved_at", "request")})
		doc.save(ignore_permissions=True)
	for row in unread_rows:
		_offline_unread(doc, row)
	return doc.name


def _sold_since(code, res):
	"""The piece was sold after the counter saved its tag list (its tag may already be free again)."""
	if res.kind not in ("tag", "unmapped") and not res.serial_no:
		return None
	filters = {"action": "Sold", "reference_doctype": ["in", ("Sales Invoice", "POS Invoice", "Delivery Note")]}
	if res.kind in ("tag", "unmapped"):
		filters["tag"] = code
	else:
		filters["serial_no"] = res.serial_no
	sold = frappe.get_all("RFID Tag Event", filters, ["reference_name", "event_time"],
		order_by="event_time desc", limit=1)
	if not sold:
		return None
	if res.kind == "tag" and res.tag_status == rfid.TAG_ASSIGNED and not res.serial_no:
		return None  # sold before, tagged again and back in stock: the normal reason applies
	return _("{0} was already sold on {1} ({2}).").format(code, sold[0].reference_name,
		frappe.utils.format_datetime(sold[0].event_time, "dd-MM-yyyy HH:mm"))


def _take_from_basket(doc, name, pos_profile):
	"""The counter's online basket the bill was started on. Only the same cashier's, on this counter,
	not already billed. Closed here: its reads move to the new basket."""
	if not name or not frappe.db.exists("RFID Basket", name):
		return None
	old = frappe.get_doc("RFID Basket", name, for_update=True)
	if old.cashier != frappe.session.user or old.pos_profile != pos_profile or old.status == "Billed":
		return None
	if old.status == "Open":
		_unclaim(old, old.reads)
		old.db_set("status", "Cancelled")
	return old


def _release_stale_claims(doc, codes, pos_profile):
	"""A piece on this bill is still held by another open basket of the same cashier on this counter
	(the basket the counter lost when it went offline, or one it opened after coming back). The piece
	left the shop on this bill, so it comes off that basket."""
	for code in codes:
		res = rfid.resolve_code(code)
		if res.serial_no:
			holder = frappe.db.get_value("Serial No", res.serial_no, "custom_rfid_basket")
		elif res.kind == "tag":
			holder = res.basket
		else:
			continue
		if not holder or holder == doc.name:
			continue
		other = frappe.db.get_value("RFID Basket", holder, ["status", "cashier", "pos_profile", "held"], as_dict=True)
		if not other or other.status != "Open" or cint(other.held) or other.cashier != frappe.session.user \
			or other.pos_profile != pos_profile:
			continue
		stale = frappe.get_doc("RFID Basket", holder, for_update=True)
		gone = [r for r in stale.reads if (res.serial_no and r.serial_no == res.serial_no) or r.epc == code]
		if not gone:
			continue
		stale.reads = [r for r in stale.reads if r not in gone]
		stale.save(ignore_permissions=True)
		_unclaim(stale, gone)


def _incomplete_sets(doc):
	seen = {}
	for r in doc.reads:
		if r.serial_no:
			seen.setdefault(r.serial_no, set()).add(r.component or r.serial_no)
	out = []
	for serial_no, pieces in seen.items():
		if not cint(frappe.db.get_value("Serial No", serial_no, "custom_is_garment_set")):
			continue
		missing = [c.role or c.name for c in rfid.get_components(serial_no) if c.name not in pieces]
		if missing:
			out.append(_("{0} is incomplete. Missing pieces: {1}.").format(serial_no, ", ".join(missing)))
	return out


def _offline_unread(doc, row):
	"""A piece whose tag would not read, approved by the cashier themselves while offline."""
	row = frappe._dict(row or {})
	if unread.approval_mode() != "self":
		frappe.throw(_("{0}: a piece sold without reading its tag needs an approver, which an offline bill "
			"cannot have.").format(row.item_code))
	basket, qty, _warehouse = _unread_basket(doc.name, row.item_code, row.reason, row.qty)
	add_unread_approval(basket.name, row.item_code, qty, row.reason, row.note, frappe.session.user)
