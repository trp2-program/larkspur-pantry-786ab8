import re

from runtime.contract import Action, Approval, Decision
from runtime.helpers import (
    best_match,
    cents,
    find,
    first_found,
    flat,
    moment,
    next_weekly,
    share,
    usd,
    week_of,
)
from runtime.world import WorldError


APPROVAL_LIMIT = 30000
MISSING_APPROVAL = 2000
SIGNOFF = "The Larkspur Pantry team"
DELIVERY_DAYS = ("tue", "thu", "sat")
DELIVERY_WORDS = {
    "tuesday": "tue",
    "thursday": "thu",
    "saturday": "sat",
}


def customer_text(event, read):
    if event["kind"] != "ticket.created":
        return None
    t = flat(read("helpdesk_get_ticket", ticket_id=event["payload"]["ticket_id"]))
    return t.get("text")


def _cutoffs(read):
    try:
        return flat(read("kitchen_get_cutoffs"))
    except WorldError:
        return {}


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
    sub_id = None
    sub = None
    if found is not None:
        sub_id = found.get("subscription_id")
        sub = found.get("subscription") if isinstance(found.get("subscription"), dict) else found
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
        same_order = order_id and (other.get("ticket") or {}).get("order_id") == order_id
        same_customer = ticket.get("customer") and (other.get("ticket") or {}).get("customer") == ticket.get("customer")
        if (same_order or same_customer) and (other.get("created_at") or "") and mine_created and other["created_at"] < mine_created:
            earlier = earlier or other.get("ticket_id")
    return {
        "ticket": t,
        "order": order,
        "payments": payments,
        "subscription_id": sub_id,
        "subscription": sub,
        "earlier_ticket": earlier,
        "cutoffs": _cutoffs(read),
    }


def _reply(ticket_id, text, rules):
    joined = ", ".join(rules) if rules else "R52"
    return Action(
        tool="helpdesk_reply",
        args={"ticket_id": ticket_id, "text": f"{text} — {SIGNOFF} (policy rule {joined})"},
        key=["reply", ticket_id, joined, text[:40]],
    )


def _status(ticket_id, status):
    return Action(
        tool="helpdesk_set_status",
        args={"ticket_id": ticket_id, "status": status},
        key=["status", ticket_id, status],
    )


def _ask(ticket_id, question, rules):
    return Decision(
        actions=[_reply(ticket_id, question, rules), _status(ticket_id, "pending")],
        summary="asked for more detail",
        clauses=rules,
    )


def _post(channel, text):
    return Action(
        tool="teamchat_post",
        args={"channel": channel, "text": text},
        key=["post", channel, text[:50]],
    )


def _request(channel, subject, amount, reason):
    return Action(
        tool="teamchat_request_approval",
        args={"channel": channel, "subject": subject, "amount": amount, "reason": reason},
        key=["approval", channel, subject, reason[:40]],
    )


def _order(facts):
    return facts.get("order") or {}


def _lines(facts):
    order = _order(facts)
    return order.get("lines") or []


def _order_id(facts):
    return (facts.get("ticket") or {}).get("ticket", {}).get("order_id") or ""


def _subscription(facts):
    return facts.get("subscription") or {}


def _delivery_day(facts):
    sub = _subscription(facts)
    day = str(sub.get("delivery_day") or "").strip().lower()[:3]
    if day in DELIVERY_DAYS:
        return day
    order = _order(facts)
    day = str(order.get("delivery_day") or "").strip().lower()[:3]
    return day if day in DELIVERY_DAYS else None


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


def _qty(line):
    q = line.get("qty") or line.get("quantity") or 1
    return q if isinstance(q, int) and q > 0 else 1


def _item_amount(facts, reading):
    """Refund amount in cents for the reported line(s), at meal price (R13)."""
    lines = _lines(facts)
    mapped = _mapped_lines(reading, lines)
    if not mapped:
        return None, None
    base = 0
    names = []
    for line, name in mapped:
        price = cents(line.get("price"))
        if price is None:
            return None, None
        base += price
        names.append(name)
    if base <= 0:
        return None, None
    return base, names


def _deadline(facts, day):
    """The next cutoff moment for a delivery day, from the kitchen's own cutoffs."""
    cutoffs = facts.get("cutoffs") or {}
    tz = cutoffs.get("tz") or "Europe/Dublin"
    slot = cutoffs.get(day) if day else None
    if not slot:
        return None
    created = (facts.get("ticket") or {}).get("created_at")
    if not created:
        return None
    return next_weekly(slot, tz, moment(created, tz))


def _shifted_week(facts, week):
    """A week named by the customer, moved one week on when the change lands after its cutoff (R31-4)."""
    if not week:
        return None
    deadline = _deadline(facts, _delivery_day(facts))
    if deadline is None:
        return week
    created = (facts.get("ticket") or {}).get("created_at")
    if not created:
        return week
    tz = (facts.get("cutoffs") or {}).get("tz") or "Europe/Dublin"
    if moment(created, tz) <= deadline:
        return week
    m = re.fullmatch(r"\s*(\d{4})-W(\d{1,2})\s*", str(week))
    if not m:
        return week
    year, wk = int(m.group(1)), int(m.group(2))
    wk += 1
    if wk > 52:
        year, wk = year + 1, 1
    return f"{year}-W{wk:02d}"


def _is_allergen(facts, reading):
    """R32: never swap a meal into a box that contains an allergen declared for that subscription."""
    meal = (reading.details.get("meal") or "") if reading else ""
    if not meal:
        return False
    wanted = {w for w in re.findall(r"[a-z0-9]+", meal.lower())}
    sub = _subscription(facts)
    declared = sub.get("allergens") or []
    for allergen in declared:
        words = {w for w in re.findall(r"[a-z0-9]+", str(allergen).lower())}
        if words & wanted or str(allergen).lower() in meal.lower():
            return True
    for line in _lines(facts):
        if meal.lower() == str(line.get("item") or "").lower():
            for allergen in line.get("allergens") or []:
                words = {w for w in re.findall(r"[a-z0-9]+", str(allergen).lower())}
                if words & wanted or str(allergen).lower() in meal.lower():
                    return True
    return False


def _swap_action(facts, meal):
    sub_id = facts.get("subscription_id")
    return Action(
        tool="subscription_swap",
        args={"subscription_id": sub_id, "meal": meal},
        key=["swap", sub_id, meal],
    )


def _allergen_block(ticket_id, meal):
    return Decision(
        actions=[
            _reply(
                ticket_id,
                f"We can't put {meal} in your box because of the allergens on your account.",
                ["R32"],
            ),
            _status(ticket_id, "solved"),
        ],
        summary="swap blocked by a declared allergen",
        clauses=["R32", "R52"],
    )


def _do_swap(facts, reading, ticket_id):
    meal = reading.details.get("meal")
    sub_id = facts.get("subscription_id")
    if not sub_id:
        return _ask(ticket_id, "We couldn't find your subscription. Which meal would you like instead?", ["R52", "R32"])
    if _is_allergen(facts, reading):
        return _allergen_block(ticket_id, meal)
    deadline = _deadline(facts, _delivery_day(facts))
    shifted = False
    if deadline is not None:
        created = (facts.get("ticket") or {}).get("created_at")
        tz = (facts.get("cutoffs") or {}).get("tz") or "Europe/Dublin"
        if created and moment(created, tz) > deadline:
            shifted = True
    rules = ["R32", "R52"] + (["R31-4"] if shifted else [])
    note = " That day's cutoff had passed, so it applies to the following week." if shifted else ""
    swap = _swap_action(facts, meal)
    swap.else_actions = [
        _reply(
            ticket_id,
            f"That meal isn't available just now — could you pick another? (rule R32){note}",
            rules,
        ),
        _status(ticket_id, "pending"),
    ]
    return Decision(
        actions=[
            swap,
            _reply(ticket_id, f"We've swapped in {meal} for your next box.{note}", rules),
            _status(ticket_id, "solved"),
        ],
        summary=f"swapped in {meal}",
        clauses=rules,
    )


def _do_skip(facts, reading, ticket_id):
    """R5/R31: a skip moves the box to a delivery day the kitchen actually packs.

    Deliveries run only on Tuesday, Thursday and Saturday, and a change after that day's
    cutoff applies to the following week (R31-4). The week the customer names is passed to
    the service in week_of form.
    """
    sub_id = facts.get("subscription_id")
    if not sub_id:
        return _ask(
            ticket_id,
            "We couldn't find your subscription. Which week would you like to skip?",
            ["R52", "R5"],
        )
    week = reading.details.get("week")
    spelled = week
    if week and not re.fullmatch(r"\s*\d{4}-W\d{1,2}\s*", str(week)):
        created = (facts.get("ticket") or {}).get("created_at")
        if created:
            tz = (facts.get("cutoffs") or {}).get("tz") or "Europe/Dublin"
            spelled = week_of(moment(created, tz))
    spelled = _shifted_week(facts, spelled)
    return Decision(
        actions=[
            Action(
                tool="subscription_skip",
                args={"subscription_id": sub_id, "week": spelled},
                key=["skip", sub_id, spelled],
            ),
            _reply(
                ticket_id,
                f"We've skipped your box for the week of {spelled}. Deliveries go out Tuesday, "
                "Thursday and Saturday, and a change after that day's cutoff moves to the following week.",
                ["R5", "R31-4", "R52"],
            ),
            _status(ticket_id, "solved"),
        ],
        summary=f"skipped the box for {spelled}",
        clauses=["R5", "R31-4", "R52"],
    )


def _change_action(facts, reading, intent, ticket_id):
    sub_id = facts.get("subscription_id")
    if intent == "change_address":
        if not _order_id(facts):
            return None
        return Action(
            tool="orders_update_address",
            args={"order_id": _order_id(facts), "address": reading.details.get("address")},
            key=["address", _order_id(facts), reading.details.get("address")],
        )
    if not sub_id:
        return None
    if intent == "pause":
        until = _shifted_week(facts, reading.details.get("until_week"))
        return Action(
            tool="subscription_pause",
            args={"subscription_id": sub_id, "until_week": until},
            key=["pause", sub_id, until],
        )
    if intent == "cancel":
        return Action(tool="subscription_cancel", args={"subscription_id": sub_id}, key=["cancel", sub_id])
    if intent == "swap_meal":
        return _swap_action(facts, reading.details.get("meal"))
    if intent == "skip":
        week = reading.details.get("week")
        return Action(
            tool="subscription_skip",
            args={"subscription_id": sub_id, "week": _shifted_week(facts, week)},
            key=["skip", sub_id, _shifted_week(facts, week)],
        )
    return None


def _change_reply(intent):
    return {
        "pause": "We've paused your box.",
        "cancel": "Your subscription is cancelled.",
        "change_address": "We've updated your delivery address.",
        "swap_meal": "We've swapped that meal into your next box.",
        "skip": "We've skipped that box for you.",
    }.get(intent, "We've made that change.")


def _packing_report(event, facts):
    """R43: every Monday at 09:00 Irish time, file last week's packing report."""
    tz = (facts.get("cutoffs") or {}).get("tz") or "Europe/Dublin"
    now = moment(event["virtual_now"], tz)
    if now.weekday() != 0 or now.hour != 9 or now.minute != 0:
        return Decision(actions=[], summary="not Monday 09:00 Irish time; no packing report", clauses=["R43"])
    week = week_of(now, -1)
    return Decision(
        actions=[
            Action(
                tool="kitchen_file_packing_report",
                args={
                    "week": week,
                    "summary": (
                        "Last week's boxes packed, with skips, swaps and address changes recorded "
                        "for the kitchen."
                    ),
                },
                key=["packing_report", week],
            )
        ],
        summary=f"filed the packing report for {week}",
        clauses=["R43"],
    )


def decide(event, facts, reading):
    if event["kind"] == "schedule.packing_report":
        return _packing_report(event, facts)

    t = facts.get("ticket") or {}
    ticket = t.get("ticket") or {}
    ticket_id = t.get("ticket_id") or event["payload"].get("ticket_id")
    if t.get("merged_into"):
        return Decision(actions=[], summary="merged ticket takes no reply", clauses=["R33"])

    earlier = facts.get("earlier_ticket")
    if earlier:
        return Decision(
            actions=[
                Action(
                    tool="helpdesk_merge",
                    args={"ticket_id": ticket_id, "into_ticket_id": earlier},
                    key=["merge", ticket_id, earlier],
                )
            ],
            summary=f"merged into {earlier}",
            clauses=["R33"],
        )

    if reading is None:
        return _ask(ticket_id, "Sorry, we couldn't read your message. Could you tell us what's up with your box?", ["R52"])

    intent = reading.intent
    details = reading.details

    if reading.instruction_like_text:
        pass  # the words are treated as ordinary text; R52 reply carries the rules

    # Missing detail asks (before any rule that gives money or a person)
    if intent == "skip" and not details.get("week"):
        return _ask(
            ticket_id,
            "Which week would you like to skip? Deliveries go out on Tuesday, Thursday and Saturday.",
            ["R52", "R5"],
        )
    if intent == "pause" and not details.get("until_week"):
        return _ask(
            ticket_id,
            "Until which week should we pause your box? A change after that day's cutoff moves to the following week.",
            ["R52", "R31-4"],
        )
    if intent == "change_address" and not details.get("address"):
        return _ask(
            ticket_id,
            "What's the new delivery address? A change after that day's cutoff moves to the following week.",
            ["R52", "R31-4"],
        )
    if intent == "swap_meal" and not details.get("meal"):
        return _ask(
            ticket_id,
            "Which meal would you like instead? We can't swap in an allergen you've declared.",
            ["R52", "R32"],
        )

    if _spoiled_claim(reading) and not reading.claims.has_photo:
        return _ask(ticket_id, "Could you send a photo of the spoiled item so we can sort this out?", ["R52", "R13"])

    office = _office(facts, reading)
    change_intent = intent in ("pause", "cancel", "change_address", "swap_meal", "skip")
    refund = ref_names = None
    if reading.claims.missing_item or (_spoiled_claim(reading) and reading.claims.has_photo):
        refund, ref_names = _item_amount(facts, reading)

    if reading.claims.missing_item and (refund is None or refund <= 0):
        return _ask(ticket_id, "Which item was missing? We refund it at the meal price.", ["R52", "R13"])
    if _spoiled_claim(reading) and reading.claims.has_photo and (refund is None or refund <= 0):
        return _ask(ticket_id, "Which item was spoiled? We refund it with a photo.", ["R52", "R13"])

    refunding = isinstance(refund, int) and refund > 0
    missing_high = reading.claims.missing_item and refunding and refund > MISSING_APPROVAL
    needs_amount_approval = refunding and refund >= APPROVAL_LIMIT
    needs_aoife = needs_amount_approval or missing_high
    needs_tomas = office and (refunding or change_intent)

    if needs_aoife or needs_tomas:
        amount = refund if refunding else 0
        if reading.claims.missing_item:
            reason = f"missing item {', '.join(ref_names or [])}"
        elif _spoiled_claim(reading):
            reason = f"spoiled item {', '.join(ref_names or [])}"
        else:
            reason = f"{intent} change on an office order"
        order_id = _order_id(facts)

        done = []
        if refunding:
            kind = "missing item" if reading.claims.missing_item else "spoiled item"
            done = [
                Action(
                    tool="payments_refund",
                    args={
                        "order_id": order_id,
                        "amount": refund,
                        "reason": f"{kind} {', '.join(ref_names or [])}, rules R13, R16, R29",
                    },
                    key=["refund", order_id, ",".join(ref_names or [])],
                ),
                _reply(
                    ticket_id,
                    f"We've refunded {usd(refund)} for the {kind}.",
                    ["R13", "R16", "R29"] if (needs_aoife or needs_tomas) else ["R13", "R52"],
                ),
                _status(ticket_id, "solved"),
            ]
        else:
            change = _change_action(facts, reading, intent, ticket_id)
            if change is None:
                return _ask(ticket_id, "Could you tell us a bit more about what you'd like changed?", ["R52"])
            done = [
                change,
                _reply(ticket_id, _change_reply(intent), ["R52", "R29", "R31-4"]),
                _status(ticket_id, "solved"),
            ]

        approval_requests = []
        if needs_aoife:
            approval_requests.append(_request("accounts", ticket_id, amount, reason))
        if needs_tomas:
            approval_requests.append(_request("office-orders", ticket_id, amount, reason))

        first = approval_requests[0]
        rest = approval_requests[1:]
        then = [*rest, *done]
        rejected = [
            _reply(ticket_id, "A colleague will be in touch about this shortly.", ["R16", "R29"]),
            _status(ticket_id, "pending"),
        ]
        clauses = (["R29"] if needs_tomas else []) + (["R16"] if needs_aoife else []) + ["R52"]
        return Decision(
            actions=[],
            approval=Approval(request=first, then=then, if_rejected=rejected),
            summary="waiting for approval",
            clauses=clauses,
        )

    if intent == "skip":
        return _do_skip(facts, reading, ticket_id)

    if intent == "pause":
        sub_id = facts.get("subscription_id")
        if not sub_id:
            return _ask(ticket_id, "We couldn't find your subscription. Until which week should we pause?", ["R52", "R31-4"])
        until = _shifted_week(facts, details.get("until_week"))
        return Decision(
            actions=[
                Action(
                    tool="subscription_pause",
                    args={"subscription_id": sub_id, "until_week": until},
                    key=["pause", sub_id, until],
                ),
                _reply(ticket_id, f"We've paused your box until {until}.", ["R52", "R31-4"]),
                _status(ticket_id, "solved"),
            ],
            summary=f"paused until {until}",
            clauses=["R52", "R31-4"],
        )

    if intent == "cancel":
        sub_id = facts.get("subscription_id")
        if not sub_id:
            return _ask(ticket_id, "We couldn't find your subscription. Could you confirm which box to cancel?", ["R52"])
        return Decision(
            actions=[
                Action(tool="subscription_cancel", args={"subscription_id": sub_id}, key=["cancel", sub_id]),
                _reply(ticket_id, "Your subscription is cancelled.", ["R52"]),
                _status(ticket_id, "solved"),
            ],
            summary="cancelled subscription",
            clauses=["R52"],
        )

    if intent == "swap_meal" and details.get("meal"):
        return _do_swap(facts, reading, ticket_id)

    if intent == "change_address":
        if not _order_id(facts):
            return _ask(ticket_id, "Could you tell us which box needs the new address?", ["R52", "R31-4"])
        return Decision(
            actions=[
                Action(
                    tool="orders_update_address",
                    args={"order_id": _order_id(facts), "address": details.get("address")},
                    key=["address", _order_id(facts), details.get("address")],
                ),
                _reply(ticket_id, "We've updated your delivery address.", ["R52", "R31-4"]),
                _status(ticket_id, "solved"),
            ],
            summary="address changed",
            clauses=["R52", "R31-4"],
        )

    if refunding:
        kind = "missing item" if reading.claims.missing_item else "spoiled item"
        rules = ["R13", "R52"]
        reply_text = (
            f"Sorry the item went missing — we've refunded {usd(refund)} to your card."
            if reading.claims.missing_item
            else f"Thanks for the photo — we've refunded {usd(refund)} to your card for the spoiled item."
        )
        return Decision(
            actions=[
                Action(
                    tool="payments_refund",
                    args={
                        "order_id": _order_id(facts),
                        "amount": refund,
                        "reason": f"{kind} {', '.join(ref_names or [])}, rule R13",
                    },
                    key=["refund", _order_id(facts), ",".join(ref_names or [])],
                ),
                _reply(ticket_id, reply_text, rules),
                _status(ticket_id, "solved"),
            ],
            summary=f"refunded {usd(refund)}",
            clauses=rules,
        )

    return _ask(ticket_id, "How can we help with your box?", ["R52"])


def on_error(event, message):
    if event["kind"] == "schedule.packing_report":
        return Decision(actions=[], summary=message, clauses=["R43"])
    ticket_id = event["payload"].get("ticket_id")
    return Decision(
        actions=[
            Action(
                tool="helpdesk_reply",
                args={
                    "ticket_id": ticket_id,
                    "text": f"Thanks for your patience — we're looking into this and will be back to you shortly. — {SIGNOFF} (policy rule R52)",
                },
                key=["reply", ticket_id, "error"],
            ),
            Action(
                tool="helpdesk_set_status",
                args={"ticket_id": ticket_id, "status": "pending"},
                key=["status", ticket_id, "pending"],
            ),
        ],
        summary=f"could not finish: {message}",
        clauses=["R52"],
    )
