"""Safe SQL identifier quoting.

Table/column names can never be bound as query parameters ($1, $2, ...) --
that placeholder syntax only works for values. The only safe way to put an
identifier into SQL text is to validate it against a known-good set first
(see introspection.py -- the allowlist is *derived from the database
itself*, not from user input) and then quote it so a crafted name can't
break out of the identifier position.

`quote_ident` is the second layer, not the first: by the time anything
calls it in this codebase, the name has already been matched against the
live schema cache. It exists so that even a schema containing a hostile
table/column name (e.g. one with an embedded double quote) can't produce
malformed SQL.
"""

from __future__ import annotations


def quote_ident(name: str) -> str:
    """Quote a single Postgres identifier (not a dotted path)."""
    return '"' + name.replace('"', '""') + '"'


def quote_qualified(schema: str, name: str) -> str:
    """Quote a schema-qualified identifier: schema.table or schema.column-ish."""
    return f"{quote_ident(schema)}.{quote_ident(name)}"
