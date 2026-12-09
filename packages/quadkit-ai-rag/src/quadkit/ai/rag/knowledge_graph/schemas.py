from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from quadkit.domain import DomainModel
from quadkit.validation import Field


@dataclass(init=False)
class ExtractionResult(DomainModel):
    text: str
    entities: list[dict[str, Any]] = Field(default_factory=list)
    relationships: list[dict[str, Any]] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
