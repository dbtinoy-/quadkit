"""Narrow conversions of selected Pydantic schemas to OpenAPI 3.0.

This deliberately does not attempt to convert arbitrary JSON Schema to OpenAPI.
"""

from __future__ import annotations

from collections.abc import Callable
import math
from typing import Any

_SCHEMA_MAPS = ("properties", "patternProperties")
_SCHEMA_SINGLES = ("items", "additionalProperties", "not")
_SCHEMA_LISTS = ("allOf", "anyOf", "oneOf")


def _map_schema(
    schema: dict[str, Any], transform: Callable[[dict[str, Any]], dict[str, Any]]
) -> dict[str, Any]:
    """Visit schema positions only, never arbitrary examples, defaults or extensions."""
    result = transform(schema)
    for key in _SCHEMA_MAPS:
        value = result.get(key)
        if isinstance(value, dict):
            result[key] = {
                name: _map_schema(child, transform)
                if isinstance(child, dict)
                else child
                for name, child in value.items()
            }
    for key in _SCHEMA_SINGLES:
        value = result.get(key)
        if isinstance(value, dict):
            result[key] = _map_schema(value, transform)
    for key in _SCHEMA_LISTS:
        value = result.get(key)
        if isinstance(value, list):
            result[key] = [
                _map_schema(child, transform) if isinstance(child, dict) else child
                for child in value
            ]
    return result


def convert_pydantic_null_branches(schema: dict[str, Any]) -> dict[str, Any]:
    """Convert only bare ``type: null`` schema nodes, never examples/defaults.

    OpenAPI 3.0 has no null type; an object marked nullable and restricted by
    enum to null is a null-only schema. Keeping it as a separate anyOf branch
    preserves nullable references and unions without weakening the other branch.
    Explicit/custom schema metadata is outside this helper's scope.
    """

    def convert(node: dict[str, Any]) -> dict[str, Any]:
        if node == {"type": "null"}:
            return {"type": "object", "nullable": True, "enum": [None]}
        return node.copy()

    return _map_schema(schema, convert)


def convert_pydantic_scalar_literal_consts(schema: dict[str, Any]) -> dict[str, Any]:
    """Translate a typed scalar ``const`` to equivalent singleton ``enum``.

    Applies only to matching string, integer, finite number and boolean scalar
    nodes without an existing enum. Leaves null, complex, untyped, inconsistent
    and conflicting/custom shapes unchanged; they may still be invalid OpenAPI
    3.0. Does not alter explicit operation metadata or runtime validation.
    """

    def convert(node: dict[str, Any]) -> dict[str, Any]:
        result = node.copy()
        if "const" not in node or "enum" in node:
            return result
        value = node["const"]
        kind = node.get("type")
        supported = (
            (kind == "string" and type(value) is str)
            or (kind == "integer" and type(value) is int)
            or (kind == "boolean" and type(value) is bool)
            or (
                kind == "number"
                and (
                    type(value) is int
                    or (type(value) is float and math.isfinite(value))
                )
            )
        )
        if supported:
            del result["const"]
            result["enum"] = [value]
        return result

    return _map_schema(schema, convert)
