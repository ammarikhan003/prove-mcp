"""Convert asyncpg's rich Python types into plain JSON-safe values before
a tool result crosses the MCP boundary.

Applied once, recursively, over the whole response dict in server.py's
tool wrapper -- individual tool logic in query_engine.py just returns
whatever asyncpg gave it (Decimal, datetime, uuid.UUID, ...).

Decimal -> float, not str: this loses precision at the extreme end (very
large or many-digit-fraction values), but keeps the value usable as a
number for the agent's own reasoning. Anything precision-sensitive
(currency totals, etc.) should go through `aggregate_rows`, which
computes in Postgres rather than relying on client-side float math.
"""

from __future__ import annotations

import datetime
import decimal
import uuid
from typing import Any


def to_jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    if isinstance(value, dict):
        return {k: to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_jsonable(v) for v in value]
    return str(value)
