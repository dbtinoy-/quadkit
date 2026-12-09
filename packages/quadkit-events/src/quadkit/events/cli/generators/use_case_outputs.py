"""Compile declared output projections without executable expressions.

The original flat ``output_fields`` contract remains supported. The additive
``output_contract`` form describes nested typed objects, bounded JSON-array
mappings and a small declarative expression language. It is deliberately not
Python, a template language, or a general related-entity query facility.
"""

from __future__ import annotations

import keyword
import math
import re
from typing import Any

from quadkit.codegen import FieldSpec, annotation_for
from quadkit.contracts.cli.generators import pascal_case

OUTPUT_TYPES = frozenset(
    {"str", "int", "float", "bool", "uuid", "date", "datetime", "time", "json"}
)
OUTPUT_VALUE_TYPES = OUTPUT_TYPES | {"object", "array"}
MAX_OUTPUT_DEPTH = 12
MAX_OUTPUT_NODES = 256
MAX_OUTPUT_ARRAY_ITEMS = 1000
MAX_OUTPUT_PROJECTION_BYTES = 10 * 1024 * 1024
MAX_OUTPUT_LITERAL_CHARS = 4096


def compile_output_fields(raw: object, fields: list[FieldSpec]) -> list[dict[str, Any]]:
    """Validate legacy flat output specifications, including dry runs.

    Aggregate shape is the caller's responsibility. Generated handlers validate
    projected values before persistence; nullable fields are always present.
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise TypeError("output_fields must be a list")
    inputs = {field.name: field for field in fields}
    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    for field in raw:
        if not isinstance(field, dict) or set(field) - {
            "name",
            "type",
            "source",
            "required",
        }:
            raise ValueError(
                "output fields require name, type, source and optional required"
            )
        name, kind, source = (field.get(key) for key in ("name", "type", "source"))
        required = field.get("required", True)
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[a-z][a-z0-9_]*", name)
            or keyword.iskeyword(name)
            or name.startswith("model_")
            or name == "self"
            or name in seen
        ):
            raise ValueError(
                "output names must be unique, nonreserved ASCII snake_case"
            )
        if (
            not isinstance(kind, str)
            or kind not in OUTPUT_TYPES
            or type(required) is not bool
        ):
            raise ValueError(
                "output type must be str/int/float/bool/uuid/date/datetime/time/json and required must be boolean"
            )
        if not isinstance(source, str) or not re.fullmatch(
            r"(input|aggregate)\.[a-z][a-z0-9_]*", source
        ):
            raise ValueError("output source must be input.<name> or aggregate.<field>")
        lane, attribute = source.split(".")
        if keyword.iskeyword(attribute):
            raise ValueError("output source requires a valid field identifier")
        if lane == "input":
            input_field = inputs.get(attribute)
            if (
                input_field is None
                or annotation_for(input_field.type) != annotation_for(kind)
                or (required and not input_field.required)
            ):
                raise ValueError(
                    "output input source must match its declared type and nullability"
                )
        seen.add(name)
        result.append(
            {
                "name": name,
                "type": "str"
                if kind in {"uuid", "date", "datetime", "time"}
                else annotation_for(kind),
                "runtime_type": "dict"
                if kind == "json"
                else "str"
                if kind in {"uuid", "date", "datetime", "time"}
                else kind,
                "json": kind == "json",
                "uuid": kind == "uuid",
                "date": kind == "date",
                "datetime": kind == "datetime",
                "time": kind == "time",
                "input": attribute if lane == "input" else None,
                "required": required,
                "expression": f"command.{attribute}"
                if lane == "input"
                else f"aggregate.get({attribute!r})",
            }
        )
        if kind in {"uuid", "date", "datetime", "time", "json"}:
            projector = f"_project_{kind}" if required else f"_project_nullable_{kind}"
            result[-1]["expression"] = f"{projector}({result[-1]['expression']})"
    return result


def _identifier(value: object, label: str) -> str:
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[a-z][a-z0-9_]*", value)
        or keyword.iskeyword(value)
        or value.startswith("model_")
        or value == "self"
    ):
        raise ValueError(f"{label} must be a nonreserved ASCII snake_case identifier")
    return value


def _source_info(
    source: object,
    inputs: dict[str, FieldSpec],
    aggregates: dict[str, FieldSpec] | None,
    *,
    in_array: bool,
) -> dict[str, Any]:
    if not isinstance(source, str):
        raise ValueError(  # noqa: TRY004
            "output source must be a string"
        )
    if source == "item" or source.startswith("item."):
        if not in_array:
            raise ValueError(
                "item output sources are only available inside an array mapping"
            )
        parts = source.split(".")
        if any(not re.fullmatch(r"[a-z][a-z0-9_]*", part) for part in parts[1:]):
            raise ValueError("item source must use item.<field>[.<field>...]")
        return {
            "type": None,
            "nullable": False,
            "input_dependencies": set(),
            "aggregate_dependencies": set(),
            "code": "_output_item"
            if len(parts) == 1
            else f"_output_path(_output_item, {tuple(parts[1:])!r})",
        }
    match = re.fullmatch(r"(input|aggregate)\.([a-z][a-z0-9_]*)", source)
    if match is None:
        raise ValueError(
            "output source must be input.<name>, aggregate.<field>, or an array-scoped item path"
        )
    lane, name = match.groups()
    if keyword.iskeyword(name):
        raise ValueError("output source requires a valid field identifier")
    if lane == "input":
        field = inputs.get(name)
        if field is None:
            raise ValueError(f"output source input.{name} is not declared")
        return {
            "type": annotation_for(field.type),
            "nullable": not field.required,
            "input_dependencies": {name},
            "aggregate_dependencies": set(),
            "code": (
                f"_output_{kind}_{name}"
                if (
                    kind := {
                        "UUID": "uuid",
                        "date": "date",
                        "datetime": "datetime",
                        "time": "time",
                        "dict[str, Any]": "json",
                    }.get(annotation_for(field.type))
                )
                else f"command.{name}"
            ),
        }
    if aggregates is None:
        field = None
    else:
        field = aggregates.get(name)
        if field is None:
            raise ValueError(f"output source aggregate.{name} is not declared")
        if field.write_only:
            raise ValueError(f"output source aggregate.{name} is write-only")
    return {
        "type": annotation_for(field.type) if field is not None else None,
        "nullable": not field.required if field is not None else False,
        "input_dependencies": set(),
        "aggregate_dependencies": {name},
        "code": f"aggregate.get({name!r})",
    }


def _combine_dependencies(*parts: dict[str, Any]) -> tuple[set[str], set[str]]:
    inputs: set[str] = set()
    aggregates: set[str] = set()
    for part in parts:
        inputs.update(part["input_dependencies"])
        aggregates.update(part["aggregate_dependencies"])
    return inputs, aggregates


def _compile_expression(
    raw: object,
    inputs: dict[str, FieldSpec],
    aggregates: dict[str, FieldSpec] | None,
    *,
    in_array: bool,
    expected_type: str | None = None,
    budget: list[int],
    depth: int,
) -> dict[str, Any]:
    budget[0] += 1
    if budget[0] > MAX_OUTPUT_NODES or depth > MAX_OUTPUT_DEPTH:
        raise ValueError("output expression exceeds the supported size/depth")
    if not isinstance(raw, dict) or not isinstance(raw.get("op"), str):
        raise ValueError(  # noqa: TRY004
            "output expression must be a closed operation object"
        )
    op = raw["op"]
    if op == "source":
        if set(raw) != {"op", "source"}:
            raise ValueError("source expression requires only op and source")
        compiled = _source_info(
            raw.get("source"), inputs, aggregates, in_array=in_array
        )
        if expected_type is not None and compiled["type"] is not None:
            expected_annotation = annotation_for(expected_type)
            if compiled["type"] != expected_annotation:
                raise ValueError(
                    "output expression source type does not match its declared type"
                )
        return compiled
    if op == "path":
        if set(raw) != {"op", "source", "path"}:
            raise ValueError("path expression requires op, source and path")
        base = _source_info(raw.get("source"), inputs, aggregates, in_array=in_array)
        if base["type"] not in {None, "dict[str, Any]"}:
            raise ValueError(
                "path expression source must be a declared JSON object or array item"
            )
        path = raw.get("path")
        if (
            not isinstance(path, list)
            or not path
            or len(path) > MAX_OUTPUT_DEPTH
            or any(
                not isinstance(part, str)
                or not part
                or len(part) > 128
                or not part.isprintable()
                for part in path
            )
        ):
            raise ValueError(
                "path expression requires a bounded list of printable JSON keys"
            )
        return {
            "type": None,
            "nullable": base["nullable"],
            "input_dependencies": set(base["input_dependencies"]),
            "aggregate_dependencies": set(base["aggregate_dependencies"]),
            "code": (
                f"_output_path({base['code']}, {tuple(path)!r}, "
                f"nullable={base['nullable']})"
            ),
        }
    if op == "literal":
        if set(raw) != {"op", "value"}:
            raise ValueError("literal expression requires only op and value")
        value = raw["value"]
        if value is None:
            kind = None
        elif type(value) is str:
            try:
                value.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise ValueError("output literal must be valid UTF-8") from exc
            if len(value) > MAX_OUTPUT_LITERAL_CHARS:
                raise ValueError("output string literal exceeds the supported size")
            kind = "str"
        elif type(value) is bool:
            kind = "bool"
        elif type(value) is int:
            if value.bit_length() > 4096:
                raise ValueError("output integer literal exceeds the supported size")
            kind = "int"
        elif type(value) is float and math.isfinite(value):
            kind = "float"
        else:
            raise ValueError(
                "output literals must be string, integer, finite number, boolean or null"
            )
        if (
            expected_type is not None
            and kind is not None
            and annotation_for(expected_type) != kind
        ):
            raise ValueError("output literal type does not match its declared type")
        return {
            "type": kind,
            "nullable": value is None,
            "input_dependencies": set(),
            "aggregate_dependencies": set(),
            "code": repr(value),
        }
    if op not in {"concat", "add", "coalesce"} or set(raw) != {"op", "args"}:
        raise ValueError(f"unsupported output expression operation {op!r}")
    args = raw.get("args")
    if not isinstance(args, list) or not 2 <= len(args) <= 16:
        raise ValueError(f"{op} expression requires between 2 and 16 arguments")
    compiled_args = [
        _compile_expression(
            item,
            inputs,
            aggregates,
            in_array=in_array,
            budget=budget,
            depth=depth + 1,
        )
        for item in args
    ]
    types = {item["type"] for item in compiled_args if item["type"] is not None}
    if op == "concat":
        if types - {"str"}:
            raise ValueError(
                "concat expressions accept only string sources and literals"
            )
        result_type: str | None = "str"
        code = f"_output_concat(({', '.join(item['code'] for item in compiled_args)},))"
    elif op == "add":
        if types - {"int", "float"}:
            raise ValueError("add expressions accept only numeric sources and literals")
        result_type = (
            "float" if "float" in types else "int" if types == {"int"} else None
        )
        code = f"_output_add(({', '.join(item['code'] for item in compiled_args)},))"
    else:
        if len(types) > 1:
            raise ValueError(
                "coalesce expressions require values with matching declared types"
            )
        result_type = next(iter(types), None)
        code = (
            f"_output_coalesce(({', '.join(item['code'] for item in compiled_args)},))"
        )
    if expected_type is not None:
        expected_annotation = annotation_for(expected_type)
        if op == "concat" and expected_annotation != "str":
            raise ValueError("concat output must declare type str")
        if op == "add" and expected_annotation not in {"int", "float"}:
            raise ValueError("add output must declare a numeric type")
        if result_type is not None and expected_annotation != result_type:
            raise ValueError(
                "computed output expression type does not match its declaration"
            )
    input_deps, aggregate_deps = _combine_dependencies(*compiled_args)
    return {
        "type": result_type,
        "nullable": all(item["nullable"] for item in compiled_args)
        if op == "coalesce"
        else any(item["nullable"] for item in compiled_args),
        "input_dependencies": input_deps,
        "aggregate_dependencies": aggregate_deps,
        "code": code,
    }


def compile_output_contract(
    raw: object,
    input_fields: list[FieldSpec],
    aggregate_fields: list[FieldSpec] | None = None,
    *,
    use_case_name: str = "UseCase",
) -> dict[str, Any]:
    """Compile a typed output tree into deterministic Python/schema metadata.

    Supported expressions are ``source``, ``path``, ``literal``, ``concat``,
    numeric ``add`` and ``coalesce``. Objects and arrays are structural nodes;
    arrays map at most ``MAX_OUTPUT_ARRAY_ITEMS`` values from a declared JSON
    path. No arbitrary Python, SQL, related repository reads or user imports
    are accepted.
    """
    if not isinstance(raw, dict) or set(raw) - {
        "type",
        "required",
        "source",
        "expression",
        "fields",
        "items",
        "name",
    }:
        raise ValueError("output_contract must be a closed output object or array")
    inputs = {field.name: field for field in input_fields}
    aggregates = (
        {field.name: field for field in aggregate_fields}
        if aggregate_fields is not None
        else None
    )
    budget = [0]
    root_name = pascal_case(use_case_name) + "Output"
    declared_classes: set[str] = set()
    input_dependencies: set[str] = set()
    aggregate_dependencies: set[str] = set()
    type_definitions: list[dict[str, Any]] = []

    def compile_node(
        node: object,
        *,
        field_name: str | None,
        class_name: str | None,
        in_array: bool,
        depth: int,
        is_root: bool = False,
    ) -> dict[str, Any]:
        budget[0] += 1
        if budget[0] > MAX_OUTPUT_NODES or depth > MAX_OUTPUT_DEPTH:
            raise ValueError("output contract exceeds the supported size/depth")
        if not isinstance(node, dict):
            raise ValueError(  # noqa: TRY004
                "output contract nodes must be objects"
            )
        allowed = {"type", "required", "source", "expression", "fields", "items"}
        if not is_root:
            allowed.add("name")
        if set(node) - allowed:
            raise ValueError("output contract node contains unsupported properties")
        kind = node.get("type")
        required = node.get("required", True)
        if (
            not isinstance(kind, str)
            or kind not in OUTPUT_VALUE_TYPES
            or type(required) is not bool
        ):
            raise ValueError(
                "output contract node requires a supported type and boolean required"
            )
        if is_root and (
            kind not in {"object", "array"} or "name" in node or required is not True
        ):
            raise ValueError(
                "output contract root must be a non-null unnamed object or array"
            )
        if not is_root:
            raw_name = node.get("name", field_name)
            if field_name is None:
                if raw_name is not None:
                    raise ValueError("array item contracts cannot have member names")
            else:
                if raw_name != field_name:
                    raise ValueError("output contract member name is inconsistent")
                field_name = _identifier(raw_name, "output member name")
        if kind == "object":
            if not required and not (in_array and field_name is None):
                raise ValueError(
                    "nullable output objects are supported only as array items"
                )
            if any(key in node for key in ("source", "expression", "items")):
                raise ValueError(
                    "typed output objects are composed from declared fields"
                )
            raw_fields = node.get("fields")
            if not isinstance(raw_fields, list) or not raw_fields:
                raise ValueError("typed output objects require at least one field")
            seen: set[str] = set()
            compiled_fields: list[dict[str, Any]] = []
            for entry in raw_fields:
                if not isinstance(entry, dict):
                    raise ValueError(  # noqa: TRY004
                        "typed output object fields must be objects"
                    )
                name = _identifier(entry.get("name"), "output member name")
                if name in seen:
                    raise ValueError(
                        "output member names must be unique within an object"
                    )
                seen.add(name)
                child_class = (
                    f"{class_name}{pascal_case(name)}"
                    if class_name is not None
                    else None
                )
                compiled_fields.append(
                    compile_node(
                        entry,
                        field_name=name,
                        class_name=child_class,
                        in_array=in_array,
                        depth=depth + 1,
                    )
                )
            if class_name is None or class_name in declared_classes:
                raise ValueError("output DTO class names must be unique")
            declared_classes.add(class_name)
            annotation = class_name
            result = {
                "kind": kind,
                "name": field_name,
                "class_name": class_name,
                "annotation": annotation,
                "required": required,
                "fields": compiled_fields,
                "items": None,
                "expression": None,
            }
            type_definitions.append(result)
            return result
        if kind == "array":
            if "fields" in node:
                raise ValueError("output arrays use one typed items node")
            raw_items = node.get("items")
            if not isinstance(raw_items, dict):
                raise ValueError("output arrays require an items contract")
            item_class = (
                f"{class_name}Item" if class_name is not None else f"{root_name}Item"
            )
            # Scalar items do not need a DTO class. Object items get a stable
            # name derived from their containing output field/root.
            item_kind = raw_items.get("type")
            compiled_items = compile_node(
                raw_items,
                field_name=None,
                class_name=item_class if item_kind == "object" else None,
                in_array=True,
                depth=depth + 1,
            )
            raw_expression = node.get("expression")
            if raw_expression is None and isinstance(node.get("source"), str):
                raw_expression = {"op": "source", "source": node["source"]}
            if "source" in node and "expression" in node:
                raise ValueError("array output uses expression or source, not both")
            if raw_expression is None:
                raise ValueError("output arrays require a JSON-array source expression")
            expression = _compile_expression(
                raw_expression,
                inputs,
                aggregates,
                in_array=in_array,
                budget=budget,
                depth=depth + 1,
            )
            if expression["type"] is not None and not str(
                expression["type"]
            ).startswith("list["):
                raise ValueError("output array expression must resolve to a JSON array")
            if expression["nullable"] and required:
                raise ValueError("a required output array cannot use a nullable source")
            input_dependencies.update(expression["input_dependencies"])
            aggregate_dependencies.update(expression["aggregate_dependencies"])
            item_annotation = compiled_items["annotation"]
            if not compiled_items["required"]:
                item_annotation += " | None"
            annotation = f"list[{item_annotation}]"
            return {
                "kind": kind,
                "name": field_name,
                "class_name": None,
                "annotation": annotation,
                "required": required,
                "fields": [],
                "items": compiled_items,
                "expression": expression,
            }
        if "fields" in node or "items" in node:
            raise ValueError("scalar output nodes cannot contain fields or items")
        raw_expression = node.get("expression")
        if raw_expression is None and isinstance(node.get("source"), str):
            raw_expression = {"op": "source", "source": node["source"]}
        if "source" in node and "expression" in node:
            raise ValueError("scalar output uses expression or source, not both")
        if raw_expression is None:
            raise ValueError("scalar output nodes require a declared expression")
        expression = _compile_expression(
            raw_expression,
            inputs,
            aggregates,
            in_array=in_array,
            expected_type=kind,
            budget=budget,
            depth=depth + 1,
        )
        if expression["nullable"] and required:
            raise ValueError(
                "a required output cannot use a nullable computed/source value"
            )
        input_dependencies.update(expression["input_dependencies"])
        aggregate_dependencies.update(expression["aggregate_dependencies"])
        annotation = {
            "str": "str",
            "int": "int",
            "float": "float",
            "bool": "bool",
            "uuid": "str",
            "date": "str",
            "datetime": "str",
            "time": "str",
            "json": "dict[str, Any]",
        }[kind]
        return {
            "kind": kind,
            "name": field_name,
            "class_name": None,
            "annotation": annotation,
            "required": required,
            "fields": [],
            "items": None,
            "expression": expression,
        }

    root = compile_node(
        raw,
        field_name=None,
        class_name=root_name if raw.get("type") == "object" else None,
        in_array=False,
        depth=0,
        is_root=True,
    )
    # Add the root object's own expressions, which are compiled while its
    # children are walked. Each child compiler records dependencies globally.
    return {
        "root": root,
        "root_kind": root["kind"],
        "root_name": root_name,
        "root_annotation": root["annotation"],
        "root_expression": root["expression"],
        "type_definitions": type_definitions,
        "input_dependencies": sorted(input_dependencies),
        "aggregate_dependencies": sorted(aggregate_dependencies),
        "max_array_items": MAX_OUTPUT_ARRAY_ITEMS,
        "max_output_bytes": MAX_OUTPUT_PROJECTION_BYTES,
    }


__all__ = [
    "MAX_OUTPUT_ARRAY_ITEMS",
    "MAX_OUTPUT_DEPTH",
    "MAX_OUTPUT_NODES",
    "MAX_OUTPUT_PROJECTION_BYTES",
    "OUTPUT_TYPES",
    "OUTPUT_VALUE_TYPES",
    "compile_output_contract",
    "compile_output_fields",
]
