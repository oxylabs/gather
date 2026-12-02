"""Schema preparation and rules (port of json_parser/schema_helpers.py, schema_validate.py,
url-schema-panel.tsx normalizeSchema and field_suggest.strip_required)."""
from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any

import jsonschema

_SCHEMA_KEYWORDS = {"properties", "type", "$ref", "$schema", "oneOf", "anyOf", "allOf", "items",
                    "additionalProperties", "definitions", "$defs"}
_UNSUPPORTED = ("not", "patternProperties", "prefixItems", "oneOf", "anyOf", "allOf", "const", "pattern")
# a top-level property becomes `def parse_<name>`; mcp_lab.validate(kind=field) uses the same pattern
FIELD_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


def _has(type_: Any, name: str) -> bool:
    return type_ == name or (isinstance(type_, list) and name in type_)


def is_empty(value: Any) -> bool:
    """No data: None, "", or a list/dict holding only such values (what fill_missing makes of an absent field)."""
    if isinstance(value, dict):
        return all(is_empty(v) for v in value.values())
    if isinstance(value, list):
        return all(is_empty(v) for v in value)
    return value is None or value == ""


def _looks_like_schema(value: Any) -> bool:
    return isinstance(value, dict) and any(k in _SCHEMA_KEYWORDS for k in value)


def normalize_envelope(obj: Any) -> Any:
    """Unwrap `{"openapi_schema"|"json_schema"|"schema"|<any single key>: <schema>}`."""
    if not isinstance(obj, dict) or _looks_like_schema(obj):
        return obj
    if len(obj) == 1:
        (value,) = obj.values()
        if _looks_like_schema(value):
            return value
    return obj


def load_schema_at(dataset_dir: Path) -> dict:
    return normalize_envelope(json.loads((Path(dataset_dir) / "schema.json").read_text(encoding="utf-8")))


def load_dataset_schema(source_dir: Path) -> dict:
    """The dataset schema for a source dir laid out as datasets/<ds>/sources/<src>."""
    return load_schema_at(Path(source_dir).parents[1])


def strip_required(schema: dict) -> tuple[dict, list[str]]:
    """Copy of `schema` with every `required` removed, plus the dotted paths that were required.

    `required` arrays make extractors and coders invent phantom fields; requiredness is kept
    aside (x-required) instead of in the build schema.
    """
    out = copy.deepcopy(schema)
    x_required: list[str] = []

    def walk(node: Any, prefix: str) -> None:
        if not isinstance(node, dict):
            return
        for name in node.pop("required", None) or []:
            x_required.append(f"{prefix}{name}")
        if isinstance(node.get("properties"), dict):
            for k, v in node["properties"].items():
                walk(v, f"{prefix}{k}.")
        if isinstance(node.get("items"), dict):
            walk(node["items"], f"{prefix[:-1]}[]." if prefix else "[].")

    walk(out, "")
    return out, x_required


def _additional_properties_false(schema: Any) -> None:
    type_ = schema.get("type")
    if type_ is None or type_ in ("string", "number", "integer", "boolean", "null"):
        return
    if _has(type_, "object") and schema.get("properties"):
        schema.setdefault("additionalProperties", False)
    for key in ("properties", "definitions", "$defs"):
        for sub in schema.get(key, {}).values():
            _additional_properties_false(sub)
    if _has(type_, "array") and "items" in schema:
        _additional_properties_false(schema["items"])


def _nullable(schema: dict) -> None:
    type_ = schema.get("type")
    if type_ is None:
        return
    # arrays stay arrays: an absent list is [] not null
    if not isinstance(type_, list) and type_ not in ("null", "array"):
        schema["type"] = [type_, "null"]
    if isinstance(type_, list) and "null" not in type_:
        schema["type"].append("null")
    if "enum" in schema and None not in schema["enum"]:
        schema["enum"].append(None)
    for key in ("properties", "definitions", "$defs"):
        for sub in schema.get(key, {}).values():
            _nullable(sub)
    if _has(type_, "array") and "items" in schema:
        _nullable(schema["items"])


def nullable_strict(schema: dict) -> dict:
    """Copy of `schema` with every field nullable and `additionalProperties: false` on objects."""
    out = copy.deepcopy(schema)
    _additional_properties_false(out)
    _nullable(out)
    return out


def prepare(schema: dict) -> dict:
    """The schema extractors and expected files are validated against."""
    return nullable_strict(strip_required(normalize_envelope(schema))[0])


def _rule_errors(schema: Any, name: str | None, errors: list[str]) -> None:
    if not isinstance(schema, dict):
        errors.append(f"Schema node '{name}' must be an object")
        return
    name = name or schema.get("title") or "schema"
    for keyword in _UNSUPPORTED:
        if keyword in schema:
            errors.append(f"'{keyword}' is not supported in '{name}'")
    for key in ("definitions", "$defs"):
        for def_name, def_schema in (schema.get(key) or {}).items():
            _rule_errors(def_schema, def_name, errors)
    type_ = schema.get("type")
    if type_ is None and any(k in schema for k in ("properties", "items", "description", "format")):
        errors.append(f"Schema node '{name}' has content but is missing a 'type'")
    if _has(type_, "object"):
        if not schema.get("properties"):
            errors.append(f"Object '{name}' must have non-empty 'properties'")
        for prop_name, prop_schema in (schema.get("properties") or {}).items():
            _rule_errors(prop_schema, prop_name, errors)
    elif _has(type_, "array"):
        items = schema.get("items")
        if not items:
            errors.append(f"Array '{name}' must have an 'items' schema -- e.g. {{\"type\": \"string\"}} or an object schema")
        elif isinstance(items, list):
            errors.append(f"Array 'items' in '{name}' must be a single schema object, not a list")
        elif not isinstance(items, dict):
            errors.append(f"Array 'items' in '{name}' must be a schema object")
        elif not items.get("type"):
            errors.append(f"Array 'items' in '{name}' must have a 'type'")
        else:
            _rule_errors(items, f"{name}[]", errors)


def validate_schema_rules(schema: Any) -> list[str]:
    """Draft 2020-12 meta-schema errors plus the house rules; empty list means valid."""
    meta = jsonschema.Draft202012Validator(jsonschema.Draft202012Validator.META_SCHEMA)
    errors = [f"{'.'.join(map(str, e.absolute_path)) or 'root'}: {e.message}" for e in meta.iter_errors(schema)]
    if errors:
        return errors
    _rule_errors(schema, None, errors)
    if isinstance(schema, dict) and isinstance(schema.get("properties"), dict):
        errors += [f"Field name '{name}' must be letters, digits and '_' (at most 64, not starting with a digit): "
                   f"it becomes parse_{name}(); use snake_case"
                   for name in schema["properties"] if not FIELD_NAME.match(name)]
    return errors


def data_errors(data: Any, schema: dict) -> list[dict]:
    """LLM-friendly instance errors: [{field, message}]."""
    return [{"field": ".".join(str(p) for p in e.path) if e.path else "root", "message": e.message}
            for e in jsonschema.Draft7Validator(schema).iter_errors(data)]


def fill_missing(schema: dict, instance: Any) -> None:
    """Add absent properties in place: [] for arrays, {} (recursively filled) for objects, else None."""
    type_ = schema.get("type")
    if _has(type_, "object"):
        if not isinstance(instance, dict):
            raise TypeError(f"Schema expects a JSON object at root but got {type(instance).__name__}. "
                            "Return a single JSON object, not an array.")
        for prop, prop_schema in schema.get("properties", {}).items():
            ptype = prop_schema.get("type")
            if instance.get(prop) is None:
                if _has(ptype, "array"):
                    instance[prop] = []
                elif _has(ptype, "object"):
                    instance[prop] = {}
                elif prop not in instance:
                    instance[prop] = None
            if isinstance(instance[prop], (dict, list)):
                fill_missing(prop_schema, instance[prop])
    elif _has(type_, "array") and isinstance(instance, list):
        items = schema.get("items") or {}
        if _has(items.get("type"), "object") or _has(items.get("type"), "array"):
            for item in instance:
                if isinstance(item, dict):
                    fill_missing(items, item)
