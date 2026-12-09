"""Recursive output contracts generate closed DTOs and bounded list projections."""

from uuid import uuid4

import pytest
from use_case_output_support import generate

from quadkit.events.cli.generators.use_case import UseCaseGenerator
from quadkit.result import Ok

AGGREGATE_FIELDS = [
    {"name": "count", "type": "int", "required": True},
    {"name": "payload", "type": "json", "required": True},
]


def nested_contract():
    return {
        "type": "object",
        "fields": [
            {
                "name": "summary",
                "type": "object",
                "fields": [
                    {
                        "name": "title",
                        "type": "str",
                        "expression": {
                            "op": "concat",
                            "args": [
                                {"op": "source", "source": "input.title"},
                                {"op": "literal", "value": "!"},
                            ],
                        },
                    },
                    {
                        "name": "next_count",
                        "type": "int",
                        "expression": {
                            "op": "add",
                            "args": [
                                {"op": "source", "source": "aggregate.count"},
                                {"op": "literal", "value": 1},
                            ],
                        },
                    },
                ],
            },
            {
                "name": "entries",
                "type": "array",
                "expression": {
                    "op": "path",
                    "source": "aggregate.payload",
                    "path": ["items"],
                },
                "items": {
                    "type": "object",
                    "fields": [
                        {
                            "name": "code",
                            "type": "int",
                            "expression": {
                                "op": "path",
                                "source": "item",
                                "path": ["code"],
                            },
                        },
                        {
                            "name": "label",
                            "type": "str",
                            "expression": {
                                "op": "concat",
                                "args": [
                                    {
                                        "op": "path",
                                        "source": "item",
                                        "path": ["label"],
                                    },
                                    {"op": "literal", "value": "!"},
                                ],
                            },
                        },
                    ],
                },
            },
        ],
    }


async def test_nested_typed_dtos_arrays_and_expressions_round_trip(
    tmp_path, monkeypatch
):
    module = generate(
        tmp_path,
        monkeypatch,
        [],
        output_contract=nested_contract(),
        output_aggregate_fields=AGGREGATE_FIELDS,
    )

    class Repository:
        async def get(self, key):
            return Ok(
                {
                    "count": 4,
                    "payload": {
                        "items": [
                            {"code": 7, "label": "first"},
                            {"code": 8, "label": "second"},
                        ]
                    },
                }
            )

        async def update(self, key, values):
            return Ok(values)

    result = await module.PublishHandler(Repository()).handle(
        module.PublishCommand(title="news").for_aggregate(uuid4())
    )

    assert result.success, result.message
    assert type(result.output) is module.PublishOutput
    assert type(result.output.summary) is module.PublishOutputSummary
    assert type(result.output.entries[0]) is module.PublishOutputEntriesItem
    assert module._serialize_declared_output(result.output) == {
        "summary": {"title": "news!", "next_count": 5},
        "entries": [
            {"code": 7, "label": "first!"},
            {"code": 8, "label": "second!"},
        ],
    }


async def test_top_level_collection_is_typed_and_bounded_before_write(
    tmp_path, monkeypatch
):
    contract = {
        "type": "array",
        "expression": {
            "op": "path",
            "source": "aggregate.payload",
            "path": ["ids"],
        },
        "items": {"type": "int", "source": "item"},
    }
    module = generate(
        tmp_path,
        monkeypatch,
        [],
        output_contract=contract,
        output_aggregate_fields=AGGREGATE_FIELDS,
    )

    class Repository:
        def __init__(self, ids):
            self.ids = ids
            self.writes = []

        async def get(self, key):
            return Ok({"count": 0, "payload": {"ids": self.ids}})

        async def update(self, key, values):
            self.writes.append(values)
            return Ok(values)

    valid = Repository([3, 5, 8])
    result = await module.PublishHandler(valid).handle(
        module.PublishCommand(title="news").for_aggregate(uuid4())
    )
    assert result.success, result.message
    assert result.output == [3, 5, 8]
    assert module._serialize_declared_output(result.output) == [3, 5, 8]
    assert len(valid.writes) == 1

    invalid = Repository([True])
    rejected = await module.PublishHandler(invalid).handle(
        module.PublishCommand(title="news").for_aggregate(uuid4())
    )
    assert not rejected.success
    assert rejected.code == "invalid_output"
    assert invalid.writes == []

    too_many = Repository(list(range(1001)))
    rejected = await module.PublishHandler(too_many).handle(
        module.PublishCommand(title="news").for_aggregate(uuid4())
    )
    assert not rejected.success
    assert rejected.code == "invalid_output"
    assert too_many.writes == []


async def test_recursive_output_has_a_global_serialized_size_limit_before_write(
    tmp_path, monkeypatch
):
    contract = {
        "type": "array",
        "expression": {
            "op": "path",
            "source": "aggregate.payload",
            "path": ["items"],
        },
        "items": {
            "type": "object",
            "fields": [
                {
                    "name": f"text_{index}",
                    "type": "str",
                    "expression": {"op": "literal", "value": "x" * 4096},
                }
                for index in range(4)
            ],
        },
    }
    module = generate(
        tmp_path,
        monkeypatch,
        [],
        output_contract=contract,
        output_aggregate_fields=AGGREGATE_FIELDS,
    )

    class Repository:
        def __init__(self):
            self.writes = []

        async def get(self, key):
            return Ok({"count": 0, "payload": {"items": [{} for _ in range(1000)]}})

        async def update(self, key, values):
            self.writes.append(values)
            return Ok(values)

    repository = Repository()
    result = await module.PublishHandler(repository).handle(
        module.PublishCommand(title="news").for_aggregate(uuid4())
    )
    assert not result.success
    assert result.code == "invalid_output"
    assert repository.writes == []


async def test_nullable_array_member_keeps_its_key_and_type(tmp_path, monkeypatch):
    contract = {
        "type": "object",
        "fields": [
            {
                "name": "items",
                "type": "array",
                "required": False,
                "expression": {
                    "op": "path",
                    "source": "aggregate.payload",
                    "path": ["items"],
                },
                "items": {"type": "int", "source": "item"},
            }
        ],
    }
    module = generate(
        tmp_path,
        monkeypatch,
        [],
        output_contract=contract,
        output_aggregate_fields=AGGREGATE_FIELDS,
    )

    class Repository:
        async def get(self, key):
            return Ok({"count": 0, "payload": {"items": None}})

        async def update(self, key, values):
            return Ok(values)

    result = await module.PublishHandler(Repository()).handle(
        module.PublishCommand(title="news").for_aggregate(uuid4())
    )
    assert result.success, result.message
    assert result.output.items is None
    assert module._serialize_declared_output(result.output) == {"items": None}


@pytest.mark.parametrize(
    ("contract", "message"),
    [
        (
            {
                "type": "object",
                "fields": [{"name": "name", "type": "str", "source": "input.missing"}],
            },
            "not declared",
        ),
        (
            {
                "type": "object",
                "fields": [
                    {
                        "name": "name",
                        "type": "str",
                        "expression": {"op": "python", "code": "__import__('os')"},
                    }
                ],
            },
            "unsupported",
        ),
        (
            {
                "type": "object",
                "fields": [
                    {
                        "name": "name",
                        "type": "int",
                        "expression": {"op": "literal", "value": "1"},
                    }
                ],
            },
            "literal type",
        ),
        (
            {
                "type": "object",
                "fields": [
                    {"name": "count", "type": "int", "source": "aggregate.secret"}
                ],
            },
            "write-only",
        ),
    ],
)
def test_invalid_or_unsafe_contracts_are_refused_during_dry_run(
    tmp_path, contract, message
):
    aggregate_fields = [
        {"name": "secret", "type": "int", "required": True, "write_only": True}
    ]
    with pytest.raises(ValueError, match=message):
        UseCaseGenerator(tmp_path).generate(
            "publish",
            fields_str="title:str",
            spec={
                "typed_outcomes": True,
                "output_contract": contract,
                "output_aggregate_fields": aggregate_fields,
            },
            dry_run=True,
        )
    assert not list(tmp_path.iterdir())


def test_flat_fields_and_recursive_contract_are_mutually_exclusive(tmp_path):
    contract = {
        "type": "object",
        "fields": [{"name": "title", "type": "str", "source": "input.title"}],
    }
    with pytest.raises(ValueError, match="mutually exclusive"):
        UseCaseGenerator(tmp_path).generate(
            "publish",
            fields_str="title:str",
            spec={
                "output_fields": [
                    {"name": "title", "type": "str", "source": "input.title"}
                ],
                "output_contract": contract,
            },
            dry_run=True,
        )
