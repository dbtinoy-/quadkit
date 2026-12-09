"""quadkit-ai-guard — Content safety and guardrails for Quadkit Framework.

Canonical import paths
-----------------------
GuardPipeline:           from quadkit.ai.guard import GuardPipeline
GuardConfig:             from quadkit.ai.guard import GuardConfig
GuardModule:             from quadkit.ai.guard import GuardModule
GuardProvider:           from quadkit.ai.guard import GuardProvider
GuardCheckResult:        from quadkit.ai.guard import GuardCheckResult
AggregateGuardResult:    from quadkit.ai.guard import AggregateGuardResult
GuardAction:             from quadkit.ai.guard import GuardAction
PromptInjectionDetector: from quadkit.ai.guard import PromptInjectionDetector
PIIDetector:             from quadkit.ai.guard import PIIDetector
InputLengthGuard:        from quadkit.ai.guard import InputLengthGuard
KeywordBlocklistGuard:   from quadkit.ai.guard import KeywordBlocklistGuard
TopicRestrictor:         from quadkit.ai.guard import TopicRestrictor
PIIRedactor:             from quadkit.ai.guard import PIIRedactor
OutputLengthGuard:       from quadkit.ai.guard import OutputLengthGuard

Quick Start
-----------

    from quadkit.ai.guard import GuardModule, GuardConfig
    from quadkit import QuadkitApplication

    app = QuadkitApplication(
        modules=[
            ...,
            GuardModule(
                config=GuardConfig(
                    injection_detection=True,
                    pii_action="redact",
                    max_input_chars=8000,
                )
            ),
        ],
    )

    # In a service, inject the pipeline and use it:
    from quadkit.ai.guard import GuardPipeline
    from quadkit.result import err
    from quadkit.di import inject

    class MyLLMService:
        def __init__(self, guard: GuardPipeline) -> None:
            self._guard = guard

        async def chat(self, user_message: str) -> str:
            result = await self._guard.check_input(user_message)
            if result.blocked:
                raise ValueError(f"Input blocked: {result.blocking_result}")
            safe_input = result.final_content or user_message
            llm_response = await self._llm.complete(safe_input)
            output = await self._guard.check_output(llm_response)
            return output.final_content or llm_response
"""

from __future__ import annotations

import importlib.metadata
import pkgutil
from typing import TYPE_CHECKING

__path__ = pkgutil.extend_path(__path__, __name__)

from quadkit.ai.guard.constants import __version__ as __version__

if TYPE_CHECKING:
    from quadkit.ai.guard.config import GuardConfig
    from quadkit.ai.guard.decorators import guarded
    from quadkit.ai.guard.di.provider import GuardProvider
    from quadkit.ai.guard.exceptions import (
        GuardConfigurationError,
        GuardError,
        GuardPipelineError,
    )
    from quadkit.ai.guard.hooks import (
        GuardInputCheckedHook,
        GuardOutputCheckedHook,
        GuardPipelineCompletedHook,
    )
    from quadkit.ai.guard.input.base import AbstractInputGuard
    from quadkit.ai.guard.input.injection import PromptInjectionDetector
    from quadkit.ai.guard.input.keywords import KeywordBlocklistGuard
    from quadkit.ai.guard.input.length import InputLengthGuard
    from quadkit.ai.guard.input.pii import PIIDetector
    from quadkit.ai.guard.input.topic import TopicRestrictor
    from quadkit.ai.guard.module import GuardModule
    from quadkit.ai.guard.output.base import AbstractOutputGuard
    from quadkit.ai.guard.output.length import OutputLengthGuard
    from quadkit.ai.guard.output.pii_redactor import PIIRedactor
    from quadkit.ai.guard.pipeline.guard_pipeline import GuardPipeline
    from quadkit.ai.guard.pipeline.result import (
        AggregateGuardResult,
        GuardAction,
        GuardCheckResult,
    )

_LAZY_IMPORTS: dict[str, tuple[str, str]] = {
    "GuardInputCheckedHook": ("quadkit.ai.guard.hooks", "GuardInputCheckedHook"),
    "GuardOutputCheckedHook": ("quadkit.ai.guard.hooks", "GuardOutputCheckedHook"),
    "GuardPipelineCompletedHook": (
        "quadkit.ai.guard.hooks",
        "GuardPipelineCompletedHook",
    ),
    "GuardConfig": ("quadkit.ai.guard.config", "GuardConfig"),
    "guarded": ("quadkit.ai.guard.decorators", "guarded"),
    "GuardProvider": ("quadkit.ai.guard.di.provider", "GuardProvider"),
    "GuardError": ("quadkit.ai.guard.exceptions", "GuardError"),
    "GuardConfigurationError": (
        "quadkit.ai.guard.exceptions",
        "GuardConfigurationError",
    ),
    "GuardPipelineError": ("quadkit.ai.guard.exceptions", "GuardPipelineError"),
    "AbstractInputGuard": ("quadkit.ai.guard.input.base", "AbstractInputGuard"),
    "PromptInjectionDetector": (
        "quadkit.ai.guard.input.injection",
        "PromptInjectionDetector",
    ),
    "InputLengthGuard": ("quadkit.ai.guard.input.length", "InputLengthGuard"),
    "KeywordBlocklistGuard": (
        "quadkit.ai.guard.input.keywords",
        "KeywordBlocklistGuard",
    ),
    "PIIDetector": ("quadkit.ai.guard.input.pii", "PIIDetector"),
    "TopicRestrictor": ("quadkit.ai.guard.input.topic", "TopicRestrictor"),
    "GuardModule": ("quadkit.ai.guard.module", "GuardModule"),
    "AbstractOutputGuard": ("quadkit.ai.guard.output.base", "AbstractOutputGuard"),
    "OutputLengthGuard": ("quadkit.ai.guard.output.length", "OutputLengthGuard"),
    "PIIRedactor": ("quadkit.ai.guard.output.pii_redactor", "PIIRedactor"),
    "GuardPipeline": ("quadkit.ai.guard.pipeline.guard_pipeline", "GuardPipeline"),
    "AggregateGuardResult": (
        "quadkit.ai.guard.pipeline.result",
        "AggregateGuardResult",
    ),
    "GuardAction": ("quadkit.ai.guard.pipeline.result", "GuardAction"),
    "GuardCheckResult": ("quadkit.ai.guard.pipeline.result", "GuardCheckResult"),
    # --- Protocols ---
    "GuardPipelineProtocol": ("quadkit.ai.guard.protocols", "GuardPipelineProtocol"),
    "GuardResultProtocol": ("quadkit.ai.guard.protocols", "GuardResultProtocol"),
    "InputGuardProtocol": ("quadkit.ai.guard.protocols", "InputGuardProtocol"),
    "OutputGuardProtocol": ("quadkit.ai.guard.protocols", "OutputGuardProtocol"),
}


def __getattr__(name: str) -> object:
    """Lazily import public symbols on first access."""
    if name in _LAZY_IMPORTS:
        import importlib

        mod_path, attr = _LAZY_IMPORTS[name]
        module = importlib.import_module(mod_path)
        value = getattr(module, attr)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = list(_LAZY_IMPORTS.keys())
