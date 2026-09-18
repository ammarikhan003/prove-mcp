from prove_mcp.identifiers import quote_ident, quote_qualified


def test_quote_ident_simple():
    assert quote_ident("orders") == '"orders"'


def test_quote_ident_escapes_embedded_quote():
    assert quote_ident('weird"name') == '"weird""name"'


def test_quote_qualified():
    assert quote_qualified("public", "orders") == '"public"."orders"'
