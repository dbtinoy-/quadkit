"""An absent optional subsystem remains serializable in public installs."""

from quadkit.ai.config import AIConfig, _DisabledSubsystem


def test_disabled_subsystem_has_a_serializable_disabled_state() -> None:
    config = AIConfig(observability=_DisabledSubsystem())
    assert not config.observability
    assert config.model_dump()["observability"] == {"enabled": False}
    assert config.model_dump(mode="json")["observability"] == {"enabled": False}
