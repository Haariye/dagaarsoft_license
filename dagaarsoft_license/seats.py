"""Users at the same time (like QuickBooks): a site may have N people signed in and working at once.

The Dagaar control server sends `seats` (0 = no limit), `idle_minutes` and `never_count` (staff accounts)
with api.update. A seat is held by a browser session (sid) and is free again when the person signs out,
is signed out by an admin, or does nothing for `idle_minutes` (the page sends a heartbeat only after real
keyboard / mouse / touch use). The same user on several devices takes one seat. Administrator, the
never-count users, website users and API-key requests are never counted.
"""

import hashlib
import json
import time

import frappe
from frappe import _

SEATS_KEY = "dagaarsoft_license_seats"
IDLE_KEY = "dagaarsoft_license_idle_minutes"
NEVER_KEY = "dagaarsoft_license_never_count"
HASH = "dagaarsoft_license:seats"
FULL_MSG = ("Dhammaan {0} kursi waa la isticmaalayaa. Sug ama weydii maamulaha inuu qof ka saaro. / "
            "All {0} users-at-the-same-time are in use. Wait, or ask your admin to sign someone out.")


def _cache():
	return frappe.cache() if callable(frappe.cache) else frappe.cache


def limit():
	return frappe.utils.cint(frappe.db.get_default(SEATS_KEY) or 0)


def idle_seconds():
	return max(5, frappe.utils.cint(frappe.db.get_default(IDLE_KEY) or 30)) * 60


def never_count():
	try:
		names = json.loads(frappe.db.get_default(NEVER_KEY) or "[]")
	except Exception:
		names = []
	return {"Administrator", "Guest"} | {str(n).strip().lower() for n in names if str(n).strip()} | {
		str(n).strip() for n in names if str(n).strip()}


def save(values):
	"""From api.update: seats / idle_minutes / never_count."""
	if "seats" in values:
		frappe.db.set_default(SEATS_KEY, str(max(0, frappe.utils.cint(values.get("seats")))))
	if "idle_minutes" in values:
		frappe.db.set_default(IDLE_KEY, str(max(5, frappe.utils.cint(values.get("idle_minutes")) or 30)))
	if "never_count" in values:
		names = values.get("never_count") or []
		if isinstance(names, str):
			names = json.loads(names) if names.strip().startswith("[") else names.split(",")
		frappe.db.set_default(NEVER_KEY, json.dumps(sorted({str(n).strip() for n in names if str(n).strip()})))


def counted(user):
	if not user or user in never_count() or user.lower() in never_count():
		return False
	return frappe.db.get_value("User", user, "user_type") == "System User"


def _is_api_request():
	try:
		return bool(frappe.get_request_header("Authorization"))
	except Exception:
		return False


def _sid():
	sid = getattr(frappe.session, "sid", None)
	return sid if sid and sid != "Guest" else None


def _key(sid):
	return hashlib.sha256(sid.encode()).hexdigest()[:16]


def _all():
	out = {}
	for k, v in (_cache().hgetall(HASH) or {}).items():
		k = k.decode() if isinstance(k, bytes) else k
		try:
			out[k] = json.loads(v) if isinstance(v, str) else v
		except Exception:
			continue
	return out


def holders(now=None):
	"""{sid: entry} for seats still held; idle and signed-out sessions are dropped here."""
	now = now or time.time()
	entries = _all()
	if not entries:
		return {}
	live = {r[0] for r in frappe.db.sql("select sid from `tabSessions` where sid in %s", [tuple(entries)])}
	out = {}
	for sid, e in entries.items():
		if sid not in live or now - float(e.get("seen") or 0) > idle_seconds() or not counted(e.get("user")):
			_cache().hdel(HASH, sid)
		else:
			out[sid] = e
	return out


def in_use(entries=None):
	entries = holders() if entries is None else entries
	return len({e.get("user") for e in entries.values()})


def _hold(sid, user, now):
	req = getattr(frappe.local, "request", None)
	agent = (req.headers.get("User-Agent") if req else "") or ""
	_cache().hset(HASH, sid, json.dumps({"user": user, "seen": now, "since": now, "ip": getattr(frappe.local,
	              "request_ip", None), "device": _device(agent)}))


def _device(agent):
	a = agent.lower()
	kind = "Phone" if any(x in a for x in ("android", "iphone", "mobile")) else "Computer"
	for name in ("Edg", "Chrome", "Firefox", "Safari"):
		if name.lower() in a:
			return f"{kind} · {'Edge' if name == 'Edg' else name}"
	return kind


def claim(user=None, sid=None, touch=True):
	"""Keep / take a seat for this session. False = all seats are taken by other people."""
	user = user or frappe.session.user
	sid = sid or _sid()
	seats = limit()
	if not sid or seats <= 0 or not counted(user) or _is_api_request():
		return True
	now = time.time()
	entries = holders(now)
	mine = entries.get(sid)
	if mine:
		if touch and now - float(mine.get("seen") or 0) > 30:
			mine["seen"] = now
			_cache().hset(HASH, sid, json.dumps(mine))
		return True
	users = {e.get("user") for e in entries.values()}
	if user not in users and len(users) >= seats:
		return False
	_hold(sid, user, now)
	return True


def release(sid=None):
	sid = sid or _sid()
	if sid:
		_cache().hdel(HASH, sid)


def full_message():
	return _(FULL_MSG).format(limit())


# ---------------------------------------------------------------- hooks


def on_session_creation():
	if not claim():
		if hasattr(frappe.local, "login_manager"):
			frappe.local.login_manager.logout()
		frappe.throw(full_message(), frappe.AuthenticationError, title=_("DagaarSoft License"))


def on_logout(login_manager=None):
	release()


def before_request():
	"""A session whose seat went idle and was taken by someone else is signed out."""
	user = getattr(frappe.session, "user", "Guest")
	if user == "Guest" or limit() <= 0:
		return
	path = frappe.request.path if getattr(frappe, "request", None) else ""
	if path in ("/api/method/logout", "/login") or path.startswith("/assets/") or path.startswith(
			"/api/method/dagaarsoft_license.seats."):
		return
	sid = _sid()
	if not sid or _cache().hget(HASH, sid):
		return  # holds a seat (kept fresh by the heartbeat)
	if claim(user, sid):
		return
	frappe.local.login_manager.logout()
	frappe.db.commit()
	if path.startswith("/api/"):
		frappe.throw(full_message(), frappe.AuthenticationError)
	from werkzeug.routing import RequestRedirect

	raise RequestRedirect("/login")


# ---------------------------------------------------------------- page calls


@frappe.whitelist(methods=["POST"])
def ping():
	"""Heartbeat after real use of the page: keeps the seat, or tells the page it was lost."""
	if limit() <= 0:
		return {"ok": True, "seats": 0}
	if claim():
		return {"ok": True, "seats": limit(), "active": in_use()}
	frappe.local.login_manager.logout()
	return {"ok": False, "message": full_message()}


def _can_manage():
	roles = set(frappe.get_roles())
	return frappe.session.user == "Administrator" or "System Manager" in roles


@frappe.whitelist()
def who():
	"""Who's signed in (client admins)."""
	if not _can_manage():
		frappe.throw(_("Only your system manager can see this."), frappe.PermissionError)
	entries = holders()
	me = _sid()
	rows = []
	for sid, e in sorted(entries.items(), key=lambda x: -float(x[1].get("seen") or 0)):
		rows.append({"id": _key(sid), "user": e.get("user"), "full_name": frappe.utils.get_fullname(e.get("user")),
		             "device": e.get("device"), "ip": e.get("ip"), "me": sid == me,
		             "since": frappe.utils.format_datetime(_dt(e.get("since"))),
		             "seen_minutes": int(max(0, time.time() - float(e.get("seen") or 0)) // 60)})
	return {"seats": limit(), "active": in_use(entries), "idle_minutes": idle_seconds() // 60, "rows": rows}


def _dt(ts):
	import datetime

	return frappe.utils.convert_utc_to_system_timezone(datetime.datetime.utcfromtimestamp(float(ts or 0))).replace(
		tzinfo=None)


@frappe.whitelist(methods=["POST"])
def sign_out(id):
	if not _can_manage():
		frappe.throw(_("Only your system manager can sign people out."), frappe.PermissionError)
	for sid in list(_all()):
		if _key(sid) == id:
			if sid == _sid():
				frappe.throw(_("Use Sign Out in your own menu."))
			from frappe.sessions import delete_session

			delete_session(sid, reason="Signed out by the site admin (seat freed)")
			release(sid)
			return {"ok": True}
	return {"ok": False}
