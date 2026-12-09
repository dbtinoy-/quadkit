"""Render the additive recursive output-contract generator surface."""

from __future__ import annotations

from itertools import count
import re
from typing import Any


def _descriptor(node: dict[str, Any]) -> str:
    """Render a closed runtime descriptor for one output member."""
    kind = node["kind"]
    if kind == "object":
        return f"('object', {node['class_name']})"
    if kind == "array":
        return (
            f"('array', {_descriptor(node['items'])}, {not node['items']['required']})"
        )
    return f"('scalar', {kind!r})"


def _project_expression(node: dict[str, Any], code: str) -> str:
    """Validate and canonicalize one expression result at its declared type."""
    return f"_output_scalar({node['kind']!r}, {code}, nullable={not node['required']})"


def _flags(root: dict[str, Any]) -> dict[str, bool]:
    found: set[str] = set()

    def visit(node: dict[str, Any]) -> None:
        if node["kind"] in {"uuid", "date", "datetime", "time", "json"}:
            found.add(node["kind"])
        if node["kind"] == "object":
            for child in node["fields"]:
                visit(child)
        elif node["kind"] == "array":
            visit(node["items"])

    visit(root)
    return {
        kind: kind in found for kind in ("uuid", "date", "datetime", "time", "json")
    }


def render_output_contract(
    compiled: dict[str, Any], *, use_case_name: str, typed_outcomes: bool
) -> dict[str, Any]:
    """Return deterministic DTO/serializer source and pre-persistence build code."""
    root = compiled["root"]
    class_lines = [
        f"MAX_OUTPUT_ARRAY_ITEMS = {compiled['max_array_items']}",
        f"MAX_OUTPUT_PROJECTION_BYTES = {compiled['max_output_bytes']}",
        "from contextvars import ContextVar as _ContextVar",
        '_OUTPUT_BUDGET: _ContextVar[list[int] | None] = _ContextVar("_OUTPUT_BUDGET", default=None)',
        "",
        "",
        "def _output_charge(size: int) -> None:",
        "    budget = _OUTPUT_BUDGET.get()",
        "    if budget is not None:",
        "        budget[0] += size",
        "        if budget[0] > MAX_OUTPUT_PROJECTION_BYTES:",
        '            raise ValueError("output projection exceeds the serialized size limit")',
        "",
        "",
        "def _output_path(value: Any, path: tuple[str, ...], *, nullable: bool = False) -> Any:",
        '    """Read only explicit JSON object keys; no attribute/index expressions."""',
        "    if value is None and nullable:",
        "        return None",
        "    for key in path:",
        "        if type(value) is not dict or key not in value:",
        '            raise ValueError("missing output JSON path")',
        "        value = value[key]",
        "    return value",
        "",
        "",
        "def _output_concat(values: tuple[Any, ...]) -> str | None:",
        '    """Concatenate exact strings; null propagates instead of coercing."""',
        "    if any(value is None for value in values):",
        "        return None",
        "    if any(type(value) is not str for value in values):",
        '        raise ValueError("invalid concat output")',
        '    result = "".join(values)',
        '    result.encode("utf-8")',
        "    return result",
        "",
        "",
        "def _output_add(values: tuple[Any, ...]) -> int | float | None:",
        '    """Add exact finite JSON numbers; bool is not a number here."""',
        "    if any(value is None for value in values):",
        "        return None",
        "    if any(type(value) not in (int, float) for value in values):",
        '        raise ValueError("invalid numeric output")',
        "    result = sum(values)",
        "    if type(result) is float and not math.isfinite(result):",
        '        raise ValueError("non-finite numeric output")',
        "    return result",
        "",
        "",
        "def _output_coalesce(values: tuple[object, ...]) -> object:",
        '    """Return the first non-null declared value."""',
        "    for value in values:",
        "        if value is not None:",
        "            return value",
        "    return None",
        "",
        "",
        "def _output_scalar(kind: str, value: Any, *, nullable: bool = False, charge: bool = True) -> Any:",
        '    """Validate one declared leaf without arbitrary coercion."""',
        "    if value is None and nullable:",
        "        return None",
        '    if kind == "uuid": value = _project_uuid(value)',
        '    elif kind == "date": value = _project_date(value)',
        '    elif kind == "datetime": value = _project_datetime(value)',
        '    elif kind == "time": value = _project_time(value)',
        '    elif kind == "json": value = _project_json(value)',
        "    else:",
        '        expected = {"str": str, "int": int, "float": float, "bool": bool}.get(kind)',
        '        if expected is None or type(value) is not expected: raise ValueError("invalid output value")',
        '        if kind == "float" and not math.isfinite(value):',
        '            raise ValueError("non-finite float output")',
        '        if kind == "str": value.encode("utf-8")',
        "    if charge:",
        '        _output_charge(len(_json.dumps(value, allow_nan=False, ensure_ascii=False).encode("utf-8")))',
        "    return value",
        "",
        "",
        "def _output_validate_value(value: object, descriptor: tuple[Any, ...], *, nullable: bool = False) -> Any:",
        '    """Validate generated DTO members, including bounded array items."""',
        "    if value is None and nullable:",
        "        return None",
        "    kind = descriptor[0]",
        '    if kind == "scalar": return _output_scalar(descriptor[1], value, charge=False)',
        '    if kind == "object":',
        '        if type(value) is not descriptor[1]: raise ValueError("invalid nested output DTO")',
        "        return value",
        '    if kind == "array":',
        '        if type(value) is not list or len(value) > MAX_OUTPUT_ARRAY_ITEMS: raise ValueError("invalid output array")',
        "        item_descriptor, item_nullable = descriptor[1], descriptor[2]",
        "        return [_output_validate_value(item, item_descriptor, nullable=item_nullable) for item in value]",
        '    raise ValueError("unknown output descriptor")',
        "",
        "",
        "def _output_map_array(value: object, mapper: Any, *, nullable: bool = False) -> Any:",
        '    """Map a detached bounded JSON list through its authored item DTO."""',
        "    if value is None and nullable:",
        "        return None",
        "    if type(value) is not list or len(value) > MAX_OUTPUT_ARRAY_ITEMS:",
        '        raise ValueError("invalid output array")',
        "    _output_charge(2 + max(0, len(value) - 1) * 2)",
        "    mapped = []",
        "    for item in value:",
        "        projected = mapper(item)",
        "        if projected is None:",
        "            _output_charge(4)",
        "        mapped.append(projected)",
        "    return mapped",
        "",
        "",
    ]

    def item_annotation(node: dict[str, Any]) -> str:
        annotation: str = node["annotation"]
        if not node["required"]:
            annotation += " | None"
        return annotation

    def class_body(type_def: dict[str, Any]) -> list[str]:
        name = type_def["class_name"]
        lines = ["@dataclass(frozen=True, kw_only=True)", f"class {name}:"]
        fields = type_def["fields"]
        for field in fields:
            annotation = field["annotation"]
            if field["kind"] == "array":
                annotation = f"list[{item_annotation(field['items'])}]"
                if not field["required"]:
                    annotation += " | None"
            elif not field["required"]:
                annotation += " | None"
            lines.append(f"    {field['name']}: {annotation}")
        lines.extend(
            ["", "    def __post_init__(self) -> None:", "        _output_charge(2)"]
        )
        for index, field in enumerate(fields):
            key_cost = 2 + (2 if index else 0)
            lines.append(
                f"        _output_charge(len(_json.dumps({field['name']!r}, ensure_ascii=False).encode('utf-8')) + {key_cost})"
            )
            if not field["required"]:
                lines.append(
                    f"        if self.{field['name']} is None: _output_charge(4)"
                )
            lines.append(
                "        object.__setattr__(self, "
                + repr(field["name"])
                + ", _output_validate_value(self."
                + field["name"]
                + ", "
                + _descriptor(field)
                + f", nullable={not field['required']}))"
            )
        lines.append("")
        return lines

    for type_def in compiled["type_definitions"]:
        class_lines.extend(class_body(type_def))
        class_lines.append("")

    root_name = compiled["root_name"]
    if compiled["root_kind"] == "array":
        class_lines.append(f"{root_name} = list[{item_annotation(root['items'])}]")
        class_lines.append("")

    render_counter = count()

    def render_node(
        node: dict[str, Any],
        *,
        item_var: str | None = None,
        as_array_item: bool = False,
    ) -> str:
        kind = node["kind"]
        if kind == "object":
            args = ", ".join(
                f"{field['name']}={render_node(field, item_var=item_var)}"
                for field in node["fields"]
            )
            result = f"{node['class_name']}({args})"
            if as_array_item and not node["required"]:
                assert item_var is not None
                return f"(None if {item_var} is None else {result})"
            return result
        if kind == "array":
            expression = node["expression"]["code"]
            if item_var is not None:
                expression = re.sub(r"\b_output_item\b", item_var, expression)
            next_var = f"_output_item_{next(render_counter)}"
            mapped = render_node(node["items"], item_var=next_var, as_array_item=True)
            result = (
                f"_output_map_array({expression}, lambda {next_var}: {mapped}, "
                f"nullable={not node['required']})"
            )
            if as_array_item and not node["required"]:
                assert item_var is not None
                return f"(None if {item_var} is None else {result})"
            return result
        expression = node["expression"]["code"]
        if item_var is not None:
            expression = re.sub(r"\b_output_item\b", item_var, expression)
        return _project_expression(node, expression)

    wire_counter = count()

    def serializer_for(
        node: dict[str, Any], variable: str, *, nullable: bool = False
    ) -> str:
        kind = node["kind"]
        if kind == "object":
            result = f"_serialize_{node['class_name']}({variable})"
        elif kind == "array":
            item_var = f"_wire_item_{next(wire_counter)}"
            item = serializer_for(
                node["items"], item_var, nullable=not node["items"]["required"]
            )
            result = f"_output_map_array({variable}, lambda {item_var}: {item})"
        else:
            result = f"_output_scalar({node['kind']!r}, {variable})"
        return f"(None if {variable} is None else {result})" if nullable else result

    for type_def in compiled["type_definitions"]:
        name = type_def["class_name"]
        field_names = tuple(field["name"] for field in type_def["fields"])
        lines = [
            f"def _serialize_{name}(value: object) -> dict[str, Any]:",
            f'    if type(value) is not {name}: raise ValueError("invalid output DTO")',
            f"    checked = {name}(**{{field: getattr(value, field) for field in {field_names!r}}})",
            "    return {",
        ]
        for field in type_def["fields"]:
            serialized = serializer_for(
                field,
                f"checked.{field['name']}",
                nullable=not field["required"],
            )
            lines.append(f"        {field['name']!r}: {serialized},")
        lines.extend(["    }", "", ""])
        class_lines.extend(lines)

    serializer_name = "_serialize_declared_output"
    root_serializer = serializer_for(root, "value")
    class_lines.extend(
        [
            f"def {serializer_name}(value: object) -> Any:",
            '    """Return the exact declared response tree after boundary revalidation."""',
            "    token = _OUTPUT_BUDGET.set([0])",
            "    try:",
            f"        projected = {root_serializer}",
            '        encoded = _json.dumps(projected, allow_nan=False, ensure_ascii=False).encode("utf-8")',
            "        if len(encoded) > MAX_OUTPUT_PROJECTION_BYTES:",
            '            raise ValueError("output projection exceeds the serialized size limit")',
            "        return projected",
            "    finally:",
            "        _OUTPUT_BUDGET.reset(token)",
            "",
        ]
    )

    build_expression = render_node(root)
    code_argument = ', code="invalid_output"' if typed_outcomes else ""
    invalid_output = (
        f"{use_case_name}Result(success=False, aggregate_id=aggregate_id, "
        f'message="invalid output projection"{code_argument})'
    )
    build_source = "\n".join(
        [
            "        _output_budget_token = _OUTPUT_BUDGET.set([0])",
            "        try:",
            f"            output = {build_expression}",
            "        except (ValueError, TypeError, OverflowError, UnicodeError, RecursionError):",
            f"            return {invalid_output}",
            "        finally:",
            "            _OUTPUT_BUDGET.reset(_output_budget_token)",
            "        try:",
            f"            _output_wire = {serializer_name}(output)",
            '            _json.dumps(_output_wire, allow_nan=False, ensure_ascii=False).encode("utf-8")',
            "        except (ValueError, TypeError, OverflowError, UnicodeError, RecursionError):",
            f"            return {invalid_output}",
        ]
    )
    return {
        "source": "\n".join(class_lines),
        "build_source": build_source,
        "serializer_name": serializer_name,
        "root_annotation": compiled["root_annotation"],
        "input_dependencies": compiled["input_dependencies"],
        "type_flags": _flags(root),
    }
