"""Shared data shapes: request-side (Filter, SortSpec) and schema-cache
(TableInfo, ColumnInfo, RelationshipInfo, TableDetail).

Request-side models are Pydantic so tool signatures get real JSON Schema
validation for free. Schema-cache models are plain dataclasses -- they're
built once per introspection refresh from trusted (self-issued) SQL, not
from agent input, so there's nothing to validate.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, Field

FilterOp = Literal["=", "!=", ">", ">=", "<", "<=", "in", "like", "ilike", "is_null", "is_not_null"]
SortDirection = Literal["asc", "desc"]
AggregateFn = Literal["count", "sum", "avg", "min", "max"]


class Filter(BaseModel):
    column: str
    op: FilterOp
    value: Any | None = None


class SortSpec(BaseModel):
    column: str
    direction: SortDirection = "asc"


class AggregateSpec(BaseModel):
    fn: AggregateFn
    column: str | None = None
    alias: str = Field(min_length=1)


@dataclass(frozen=True)
class ColumnInfo:
    name: str
    data_type: str
    nullable: bool
    is_primary_key: bool
    is_foreign_key: bool
    description: str | None = None


@dataclass(frozen=True)
class RelationshipInfo:
    name: str  # the underlying FK constraint name -- unique per table, stable
    type: Literal["many_to_one", "one_to_many"]
    # Columns on the "child" (FK-holding) side, in this table's frame if
    # many_to_one, or in the target table's frame if one_to_many.
    local_columns: tuple[str, ...]
    # Columns on the "parent" (referenced) side, matched positionally to
    # local_columns.
    referenced_columns: tuple[str, ...]
    target_schema: str
    target_table: str


@dataclass(frozen=True)
class TableInfo:
    schema_name: str
    table_name: str
    kind: Literal["table", "view"]
    description: str | None
    approx_row_count: int
    primary_key: tuple[str, ...] | None  # None => no stable key, provenance-limited


@dataclass(frozen=True)
class TableDetail:
    schema_name: str
    table_name: str
    kind: Literal["table", "view"]
    description: str | None
    primary_key: tuple[str, ...]
    columns: tuple[ColumnInfo, ...] = field(default_factory=tuple)
    relationships: tuple[RelationshipInfo, ...] = field(default_factory=tuple)

    @property
    def qualified_name(self) -> str:
        return f"{self.schema_name}.{self.table_name}"

    def column(self, name: str) -> ColumnInfo | None:
        for c in self.columns:
            if c.name == name:
                return c
        return None

    def relationship(self, name: str) -> RelationshipInfo | None:
        for r in self.relationships:
            if r.name == name:
                return r
        return None
