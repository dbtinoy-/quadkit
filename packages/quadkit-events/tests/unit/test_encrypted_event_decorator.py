"""Tests for the @encrypted_event class decorator."""

from __future__ import annotations

from quadkit.events.decorators.encryption import (
    ENCRYPTED_ATTR,
    encrypted_event,
)


class TestEncryptedEvent:
    def test_sets_key_alias_attribute(self) -> None:
        @encrypted_event(key_alias="events-key")
        class MyEvent:
            pass

        assert getattr(MyEvent, ENCRYPTED_ATTR) == "events-key"

    def test_attribute_name_constant(self) -> None:
        assert ENCRYPTED_ATTR == "__encrypted_event_key_alias__"

    def test_class_identity_preserved(self) -> None:
        base = type("Base", (), {})
        decorated = encrypted_event(key_alias="k")(base)
        assert decorated is base

    def test_undecorated_class_has_no_attribute(self) -> None:
        class Plain:
            pass

        assert not hasattr(Plain, ENCRYPTED_ATTR)

    def test_multiple_classes_independent(self) -> None:
        @encrypted_event(key_alias="a")
        class A:
            pass

        @encrypted_event(key_alias="b")
        class B:
            pass

        assert getattr(A, ENCRYPTED_ATTR) == "a"
        assert getattr(B, ENCRYPTED_ATTR) == "b"

    def test_key_alias_must_be_keyword(self) -> None:
        import pytest

        with pytest.raises(TypeError):
            encrypted_event("positional")  # type: ignore[call-arg]


class TestEncryptedSerializerRoundtrip:
    """`EncryptedEventSerializer` must encrypt marked events end to end.

    Regression: `serialize()` called `.encode()` on the `bytes` returned
    by `dumps()`, so every marked event crashed with `AttributeError`.
    """

    def test_encrypt_decrypt_roundtrip(self) -> None:
        from cryptography.fernet import Fernet

        from quadkit.events import Event
        from quadkit.events.encryption.serializer import EncryptedEventSerializer

        @encrypted_event(key_alias="test-key")
        class SecretEvent(Event):
            ssn: str = ""

        key = Fernet.generate_key()

        class FakeStore:
            def get_secret(self, alias: str) -> bytes:
                assert alias == "test-key"
                return key

        class StubInner:
            _event_type_registry = {"SecretEvent": SecretEvent}

            def serialize(self, event: SecretEvent) -> dict:
                return {"event_type": "SecretEvent", "ssn": event.ssn}

        serializer = EncryptedEventSerializer(FakeStore())
        serializer._inner = StubInner()

        record = serializer.serialize(SecretEvent(ssn="123-45-6789"))
        assert record["_enc"] == 1
        assert "123-45-6789" not in record["payload"]
        assert serializer.deserialize(record)["ssn"] == "123-45-6789"

    def test_plaintext_passthrough(self) -> None:
        from quadkit.events import Event
        from quadkit.events.encryption.serializer import EncryptedEventSerializer

        class PlainEvent(Event):
            note: str = ""

        class FakeStore:
            def get_secret(self, alias: str) -> bytes:  # pragma: no cover
                raise AssertionError("no key lookup for plaintext events")

        serializer = EncryptedEventSerializer(FakeStore())
        record = serializer.serialize(PlainEvent(note="hello"))
        assert "_enc" not in record
        assert serializer.deserialize(record) is record
