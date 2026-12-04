"""A physical count sent from the handheld app.

`push` turns what the phone counted into a Physical Audit in Draft. It changes no stock and no tag:
the record only shows what the phone saw, for a manager to look at.
"""

import frappe
from frappe import _
from frappe.utils import cint, flt, get_datetime

from rfid_retail import rfid
from rfid_retail.api.pos import _load
from rfid_retail.settings import require_station

MAX_ITEMS = 20000
MAX_TAGS = 100000
RESULTS = ("Matched", "Missing", "Unknown")
# Why a count differs; the same list as the Physical Audit Item's Reason field.
REASONS = ("Theft", "Damage", "Misbilled", "Misplaced", "Tag fault")
MAX_PHOTOS = 5
MAX_PHOTO_BYTES = 4 * 1024 * 1024
JPEG_MAGIC = bytes([0xFF, 0xD8, 0xFF])
PNG_MAGIC = bytes([0x89, 0x50, 0x4E, 0x47])


@frappe.whitelist(methods=["POST"])
def push(client_id=None, warehouse=None, downloaded_at=None, items=None, tags=None, device_info=None, device_id=None):
	"""Creates a Physical Audit (Draft) and returns `{name, duplicate}`.

	client_id: an ID the app makes up for this push. Sending the same one again (a retry after a lost
	reply) returns the record it already made instead of a second one; a new push has a new ID.
	items: [{item_code, system_qty, scanned_qty, erp_stock_qty, reason?, remarks?}] with reason one of REASONS
	device_id: the handheld's ID, as registered with register_device (links the count to the device)
	tags:  [{epc, item_code?, result}] with result Matched / Missing / Unknown
	"""
	require_station("Stock Audit")

	client_id = (client_id or "").strip()
	if not client_id or len(client_id) > 64:
		frappe.throw(_("The push needs an ID (up to 64 characters)."))
	existing = frappe.db.get_value("Physical Audit", {"client_id": client_id}, ["name", "operator"], as_dict=True)
	if existing:
		if existing.operator != frappe.session.user:
			frappe.throw(_("This push ID is already used."))
		return {"name": existing.name, "duplicate": True}

	if not warehouse or not frappe.db.exists("Warehouse", warehouse):
		frappe.throw(_("Warehouse {0} not found.").format(warehouse or ""), frappe.DoesNotExistError)

	item_rows = _item_rows(_load(items))
	tag_rows = _tag_rows(_load(tags))
	if not item_rows and not tag_rows:
		frappe.throw(_("There is nothing to send: no items and no tags."))

	doc = frappe.get_doc({
		"doctype": "Physical Audit",
		"warehouse": warehouse,
		"client_id": client_id,
		"downloaded_at": _when(downloaded_at),
		"device_info": (device_info or "")[:140] or None,
		"device": device_id if device_id and frappe.db.exists("RFID Device", device_id) else None,
		"items": item_rows,
		"tags": tag_rows,
	})
	doc.insert()  # as the caller, so the doctype's own permissions apply as well as the station rule
	return {"name": doc.name, "duplicate": False}


@frappe.whitelist(methods=["POST"])
def attach_photo(name=None, item_code=None):
	"""Adds one photo (multipart field `file`) to a Physical Audit that is still a draft, against one of its items.

	The file is kept private on the audit, and its link is added to the item's Photos. Up to MAX_PHOTOS per
	item, MAX_PHOTO_BYTES each, images only."""
	require_station("Stock Audit")
	doc = frappe.get_doc("Physical Audit", name)
	doc.check_permission("write")
	if doc.docstatus != 0:
		frappe.throw(_("Photos can only be added while the count is a draft."))
	row = next((r for r in doc.items if r.item_code == item_code), None)
	if not row:
		frappe.throw(_("{0} is not in this count.").format(item_code or ""))

	upload = frappe.request.files.get("file") if getattr(frappe, "request", None) else None
	if not upload:
		frappe.throw(_("No photo was sent."))
	content = upload.stream.read(MAX_PHOTO_BYTES + 1)
	if len(content) > MAX_PHOTO_BYTES:
		frappe.throw(_("The photo is too large (limit {0} MB).").format(MAX_PHOTO_BYTES // (1024 * 1024)))
	if not _looks_like_image(content):
		frappe.throw(_("Only photos (JPEG or PNG) can be attached."))
	current = [u for u in (row.photos or "").splitlines() if u.strip()]
	if len(current) >= MAX_PHOTOS:
		frappe.throw(_("At most {0} photos per item.").format(MAX_PHOTOS))

	ext = "png" if content.startswith(PNG_MAGIC) else "jpg"
	file = frappe.get_doc({
		"doctype": "File",
		"file_name": f"{doc.name}-{item_code}-{len(current) + 1}.{ext}".replace("/", "-"),
		"attached_to_doctype": "Physical Audit",
		"attached_to_name": doc.name,
		"is_private": 1,
		"content": content,
	}).insert()
	frappe.db.set_value("Physical Audit Item", row.name, "photos", chr(10).join(current + [file.file_url]))
	return {"file_url": file.file_url, "photos": len(current) + 1}


def _looks_like_image(content):
	return content.startswith(JPEG_MAGIC) or content.startswith(PNG_MAGIC)


def _when(value):
	if not value:
		return None
	try:
		return get_datetime(value)
	except Exception:
		return None


def _item_rows(rows):
	if len(rows) > MAX_ITEMS:
		frappe.throw(_("Too many items in one push (limit {0}).").format(MAX_ITEMS))
	out = []
	for r in rows:
		code = (r.get("item_code") or "").strip()
		if not code:
			frappe.throw(_("An item row has no item code."))
		out.append({
			"item_code": code,
			"system_qty": cint(r.get("system_qty")),
			"scanned_qty": cint(r.get("scanned_qty")),
			"erp_stock_qty": flt(r.get("erp_stock_qty")),
			"reason": r.get("reason") if r.get("reason") in REASONS else None,
			"remarks": (r.get("remarks") or "").strip()[:500] or None,
		})
	return out


def _tag_rows(rows):
	if len(rows) > MAX_TAGS:
		frappe.throw(_("Too many tags in one push (limit {0}).").format(MAX_TAGS))
	out = []
	for r in rows:
		epc = rfid.normalize(r.get("epc"))
		result = r.get("result")
		if not epc:
			continue
		if result not in RESULTS:
			frappe.throw(_("Tag {0}: result must be one of {1}.").format(epc, ", ".join(RESULTS)))
		out.append({"epc": epc, "item_code": (r.get("item_code") or "").strip() or None, "result": result})
	return out
