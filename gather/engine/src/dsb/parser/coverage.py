"""Schema-aware fill rates (port of frontend/src/lib/schema-coverage.ts).

Nested objects score the mean of their declared children, arrays the mean of their elements,
leaves 1 when filled; a field's rate is the mean score over records."""
from __future__ import annotations

from typing import Any


def _type(node: dict) -> str | None:
    t = node.get("type")
    if isinstance(t, str):
        return t
    if isinstance(t, list):
        non_null = [x for x in t if x not in ("null", None)]
        if len(non_null) == 1 and isinstance(non_null[0], str):
            return non_null[0]
        for want, label in (("object", "object"), ("array", "array"), ("number", "number"),
                            ("integer", "number"), ("boolean", "boolean"), ("string", "string")):
            if want in non_null:
                return label
    return None


def _leaf_filled(value: Any) -> bool:
    return value is not None and value != "" and value != []


def score(schema_node: Any, value: Any) -> float:
    if not isinstance(schema_node, dict):
        return 1.0 if _leaf_filled(value) else 0.0
    props = schema_node.get("properties")
    kind = _type(schema_node)
    if kind == "object" and props:
        if not isinstance(value, dict):
            return 0.0
        return sum(score(sub, value.get(k)) for k, sub in props.items()) / len(props)
    if kind == "array":
        items = schema_node.get("items")
        item_schema = items if isinstance(items, dict) else (items[0] if isinstance(items, list) and items else None)
        if not isinstance(value, list) or not value:
            return 0.0
        if item_schema is None:
            return 1.0 if all(_leaf_filled(v) for v in value) else 0.0
        return sum(score(item_schema, v) for v in value) / len(value)
    return 1.0 if _leaf_filled(value) else 0.0


def coverage(records: list[dict], schema: dict) -> dict[str, float]:
    """{top-level field: mean score in [0, 1] over records}; {} when there is nothing to score."""
    props = (schema or {}).get("properties") or {}
    if not props or not records:
        return {}
    return {f: sum(score(sub, (r or {}).get(f)) for r in records) / len(records) for f, sub in props.items()}
