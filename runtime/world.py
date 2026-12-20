import asyncio
import itertools
import json
import random

import httpx

PROTOCOL_VERSION = "2025-06-18"


OVER = ("run_ended", "run has ended", "http 401", "http 403")
PASSING = (
    "503", "unavailable", "timeout", "timed out", "try again", "retry",
    "http 429", "http 500", "http 502", "http 504",
)  # fmt: skip


class WorldError(Exception):
    def __init__(self, message: str, retry_after: float = 0.0):
        super().__init__(message)
        self.retry_after = retry_after


def transient(err: Exception) -> bool:
    """Worth trying again; never once the run is over."""
    text = str(err).lower()
    return not any(s in text for s in OVER) and any(s in text for s in PASSING)


def wait_for(delay: float, err: Exception) -> float:
    """The delay, or the longer one the server asked for, spread so that clients do not return together."""
    return max(delay, getattr(err, "retry_after", 0.0)) * random.uniform(1, 1.25)


class WorldClient:
    """Calls a Sim Hours world's MCP tools over streamable HTTP with one token (factory or app)."""

    def __init__(
        self, mcp_url: str, token: str, timeout_s: float = 30.0, client: httpx.AsyncClient | None = None
    ):
        self.mcp_url = mcp_url
        self._headers = {
            "authorization": f"Bearer {token}",
            "accept": "application/json, text/event-stream",
            "content-type": "application/json",
        }
        self._client = client or httpx.AsyncClient(timeout=timeout_s)
        self._ids = itertools.count(1)
        self._session: str | None = None
        self._ready = False
        self._opening = asyncio.Lock()

    async def call(self, tool: str, **arguments) -> dict:
        await self._initialize()
        result = await self._rpc("tools/call", {"name": tool, "arguments": arguments})
        if result.get("isError"):
            raise WorldError(f"{tool}: {_text(result)}")
        if "structuredContent" in result:
            return unwrap(tool, result["structuredContent"])
        text = _text(result)
        try:
            return unwrap(tool, json.loads(text))
        except json.JSONDecodeError:
            return {"text": text}

    async def list_tools(self) -> list[dict]:
        await self._initialize()
        return (await self._rpc("tools/list", {}))["tools"]

    def reset(self) -> None:
        """Forget the session so the next call opens a new one."""
        self._ready = False
        self._session = None

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _initialize(self) -> None:
        async with self._opening:
            if self._ready:
                return
            params = {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "delivery-runtime", "version": "1"},
            }
            await self._rpc("initialize", params)
            await self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
            self._ready = True

    async def _rpc(self, method: str, params: dict) -> dict:
        msg_id = next(self._ids)
        response = await self._post({"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params})
        body = _parse(response)
        if "error" in body:
            raise WorldError(f"{method}: {body['error']}")
        return body["result"]

    async def _post(self, payload: dict) -> httpx.Response:
        headers = dict(self._headers)
        if self._session:
            headers["mcp-session-id"] = self._session
        try:
            r = await self._client.post(self.mcp_url, json=payload, headers=headers)
        except httpx.TransportError as e:
            raise WorldError(f"unavailable: {type(e).__name__} {e}") from e
        if r.status_code == 404 and self._session:
            self.reset()
            raise WorldError("HTTP 404: the session is gone; try again")
        if r.status_code >= 400:
            raise WorldError(f"HTTP {r.status_code}: {r.text[:300]}", _retry_after(r))
        self._session = r.headers.get("mcp-session-id", self._session)
        return r


def _parse(response: httpx.Response) -> dict:
    if response.headers.get("content-type", "").startswith("text/event-stream"):
        for line in response.text.splitlines():
            if line.startswith("data:"):
                data = json.loads(line[5:].strip())
                if "id" in data:
                    return data
        raise WorldError("no JSON-RPC response in event stream")
    return response.json()


def _retry_after(response: httpx.Response) -> float:
    try:
        return min(float(response.headers.get("retry-after", 0)), 60.0)
    except ValueError:
        return 0.0


def _text(result: dict) -> str:
    return "".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text")


def unwrap(tool: str, body):
    """Unwraps {ok, data, error, grade} and a service's {status, response}; returns the response."""
    if isinstance(body, dict) and {"ok", "data"} <= body.keys():
        if not body["ok"]:
            error = body.get("error") or {}
            raise WorldError(f"{error.get('code', 'error')}: {tool}: {error.get('message', '')}")
        body = body["data"]
    if isinstance(body, dict) and {"status", "response", "tool"} <= body.keys():
        if body["status"] == "error":
            response = body.get("response") or {}
            raise WorldError(f"{response.get('error', 'error')}: {tool}")
        body = body["response"]
    return body
