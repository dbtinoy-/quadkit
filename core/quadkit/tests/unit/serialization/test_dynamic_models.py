"""Serialization boundaries for dynamic objects and ordinary dataclasses."""

from dataclasses import dataclass

from quadkit.serialization.domain import model_dump_to_dict


def test_dynamic_none_model_dump_does_not_impersonate_dataclass() -> None:
    class OptionalPlaceholder:
        def __getattr__(self, name: str) -> None:
            return None

    @dataclass
    class Holder:
        nested: object

    placeholder = OptionalPlaceholder()
    python_dump = model_dump_to_dict(Holder(placeholder))
    assert python_dump["nested"] is placeholder
    assert model_dump_to_dict(Holder(placeholder), mode="json") == {"nested": {}}


def test_dataclass_with_noncallable_model_dump_uses_asdict() -> None:
    @dataclass
    class Child:
        value: int = 7
        model_dump = None

    @dataclass
    class Holder:
        child: Child

    assert model_dump_to_dict(Holder(Child())) == {"child": {"value": 7}}
