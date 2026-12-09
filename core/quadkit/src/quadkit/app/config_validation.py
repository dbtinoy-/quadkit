"""Boot-time configuration validation for :class:`~quadkit.app.base.Application`.

Extracted from ``Application._validate_config`` to keep the base class
under the 500-LOC budget; behavior is verbatim, plus nested-section discovery
(see :func:`_section_configs`).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from quadkit.config import BaseConfig
from quadkit.contracts.core.config import ConfigIssue, Environment

if TYPE_CHECKING:
    from quadkit.contracts.core.config import ConfigProtocol
    from quadkit.logging import LoggerProtocol


def validate_app_config(
    config: ConfigProtocol,
    logger: LoggerProtocol,
) -> None:
    """Validate *config* against the active environment.

    Runs :meth:`validate_for_environment
    <quadkit.contracts.core.config.ConfigProtocol.validate_for_environment>` on
    the root config **and on every declared module section**, and collects all
    returned :class:`~quadkit.contracts.core.config.ConfigIssue` entries.

    - ``severity="warning"`` issues are logged.
    - ``severity="error"`` issues (e.g. ``debug=True`` in production)
      abort the boot with :class:`ConfigurationError`.

    Nested sections matter: ``QuadkitConfig`` stores module sections as plain
    dicts, so validating only the root meant *no* module's
    ``validate_for_environment`` ever ran. Sixteen implementations across
    thirteen packages — production guards for debug mode, endpoint exposure,
    pickle trust, and PII handling — were unreachable. See
    :func:`_section_configs`.

    Args:
        config: The root application config.
        logger: Logger receiving warning-level issues.

    Raises:
        ConfigurationError: When hard validation constraints are violated.
    """
    from quadkit.config.lib.validation import validate_all_configs
    from quadkit.contracts.exceptions.config import ConfigurationError

    issues = validate_all_configs([config, *_section_configs(config, logger)])
    for issue in issues:
        if issue.severity != "error":
            logger.warning(
                "config.validation.issue",
                field=issue.field,
                message=issue.message,
                suggestion=issue.suggestion,
            )
    errors = [issue for issue in issues if issue.severity == "error"]
    if errors:
        details = "; ".join(f"{i.field}: {i.message}" for i in errors)
        hints = "; ".join(i.suggestion for i in errors if i.suggestion)
        raise ConfigurationError(
            f"Configuration validation failed — refusing to start: {details}"
            + (f" ({hints})" if hints else ""),
            issues=list(issues),
        )


def _section_configs(config: ConfigProtocol, logger: LoggerProtocol) -> list[Any]:
    """Materialize typed configs for the module sections present in *config*.

    ``QuadkitConfig`` keeps each module section (``monitor``, ``cache``, …) as
    the raw dict it was loaded from, and each package declares its model via
    ``config_section``. Boot validation therefore has two halves that never met:
    a config class with real ``validate_for_environment`` logic, and a root
    config that never instantiated it.

    Rather than add a second registry, this walks the sections that are
    actually present and asks the framework's own models for a typed view.
    A section is validated when *any* registered ``BaseConfig`` subclass claims
    it via ``config_section`` and defines ``validate_for_environment``. Unknown
    sections are skipped: they are either third-party config with no model, or
    a typo the schema already ignores.

    Args:
        config: The root application config.
        logger: Logger for sections that cannot be coerced.

    Returns:
        Typed section configs that implement ``validate_for_environment``.
    """
    raw = _raw_sections(config)
    if not raw:
        return []

    models = _section_models()
    materialized: list[Any] = []
    for name, data in raw.items():
        model = models.get(name)
        if model is None:
            continue
        try:
            section_config = model.from_dict(_with_root_env(data, model, config))
            materialized.append(section_config)
        except (TypeError, ValueError) as exc:
            # A section whose own constructor rejects its configuration is a
            # security/consistency verdict, not a loader detail: dropping it
            # would turn a production guard into a silent "skip". Surface it
            # as a boot-blocking issue on the section's own name, and keep the
            # rest of the sections validated so an operator sees every problem
            # in one pass.
            materialized.append(
                _RejectedSection(
                    section=name,
                    message=str(exc),
                    reason=type(exc).__name__,
                )
            )
    return materialized


@dataclass(frozen=True)
class _RejectedSection:
    """A section that refused to construct, reported as a config issue.

    Shaped like a config object so ``validate_all_configs`` can treat it
    uniformly: it exposes ``validate_for_environment`` and returns the
    constructor's verdict as an error-severity :class:`ConfigIssue`.
    """

    section: str
    message: str
    reason: str

    def validate_for_environment(self) -> list[ConfigIssue]:
        """Report the construction failure as an error-severity issue."""
        return [
            ConfigIssue(
                field=self.section,
                message=self.message,
                severity="error",
                suggestion=(
                    f"{self.section}: the configuration was rejected by its own "
                    f"model ({self.reason}) during startup validation"
                ),
            )
        ]


def _with_root_env(
    data: Any, model: type[BaseConfig], config: ConfigProtocol
) -> dict[str, Any]:
    """Return *data* as a dict carrying the deployment's environment.

    The environment is a property of the deployment, held on the root config;
    a module section loaded from YAML has none of its own. It has to be part
    of the data *before* the section is constructed, not written on afterwards:
    a config's ``@model_validator`` (production security guards are the common
    case) runs during construction, and ``BaseConfig.environment`` falls back
    to ``development`` when nothing is declared. Stamping after the fact meant
    every such guard judged the config against development and silently passed.

    Subclasses that require their first positional argument (some models are
    ``(value, field)`` pairs rather than named-field containers) are left alone.

    Args:
        data: The raw section payload.
        model: The config model that claims the section.
        config: The root config supplying ``env``.

    Returns:
        The section payload as a mapping, with ``env`` filled in when the
        model accepts it.
    """
    payload = dict(data)
    root_env = getattr(config, "env", None)
    if not isinstance(root_env, Environment):
        return payload
    if payload.get("env") is not None:
        # An explicit per-section environment wins over the root's.
        return payload
    if not _accepts_env(model):
        return payload
    payload["env"] = root_env
    return payload


def _accepts_env(model: type[BaseConfig]) -> bool:
    """Return whether *model* declares an ``env`` field.

    Checking the declared field names (not ``__init__``) is deliberate: every
    ``DomainModel`` exposes a generic ``(*args, **kwargs)`` constructor, so the
    signature says nothing about which names the model accepts. The model
    caches its resolved hints at class-creation time; ``__dataclass_fields__``
    is not reliable here because these configs apply ``@dataclass`` to
    themselves and inherited fields do not always land in it.
    """
    hints = getattr(model, "_cached_type_hints", None)
    if isinstance(hints, dict) and hints:
        return "env" in hints
    return "env" in getattr(model, "__annotations__", {})


def _raw_sections(config: ConfigProtocol) -> dict[str, Any]:
    """Return the root config's module sections as a name → data mapping."""
    extra = getattr(config, "model_extra", None)
    sections: dict[str, Any] = dict(extra) if isinstance(extra, dict) else {}
    for name in getattr(config, "__dict__", {}):
        if name.startswith("_"):
            continue
        value = getattr(config, name, None)
        if isinstance(value, dict) and name not in sections:
            sections[name] = value
    # ``model_config`` is framework metadata, never a section.
    sections.pop("model_config", None)
    return sections


def _section_models() -> dict[str, type[BaseConfig]]:
    """Map every imported ``config_section`` to its config model.

    Only configs already imported are visible. That is deliberate: it keeps
    boot validation free of import side effects, and a module that is composed
    into the application has necessarily imported its own config by the time
    the app starts.
    """
    models: dict[str, type[BaseConfig]] = {}
    for subclass in _all_subclasses(BaseConfig):
        section = getattr(subclass, "config_section", "")
        if not section:
            continue
        if not callable(getattr(subclass, "validate_for_environment", None)):
            continue
        # A module's top-level config wins over a nested one claiming the same
        # name; both were loaded from the same dict, so either is faithful.
        models.setdefault(str(section), subclass)
    return models


def _all_subclasses(cls: type) -> set[type]:
    """Return every transitive subclass of *cls* that has been defined."""
    found: set[type] = set()
    stack = list(cls.__subclasses__())
    while stack:
        subclass = stack.pop()
        if subclass in found:
            continue
        found.add(subclass)
        stack.extend(subclass.__subclasses__())
    return found
