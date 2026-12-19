"""Client for the Sim Hours world's MCP server (world.mcp_url), with a factory or app token."""
import asyncio, json, random
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client


async def _with_session(url: str, token: str, fn):
    async with streamablehttp_client(url, headers={"Authorization": f"Bearer {token}"}) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            return await fn(s)


def unwrap(out):
    """Sim Hours wraps every answer: {ok, data: {status, replayed, response, tool}, error, grade}.
    Returns the response itself, or {"is_error": True, "error": <code>, "text": <message>} when ok is false."""
    if isinstance(out, dict) and "ok" in out and ("data" in out or "error" in out):
        if out.get("ok") is False:
            err = out.get("error") or {}
            code = err.get("code", "error") if isinstance(err, dict) else str(err)
            msg = err.get("message", "") if isinstance(err, dict) else ""
            return {"is_error": True, "error": code, "text": f"{code}: {msg}"}
        data = out.get("data")
        if isinstance(data, dict) and "response" in data:
            return data["response"]
        return data
    return out


def _result_to_py(res):
    """Read a tool result. isError is kept whatever kind of content came back (tutorial: check isError before
    trusting the data), so a failed call can never look like a success."""
    failed = bool(getattr(res, "isError", False))
    if getattr(res, "structuredContent", None):
        out = unwrap(res.structuredContent)
    else:
        texts = [c.text for c in res.content if getattr(c, "type", "") == "text"]
        joined = "\n".join(texts)
        try:
            out = unwrap(json.loads(joined))
        except Exception:
            out = {"text": joined}
    if failed:
        if isinstance(out, dict):
            out = {**out, "is_error": True}
        else:
            out = {"is_error": True, "data": out}
    return out


async def list_tools(url: str, token: str, attempts: int = 8):
    """List the world's tools. The world can be slow to answer this first call (Sim Hours answered 504 Gateway
    Time-out on 18 Dec while starting the Larkspur world), so it is retried with growing waits (about 7 minutes
    in all) instead of failing the whole order."""
    async def fn(s):
        t = await s.list_tools()
        return [{"name": x.name, "description": x.description, "input_schema": x.inputSchema} for x in t.tools]
    last = None
    for attempt in range(attempts):
        try:
            return await asyncio.wait_for(_with_session(url, token, fn), 150)
        except Exception as e:
            last = e
            wait = min(10 * (attempt + 1), 60)
            print(f"world tool list failed (attempt {attempt + 1} of {attempts}): {str(e)[:120]}  retrying in {wait} s",
                  flush=True)
            await asyncio.sleep(wait)
    raise RuntimeError(f"world tool list failed {attempts} times: {last!r}")


# Temporary failures may work on another attempt; anything else (not_found, exceeds_paid, forbidden, invalid
# arguments) will fail the same way again, so it is returned at once and never retried.
TEMPORARY = ("timeout", "timed out", "service_unavailable", "unavailable", "rate_limited", "rate limit",
             "too many requests", "503", "502", "504", "429", "temporarily")
TEMPORARY_CODES = {"timeout", "service_unavailable", "unavailable", "rate_limited", "temporarily_unavailable",
                   "too_many_requests", "upstream_error", "gateway_timeout", "outage"}
# Sim Hours' slow stretches make a call take 30-40 s; a 20 s timeout threw those answers away and the retry
# added load (19 Dec runs 3 and 4). Wait longer, retry less.
CALL_TIMEOUT_S = float(__import__("os").environ.get("CALL_TIMEOUT_S", "45"))
SLOW_TOOLS = {"ask_person": 90.0, "world_ask": 90.0, "view": 45.0}   # a person answering takes longer


def is_temporary(out) -> bool:
    if not (isinstance(out, dict) and out.get("is_error")):
        return False
    code = out.get("error")
    if isinstance(code, dict):
        code = code.get("code")
    if isinstance(code, str) and code:                  # the error code decides when there is one
        return code.lower() in TEMPORARY_CODES
    text = json.dumps(out, default=str).lower()
    return any(t in text for t in TEMPORARY)


import threading as _threading
# Every delivery and every background retry runs in its own thread and opens its own MCP session. During the
# 19 Dec help-desk outage dozens did so at once; at most WORLD_CONCURRENCY calls now reach the world together.
_SLOTS = _threading.BoundedSemaphore(int(__import__("os").environ.get("WORLD_CONCURRENCY", "4")))


import contextvars as _cv
# Graded cases first: a delivery for a customer complaint (LK-...), the packing report or an approval runs at
# high priority; bulk box changes (LR-/LM-/LW-...) wait while any high-priority call is waiting for a slot.
# In runs 3 and 4 the last LK tickets lost their slots to a flood of LR tickets in the final rush.
PRIORITY = _cv.ContextVar("world_priority", default=True)
# Per-delivery accounting: deliver() puts a dict here; every world call made for that delivery adds to it.
STATS = _cv.ContextVar("world_stats", default=None)
_high_waiting = 0
_hw_lock = _threading.Lock()
_LOW = _threading.BoundedSemaphore(2)     # bulk (low-priority) calls in flight at most


async def _acquire(high: bool):
    global _high_waiting
    if high:
        with _hw_lock:
            _high_waiting += 1
        try:
            while not _SLOTS.acquire(blocking=False):
                await asyncio.sleep(0.05)
        finally:
            with _hw_lock:
                _high_waiting -= 1
        return False
    while True:
        # bulk work never takes the last two slots, so a complaint arriving later finds one free at once
        if _high_waiting == 0 and _LOW.acquire(blocking=False):
            if _SLOTS.acquire(blocking=False):
                return True
            _LOW.release()
        await asyncio.sleep(0.1)


async def call(url: str, token: str, tool: str, args: dict, retries: int = 2, timeout: float | None = None):
    return await _call(url, token, tool, args, retries, timeout)


async def _call(url: str, token: str, tool: str, args: dict, retries: int = 2, timeout: float | None = None):
    """Call one world tool: a timeout on every attempt, retries only for temporary failures, waits that grow
    (0.5 s, 1 s, 2 s) with random jitter so clients that failed together do not all retry together.
    A side effect is safe to retry because every one carries a stable idempotency key built from the facts."""
    limit = timeout or SLOW_TOOLS.get(tool, CALL_TIMEOUT_S)
    if tool in SLOW_TOOLS:
        retries = min(retries, 3)        # a 502 means the question never reached the person; a few retries are worth it
    last = None
    for attempt in range(retries + 1):
        wait = min(0.5 * (2 ** attempt), 4.0) * (0.5 + random.random())
        try:
            async def fn(s):
                return _result_to_py(await s.call_tool(tool, args))
            low_held = await _acquire(PRIORITY.get())   # a slot per attempt: waiting between retries frees it for others
            try:
                out = await asyncio.wait_for(_with_session(url, token, fn), limit)
            finally:
                _SLOTS.release()
                if low_held:
                    _LOW.release()
            st = STATS.get()
            if st is not None:
                st["world_calls"] = st.get("world_calls", 0) + 1
                if is_temporary(out):
                    st["unavailable"] = st.get("unavailable", 0) + 1
            if is_temporary(out) and attempt < retries:
                await asyncio.sleep(wait)
                continue
            return out
        except Exception as e:  # network error, protocol error or our own timeout: all temporary
            last = e
            st = STATS.get()
            if st is not None:
                st["world_calls"] = st.get("world_calls", 0) + 1
                st["unavailable"] = st.get("unavailable", 0) + 1
            if attempt < retries:
                await asyncio.sleep(wait)
    return {"is_error": True, "error": "unavailable", "text": f"call failed after {retries + 1} attempts: {last!r}"}
