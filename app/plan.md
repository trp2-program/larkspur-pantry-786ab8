I'll build the box desk procedure from these client rules, organizing the checks in the required order.

# Larkspur Pantry Box Desk — Procedure

## A. Facts gathered once at the start of each ticket

For ticket `T`:
1. `helpdesk_get_ticket(T)` → `ticket.customer`, `ticket.order_id`, `ticket.status`, `ticket.merged_into`, `ticket.created_at`.
2. `orders_get(ticket.order_id)` (when `ticket.order_id` is non-empty) → `order.customer`, `order.total`, `order.delivered_at`, `order.tz`, `order.final_sale`, `order.gift_card`, `order.address`, `order.lines[] {item, kind, price, qty, allergens}`.
3. Subscription: `found = first_found(read, "orders_get_subscription", "subscription_id", find("subscription_id", ticket, order), <ticket.customer>, <order id>)`. If `found` is not None, every later subscription call takes `found["subscription_id"]`.
4. `payments_get(order_id)` → `paid`, `refunded`, `credited`, `remaining`.
5. Reading facts (already held): `intent`, `claims.*`, `details.*`.
6. `kitchen_get_cutoffs()` when a delivery-day cutoff is needed → `{tue: "sun 18:00", thu: "tue 18:00", sat: "thu 18:00", tz: "Europe/Dublin"}`.

Worked amounts are whole US cents. Order `total` is in minor units.

---

## B. Numbered steps, in the order the software must check them

### Step 1 — Duplicate merge (R33)

- **Facts read:** `helpdesk_search(order_id)` and `helpdesk_search(ticket.customer)` → candidate ticket ids; then `helpdesk_get_ticket` on each candidate for `merged_into`, `status`, `created_at`.
- **Condition:** this ticket is not the earliest still-open ticket for the same order/customer; an earlier ticket exists with the same `order_id` (both non-empty and equal) and earlier `created_at`, and neither ticket is already merged elsewhere.
- **Action:** `helpdesk_merge(ticket_id = T, into_ticket_id = earlier_ticket)`. No other step runs for `T` (the earlier ticket carries the work — "act only once"). Final status: `T` closed by the merge.
- **Calls:** `helpdesk_merge`.
- **Receives:** nothing sent to the customer from this step; the earlier ticket is the one that will be replied on.
- **Rule ids:** R33.

---

### Step 2 — Missing facts → ask the customer (pending, no money, no label)

Run after the merge check. Checks in this order; the first that matches stops the run.

**2a. Intent names an action but a required detail is absent.**
- **Facts read:** `reading.intent`, `reading.details.get("week")`, `reading.details.get("until_week")`, `reading.details.get("address")`, `reading.details.get("meal")`.
- **Condition:** `intent == skip` and `details.get("week") is None`; or `intent == pause` and `details.get("until_week") is None`; or `intent == change_address` and `details.get("address") is None`; or `intent == swap_meal` and `details.get("meal") is None`.
- **Action:** `helpdesk_reply(T, <short warm ask for that one field, signed "The Larkspur Pantry team", naming R31-4 or R32 where relevant>)`, then `helpdesk_set_status(T, "pending")`.
- **No calls:** no `payments_*`, no `subscription_*`, no `teamchat_request_approval`, no label.
- **Rule ids:** R52, plus the rule the action rests on (R31-4 for skip/pause/address, R32 for swap).

**2b. Spoiled claim without a photo.**
- **Facts read:** `reading.claims.spoiled_item` (or `reading.claims.spoiled`), `reading.claims.has_photo`.
- **Condition:** spoiled claim is true AND `has_photo` is false.
- **Action:** `helpdesk_reply(T, "Could you send a photo of the spoiled item so we can sort this out? — The Larkspur Pantry team (policy rule R13)")`, `helpdesk_set_status(T, "pending")`. **Do not move money.** No store credit, no refund.
- **Rule ids:** R13, R52.

**2c. Approvals required and not yet delivered — wait.**
- **Facts read:** `reading.claims.office_order` (order id starts with `office-`); refund amount computed in Step 6.
- **Condition:** `office_order` is true, OR the refund amount to move `>= 30000` cents — and no delivered approval exists yet.
- **Action (per exception ordering in Step 3):** post the approval request first (see Step 3/6), then `helpdesk_reply(T, "We've asked for approval and will come back to you shortly — The Larkspur Pantry team")`, `helpdesk_set_status(T, "pending")`. No money moved, no label printed.
- **Rule ids:** R16, R29, R52.

---

### Step 3 — Exceptions (beat the general rules)

**3a. Office order approval (R29).**
- **Facts read:** `reading.claims.office_order`, or equivalently `ticket.order_id` / `order.id` startswith `"office-"`.
- **Condition:** office order AND (a refund or a change to the order/subscription is about to be processed).
- **Action:** `teamchat_post("office-orders", "Approval needed: <T> — <what will be done>, amount <N> cents, order <order_id>")` **and/or** `teamchat_request_approval(channel = "office-orders", subject = T, amount = <N>, reason = "<summary>")`. Hold all processing until Tomás approves. When approved: continue at the step the exception was protecting (refund, address change, subscription change). Reply to the customer: short, warm, signed, referencing R29. Final status while waiting: `pending`; after completion: `solved`.
- **Receives:** Tomás / the `office-orders` channel; the reply goes to `ticket.customer`.
- **Rule ids:** R29, R52.

**3b. Refund ≥ €300.00 → Aoife approval (R16).**
- **Facts read:** refund amount in cents (computed in Step 6), `ticket.customer`.
- **Condition:** `refund_amount >= 30000`.
- **Action:** `teamchat_post("accounts", "Approval needed: refund of <refund_amount> cents on <T>, order <order_id>")` **and** `teamchat_request_approval(channel = "accounts", subject = T, amount = refund_amount, reason = "<reason>")`. **No `payments_refund` until approved.** Reply referencing R16; status `pending`, then `solved` after payout.
- **Receives:** Aoife / `accounts` channel; reply to `ticket.customer`.
- **Rule ids:** R16, R52.

**3c. Office + large refund:** both 3a and 3b post — R29 first (it is the earlier exception), then R16. Money moves only when both approvals are in.

---

### Step 4 — Wrong recipient of a non-buyer's remedy

- **Facts read:** `ticket.customer`, `order.customer` (from `orders_get`), `reading.claims.missing_item`, `reading.claims.spoiled_item`.
- **Condition:** a remedy that gives money (refund or store credit) is due AND `ticket.customer != order.customer` (the writer is not the order's customer). The reading's claim, or a writer who is not the order's customer, is enough to know this.
- **Action:** all money (`payments_refund`, `payments_issue_credit`) is addressed to **`ticket.customer`'s order context** — i.e. the remedy is credited against the order but the reply, the reason line and the approval subject name **`ticket.customer`**, never the buyer. The order id is still `ticket.order_id` because that is where the payment sits. Reply goes only to `ticket.customer`.
- **Rule ids:** R13 (the remedy's destination), R52.

---

### Step 5 — General rules (only after Steps 1–4)

**5a. Skip a week (intent `skip`).**
- **Facts read:** `reading.details.get("week")`, subscription id via Step A.3, `kitchen_get_cutoffs()`, `ticket.created_at`, order `delivered_at`, `order.tz`.
- **Condition:** `week` is not None AND a subscription was found AND no approval is pending (Steps 3a/3b clear).
- **Cutoff check:** map the requested `week` to its delivery day (`tue` / `thu` / `sat`). Read `kitchen_get_cutoffs()`. If `ticket.created_at` in `Europe/Dublin` is after that day's cutoff (`sun 18:00` / `tue 18:00` / `thu 18:00` respectively), the change applies to **the following week** instead (R31-4).
- **Action:** `subscription_skip(subscription_id, week = <week, or the following week per R31-4>)`.
- **Receives:** reply to `ticket.customer` naming R31-4 and R52; status `solved`.
- **Rule ids:** R31-1, R31-2, R31-3, R31-4, R52.

**5b. Pause (intent `pause`).**
- **Facts read:** `reading.details.get("until_week")`, subscription id.
- **Condition:** `until_week` is not None AND subscription found AND no pending approval.
- **Action:** `subscription_pause(subscription_id, until_week)`. Cutoff check as in 5a; if past that day's cutoff, apply from the following week (R31-4).
- **Receives:** reply to `ticket.customer`, references R31-4, R52. Status `solved`.
- **Rule ids:** R31-1…R31-4, R52.

**5c. Cancel (intent `cancel`).**
- **Facts read:** subscription id, `reading.intent`.
- **Condition:** `intent == cancel` AND subscription found AND no pending approval.
- **Action:** `subscription_cancel(subscription_id)`.
- **Receives:** reply to `ticket.customer`, references R52 (and R31-4 if a cutoff was crossed and a final box is affected). Status `solved`.
- **Rule ids:** R31-4 (if a box date is affected), R52.

**5d. Change address (intent `change_address`).**
- **Facts read:** `reading.details.get("address")`, `order_id`, cutoff facts as in 5a.
- **Condition:** `address` is not None AND `ticket.order_id` non-empty AND no pending approval.
- **Cutoff check:** the delivery day of the affected box, from `order` / `subscription.delivery_day`, against `kitchen_get_cutoffs()`. After that day's cutoff, the new address applies to the following week's box (R31-4). Office orders go through Step 3a first.
- **Action:** `orders_update_address(order_id, address)`.
- **Receives:** reply to `ticket.customer`, references R31-4 and R52. Status `solved`.
- **Rule ids:** R31-4, R29 (office only), R52.

**5e. Swap a meal (intent `swap_meal`).**
- **Facts read:** `reading.details.get("meal")`, `orders_get_subscription → subscription.allergens`, `orders_get → order.lines[].allergens`, `order.lines[].item` (for availability), `kitchen_get_cutoffs()`.
- **Condition:** `meal` is not None AND subscription found AND `meal` is **not** an allergen declared for that subscription AND `meal` is available in the next box AND no pending approval. Cutoff check as in 5a (past cutoff → next week, R31-4).
- **Blocked case:** if `meal` **is** a declared allergen for the subscription — **do not swap**. `helpdesk_reply(T, "We can't put that in your box because of the allergens on your account — The Larkspur Pantry team (policy rule R32)")`, `helpdesk_set_status(T, "solved")`. If out of stock at the call, the call fails `out_of_stock`; reply and set `pending` asking for another choice, referencing R32/R52.
- **Action on success:** `subscription_swap(subscription_id, meal)`.
- **Rule ids:** R32, R31-4, R52.

**5f. Missing item → card refund at meal price (R13).**
- **Facts read:** `reading.claims.missing_item` (a claim counts on its own), `orders_get → order.lines[] {item, kind, price, qty}`, `payments_get → paid, refunded, credited, remaining`, `reading.claims.office_order`, `ticket.customer` vs `order.customer`.
- **Condition:** `missing_item == true`.
- **Line price in cents:** `price_cents = round_half_up(price * 100)` from the matched line; the missing line's refund base is `line_cents = share(price_cents, qty_of_that_line)` if only part of the line is missing, else `price_cents * qty`.
- **Amount formula (order of application):** `refund = min(line_cents, payments.remaining)`. No fee applies to a missing-item refund; no deduction applies. Deduction for missing parts (`deduct_missing`) is not applied here because the item itself is what is missing and is refunded at meal price.
- **Recipient:** `ticket.customer` (Step 4) — refund goes to the card of the order that was paid, but the reply and any approval subject name the writer.
- **Calls:** Step 3c/3a/3b first if `refund >= 30000` or office order. Then `payments_refund(order_id, amount = refund, reason = "missing item <item>, rule R13")`.
- **Refusal:** `exceeds_remaining` → re-read `payments_get`, clamp to `remaining`, retry once, else reply explaining and set `pending`.
- **Reply:** names R13 (and R16/R29 if an approval applied, and R52). Status `solved`.
- **Rule ids:** R13, R16 (if `refund >= 30000`), R29 (office), R52.

**5g. Spoiled item with photo → store credit (R13).**
- **Facts read:** `reading.claims.spoiled_item` or `reading.claims.spoiled`, `reading.claims.has_photo`, matched line price, `payments_get`, `reading.claims.office_order`.
- **Condition:** spoiled claim true AND `has_photo` true AND no pending approval.
- **Amount formula:** `credit_base = share(price_cents, qty)` of the spoiled line (kit share rule: a kit's list prices are its parts' list prices and are used only to split what was paid — so the split runs off **paid**). `credit = min(credit_base, payments.remaining)`. Fees and deductions count for store credit exactly as for a refund (no fee applies on a plain spoiled-credit case, but if one did it would be subtracted here in the same position).
- **Calls:** Step 3a first if office order. Then `payments_issue_credit(order_id, amount = credit, reason = "spoiled item with photo, rule R13")`.
- **Reply:** references R13, R29 if applicable, R52. Status `solved`.
- **Rule ids:** R13, R29 (office), R52.

**5h. Everything else.**
- **Condition:** no intent matched and no claim matched.
- **Action:** `helpdesk_reply(T, short warm reply asking what the box issue is, signed, referencing R52)`, `helpdesk_set_status(T, "pending")`.

---

### Step 6 — Scheduled packing report (separate entry point)

Runs on `event["kind"] == "schedule.packing_report"` — no ticket, no reading.
- **Facts read:** `event["virtual_now"]` (the day), `kitchen_get_cutoffs()`.
- **Condition:** day is Monday and local time is 09:00 `Europe/Dublin`.
- **Amounts:** none.
- **Action:** `kitchen_file_packing_report(week = <ISO week of the preceding seven days>, summary = "<counts of boxes packed, skips, swaps, address changes>")`. Posted nowhere else (R43 names no channel, so no `teamchat_post`).
- **Rule ids:** R43.

---

### Step 7 — Final reply shaping (applies to every customer-facing outcome)

- Short, warm, signed exactly `The Larkspur Pantry team`, and every reply names every rule that shaped the result (the fee, the kit share, the approval limit, the cutoff, R13/R16/R29/R31/R32/R33/R52).
- `teamchat_post` only to channels a rule names: `accounts` (R16), `office-orders` (R29). Never a generic channel.
- Final status: `solved` when the requested action completed or the blocker was explained; `pending` while awaiting a photo, a detail, or an approval; `closed` only by merge.

---

## C. Three worked examples

### Example 1 — Missing item, no fee, refund under the limit

**Facts:** Ticket `T-100`, customer `c-100`, order `H-100`. `orders_get(H-100)` → customer `c-100`, `lines: [{item: "cornbread", kind: "meal", price: "6.00", qty: 1}]`, `total: 600`. `payments_get(H-100)` → `paid 600, refunded 0, credited 0, remaining 600`. Reading: `claims.missing_item = true`, `claims.office_order = false`, no spoiled claim, no intent match. Not a duplicate.

- **Step 1:** search finds no earlier ticket → continue.
- **Step 2:** nothing missing (no intent needing a detail; no spoiled claim). No approval needed: `600 < 30000`, not office.
- **Step 3:** no exception triggers.
- **Step 4:** `ticket.customer (c-100) == order.customer (c-100)` → no redirect, but reply still to `ticket.customer`.
- **Step 5f:** `price_cents = round_half_up(6.00 × 100) = 600`. `line_cents = 600 × 1 = 600`. `refund = min(600, remaining 600) = 600`. Call `payments_refund("H-100", 600, "missing item cornbread, rule R13")` → succeeds; `remaining` becomes `0`.
- **Reply:** "Sorry the cornbread went missing — we've refunded €6.00 to your card. — The Larkspur Pantry team (policy rule R13)". Status `solved`.
- **Rule ids:** R13, R52.

### Example 2 — Spoiled item with a photo → store credit (and an office-order fee/approval twist removed)

**Facts:** Ticket `T-200`, customer `c-200`, order `H-200` (not office). `orders_get(H-200)` → `lines: [{item: "kit-soup", kind: "meal", price: "12.00", qty: 2}]`, `total: 2400`. `payments_get` → `paid 2400, refunded 0, credited 0, remaining 2400`. Reading: `claims.spoiled_item = true`, `claims.has_photo = true`, `claims.office_order = false`, intent not one of skip/pause/cancel/change_address/swap_meal.

- **Step 1:** not a duplicate.
- **Step 2:** `has_photo` true → 2b does not fire. No approval: `credit < 30000`, not office.
- **Step 3:** none.
- **Step 4:** writer is the order's customer → reply to `c-200`.
- **Step 5g:** `price_cents = round_half_up(12.00 × 100) = 1200`. Split across the line: `share(1200, 2) = 600` (half up). `credit = min(600, remaining 2400) = 600`. Call `payments_issue_credit("H-200", 600, "spoiled item with photo, rule R13")`. `credited` becomes `600`, `remaining` `1800`.
- **Reply:** "Thanks for the photo of the spoiled soup — we've added €6.00 store credit to your account. — The Larkspur Pantry team (policy rule R13)". Status `solved`.
- **Rule ids:** R13, R52.

### Example 3 — Office order, refund at exactly €300.00, plus a fee line

**Facts:** Ticket `T-300`, customer `c-300`, order `office-H-300`. Reading: `claims.missing_item = true`, `claims.office_order = true`, intent not one of the handled ones, no photo issue. `orders_get("office-H-300")` → customer `c-301` (the **buyer** differs from the writer), `lines: [{item: "pantry-box", kind: "meal", price: "300.00", qty: 1}]`, `total: 30000`. `payments_get` → `paid 30000, refunded 0, credited 0, remaining 30000`.

- **Step 1:** `helpdesk_search("office-H-300")` returns only `T-300` → not a duplicate.
- **Step 2:** nothing to ask; `has_photo` irrelevant (missing, not spoiled). Approvals: amount will be `30000 >= 30000` **and** office → both 3a and 3b fire before any money.
- **Step 3a (first, R29):** `teamchat_post("office-orders", "Approval needed: T-300 refund 30000 cents, order office-H-300")` and `teamchat_request_approval("office-orders", "T-300", 30000, "missing pantry box")`.
- **Step 3b (then, R16):** `teamchat_post("accounts", "Approval needed: refund 30000 cents on T-300")` and `teamchat_request_approval("accounts", "T-300", 30000, "missing pantry box, at the €300.00 limit")`.
- **Step 2c:** reply "We've asked for approval and will come back to you shortly — The Larkspur Pantry team (policy rules R29 and R16)", status `pending`. **No money, no label.**
- **Runtime delivers both approvals → continue at Step 5f:**
  - **Step 4:** writer `c-300` ≠ buyer `c-301` → the remedy is for `c-300`; every reply, reason and approval subject names `c-300`, never `c-301`.
  - **Amount:** `price_cents = round_half_up(300.00 × 100) = 30000`. No fee, no deduction, no bonus applies (none is named for a missing item). `refund = min(30000, remaining 30000) = 30000`.
  - `payments_refund("office-H-300", 30000, "missing item pantry-box, rules R13, R16, R29")` → `remaining` `0`.
- **Final reply:** "Refund of €300.00 sent for the missing pantry box, approved by Aoife and Tomás — The Larkspur Pantry team (policy rules R13, R16, R29)". Status `solved`.
- **Rule ids:** R13, R16 (`>= 30000` exactly triggers it), R29, R52.
