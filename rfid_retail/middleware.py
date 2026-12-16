"""Exit-gate reader middleware client.

The middleware (Flask app next to the Zebra FX9600) keeps its own list of tags and sounds the
buzzer for any tag that is reusable or not whitelisted. ERP keeps it up to date:

	push_items(epcs)  POST   /api/master/items        add / update tags
	mark_sold(epcs)   POST   /api/pos/transaction     sold tags become whitelisted
	delete_items(epcs) DELETE /api/master/items       remove tags

Tags are identified by EPC only. A failure never raises into the caller (a sale must not fail
because the reader PC is down): it is logged as an RFID Exception instead.
"""

import frappe
import requests
from frappe import _
from frappe.utils import cint

from rfid_retail import rfid
from rfid_retail.settings import get as setting
from rfid_retail.settings import is_enabled

# Name of the list in the sale and delete calls (fixed by the middleware). It carries EPCs.
IDS_KEY = "epcs"

# Seconds to wait for the middleware on any call (fixed, not a setting).
TIMEOUT = 5

# Tag statuses the gate lets through: the piece has been paid for.
WHITELISTED_STATUSES = (rfid.TAG_SOLD,)


def enabled():
	return bool(is_enabled() and cint(setting("middleware_enabled")) and (setting("middleware_url") or "").strip())


def _url(path):
	return (setting("middleware_url") or "").strip().rstrip("/") + path


def _call(method, path, payload, what):
	"""Send one request. Returns the reply on success, None (and logs) on any failure."""
	try:
		response = requests.request(method, _url(path), json=payload, timeout=TIMEOUT)
		response.raise_for_status()
		return response
	except Exception as e:
		rfid.log_exception("Middleware Sync Failed", _("{0} failed: {1}").format(what, e), severity="Medium")
		return None


def _unmatched(epcs, response):
	"""EPCs the middleware did not report back as updated (it answers 200 even when it knew none of them).

	Reads the list the reply gives back (`updated_items` for a sale, `items` for the item upload).
	Returns [] when the reply has no usable list, since nothing can be judged then.
	"""
	try:
		body = response.json()
		updated = body.get("updated_items") if "updated_items" in body else body.get("items")
	except Exception:
		return []
	if not isinstance(updated, list):
		return []
	matched = {str(i.get("epc") or "").strip().upper() for i in updated if isinstance(i, dict)}
	if matched == {""}:
		# the items carry no EPC to compare: all we can check is how many came back
		return list(epcs) if not updated else []
	return [e for e in epcs if str(e).strip().upper() not in matched]


def _barcode(item_code):
	"""The item's first barcode, or "" when it has none."""
	if not item_code:
		return ""
	return frappe.db.get_value("Item Barcode", {"parent": item_code, "parenttype": "Item"}, "barcode", order_by="idx asc") or ""


def item_payload(tag):
	"""One middleware item from an RFID Tag (name, doc or dict with the fields below)."""
	if isinstance(tag, str):
		tag = frappe.db.get_value("RFID Tag", tag, ["epc", "item_code", "status", "rfid_reusable"], as_dict=True)
	return {
		"epc": tag.epc,
		"item_name": frappe.db.get_value("Item", tag.item_code, "item_name") if tag.item_code else None,
		"barcode_number": _barcode(tag.item_code),
		"reusable": bool(cint(tag.rfid_reusable)),
		"whitelisted": tag.status in WHITELISTED_STATUSES,
		"tag_status": "inactive" if tag.status in rfid.UNUSABLE else "active",
	}


def push_items(epcs):
	"""Add or update tags in the middleware (API 1).

	Returns {"sent", "skipped", "failed"}. A tag with no item is skipped (the middleware ignores
	an item without a name); one the middleware does not report back as added or updated is failed.
	"""
	result = {"sent": 0, "skipped": 0, "failed": 0}
	if not enabled() or not epcs:
		return result
	items = []
	for epc in epcs:
		if not frappe.db.exists("RFID Tag", epc):
			continue
		item = item_payload(epc)
		if item["item_name"]:
			items.append(item)
		else:
			result["skipped"] += 1
	if not items:
		return result
	sent = [i["epc"] for i in items]
	response = _call("POST", "/api/master/items", items,
		_("Sending {0} tag(s) to the reader middleware").format(len(items)))
	if response is None:
		result["failed"] = len(items)
		return result
	missing = _unmatched(sent, response)
	if missing:
		rfid.log_exception("Middleware Sync Failed",
			_("The reader middleware did not accept {0} of {1} tag(s): {2}").format(
				len(missing), len(sent), ", ".join(missing[:20])), severity="Medium",
			epc=missing[0] if len(missing) == 1 else None)
	result["failed"] = len(missing)
	result["sent"] = len(sent) - len(missing)
	return result


def mark_sold(epcs):
	"""Tell the middleware these tags were sold, so the gate stays silent (API 2)."""
	if not enabled() or not epcs:
		return False
	response = _call("POST", "/api/pos/transaction", {IDS_KEY: list(epcs)},
		_("Marking {0} sold tag(s) in the reader middleware").format(len(epcs)))
	if response is None:
		return False
	missing = _unmatched(epcs, response)
	if missing:
		rfid.log_exception("Middleware Sync Failed",
			_("The reader middleware did not know {0} of {1} sold tag(s), so the gate may still alarm on them: {2}").format(
				len(missing), len(epcs), ", ".join(missing)), severity="Medium", epc=missing[0] if len(missing) == 1 else None)
		return False
	return True


def delete_items(epcs):
	"""Remove tags from the middleware (API 3)."""
	if not enabled() or not epcs:
		return False
	return bool(_call("DELETE", "/api/master/items", {IDS_KEY: list(epcs)},
		_("Removing {0} tag(s) from the reader middleware").format(len(epcs))))


def queue_mark_sold(epcs):
	"""Send the sale after the invoice is committed, off the request, so billing never waits on the reader PC."""
	if enabled() and epcs:
		frappe.enqueue("rfid_retail.middleware.mark_sold", queue="short", enqueue_after_commit=True, epcs=list(epcs))


def queue_delete(epcs):
	"""Remove tags from the middleware after the change is committed, off the request."""
	if enabled() and epcs:
		frappe.enqueue("rfid_retail.middleware.delete_items", queue="short", enqueue_after_commit=True, epcs=list(epcs))


def on_tag_update(doc, method=None):
	"""Keep the middleware in step when a tag is created or what the gate looks at changes.

	Only a new tag, a changed Reusable flag, a new item, or a status change triggers a push.
	A tag freed after a sale has no item any more, so it is skipped and the sale's whitelist stays.
	"""
	if not enabled():
		return
	before = doc.get_doc_before_save()
	if before and cint(before.rfid_reusable) == cint(doc.rfid_reusable) and (
		before.status == doc.status
	) and (before.item_code or None) == (doc.item_code or None):
		return
	frappe.enqueue("rfid_retail.middleware.push_items", queue="short", enqueue_after_commit=True, epcs=[doc.name])


def _first_barcode(doc):
	rows = sorted(doc.get("barcodes") or [], key=lambda r: r.idx or 0)
	return (rows[0].barcode if rows else "") or ""


def on_item_update(doc, method=None):
	"""An item's name or first barcode changed: send its tagged garments again."""
	if not enabled():
		return
	before = doc.get_doc_before_save()
	if before and before.item_name == doc.item_name and _first_barcode(before) == _first_barcode(doc):
		return
	if frappe.db.exists("RFID Tag", {"item_code": doc.name}):
		frappe.enqueue("rfid_retail.middleware.push_item_tags", queue="short", enqueue_after_commit=True, item_code=doc.name)


def push_item_tags(item_code):
	epcs = frappe.get_all("RFID Tag", filters={"item_code": item_code}, pluck="name")
	for start in range(0, len(epcs), BATCH):
		push_items(epcs[start : start + BATCH])


def on_tag_trash(doc, method=None):
	"""A tag deleted in ERP is removed from the middleware too (sent after the delete is committed)."""
	if enabled():
		frappe.enqueue("rfid_retail.middleware.delete_items", queue="short", enqueue_after_commit=True, epcs=[doc.name])


@frappe.whitelist()
def test_connection(url=None):
	"""RFID Settings button: ask the middleware's /api/health and say whether it answered."""
	frappe.only_for(("System Manager", "RFID Store Manager"))
	url = (url or setting("middleware_url") or "").strip().rstrip("/")
	if not url:
		return {"ok": False, "message": _("Enter the middleware URL first.")}
	if not url.lower().startswith(("http://", "https://")):
		return {"ok": False, "message": _("The URL must start with http:// or https://")}
	wait = TIMEOUT
	try:
		response = requests.get(url + "/api/health", timeout=wait)
	except requests.exceptions.Timeout:
		return {"ok": False, "message": _("No answer from {0} within {1} seconds.").format(url, wait)}
	except requests.exceptions.ConnectionError:
		return {"ok": False, "message": _("Could not reach {0}. Check the address, that the middleware is running and the firewall allows it.").format(url)}
	except Exception as e:
		return {"ok": False, "message": _("Test failed: {0}").format(e)}
	if response.ok:
		return {"ok": True, "message": _("Connected: {0} answered OK ({1}).").format(url, response.status_code)}
	return {"ok": False, "message": _("{0} answered, but with HTTP {1} for /api/health.").format(url, response.status_code)}


NOTIFY_ROLES = ("System Manager", "RFID Store Manager")


@frappe.whitelist(allow_guest=True, methods=["POST"])
def notify(message=None, epcs=None):
	"""The middleware calls this (when it decides to) to tell the store something happened to its tag list,
	for example that items were cleared from its cache. ERP shows the message to the store managers as a bell
	notification, and logs an RFID Exception to follow up. No popup (it would disturb billing). Nothing is changed or sent back.
	"""
	# open on purpose: the middleware calls it without a key. It only raises an alert, nothing is changed.
	text = (message or "").strip()[:500] or _("The reader middleware reported a change to its item list.")
	epcs = [str(e).strip() for e in (frappe.parse_json(epcs) if epcs else []) if str(e).strip()]
	if epcs:
		text += "\n" + _("Tags: {0}").format(", ".join(epcs[:20]) + (" ..." if len(epcs) > 20 else ""))
	text += "\n" + _("Open RFID Tag, select the tags (or none for all) and use Menu > Send to Middleware.")
	frappe.set_user("Administrator")  # a guest call: the alert is written on the system's behalf
	rfid.log_exception("Middleware Sync Failed", text, severity="High", epc=epcs[0] if len(epcs) == 1 else None)
	users = set(frappe.get_all("Has Role", filters={"role": ["in", NOTIFY_ROLES], "parenttype": "User"}, pluck="parent"))
	users.discard("Guest")
	for user in users:
		if not frappe.db.get_value("User", user, "enabled"):
			continue
		subject = _("Reader middleware: {0}").format(text.splitlines()[0])
		# the same message still unread: do not ring the bell again
		if frappe.db.exists("Notification Log", {"for_user": user, "subject": subject, "read": 0}):
			continue
		frappe.get_doc({"doctype": "Notification Log", "for_user": user, "type": "Alert",
			"subject": subject,
			"email_content": text.replace("\n", "<br>")}).insert(ignore_permissions=True)
	return {"status": "success"}


BATCH = 500


@frappe.whitelist()
def send_tags(epcs=None):
	"""RFID Tag list button: send the selected tags (or every tag when none is selected) to the middleware."""
	frappe.only_for(("System Manager", "RFID Store Manager", "RFID Stock Operator"))
	if not enabled():
		frappe.throw(_("Reader middleware is not switched on. Set it up in RFID Settings > Reader middleware."))
	epcs = frappe.parse_json(epcs) if epcs else frappe.get_all("RFID Tag", pluck="name")
	total = {"sent": 0, "skipped": 0, "failed": 0}
	for start in range(0, len(epcs), BATCH):
		for key, n in push_items(epcs[start : start + BATCH]).items():
			total[key] += n
	return total
