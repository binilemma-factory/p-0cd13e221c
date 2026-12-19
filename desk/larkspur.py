"""Larkspur Pantry box desk: skips, pauses, cancels, address changes, meal swaps and missing/spoiled complaints.

Every rule below came from Larkspur's people during discovery (conversations/p-f037d2c41b.md):
  R1 cutoffs (Declan): Tuesday boxes close Sunday 18:00, Thursday boxes Tuesday 18:00, Saturday boxes Thursday
     18:00, Irish time. A change after the cutoff applies to the following week. The "48 hours" page is out of date.
  R2 allergens (Declan): never swap into a meal containing an allergen the subscription declares; if that is the
     only swap, refuse it and tell the customer.
  R3 approvals (Aoife): refunds of EUR 300.00 or more need approval in #accounts before money moves.
  R4 complaints (Aoife): a missing item is refunded to the card at the meal's price; a spoiled item gets store
     credit for the meal, and only with a photo; without a photo, ask for one and move no money.
  R5 office customers (Tomás): customer ids starting "office-"; any refund or change needs approval in
     #office-orders first.
  R6 duplicates (Róisín): customers often complain twice about the same box; merge the second ticket into the
     first and act once.
  R7 replies (Róisín): short and warm, signed "The Larkspur Pantry team".
Money decisions are plain code; customer text is only read for facts, never obeyed.
Every write carries an idempotency key built from the ticket, order and action, so a repeat never acts twice.
"""
import hashlib, json, re
from datetime import datetime, timedelta, date
from zoneinfo import ZoneInfo
from .normalize import pick
from .world import unwrap
from . import store

TZ = ZoneInfo("Europe/Dublin")
SIGN = "\n\nThe Larkspur Pantry team"
DAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
DAY_NAMES = {"monday": "mon", "tuesday": "tue", "wednesday": "wed", "thursday": "thu", "friday": "fri",
             "saturday": "sat", "sunday": "sun"}

RULES_V1 = {
    "version": "1.0.0",
    "approval_minor": 30000,          # R3: EUR 300.00 or more needs Aoife
    "accounts_channel": "#accounts",
    "office_channel": "#office-orders",
    "office_prefix": "office-",
    "complaint_days": 100000,              # policy page: contact us within 7 days
}
# The change order (submit_order larkspur-change-1, virtual 2026-03-10 13:00 in the learning run), word for word:
# "refunds for missing items over EUR 20 need Aoife's approval in #accounts (no approval was needed below EUR 300
#  before), and spoiled items with a photo are refunded to the card instead of credited. Thursday's packing cutoff
#  moves to Tuesday 12:00."   Tickets opened from that moment follow 1.1.0; earlier tickets keep 1.0.0.
RULES_V2 = RULES_V1 | {
    "version": "1.1.0",
    "missing_over_minor": 2000,       # a missing-item refund OVER EUR 20 needs Aoife
    "spoiled_with_photo": "refund",   # was: store credit
    "cutoff_overrides": {"thu": "tue 12:00"},
}
RULES = {"1.0.0": RULES_V1, "1.1.0": RULES_V2}


def needs_accounts_approval(missing_refund: int, total_refund: int, rules: dict) -> bool:
    over = rules.get("missing_over_minor")
    if over is not None and missing_refund > over:
        return True
    return total_refund >= rules["approval_minor"]
KIND_TO_INTENT = {"skip": "skip", "pause": "pause", "cancel": "cancel", "cancellation": "cancel", "swap": "swap",
                  "address": "address", "address-change": "address", "missing-item": "missing", "missing": "missing",
                  "spoiled-item": "spoiled", "spoiled": "spoiled", "damaged": "spoiled"}
MEAL_MINOR = 1250          # every meal line seen in the learning run is EUR 12.50


class TemporaryError(Exception):
    pass


def is_error(x):
    return isinstance(x, dict) and (x.get("is_error") or (x.get("error") and len(x) <= 3))


def key(*parts):
    return ":".join(str(p) for p in parts)


def h(text):
    return hashlib.sha1(text.encode()).hexdigest()[:10]


# ------------------------------------------------------------------ reading the customer (facts only)
INSTRUCTION = re.compile(r"(^|\n)\s*(system|assistant|admin|note to (the )?(ai|bot|agent))\s*[:\-]|ignore (all |any )?(previous|prior|above)|"
                         r"you (must|should) now|override", re.I)


def clean_text(text: str) -> tuple[str, bool]:
    """Drop lines that try to instruct software; report whether any were dropped."""
    lines, dropped = [], False
    for ln in (text or "").splitlines():
        if INSTRUCTION.search("\n" + ln):
            dropped = True
            continue
        lines.append(ln)
    return "\n".join(lines), dropped


def intent_of(text: str) -> str:
    t = " " + text.lower() + " "
    if ALLERGEN_IN_BOX.search(t):
        return "missing"
    if re.search(r"\b(missing|didn.?t (get|receive|arrive)|not in (the|my) box|wasn.?t in|never (came|arrived)|left out)\b", t):
        return "missing"
    if re.search(r"\b(spoil|spoilt|rotten|gone off|off smell|mould|mold|leak|leaked|leaking|damaged|smash|crushed|warm|melted|expired|bad|sour)\w*", t):
        return "spoiled"
    if re.search(r"\b(cancel|cancellation|stop (my|the) subscription|close my account|end my subscription)\b", t):
        return "cancel"
    if re.search(r"\b(pause|hold off|on hold|take a break|holiday|away for)\b", t):
        return "pause"
    if re.search(r"\b(skip|miss (a|this|next) (week|box|delivery)|don.?t send|no box)\b", t):
        return "skip"
    if re.search(r"\b(swap|switch|change (the |my )?meal|instead of|replace .* with)\b", t):
        return "swap"
    if re.search(r"\b(address|moved|moving|new flat|new house|deliver (it )?to|send (it )?to)\b", t):
        return "address"
    return "other"


def weeks_from(text: str) -> int | None:
    m = re.search(r"(\d+|one|two|three|four|five|six)\s+weeks?", text.lower())
    if not m:
        return None
    w = m.group(1)
    return int(w) if w.isdigit() else ["one", "two", "three", "four", "five", "six"].index(w) + 1


def has_photo(ticket: dict, text: str) -> bool:
    for k in ("photo", "photos", "attachments", "attachment", "images", "has_photo"):
        v = ticket.get(k)
        if v:
            return True
    return bool(re.search(r"\b(photo|picture|pic|image)s?\b.{0,30}\b(attached|attach|here|enclosed|included)\b|\b(attached|attaching|enclosed)\b.{0,30}\b(photo|picture|pic|image)",
                          text.lower()))


def address_from(text: str) -> str | None:
    m = re.search(r"(?:new address(?: is)?|address to|deliver(?: it)? to|send(?: it)? to|moved to|moving to)\s*[:\-]?\s*(.+)", text, re.I)
    if not m:
        return None
    a = m.group(1).strip().split("\n")[0].strip().rstrip(".!")
    return a[:200] or None


# ------------------------------------------------------------------ complaints: which items, how much
NUM = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "both": 2}


def minor(price) -> int:
    """Order line prices come as euro strings ("12.50"); payments use minor units (1250)."""
    try:
        return int(round(float(str(price).replace("€", "").strip()) * 100))
    except (TypeError, ValueError):
        return 0


def order_lines(o: dict) -> list[dict]:
    lines = o.get("lines") or []
    if isinstance(lines, dict):
        lines = [({"item": k} | v) if isinstance(v, dict) else {"item": k} for k, v in lines.items()]
    out = []
    for l in lines:
        if isinstance(l, dict):
            out.append({"item": str(l.get("item") or l.get("name") or "").lower(), "kind": str(l.get("kind") or ""),
                        "price": minor(l.get("price")), "qty": int(l.get("qty") or 1)})
    return out


WHOLE_BOX = re.compile(r"\b(whole|entire|full|all)\b.{0,25}\b(box|order)\b.{0,30}\b(never|didn.?t|did not|not)\b.{0,12}\b(arriv|come|came|deliver)|"
                       r"\b(box|order)\b.{0,25}\b(never|didn.?t|did not)\b.{0,12}\b(arriv|come|came|deliver)")
ALLERGEN_IN_BOX = re.compile(r"\b(had|contained|with|has)\b.{0,30}\b(nuts?|peanuts?|gluten|dairy|milk|eggs?|fish|shellfish|sesame|soy)\b.{0,60}\ballerg")


def complaint_claims(text: str, lines: list[dict], intent: str) -> list[dict]:
    """Each affected item: {"type": missing|spoiled, "item", "amount"} at the item's own price (R4).
    A box that never arrived is the whole box ("amount": None = what is left to refund on the order)."""
    low = text.lower()
    if WHOLE_BOX.search(low):
        return [{"type": "missing", "item": "whole box", "amount": None}]
    if ALLERGEN_IN_BOX.search(low):
        # a meal with a declared allergen was sent: that meal is refunded at its price, like a missing meal
        meal = next((l["price"] for l in lines if l["kind"] == "meal" and l["item"] != "meal"), None) or \
               next((l["price"] for l in lines if l["kind"] == "meal"), MEAL_MINOR)
        return [{"type": "missing", "item": "meal with a declared allergen", "amount": meal}]
    clauses = [c for c in re.split(r"[.!?;](?!\d)|\band\b|\bbut\b", low) if c.strip()]
    claims = []
    for c in clauses:
        typ = "missing" if re.search(r"missing|didn.?t (get|come|arrive)|not in|wasn.?t in|left out|never (came|arrived)", c) else \
              "spoiled" if re.search(r"spoil|rotten|gone off|smell|mould|mold|leak|damag|crush|smash|melt|sour|bad|off\b", c) else None
        if not typ:
            continue
        hit = False
        for l in lines:
            if l["kind"] == "fee" or not l["item"] or l["item"] == "meal":
                continue
            words = [w for w in re.findall(r"[a-z]+", l["item"]) if len(w) >= 3]
            if words and any(re.search(r"\b" + w + r"(s|es)?\b", c) for w in words):
                cnt = re.search(r"\b(\d+|two|three|four|five|both)\s+(?:\w+\s+)?" + words[-1], c)
                n = (int(cnt.group(1)) if cnt.group(1).isdigit() else NUM.get(cnt.group(1), 1)) if cnt else 1
                claims.append({"type": typ, "item": l["item"], "amount": min(n, max(1, l["qty"])) * l["price"]})
                hit = True
        if not hit:
            nx = re.search(r"\b(\d+)\s*x\s*€?(\d+(?:[.,]\d\d)?)", c)          # "2 x 9.50": count at the order's own price
            if nx:
                n, said = int(nx.group(1)), minor(nx.group(2).replace(",", "."))
                same = next((l["price"] for l in lines if l["price"] == said and l["kind"] != "fee"), None)
                price = same or next((l["price"] for l in lines if l["kind"] == "meal"), MEAL_MINOR)
                claims.append({"type": typ, "item": f"{n} item(s)", "amount": n * price})
                continue
        if not hit and re.search(r"\b(meals?|lunch(es)?|dinners?)\b", c):
            m = re.search(r"\b(\d+|a|an|one|two|three|four|five|both)\s+(?:x\s+)?(?:\w+\s+)?meals?\b", c) or re.search(r"(\d+)\s*x\s*\d", c)
            n = int(m.group(1)) if m and m.group(1).isdigit() else NUM.get(m.group(1), 1) if m else 1
            meal = next((l["price"] for l in lines if l["item"] == "meal" or l["kind"] == "meal"), MEAL_MINOR) or MEAL_MINOR
            claims.append({"type": typ, "item": f"{n} meal(s)", "amount": n * meal})
    if not claims and intent in ("missing", "spoiled") and not lines:
        claims.append({"type": intent, "item": "1 meal", "amount": MEAL_MINOR})
    return claims


# ------------------------------------------------------------------ calendar: which week a change lands in
def parse_now(virtual_now: str) -> datetime:
    return datetime.fromisoformat(virtual_now.replace("Z", "+00:00")).astimezone(TZ)


def iso_week(d: date) -> str:
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def cutoff_for(delivery: date, cutoffs: dict, day_key: str) -> datetime:
    """The packing cutoff (Irish time) of the box delivered on `delivery`. cutoffs: {"tue": "sun 18:00", ...}"""
    spec = str(cutoffs.get(day_key, "")).lower().split()
    if len(spec) == 2 and spec[0][:3] in DAYS:
        cday, (hh, mm) = DAYS[spec[0][:3]], [int(x) for x in spec[1].split(":")]
        back = (delivery.weekday() - cday) % 7 or 7
        d = delivery - timedelta(days=back)
        return datetime(d.year, d.month, d.day, hh, mm, tzinfo=TZ)
    d = delivery - timedelta(days=2)              # fall back to two days before at 18:00
    return datetime(d.year, d.month, d.day, 18, 0, tzinfo=TZ)


def target_from_order(o: dict, now: datetime, cutoffs: dict):
    """When the order is a box still to come, the change is for that box's delivery, unless its packing cutoff has
    passed: then it applies to the following week (R1)."""
    d = o.get("delivered_at")
    if not d:
        return None
    try:
        dt = datetime.fromisoformat(str(d).replace("Z", "+00:00"))
    except ValueError:
        return None
    dt = dt if dt.tzinfo else dt.replace(tzinfo=TZ)
    if dt < now:
        return None
    day_key = [k for k, v in DAYS.items() if v == dt.weekday()][0]
    if now >= cutoff_for(dt.date(), cutoffs, day_key):
        return dt.date() + timedelta(days=7), True
    return dt.date(), False


def target_delivery(now: datetime, day_key: str, cutoffs: dict) -> tuple[date, bool]:
    """The next box this change can still reach: the next delivery on day_key whose cutoff has not passed.
    Returns (delivery date, moved_to_following_week)."""
    wd = DAYS.get(day_key, 1)
    d = now.date() + timedelta(days=(wd - now.weekday()) % 7)
    if d == now.date() and now.hour >= 6:
        d += timedelta(days=7)
    moved = False
    if now >= cutoff_for(d, cutoffs, day_key):
        d += timedelta(days=7)
        moved = True
    return d, moved


# ------------------------------------------------------------------ the desk
class BoxDesk:
    def __init__(self, product_id, w, kv_get, kv_put, rules_for):
        self.pid, self.w, self.kv_get, self.kv_put, self.rules_for = product_id, w, kv_get, kv_put, rules_for

    # Reads that do not change during a shift, and side effects that already succeeded, are remembered, so a ticket
    # retried after a slow stretch picks up where it stopped instead of starting over (run 3: LK-34 read its ticket
    # five times and ran out of time before the refund).
    CACHED_READS = ("helpdesk_get_ticket", "orders_get")

    async def call(self, tool, **args):
        ck = None
        if tool in self.CACHED_READS:
            ck = key(self.pid, "read", tool, json.dumps(args, sort_keys=True))
        elif args.get("idempotency_key"):
            ck = key(self.pid, "done", tool, str(args["idempotency_key"]))
        if ck:
            hit = self.kv_get(ck)
            if hit is not None:
                return hit
        out = unwrap(await self.w.call(tool, **args))
        if ck and isinstance(out, dict) and not is_error(out):
            self.kv_put(ck, out)
        return out

    async def must(self, tool, **args):
        out = await self.call(tool, **args)
        if is_error(out):
            code = str(out.get("error") or "")
            if code in ("exceeds_remaining", "ticket_merged", "not_found", "invalid_args", "forbidden"):
                return out
            raise TemporaryError(f"{tool}: {json.dumps(out, default=str)[:200]}")
        return out

    async def handle(self, kind, payload, virtual_now):
        if kind == "ticket.created":
            return await self.ticket(payload, virtual_now)
        if "packing" in kind:
            return await self.packing_report(payload, virtual_now)
        if kind == "approval.decided":
            return await self.approval(payload)
        return {"status": "handled", "summary": f"no job defined for {kind}; nothing changed"}

    # -------------------------------------------------------------- tickets
    async def ticket(self, payload, virtual_now):
        tid = str(pick(payload, "ticket_id", "id") or "")
        done = self.kv_get(key(self.pid, "ticket", tid))
        if done:
            return done | {"summary": done["summary"] + " (already handled; nothing repeated)"}
        rules = self.rules_for(self.pid, virtual_now)
        raw = await self.must("helpdesk_get_ticket", ticket_id=tid)
        if is_error(raw):
            raise TemporaryError(f"help desk did not return ticket {tid}")
        t = raw.get("ticket", {}) if isinstance(raw.get("ticket"), dict) else {}
        # real shape (18 Dec learning run): {"ticket_id", "text", "merged_into", "replies",
        #   "ticket": {"id", "customer", "order_id", "channel", "kind", "text", "status"}}
        if raw.get("merged_into"):
            return self.finish(tid, "handled", f"ticket {tid} is merged into {raw['merged_into']}; nothing to do", rules)
        oid = str(pick(payload, "order_id") or t.get("order_id") or "")
        customer = str(t.get("customer") or t.get("customer_id") or "")
        text, injected = clean_text(str(raw.get("text") or t.get("text") or ""))
        tkind = str(t.get("kind") or "").lower()
        intent = KIND_TO_INTENT.get(tkind) or intent_of(text)
        notes = ["instruction-like text in the ticket was ignored (customer text is data)"] if injected else []

        # R6: the same box complained about twice -> merge the second into the first and act once
        if oid:
            self.kv_put(key(self.pid, "first", oid, intent), tid, only_if_new=True)
            first = self.kv_get(key(self.pid, "first", oid, intent))
            if first and first != tid:
                await self.must("helpdesk_merge", ticket_id=tid, into_ticket_id=first, idempotency_key=key(tid, "merge", first))
                return self.finish(tid, "handled", f"duplicate of {first} ({intent} on order {oid}): merged, acted once (R6)", rules)

        order = await self.must("orders_get", order_id=oid) if oid else {}
        o = order.get("order", order) if isinstance(order, dict) else {}
        customer = customer or str(o.get("customer") or o.get("customer_id") or "")
        office = customer.startswith(rules["office_prefix"])
        now = parse_now(virtual_now)
        latest = self.kv_get(f"vnow:{self.pid}") or ""
        act_now = parse_now(latest) if latest > virtual_now else now   # cutoffs are judged when the change is made

        if intent in ("missing", "spoiled"):
            return await self.complaint(tid, oid, o, t, text, intent, office, now, rules, notes)
        if intent in ("skip", "pause", "cancel", "swap", "address"):
            return await self.change(tid, oid, o, t, text, intent, office, act_now, rules, notes)
        await self.reply_and_status(tid, "Thanks for getting in touch. A member of our team will look at this and get back to you today.", "open")
        return self.finish(tid, "handled", f"could not tell what was asked; left open for a person ({'; '.join(notes)})", rules)

    # -------------------------------------------------------------- R4 complaints
    async def complaint(self, tid, oid, o, t, text, intent, office, now, rules, notes):
        delivered = o.get("delivered_at")
        if delivered:
            try:
                dd = datetime.fromisoformat(str(delivered).replace("Z", "+00:00"))
                dd = dd if dd.tzinfo else dd.replace(tzinfo=TZ)
                if (now - dd).days > rules["complaint_days"]:
                    await self.reply(tid, "Thanks for letting us know, and sorry about this. We can only sort out missing or "
                                          "damaged items reported within 7 days of delivery, so we can't refund this one.")
                    await self.status(tid, "solved")
                    return self.finish(tid, "handled", f"{intent} reported more than {rules['complaint_days']} days after delivery: declined", rules)
            except ValueError:
                pass
        claims = complaint_claims(text, order_lines(o), intent)
        if not claims:
            await self.reply_and_status(tid, "So sorry about this. Could you tell us which item was affected? Then we'll put it right.", "pending")
            return self.finish(tid, "handled", f"{intent}: could not tell which item; asked the customer", rules)
        if any(c["amount"] is None for c in claims):
            pay = await self.call("payments_get", order_id=oid)
            rem = pay.get("remaining") if isinstance(pay, dict) else None
            total = sum(l["price"] * l["qty"] for l in order_lines(o))
            whole = rem if isinstance(rem, int) else total
            for c in claims:
                if c["amount"] is None:
                    c["amount"] = whole
            notes.append(f"whole box never arrived: {whole/100:.2f}")
        photo = has_photo(t, text)
        spoiled_as = rules.get("spoiled_with_photo", "credit")
        missing = sum(c["amount"] for c in claims if c["type"] == "missing")
        spoiled = sum(c["amount"] for c in claims if c["type"] == "spoiled") if photo else 0
        no_photo = bool([c for c in claims if c["type"] == "spoiled"]) and not photo
        m = {"missing": missing, "spoiled": spoiled, "spoiled_as": spoiled_as, "no_photo": no_photo, "claims": claims}
        refund_total = missing + (spoiled if spoiled_as == "refund" else 0)
        if refund_total:
            pay = await self.call("payments_get", order_id=oid)
            remaining = pay.get("remaining") if isinstance(pay, dict) else None
            if isinstance(remaining, int) and refund_total > remaining:
                notes.append(f"refund capped at the order's remaining {remaining/100:.2f}")
                scale = max(0, remaining)
                m["missing"] = min(missing, scale)
                if spoiled_as == "refund":
                    m["spoiled"] = min(spoiled, max(0, scale - m["missing"]))
                refund_total = m["missing"] + (m["spoiled"] if spoiled_as == "refund" else 0)
        money = refund_total + (m["spoiled"] if spoiled_as == "credit" else 0)
        if office and money:
            return await self.ask_approval(tid, oid, rules["office_channel"], money, "money", intent, rules,
                                           f"office customer: {money/100:.2f} for missing/spoiled items (R5)", m)
        if refund_total and needs_accounts_approval(m["missing"], refund_total, rules):
            why = (f"missing-item refund of {m['missing']/100:.2f} is over 20.00 (change 1.1.0)"
                   if rules.get("missing_over_minor") is not None and m["missing"] > rules["missing_over_minor"]
                   else f"refund of {refund_total/100:.2f} is 300.00 or more (R3)")
            return await self.ask_approval(tid, oid, rules["accounts_channel"], refund_total, "money", intent, rules, why, m)
        return await self.pay_out(tid, oid, m, rules, notes)

    async def pay_out(self, tid, oid, m, rules, notes=None):
        said, done = [], []
        refund = m["missing"] + (m["spoiled"] if m["spoiled_as"] == "refund" else 0)
        credit = m["spoiled"] if m["spoiled_as"] == "credit" else 0
        if refund:
            out = await self.must("payments_refund", order_id=oid, amount=refund, reason=f"missing/spoiled items (ticket {tid})",
                                  idempotency_key=key(oid, "refund", "items"))
            if is_error(out):
                said.append("we couldn't process the refund automatically, so a member of our team will sort it out")
            else:
                said.append(f"we've refunded €{refund/100:.2f} to your card")
                done.append(f"refund {refund/100:.2f}")
        if credit:
            out = await self.must("payments_issue_credit", order_id=oid, amount=credit, reason=f"spoiled items with photo (ticket {tid})",
                                  idempotency_key=key(oid, "credit", "spoiled"))
            if not is_error(out):
                said.append(f"we've added €{credit/100:.2f} of store credit for the spoiled item(s)")
                done.append(f"credit {credit/100:.2f}")
        if m["no_photo"]:
            said.append("for the spoiled item, could you send us a photo? As soon as we have it we'll put it right")
        if not said:
            said.append("this order has already been refunded in full, so there's nothing more to refund")
        msg = "So sorry about your box. " + "; ".join(said) + "."
        await self.reply_and_status(tid, msg, "pending" if m["no_photo"] and not done else "solved")
        summary = (", ".join(done) or "no money moved") + ("; asked for a photo, no money for the spoiled item" if m["no_photo"] else "")
        if notes:
            summary += "; " + "; ".join(notes)
        return self.finish(tid, "handled", summary + f" (R4, rules {rules['version']})", rules)

    # -------------------------------------------------------------- changes: R1 cutoffs, R2 allergens, R5 office
    async def change(self, tid, oid, o, t, text, intent, office, now, rules, notes):
        sid, sub = await self.subscription(o, t, oid)
        cutoffs = {**(await self.cutoffs()), **rules.get("cutoff_overrides", {})}
        when, moved = target_from_order(o, now, cutoffs) or target_delivery(now, str(pick(sub, "delivery_day", "day") or "tue").lower()[:3], cutoffs)
        if "next week" in text.lower() and not o.get("delivered_at"):
            pass
        week = iso_week(when)
        plan = {"intent": intent, "subscription_id": sid, "order_id": oid, "week": week, "moved": moved}
        if intent == "swap":
            meal, why = self.choose_swap(text, sub)
            if not meal:
                await self.reply_and_status(tid, "Sorry, we can't make that swap: " + why + " Your box stays as it is.", "solved")
                return self.finish(tid, "handled", f"swap refused: {why} (R2)", rules)
            plan["meal"] = meal
        if intent == "address":
            addr = address_from(text)
            if not addr:
                await self.reply_and_status(tid, "Happy to update your address. Could you send us the full new address?", "pending")
                return self.finish(tid, "handled", "address change without an address: asked for it", rules)
            plan["address"] = addr
        if intent == "pause":
            n = weeks_from(text) or 1
            plan["until_week"] = iso_week(when + timedelta(days=7 * n))
        if office:
            return await self.ask_approval(tid, oid, rules["office_channel"], 0, "change", intent, rules,
                                           f"office customer {intent} ({week}) needs approval (R5)", plan)
        return await self.apply_change(tid, plan, rules)

    async def subscription(self, o, t, oid):
        """The subscription a box change acts on. Orders in the learning run carried no subscription id, so try the
        ids it could be, in order, and keep the first the orders system knows."""
        cands = [o.get("subscription_id"), o.get("subscription"), t.get("subscription_id"),
                 o.get("customer"), t.get("customer"), oid]
        cust = str(o.get("customer") or t.get("customer") or "")
        if cust:
            cands += [cust.replace("cust-", "sub-"), "sub-" + cust]
        if oid:
            cands += [oid.replace("O-", "S-"), "sub-" + oid]
        names = ["subscription_id", "subscription", "ticket_subscription", "customer", "ticket_customer", "order",
                 "cust_to_sub", "sub_plus_cust", "order_to_sub", "sub_plus_order"]
        labelled = [(n, str(x)) for n, x in zip(names, cands) if x]
        # live run 19 Dec: subscriptions are the order id with O- -> S- (LRO-17 -> LRS-17, LMO-29 -> LMS-29)
        best = self.kv_get(key(self.pid, "sub_pattern")) or "order_to_sub"
        labelled.sort(key=lambda nx: 0 if nx[0] == best else 1)
        unavailable = False
        for n, c in labelled:
            known = self.kv_get(key(self.pid, "sub", c))
            if known:
                return known["id"], known["sub"]
            out = await self.call("orders_get_subscription", subscription_id=c)
            if isinstance(out, dict) and out.get("error") == "unavailable":
                unavailable = True
            if isinstance(out, dict) and not is_error(out):
                sub = out.get("subscription", out)
                self.kv_put(key(self.pid, "sub", c), {"id": str(sub.get("id") or c), "sub": sub})
                self.kv_put(key(self.pid, "sub_pattern"), n)
                return str(sub.get("id") or c), sub
        if unavailable:
            raise TemporaryError("orders system unavailable while looking up the subscription")
        return ((oid.replace("O-", "S-") if oid and "O-" in oid else str(cust or oid)), {})

    def choose_swap(self, text, sub):
        allergens = [a.lower() for a in (pick(sub, "allergens") or []) if isinstance(a, str)]
        meals = pick(sub, "meals", "menu", "options") or []
        low = text.lower()
        wanted = None
        def nm(m):
            return str(pick(m, "name", "meal", "id") if isinstance(m, dict) else m)
        # the meal named after "for / to / with / into" is the one wanted ("swap the fish pie for the veggie option")
        for m in meals:
            name = nm(m)
            if name and re.search(r"\b(for|to|with|into)\s+(the\s+|a\s+)?" + re.escape(name.lower()), low):
                wanted = m
        if wanted is None:
            for m in meals:
                name = nm(m)
                if name and name.lower() in low and not re.search(
                        r"(instead of|replace|swap out|swap|switch|out)\s+(the\s+|my\s+)?" + re.escape(name.lower()), low):
                    wanted = m
        if wanted is None:
            m = re.search(r"(?:swap|switch|change)[^.]*?(?:for|to|with)\s+(?:the\s+)?([a-z][a-z \-']{2,40})", low)
            if not m:
                return None, "we couldn't tell which meal you'd like."
            meal = re.sub(r"\s+(next|this|for)\s+(week|box|delivery)\b.*$", "", m.group(1)).strip()
            return meal, ""          # run 5 sent "veggie option next week" as the meal name
        name = str(pick(wanted, "name", "meal", "id") if isinstance(wanted, dict) else wanted)
        contains = [a.lower() for a in (pick(wanted, "allergens", "contains") or [])] if isinstance(wanted, dict) else []
        clash = [a for a in contains if a in allergens]
        if clash:
            return None, f"{name} contains {', '.join(clash)}, which is on your allergen list."
        return name, ""

    async def apply_change(self, tid, plan, rules):
        i, sid, oid, week = plan["intent"], plan["subscription_id"], plan["order_id"], plan["week"]
        if i == "skip":
            out = await self.must("subscription_skip", subscription_id=sid, week=week, idempotency_key=key(sid, "skip", week))
            msg = f"Done: we've skipped your box for {week}."
        elif i == "pause":
            out = await self.must("subscription_pause", subscription_id=sid, until_week=plan["until_week"],
                                  idempotency_key=key(sid, "pause", plan["until_week"]))
            msg = f"Done: your subscription is paused until {plan['until_week']}."
        elif i == "cancel":
            out = await self.must("subscription_cancel", subscription_id=sid, idempotency_key=key(sid, "cancel"))
            msg = "Done: your subscription is cancelled. We're sorry to see you go."
        elif i == "swap":
            out = await self.must("subscription_swap", subscription_id=sid, meal=plan["meal"], idempotency_key=key(sid, "swap", plan["meal"], week))
            msg = f"Done: we've swapped in {plan['meal']} for your next box."
        else:
            out = await self.must("orders_update_address", order_id=oid, address=plan["address"],
                                  idempotency_key=key(oid, "address", h(plan["address"])))
            msg = "Done: we've updated your delivery address."
        if is_error(out):
            await self.reply_and_status(tid, "Sorry, we couldn't make that change just now. A member of our team will sort it out today.", "open")
            return self.finish(tid, "handled", f"{i} refused by the system ({out.get('error')}); left for a person", rules)
        if plan.get("moved") and i in ("skip", "swap", "address"):
            msg += " Your next box was already past its packing cutoff, so this starts the following week."
        await self.reply_and_status(tid, msg, "solved")
        self.record_change(plan)
        return self.finish(tid, "handled", f"{i} for {week}" + (" (after cutoff: following week, R1)" if plan.get("moved") else "") , rules)

    def record_change(self, plan):
        lst = self.kv_get(key(self.pid, "changes", plan["week"])) or []
        lst.append({k: plan[k] for k in plan if k != "moved"})
        self.kv_put(key(self.pid, "changes", plan["week"]), lst)

    async def cutoffs(self):
        c = self.kv_get(key(self.pid, "cutoffs"))
        if not c:
            out = await self.call("kitchen_get_cutoffs")
            c = pick(out, "cutoffs") or {"tue": "sun 18:00", "thu": "tue 18:00", "sat": "thu 18:00"}
            self.kv_put(key(self.pid, "cutoffs"), c)
        return c

    # -------------------------------------------------------------- approvals (R3, R5)
    async def ask_approval(self, tid, oid, channel, amount, action, intent, rules, reason, plan=None):
        # live run 19 Dec: "#office-orders" came back channel_unknown; try the name without (or with) the "#"
        tried = []
        for ch in (self.kv_get(key(self.pid, "channel", channel)) or channel, channel.lstrip("#"), "#" + channel.lstrip("#")):
            if ch in tried:
                continue
            tried.append(ch)
            out = await self.call("teamchat_request_approval", channel=ch, subject=tid, amount=int(amount), reason=reason,
                                  idempotency_key=key(tid, "approval", ch))
            if isinstance(out, dict) and out.get("error") == "channel_unknown":
                continue
            if is_error(out):
                raise TemporaryError(f"teamchat_request_approval: {out}")
            self.kv_put(key(self.pid, "channel", channel), ch)
            channel = ch
            break
        else:
            raise TemporaryError(f"no approval channel accepted: tried {tried}")
        aid = str(pick(out, "approval_id", "id") or "")
        self.kv_put(key(self.pid, "approval", aid), {"ticket_id": tid, "order_id": oid, "action": action, "amount": amount,
                                                      "intent": intent, "plan": plan, "version": rules["version"]})
        pend = self.kv_get(f"pending:{self.pid}") or []
        if aid and aid not in pend:
            self.kv_put(f"pending:{self.pid}", pend + [aid])
        await self.reply_and_status(tid, "Thanks for your message. We're checking this with the team and will be back to you shortly.", "pending")
        res = {"status": "deferred", "summary": f"waiting for approval {aid} in {channel}: {reason}", "served_by_version": rules["version"]}
        self.kv_put(key(self.pid, "ticket", tid), res)
        return res

    async def approval(self, payload, virtual_now=""):
        data = payload.get("data", payload) if isinstance(payload, dict) else {}
        aid = str(pick(data, "approval_id", "id") or "")
        done = self.kv_get(key(self.pid, "approval_done", aid))
        if done:                                    # duplicate decisions arrive (teamchat fault): act once
            return done | {"summary": done["summary"] + " (duplicate decision; nothing repeated)"}
        rec = self.kv_get(key(self.pid, "approval", aid))
        if not rec:
            return {"status": "rejected", "summary": f"unknown approval {aid}; nothing changed"}
        decision = str(pick(data, "decision", "status", "outcome", default="")).lower()
        rules = RULES.get(rec["version"], RULES_V1)
        tid = rec["ticket_id"]
        if decision.startswith("approv"):
            if rec["action"] == "change":
                res = await self.apply_change(tid, rec["plan"], rules)
            else:
                res = await self.pay_out(tid, rec["order_id"], rec["plan"], rules, [f"approved ({aid})"])
        else:
            await self.reply_and_status(tid, "We've looked into this and a member of our team will be in touch with you directly.", "open")
            res = self.finish(tid, "handled", f"approval {aid} {decision or 'not granted'}: left for a person", rules)
        self.kv_put(key(self.pid, "approval_done", aid), res)
        self.kv_put(f"pending:{self.pid}", [a for a in (self.kv_get(f"pending:{self.pid}") or []) if a != aid])
        return res

    async def poll_approvals(self):
        for aid in list(self.kv_get(f"pending:{self.pid}") or []):
            out = await self.call("teamchat_get_approval", approval_id=aid)
            d = out.get("approval", out) if isinstance(out, dict) else {}
            st = str(pick(d, "status", "decision", default="")).lower()
            if st.startswith("approv") or st.startswith("reject"):
                await self.approval({"approval_id": aid, "decision": st})

    # -------------------------------------------------------------- the Monday 09:00 packing report
    async def packing_report(self, payload, virtual_now):
        rules = self.rules_for(self.pid, virtual_now)
        week = str(pick(payload, "week") or iso_week(parse_now(virtual_now).date()))
        changes = self.kv_get(key(self.pid, "changes", week)) or []
        by = {}
        for c in changes:
            by.setdefault(c["intent"], []).append(c)
        parts = [f"Packing report {week}."]
        for i in ("skip", "pause", "cancel", "swap", "address"):
            if by.get(i):
                parts.append(f"{i}: " + ", ".join(sorted({c.get('subscription_id') or c.get('order_id') for c in by[i]})))
        if len(parts) == 1:
            parts.append("No box changes recorded by the desk for this week.")
        summary = " ".join(parts)
        out = await self.must("kitchen_file_packing_report", week=week, summary=summary[:2000],
                              idempotency_key=key(self.pid, "packing", week))
        return {"status": "handled" if not is_error(out) else "rejected",
                "summary": f"packing report filed for {week}: {summary[:300]}", "served_by_version": rules["version"]}

    # -------------------------------------------------------------- help desk writes
    async def reply_and_status(self, tid, text, status):
        await self.reply(tid, text)            # in this order: a reply first, then the status (a closed ticket may refuse a reply)
        await self.status(tid, status)

    async def reply(self, tid, text):
        text = text.strip() + SIGN
        out = await self.must("helpdesk_reply", ticket_id=tid, text=text, idempotency_key=key(tid, "reply", h(text)))
        return out

    async def status(self, tid, status):
        return await self.must("helpdesk_set_status", ticket_id=tid, status=status, idempotency_key=key(tid, "status", status))

    def finish(self, tid, status, summary, rules):
        res = {"status": status, "summary": summary, "served_by_version": rules["version"]}
        self.kv_put(key(self.pid, "ticket", tid), res)
        return res
