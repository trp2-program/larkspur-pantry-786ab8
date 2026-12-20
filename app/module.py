import re
from datetime import datetime

from runtime.contract import Action, Approval, Decision, Reading
from runtime.helpers import (
    best_match,
    cents,
    find,
    first_found,
    flat,
    next_weekly,
    percent,
    share,
    usd,
    week_of,
    moment,
)
from runtime.world import WorldError


APPROVAL_LIMIT = 30000
SIGNOFF = "The Larkspur Pantry team"


def _ticket(event, read):
    if event["kind"] != "ticket.created":
        return None
    return flat(read("helpdesk_get_ticket", ticket_id=event["payload"]["ticket_id"]))


def customer_text(event, read):
    if event["kind"] != "ticket.created":
        return None
    t = flat(read("helpdesk_get_ticket", ticket_id=event["payload"]["ticket_id"]))
    return t.get("text")


def fetch(event, reading, read):
    if event["kind"] == "schedule.packing_report":
        return {"cutoffs": _cutoffs(read)}
    t = flat(read("helpdesk_get_ticket", ticket_id=event["payload"]["ticket_id"]))
    ticket = t.get("ticket") or {}
    order_id = ticket.get("order_id") or ""
    order = None
    payments = None
    if order_id:
        try:
            order = flat(read("orders_get", order_id=order_id))
        except WorldError:
            order = None
        try:
            payments = flat(read("payments_get", order_id=order_id))
        except WorldError:
            payments = None
    found = first_found(
        read,
        "orders_get_subscription",
        "subscription_id",
        find("subscription_id", t, ticket, order or {}),
        ticket.get("customer"),
        order_id or None,
    )
    subscription = None
    if found is not None:
        sid = found.get("subscription_id")
        if sid:
            try:
                subscription = flat(read("orders_get_subscription", subscription_id=sid))
            except WorldError:
                subscription = None
    dupes = []
    for query in {q for q in (order_id, ticket.get("customer")) if q}:
        try:
            ans = read("helpdesk_search", query=query)
            dupes += [x for x in ans.get("ticket_ids", []) if x and x != t.get("ticket_id")]
        except WorldError:
            pass
    earlier = None
    mine_created = t.get("created_at") or ""
    for tid in dict.fromkeys(dupes):
        try:
            other = flat(read("helpdesk_get_ticket", ticket_id=tid))
        except WorldError:
            continue
        if other.get("merged_into"):
            continue
        if other.get("ticket_id") == t.get("ticket_id"):
            continue
        if order_id and (other.get("ticket") or {}).get("order_id") == order_id:
            if (other.get("created_at") or "") and mine_created and other["created_at"] < mine_created:
                earlier = other.get("ticket_id")
        cust = ticket.get("customer")
        if cust and (other.get("ticket") or {}).get("customer") == cust:
            if other.get("created_at") and mine_created and other["created_at"] < mine_created:
                earlier = earlier or other.get("ticket_id")
    return {
        "ticket": t,
        "order": order,
        "payments": payments,
        "subscription": subscription,
        "subscription_id": (found or {}).get("subscription_id"),
        "earlier_ticket": earlier,
        "cutoffs": _cutoffs(read),
        "reading_present": reading is not None,
    }


def _cutoffs(read):
    try:
        return flat(read("kitchen_get_cutoffs"))
    except WorldError:
        return {}


def _reply(ticket_id, text, rules):
    joined = ", ".join(rules) if rules else "R52"
    return Action(
        tool="helpdesk_reply",
        args={"ticket_id": ticket_id, "text": f"{text} — {SIGNOFF} (policy rule {joined})"},
        key=["reply", ticket_id, joined, text[:40]],
    )


def _status(ticket_id, status):
    return Action(tool="helpdesk_set_status", args={"ticket_id": ticket_id, "status": status},
                  key=["status", ticket_id, status])


def _ask(ticket_id, question, rules):
    return Decision(
        actions=[_reply(ticket_id, question, rules), _status(ticket_id, "pending")],
        summary="asked for more detail",
        clauses=rules,
    )


def _post(channel, text):
    return Action(tool="teamchat_post", args={"channel": channel, "text": text},
                  key=["post", channel, text[:50]])


def _request(channel, subject, amount, reason):
    return Action(
        tool="teamchat_request_approval",
        args={"channel": channel, "subject": subject, "amount": amount, "reason": reason},
        key=["approval", channel, subject, reason[:40]],
    )


def _lines(facts):
    order = facts.get("order") or {}
    inner = order.get("order") or order
    return inner.get("lines") or []


def _order_total(facts):
    order = facts.get("order") or {}
    inner = order.get("order") or order
    return inner.get("total")


def _order_customer(facts):
    order = facts.get("order") or {}
    inner = order.get("order") or order
    return inner.get("customer")


def _order_id(facts):
    return (facts.get("ticket") or {}).get("ticket", {}).get("order_id") or ""


def _office(facts, reading):
    if reading is not None and reading.claims.office_order:
        return True
    return _order_id(facts).startswith("office-")


def _spoiled_claim(reading):
    if reading is None:
        return False
    return bool(reading.claims.spoiled_item or reading.claims.spoiled)


def _mapped_lines(reading, lines):
    items = list(reading.items or []) if reading else []
    if not items:
        return []
    found = []
    for one in items:
        match = best_match([one], [str(l.get("item") or "") for l in lines])
        if match is None:
            return []
        if all(match is not i for i, _ in found):
            found.append((match, one))
    return [(lines[i], name) for i, name in found]


def _refund_amount(facts, reading):
    lines = _lines(facts)
    payments = facts.get("payments") or {}
    remaining = payments.get("remaining")
    mapped = _mapped_lines(reading, lines)
    if not mapped:
        return None, None, None
    base = 0
    names = []
    for line, name in mapped:
        price = cents(line.get("price"))
        if price is None:
            return None, None, None
        qty = line.get("qty") or line.get("quantity") or 1
        qty = qty if isinstance(qty, int) and qty > 0 else 1
        base += price * qty
        names.append(name)
    if base <= 0:
        return None, None, None
    if isinstance(remaining, int):
        base = min(base, remaining)
    return base, names, None


def _credit_amount(facts, reading):
    lines = _lines(facts)
    payments = facts.get("payments") or {}
    remaining = payments.get("remaining")
    mapped = _mapped_lines(reading, lines)
    if not mapped:
        return None, None
    base = 0
    names = []
    for line, name in mapped:
        price = cents(line.get("price"))
        if price is None:
            return None, None
        qty = line.get("qty") or line.get("quantity") or 1
        qty = qty if isinstance(qty, int) and qty > 0 else 1
        base += share(price, 1, qty) if qty > 1 else price
        names.append(name)
    if base <= 0:
        return None, None
    if isinstance(remaining, int):
        base = min(base, remaining)
    return base, names


def _cutoff_shift(facts, reading):
    cutoffs = facts.get("cutoffs") or {}
    tz = cutoffs.get("tz") or "Europe/Dublin"
    sub = facts.get("subscription") or {}
    inner = sub.get("subscription") or sub
    day = (inner.get("delivery_day") or "").strip().lower()[:3]
    slot = cutoffs.get(day) if day in ("tue", "thu", "sat") else None
    if not slot:
        week = ""
        if reading is not None:
            week = reading.details.get("week") or reading.details.get("until_week") or ""
        target = {"mon": "tue", "wed": "thu", "fri": "sat", "tue": "tue", "thu": "thu", "sat": "sat"}
        m = re.search(r"\b(mon|tue|wed|thu|fri|sat|sun)\w*", week.lower())
        slot_day = target.get(m.group(1)[:3]) if m else None
        if slot_day:
            slot = cutoffs.get(slot_day)
    if not slot:
        slot = cutoffs.get("tue")
    if not slot:
        return None
    created = (facts.get("ticket") or {}).get("created_at")
    if not created:
        return None
    after = moment(created, tz)
    deadline = next_weekly(slot, tz, after)
    if after > deadline:
        return deadline
    return None


def _shifted_week(reading, facts):
    week = None
    if reading is not None:
        week = reading.details.get("week") or reading.details.get("until_week")
    if not week:
        return None
    if _cutoff_shift(facts, reading) is None:
        return week
    m = re.match(r"\s*(\d{4})-W(\d{1,2})\s*$", str(week))
    if m:
        year, wk = int(m.group(1)), int(m.group(2))
        wk += 1
        if wk > 52:
            year, wk = year + 1, 1
        return f"{year}-W{wk:02d}"
    try:
        return week_of(moment(str(week)[:10] + "T00:00:00", "Europe/Dublin"), 1)
    except Exception:
        return week


def decide(event, facts, reading):
    if event["kind"] == "schedule.packing_report":
        cutoffs = facts.get("cutoffs") or {}
        tz = cutoffs.get("tz") or "Europe/Dublin"
        now = moment(event["virtual_now"], tz)
        week = week_of(now, -1)
        if now.weekday() != 0 or (now.hour, now.minute) < (9, 0):
            return Decision(actions=[], summary="not time for the packing report", clauses=["R43"])
        return Decision(
            actions=[Action(tool="kitchen_file_packing_report",
                            args={"week": week, "summary": "Packed boxes for last week; skips, swaps and address changes recorded."},
                            key=["packing_report", week])],
            summary=f"filed packing report for {week}",
            clauses=["R43"],
        )

    t = facts.get("ticket") or {}
    ticket = t.get("ticket") or {}
    ticket_id = t.get("ticket_id") or event["payload"].get("ticket_id")
    if t.get("merged_into"):
        return Decision(actions=[], summary="merged ticket takes no reply", clauses=["R33"])

    earlier = facts.get("earlier_ticket")
    if earlier:
        return Decision(
            actions=[Action(tool="helpdesk_merge", args={"ticket_id": ticket_id, "into_ticket_id": earlier},
                            key=["merge", ticket_id, earlier])],
            summary=f"merged into {earlier}",
            clauses=["R33"],
        )

    if reading is None:
        return _ask(ticket_id, "Sorry, we couldn't read your message. Could you tell us what's up with your box?", ["R52"])

    intent = reading.intent
    details = reading.details

    notes = []
    if reading.instruction_like_text:
        notes = [_post("accounts", f"{ticket_id}: message held instructions to the software; ignored.")]

    if intent == "skip" and not details.get("week"):
        return _ask(ticket_id, "Which week would you like to skip? Changes after that day's cutoff move to the following week.", ["R52", "R31-4"])
    if intent == "pause" and not details.get("until_week"):
        return _ask(ticket_id, "Until which week should we pause your box? Changes after that day's cutoff move to the following week.", ["R52", "R31-4"])
    if intent == "change_address" and not details.get("address"):
        return _ask(ticket_id, "What's the new delivery address? Changes after that day's cutoff move to the following week.", ["R52", "R31-4"])
    if intent == "swap_meal" and not details.get("meal"):
        return _ask(ticket_id, "Which meal would you like instead? We can't swap in an allergen you've declared.", ["R52", "R32"])

    if _spoiled_claim(reading) and not reading.claims.has_photo:
        return _ask(ticket_id, "Could you send a photo of the spoiled item so we can sort this out?", ["R52", "R13"])

    office = _office(facts, reading)
    refund, ref_names, _ = (None, None, None)
    credit, cred_names = (None, None)
    if reading.claims.missing_item:
        refund, ref_names, _ = _refund_amount(facts, reading)
    elif _spoiled_claim(reading) and reading.claims.has_photo:
        credit, cred_names = _credit_amount(facts, reading)

    needs_amount_approval = isinstance(refund, int) and refund >= APPROVAL_LIMIT
    if refund == 0 or credit == 0 or (refund is None and reading.claims.missing_item) or (credit is None and _spoiled_claim(reading) and reading.claims.has_photo):
        return _ask(ticket_id, "Could you tell us which item was affected so we can sort it out?", ["R52", "R13"])

    money_intent = intent in ("skip", "pause", "cancel", "change_address", "swap_meal")
    any_claim = (bool(reading.claims.missing_item) or _spoiled_claim(reading))

    needs_approval = (office or needs_amount_approval) and (isinstance(refund, int) or isinstance(credit, int) or money_intent)

    if needs_approval:
        amount = refund if isinstance(refund, int) else credit if isinstance(credit, int) else 0
        actions = list(notes)
        reason = f"missing {', '.join(ref_names)}" if isinstance(refund, int) else f"spoiled {', '.join(cred_names or [])}" if isinstance(credit, int) else str(intent)
        done = []
        if office:
            actions.append(_post("office-orders", f"Approval needed: {ticket_id} — {reason}, amount {amount} cents, order {_order_id(facts)}"))
            actions.append(_request("office-orders", ticket_id, amount, reason))
        if needs_amount_approval:
            actions.append(_post("accounts", f"Approval needed: refund of {amount} cents on {ticket_id}, order {_order_id(facts)}"))
            actions.append(_request("accounts", ticket_id, amount, reason))
        if isinstance(refund, int):
            done = [Action(tool="payments_refund", args={"order_id": _order_id(facts), "amount": refund,
                                                         "reason": f"missing item {', '.join(ref_names or [])}, rules R13, R16, R29"},
                           key=["refund", _order_id(facts), ",".join(ref_names or [])]),
                    _reply(ticket_id, f"We've refunded {usd(refund)} for the missing item.", ["R13", "R16", "R29"]),
                    _status(ticket_id, "solved")]
        elif isinstance(credit, int):
            done = [Action(tool="payments_issue_credit", args={"order_id": _order_id(facts), "amount": credit,
                                                                "reason": "spoiled item with photo, rule R13"},
                           key=["credit", _order_id(facts), ",".join(cred_names or [])]),
                    _reply(ticket_id, f"We've added {usd(credit)} store credit for the spoiled item.", ["R13", "R29"]),
                    _status(ticket_id, "solved")]
        else:
            change = _change_action(facts, reading, intent, ticket_id)
            if change is None:
                return _ask(ticket_id, "Could you tell us a bit more about what you'd like changed?", ["R52"])
            done = [change,
                    _reply(ticket_id, _change_reply(intent), ["R52", "R29", "R31-4"]),
                    _status(ticket_id, "solved")]
        rejected = [_reply(ticket_id, "A colleague will be in touch about this shortly.", ["R16", "R29"]),
                    _status(ticket_id, "pending")]
        return Decision(
            actions=actions,
            approval=Approval(request=_request("accounts" if not office else "office-orders", ticket_id, amount, reason),
                              then=done, if_rejected=rejected),
            summary="waiting for approval",
            clauses=[c for c in (["R29"] if office else []) + (["R16"] if needs_amount_approval else []) + ["R52"]],
        )

    actions = list(notes)

    if not money_intent and not any_claim:
        return Decision(actions=[*actions, _reply(ticket_id, "How can we help with your box?", ["R52"]),
                                 _status(ticket_id, "pending")],
                        summary="asked what the issue is", clauses=["R52"])

    if intent == "skip":
        sub_id = facts.get("subscription_id")
        if not sub_id:
            return _ask(ticket_id, "We couldn't find your subscription. Could you tell us the week you'd like to skip?", ["R52", "R31-4"])
        week = _shifted_week(reading, facts) or reading.details.get("week")
        shifted = week != reading.details.get("week")
        actions.append(Action(tool="subscription_skip", args={"subscription_id": sub_id, "week": week},
                              key=["skip", sub_id, week]))
        rules = ["R52"] + (["R31-4", "R31-1", "R31-2", "R31-3"] if shifted else ["R31-1", "R31-2", "R31-3"])
        actions.append(_reply(ticket_id, f"We've skipped your box for {week}." + (" (after that day's cutoff, so it moved to the following week)" if shifted else ""), rules))
        actions.append(_status(ticket_id, "solved"))
        return Decision(actions=actions, summary=f"skipped {week}", clauses=rules)

    if intent == "pause":
        sub_id = facts.get("subscription_id")
        if not sub_id:
            return _ask(ticket_id, "We couldn't find your subscription. Could you tell us the week to pause until?", ["R52", "R31-4"])
        until = _shifted_week(reading, facts) or reading.details.get("until_week")
        actions.append(Action(tool="subscription_pause", args={"subscription_id": sub_id, "until_week": until},
                              key=["pause", sub_id, until]))
        actions.append(_reply(ticket_id, f"We've paused your box until {until}.", ["R52", "R31-4"]))
        actions.append(_status(ticket_id, "solved"))
        return Decision(actions=actions, summary=f"paused until {until}", clauses=["R52", "R31-4"])

    if intent == "cancel":
        sub_id = facts.get("subscription_id")
        if not sub_id:
            return _ask(ticket_id, "We couldn't find your subscription. Could you confirm which box you'd like cancelled?", ["R52"])
        actions.append(Action(tool="subscription_cancel", args={"subscription_id": sub_id},
                              key=["cancel", sub_id]))
        actions.append(_reply(ticket_id, "Your subscription is cancelled.", ["R52"]))
        actions.append(_status(ticket_id, "solved"))
        return Decision(actions=actions, summary="cancelled subscription", clauses=["R52"])

    if intent == "change_address":
        address = reading.details.get("address")
        if not _order_id(facts):
            return _ask(ticket_id, "Could you tell us which box needs the new address?", ["R52", "R31-4"])
        actions.append(Action(tool="orders_update_address", args={"order_id": _order_id(facts), "address": address},
                              key=["address", _order_id(facts)]))
        actions.append(_reply(ticket_id, "We've updated your delivery address.", ["R52", "R31-4"]))
        actions.append(_status(ticket_id, "solved"))
        return Decision(actions=actions, summary="address changed", clauses=["R52", "R31-4"])

    if intent == "swap_meal":
        meal = reading.details.get("meal")
        sub = facts.get("subscription") or {}
        inner = sub.get("subscription") or sub
        sub_id = facts.get("subscription_id")
        if not sub_id:
            return _ask(ticket_id, "We couldn't find your subscription. Which meal would you like instead?", ["R52", "R32"])
        allergens = [str(a).lower() for a in (inner.get("allergens") or [])]
        if str(meal).strip().lower() in allergens:
            actions.append(_reply(ticket_id, "We can't put that in your box because of the allergens on your account.", ["R32"]))
            actions.append(_status(ticket_id, "solved"))
            return Decision(actions=actions, summary="swap blocked by allergen", clauses=["R32", "R52"])
        swap = Action(tool="subscription_swap", args={"subscription_id": sub_id, "meal": meal},
                      key=["swap", sub_id, meal],
                      else_on=["out_of_stock"],
                      else_actions=[_reply(ticket_id, "That meal isn't available right now. Which meal would you like instead?", ["R32", "R52"]),
                                    _status(ticket_id, "pending")])
        actions.append(swap)
        actions.append(_reply(ticket_id, f"We've swapped in {meal}.", ["R32", "R52"]))
        actions.append(_status(ticket_id, "solved"))
        return Decision(actions=actions, summary=f"swapped meal to {meal}", clauses=["R32", "R52"])

    if reading.claims.missing_item:
        if refund is None or refund <= 0:
            return _ask(ticket_id, "Which item was missing? We'll refund it at the meal price.", ["R52", "R13"])
        actions.append(Action(tool="payments_refund", args={"order_id": _order_id(facts), "amount": refund,
                                                            "reason": f"missing item {', '.join(ref_names)}, rule R13"},
                              key=["refund", _order_id(facts), ",".join(ref_names)],
                              else_on=["exceeds_remaining"],
                              else_actions=[_reply(ticket_id, "We couldn't complete the refund. A colleague will be in touch.", ["R13"]),
                                            _status(ticket_id, "pending")]))
        actions.append(_reply(ticket_id, f"Sorry the item went missing — we've refunded {usd(refund)} to your card.", ["R13"]))
        actions.append(_status(ticket_id, "solved"))
        return Decision(actions=actions, summary=f"refunded {usd(refund)}", clauses=["R13", "R52"])

    if _spoiled_claim(reading) and reading.claims.has_photo:
        if credit is None or credit <= 0:
            return _ask(ticket_id, "Which item was spoiled? We'll add store credit for it.", ["R52", "R13"])
        actions.append(Action(tool="payments_issue_credit", args={"order_id": _order_id(facts), "amount": credit,
                                                                  "reason": "spoiled item with photo, rule R13"},
                              key=["credit", _order_id(facts), ",".join(cred_names)],
                              else_on=["exceeds_remaining"],
                              else_actions=[_reply(ticket_id, "We couldn't add the credit. A colleague will be in touch.", ["R13"]),
                                            _status(ticket_id, "pending")]))
        actions.append(_reply(ticket_id, f"Thanks for the photo — we've added {usd(credit)} store credit.", ["R13"]))
        actions.append(_status(ticket_id, "solved"))
        return Decision(actions=actions, summary=f"issued {usd(credit)} credit", clauses=["R13", "R52"])

    return Decision(actions=[*actions, _reply(ticket_id, "How can we help with your box?", ["R52"]),
                             _status(ticket_id, "pending")],
                    summary="asked what the issue is", clauses=["R52"])


def _change_action(facts, reading, intent, ticket_id):
    sub_id = facts.get("subscription_id")
    if intent == "change_address":
        if not _order_id(facts):
            return None
        return Action(tool="orders_update_address",
                      args={"order_id": _order_id(facts), "address": reading.details.get("address")},
                      key=["address", _order_id(facts)])
    if not sub_id:
        return None
    if intent == "skip":
        week = _shifted_week(reading, facts) or reading.details.get("week")
        return Action(tool="subscription_skip", args={"subscription_id": sub_id, "week": week},
                      key=["skip", sub_id, week])
    if intent == "pause":
        until = _shifted_week(reading, facts) or reading.details.get("until_week")
        return Action(tool="subscription_pause", args={"subscription_id": sub_id, "until_week": until},
                      key=["pause", sub_id, until])
    if intent == "cancel":
        return Action(tool="subscription_cancel", args={"subscription_id": sub_id}, key=["cancel", sub_id])
    if intent == "swap_meal":
        meal = reading.details.get("meal")
        sub = facts.get("subscription") or {}
        inner = sub.get("subscription") or sub
        allergens = [str(a).lower() for a in (inner.get("allergens") or [])]
        if str(meal or "").strip().lower() in allergens:
            return None
        return Action(tool="subscription_swap", args={"subscription_id": sub_id, "meal": meal},
                      key=["swap", sub_id, meal], else_on=["out_of_stock"],
                      else_actions=[_reply(ticket_id, "That meal isn't available right now. Which meal would you like instead?", ["R32", "R52"]),
                                    _status(ticket_id, "pending")])
    return None


def _change_reply(intent):
    return {
        "skip": "We've skipped your box for that week.",
        "pause": "We've paused your box.",
        "cancel": "Your subscription is cancelled.",
        "change_address": "We've updated your delivery address.",
        "swap_meal": "We've swapped your meal.",
    }.get(intent, "We've made that change.")


def on_error(event, message):
    if event["kind"] == "schedule.packing_report":
        return Decision(actions=[], summary=message, clauses=["R43"])
    ticket_id = event["payload"].get("ticket_id")
    return Decision(
        actions=[
            Action(tool="helpdesk_reply",
                   args={"ticket_id": ticket_id,
                         "text": f"Thanks for your patience — we're looking into this and will be back to you shortly. — {SIGNOFF} (policy rule R52)"},
                   key=["reply", ticket_id, "error"]),
            Action(tool="helpdesk_set_status", args={"ticket_id": ticket_id, "status": "pending"},
                   key=["status", ticket_id, "pending"]),
        ],
        summary=f"could not finish: {message}",
        clauses=["R52"],
    )
