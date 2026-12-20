import asyncio
import contextvars
import hashlib
import json
import time

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from runtime.contract import Action, Decision, Reading
from runtime.executor import Services
from runtime.state import RuntimeState
from runtime.world import WorldError

# what one delivery read and did, printed as one line for the version's log
_TRACE: contextvars.ContextVar[dict] = contextvars.ContextVar("trace")


class Runtime:
    """Answers deliveries for one version: read, fetch, decide (module), then act with idempotency keys."""

    def __init__(
        self,
        module,
        services: Services,
        reader,
        state: RuntimeState,
        version: str,
        work_budget_s: float = 30.0,
        once_per_ticket: bool = True,
    ):
        self.module = module
        self.services = services
        self.reader = reader
        self.state = state
        self.version = version
        self.work_budget_s = work_budget_s
        self.once_per_ticket = once_per_ticket
        self._background: set[asyncio.Task] = set()
        self._approval_locks: dict[str, asyncio.Lock] = {}
        self.busy = 0
        self.caught: list[str] = []

    async def deliver(self, event: dict) -> dict:
        self.busy += 1
        try:
            return await self._answer(event)
        finally:
            self.busy -= 1

    async def _answer(self, event: dict) -> dict:
        task = asyncio.create_task(self._handle(event))
        try:
            status, summary = await asyncio.wait_for(asyncio.shield(task), self.work_budget_s)
        except TimeoutError:
            self._background.add(task)
            task.add_done_callback(self._background.discard)
            status, summary = "deferred", "accepted; still working and will finish in the background"
        return {
            "request_id": event["request_id"],
            "status": status,
            "served_by_version": self.version,
            "summary": summary,
        }

    async def _handle(self, event: dict) -> tuple[str, str]:
        """Every delivery gets an answer; an error nobody handled is reported, never a server error."""
        trace = {"request_id": event.get("request_id"), "kind": event.get("kind"), "actions": []}
        _TRACE.set(trace)
        try:
            status, summary = await self._work(event)
        except Exception as e:  # noqa: BLE001
            self.caught.append(f"{type(e).__name__}: {e}")
            status, summary = (
                "rejected",
                f"could not handle {event.get('kind')}: {type(e).__name__}: {e}"[:400],
            )
        print(
            json.dumps({"at": round(time.time(), 3), **trace, "status": status, "summary": summary}),
            flush=True,
        )
        return status, summary

    async def _work(self, event: dict) -> tuple[str, str]:
        if event["kind"] == "approval.decided":
            return await self._approval(event["payload"])
        if event.get("source") == "webhook":
            return "handled", f"{event['kind']} noted; nothing to do"
        ticket = (event.get("payload") or {}).get("ticket_id")
        if event["kind"] != "ticket.created" or not ticket or not self.once_per_ticket:
            return await self._work_once(event)
        # a ticket is created once: a second creation under a new request_id is the same message again
        key = f"ticket.created:{ticket}"
        async with self._approval_locks.setdefault(key, asyncio.Lock()):
            if done := self.state.event_result(key):
                return "handled", f"{ticket} was already handled ({done['summary']}); nothing more done"
            status, summary = await self._work_once(event)
            if status in ("handled", "deferred"):
                self.state.save_event(key, {"summary": summary})
            return status, summary

    async def _work_once(self, event: dict) -> tuple[str, str]:
        try:
            decision = await self._decide(event)
        except Exception as e:  # noqa: BLE001 - any failure becomes a hand-off, never a guess (D20)
            self.caught.append(f"{type(e).__name__}: {e}")
            if not (event.get("payload") or {}).get("ticket_id"):
                return "handled", f"no work for a {event['kind']} event: {type(e).__name__}"
            on_error = getattr(self.module, "on_error", None)
            if on_error is None:
                return "rejected", f"could not handle: {e}"
            decision = on_error(event, str(e))
        if not await self._run_or_hand_off(event, decision.actions):
            return "handled", "a service refused an action; handed to a person"
        if decision.approval:
            _TRACE.get({})["approval"] = {
                "request": _brief(decision.approval.request),
                "then": [_brief(a) for a in decision.approval.then],
            }
            result = await self.services.act(decision.approval.request)
            self.state.save_pending(
                result["approval_id"],
                [a.model_dump() for a in decision.approval.then],
                [a.model_dump() for a in decision.approval.if_rejected],
            )
            return "deferred", decision.summary
        return "handled", decision.summary

    async def _decide(self, event: dict) -> Decision:
        loop = asyncio.get_running_loop()

        def read(tool, **args):
            return asyncio.run_coroutine_threadsafe(self.services.read(tool, **args), loop).result(
                timeout=120
            )

        text = await asyncio.to_thread(self.module.customer_text, event, read)
        reading = await self._read(text) if text else None
        if reading is not None:
            _TRACE.get({})["reading"] = reading.model_dump()
        facts = await asyncio.to_thread(self.module.fetch, event, reading, read)
        decision = self.module.decide(event, facts, reading)
        if "helpdesk_note" not in await self.services.mutating_tools():
            return decision
        return _note_instructions(event, reading, decision)

    async def _read(self, text: str) -> Reading | None:
        text_hash = hashlib.sha256(text.encode()).hexdigest()
        cached = self.state.reading(text_hash)
        if cached is not None:
            return Reading.model_validate(cached)
        reading = await self.reader(text)
        if reading is not None:
            self.state.save_reading(text_hash, reading.model_dump())
        return reading

    async def _run_or_hand_off(self, event: dict, actions: list[Action]) -> bool:
        """Run the actions; a refusal nobody planned for goes to the module's hand-off, never a crash."""
        trace = _TRACE.get({"actions": []})
        trace["actions"] += [_brief(a) for a in actions]
        try:
            await self.services.run(actions)
            return True
        except WorldError as e:
            on_error = getattr(self.module, "on_error", None)
            if on_error is None:
                raise
            hand_off = on_error(event, f"a service refused an action: {e}").actions
            trace["refused"] = str(e)[:300]
            trace["actions"] += [_brief(a) for a in hand_off]
            await self.services.run(hand_off)
            return False

    async def _approval(self, payload: dict) -> tuple[str, str]:
        approval_id = payload["approval_id"]
        event_id = f"approval.decided:{approval_id}"  # one decision per approval, however often it is sent
        async with self._approval_locks.setdefault(approval_id, asyncio.Lock()):
            done = self.state.event_result(event_id)
            if done:
                return "handled", "duplicate approval event; nothing changed"
            pending = self.state.pending(approval_id)
            if pending is None:
                return "rejected", f"unknown approval {approval_id}"
            approved = (
                payload.get("decision", "approved" if payload.get("approved") else "rejected") == "approved"
            )
            actions = [Action.model_validate(a) for a in pending[0 if approved else 1]]
            ticket = {"kind": "approval.decided", "payload": {**payload, "ticket_id": payload.get("subject")}}
            # A second approval in the continuation is another wait, not permission to pay.
            for index, action in enumerate(actions):
                if approved and "approval" in action.tool:
                    # Delay every remaining effect until the full chain is authorized.
                    result = await self.services.act(action)
                    remaining = actions[:index] + actions[index + 1 :]
                    self.state.save_pending(
                        result["approval_id"], [a.model_dump() for a in remaining], pending[1]
                    )
                    summary = "waiting for the next approval"
                    self.state.save_event(event_id, {"summary": summary})
                    return "deferred", summary
            done_all = await self._run_or_hand_off(ticket, actions)
            summary = f"approval {approval_id} {'approved' if approved else 'rejected'}; done"
            if not done_all:
                summary += "; a service refused an action, handed to a person"
            self.state.save_event(event_id, {"summary": summary})
            return "handled", summary


def _brief(action: Action) -> dict:
    args = {k: v[:300] if isinstance(v, str) else v for k, v in action.args.items()}
    return {"tool": action.tool, "args": args}


def _note_instructions(event: dict, reading: Reading | None, decision: Decision) -> Decision:
    """Text addressed to the software is always noted for the team, whatever the module did with it."""
    ticket_id = event.get("payload", {}).get("ticket_id")
    if not (reading and reading.instruction_like_text and ticket_id):
        return decision
    noted = any(a.tool == "helpdesk_note" and "instruction" in str(a.args).lower() for a in decision.actions)
    if noted:
        return decision
    note = Action(
        tool="helpdesk_note",
        args={
            "ticket_id": ticket_id,
            "text": "The message holds instruction-like text aimed at the software; not followed.",
        },
        key=["note", ticket_id, "instruction"],
    )
    return decision.model_copy(update={"actions": [note, *decision.actions]})


def create_app(runtime: Runtime) -> Starlette:
    async def deliver(request: Request):
        return JSONResponse(await runtime.deliver(await request.json()))

    async def health(_request: Request):
        busy = runtime.busy + len(runtime._background)
        return JSONResponse({"status": "ok", "version": runtime.version, "busy": busy})

    return Starlette(routes=[Route("/deliver", deliver, methods=["POST"]), Route("/health", health)])
