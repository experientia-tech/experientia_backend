"""Run background work as async invocations of this same Lambda function.

On Lambda the instance is frozen as soon as a response is sent, so the in-process
worker threads used on a normal server never get to finish. Instead, `dispatch()`
invokes the function again with InvocationType="Event". The Lambda Web Adapter
forwards that non-HTTP event as `POST /events` (AWS_LWA_PASS_THROUGH_PATH), where
`handle()` runs the job synchronously, within the function timeout.

The Function URL is public, so every event carries an HMAC token derived from
SECRET_KEY; `/events` rejects anything without it.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any, Callable

import boto3

from app.config import get_settings

_client = None
_handlers: dict[str, Callable[[dict, float], None]] = {}


def _token() -> str:
    key = get_settings().secret_key.encode()
    return hmac.new(key, b"experientia-lambda-jobs", hashlib.sha256).hexdigest()


def register(kind: str):
    """Decorator: `fn(payload, deadline)` runs a job; deadline is a time.monotonic() value."""

    def wrap(fn: Callable[[dict, float], None]):
        _handlers[kind] = fn
        return fn

    return wrap


def dispatch(kind: str, payload: dict[str, Any]) -> None:
    global _client
    settings = get_settings()
    if _client is None:
        _client = boto3.client("lambda", region_name=settings.aws_region)
    body = {"experientia_job": kind, "payload": payload, "token": _token()}
    _client.invoke(
        FunctionName=settings.lambda_function_name,
        InvocationType="Event",
        Payload=json.dumps(body).encode(),
    )


def handle(event: dict) -> dict:
    """Run one dispatched job. Raises PermissionError / KeyError on bad events."""
    if not hmac.compare_digest(str(event.get("token", "")), _token()):
        raise PermissionError("bad job token")
    kind = event.get("experientia_job")
    fn = _handlers.get(kind)  # type: ignore[arg-type]
    if fn is None:
        raise KeyError(f"unknown job {kind!r}")
    deadline = time.monotonic() + get_settings().job_time_budget_seconds
    fn(event.get("payload") or {}, deadline)
    return {"ok": True, "job": kind}
