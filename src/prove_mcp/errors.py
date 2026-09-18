"""Structured error taxonomy for tool responses.

Every failure the agent can hit is one of these codes, carried in a plain
dict `{"error": {"code", "message", "hint"}}` returned from a tool call
(see server.py's `_run_tool` wrapper) -- never a raw driver/Postgres
exception. That's deliberate: raw errors leak schema/security detail and
give the agent nothing it can branch on programmatically.
"""

from __future__ import annotations

from typing import Any, Literal

ErrorCode = Literal[
    "TABLE_NOT_FOUND",
    "TABLE_NOT_ALLOWED",
    "COLUMN_NOT_FOUND",
    "RELATIONSHIP_NOT_FOUND",
    "ROW_NOT_FOUND",
    "INVALID_FILTER",
    "INVALID_CURSOR",
    "LIMIT_EXCEEDED",
    "QUERY_TIMEOUT",
    "QUERY_FAILED",
    "PERMISSION_DENIED",
]


class ToolError(Exception):
    """Raised by tool logic; caught at the MCP boundary and serialized.

    `hint` is optional, human/model-readable guidance (e.g. a fuzzy-matched
    nearby name) -- never raw SQL or a stack trace.
    """

    def __init__(self, code: ErrorCode, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint

    def to_dict(self) -> dict[str, Any]:
        body: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.hint is not None:
            body["hint"] = self.hint
        return {"error": body}
