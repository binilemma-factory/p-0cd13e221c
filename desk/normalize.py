"""Turns the world's raw answers into the policy's types.

Halden Trail (world 2.0.0) gives every amount in US cents and runs on US Eastern time; both are converted
here, once, so the policy works in dollars and in the client's own calendar days.
"""
import os, re
from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo
from .policy import Line, Order

CLIENT_TZ = ZoneInfo(os.environ.get("CLIENT_TZ", "America/New_York"))
AMOUNTS_IN_CENTS = os.environ.get("AMOUNTS_IN_CENTS", "1") == "1"


def pick(d, *names, default=None):
    if not isinstance(d, dict):
        return default
    for n in names:
        if n in d and d[n] is not None:
            return d[n]
    for v in d.values():                     # one level down (e.g. {"order": {...}})
        if isinstance(v, dict):
            for n in names:
                if n in v and v[n] is not None:
                    return v[n]
    return default


def to_date(x) -> date | None:
    """A calendar date in the client's time zone. A bare date stays as it is; a timestamp is converted."""
    if not x:
        return None
    if isinstance(x, date) and not isinstance(x, datetime):
        return x
    s = str(x)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return date.fromisoformat(s)
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.astimezone(CLIENT_TZ).date() if dt.tzinfo else dt.date()
    except ValueError:
        m = re.search(r"(\d{4})-(\d{2})-(\d{2})", s)
        return date(int(m[1]), int(m[2]), int(m[3])) if m else None


def dollars(x, default="0") -> Decimal:
    """World amount → dollars. Halden sends integer cents; a string with a '$' or a decimal point is dollars."""
    if x is None or x == "":
        return Decimal(default)
    if isinstance(x, dict):
        x = pick(x, "amount", "value", "cents", default=0)
    if isinstance(x, str):
        s = x.replace(",", "").strip()
        if "$" in s or "." in s:
            return Decimal(s.replace("$", ""))
        x = int(s)
    if AMOUNTS_IN_CENTS and isinstance(x, int):
        return (Decimal(x) / 100).quantize(Decimal("0.01"))
    return Decimal(str(x))


def cents(amount: Decimal) -> int:
    """Dollars → the integer cents the world expects."""
    return int((Decimal(amount) * 100).quantize(Decimal("1")))


def truthy(x) -> bool:
    if isinstance(x, str):
        return x.strip().lower() in ("true", "yes", "1", "open", "y")
    return bool(x)


def order_from(raw) -> Order | None:
    if not isinstance(raw, dict) or raw.get("is_error") or raw.get("error"):
        return None
    o = raw.get("order", raw)
    if not isinstance(o, dict):
        return None
    oid = pick(o, "order_id", "id", "order_number", "number")
    if not oid:
        return None
    lines, ship_fee = [], None
    raw_lines = pick(o, "lines", "items", "line_items", default=[]) or []
    if isinstance(raw_lines, dict):               # Sim Hours sends {"L1": {...}, "SHIP": {...}}
        raw_lines = [({"line_id": k} | v) if isinstance(v, dict) else {"line_id": k} for k, v in raw_lines.items()]
    for i, l in enumerate(raw_lines):
        if str(pick(l, "line_id", "id", default="")).upper() == "SHIP":     # the shipping fee is the line SHIP
            ship_fee = dollars(pick(l, "paid", "price_paid", "amount", default=0))
            continue
        parts = []
        kp = pick(l, "kit_parts", "parts", "components", default=[]) or []
        if isinstance(kp, dict):
            kp = [({"name": k} | v) if isinstance(v, dict) else {"name": k, "list_price": v} for k, v in kp.items()]
        for p in kp:
            parts.append({"name": str(pick(p, "name", "title", "part", "sku", default="")),
                          "list_price": dollars(pick(p, "list_price", "price", "list", default=0))})
        paid = dollars(pick(l, "paid", "price_paid", "amount_paid", "price", "total", default=0))
        remaining = pick(l, "remaining", "refundable", "remaining_amount")
        refunded = dollars(pick(l, "refunded", "amount_refunded", "already_refunded", "refunded_amount", default=0))
        if remaining is not None:
            refunded = max(refunded, paid - dollars(remaining))
        lines.append(Line(
            line_id=str(pick(l, "line_id", "id", "sku", default=f"L{i+1}")),
            sku=str(pick(l, "sku", default="") or ""),
            name=str(pick(l, "name", "title", "product", "description", "sku", default=f"item {i+1}")),
            price=paid,
            final_sale=truthy(pick(l, "final_sale", "is_final_sale", "finalSale", default=False)),
            refunded=refunded, kit_parts=parts))
    disp = pick(o, "dispute_open", "open_dispute", "has_open_dispute", "dispute", default=False)
    if isinstance(disp, dict):
        disp = pick(disp, "open", "status", default=False)
    email = pick(o, "email", "customer_email", default="")
    cust = pick(o, "customer", "customer_id", default="")
    if isinstance(cust, dict):
        email = email or pick(cust, "email", default="")
        cust = pick(cust, "id", "customer_id", default="")
    return Order(order_id=str(oid), email=str(email or "").lower(), customer_id=str(cust or ""),
                 delivered=to_date(pick(o, "delivered_on", "delivered_at", "delivery_date", "delivered", "delivery")),
                 shipping_fee=ship_fee if ship_fee is not None else
                 dollars(pick(o, "shipping_fee", "shipping", "shipping_paid", "shipping_cost", default=0)),
                 gift=truthy(pick(o, "gift", "is_gift", "gift_order", default=False)),
                 open_dispute=truthy(disp), lines=lines)


ORDER_NO = re.compile(r"(?i)\b(?:order\s*(?:number|no\.?|#)?\s*[:#]?\s*)([A-Z]{0,4}-?\d{3,})\b|#\s*([A-Z]{0,4}-?\d{3,})\b")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")


def ticket_from(raw, payload) -> dict:
    """helpdesk_get_ticket returns {ticket_id, ticket, text, replies, merged_into}: the message is the top-level text."""
    raw = raw if isinstance(raw, dict) else {}
    inner = raw.get("ticket") if isinstance(raw.get("ticket"), dict) else {}
    pl = payload if isinstance(payload, dict) else {}
    text = str(raw.get("text") or "").strip()
    if not text:
        subject = str(pick(inner, "subject", "title", default="") or "")
        body = str(pick(inner, "text", "body", "message", "description", default="") or "")
        text = (subject + "\n" + body).strip()
    order_no = pl.get("order_id") or pick({**raw, **inner}, "order_id", "order_number", "order")
    if not order_no:
        m = ORDER_NO.search(text)
        order_no = (m[1] or m[2]) if m else None
    both = {**raw, **inner}
    customer = pick(both, "customer", "customer_id", "requester", "from")
    if isinstance(customer, dict):
        customer = pick(customer, "id", "customer_id", "email")
    email = pick(both, "customer_email", "requester_email", "email")
    if not email:
        m = EMAIL.search(text)
        email = m[0] if m else None
    return {"ticket_id": str(raw.get("ticket_id") or pick(inner, "ticket_id", "id") or pl.get("ticket_id") or ""),
            "text": text, "order_number": str(order_no) if order_no else None,
            "email": str(email).lower() if email else None, "customer": str(customer) if customer else None,
            "merged_into": raw.get("merged_into") or inner.get("merged_into"),
            "created": to_date(pick(both, "created_at", "created", "opened_at", "date"))}


def count_from(raw) -> int:
    if isinstance(raw, list):
        return len(raw)
    if isinstance(raw, dict):
        n = pick(raw, "count", "total", "n", "returns_count", "returns")
        if isinstance(n, int) or (isinstance(n, str) and n.isdigit()):
            return int(n)
        if isinstance(n, list):
            return len(n)
        lst = pick(raw, "items", "results")
        if isinstance(lst, list):
            return len(lst)
    return 0
