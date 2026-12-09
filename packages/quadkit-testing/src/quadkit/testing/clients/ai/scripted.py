"""Deterministic scripted FIFO client for offline agent tests.

`AITestBed.mock_llm` is a MagicMock returning one constant, which cannot
drive a ReAct loop (the loop needs a *sequence*: a tool-call answer, then
a final answer). This client implements `LLMClientProtocol.complete` by
popping pre-scripted texts from a FIFO, so a test can assert the full
Think -> Act -> Observe cycle with no provider key in the environment.

Usage::

    llm = ScriptedLLMClient([
        "THOUGHT: need the order\\nACTION: lookup_order\\n"
        'ACTION_INPUT: {"order_id": "o1"}',
        "THOUGHT: got it\\nFINAL_ANSWER: found o1",
    ])
    result = await ReActStrategy().execute(message, tools, [], llm=llm)

Each call to ``complete`` consumes one response; the texts follow the
ReAct wire format the strategy's parser expects (``THOUGHT:`` /
``ACTION:`` + ``ACTION_INPUT:`` / ``FINAL_ANSWER:``).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from quadkit.contracts.ai.exceptions import LLMError
from quadkit.contracts.ai.llm import ChatMessage
from quadkit.contracts.ai.llm.types import Completion
from quadkit.result import Err, Ok, Result

__all__ = ["ScriptedLLMClient"]


class ScriptedLLMClient:
    """FIFO-scripted `LLMClientProtocol` implementation.

    Args:
        responses: Texts returned by successive ``complete`` calls, in
            order. The queue is consumed destructively; a call with an
            empty queue returns ``Err(LLMError)`` (the strategy degrades
            to ``None`` exactly as a provider failure would).
        model: Model name stamped on every completion (cosmetic — the
            offline loop never reads it for routing).
        prompt_tokens: Fixed prompt-token count reported per completion
            (deterministic; ``len(text) // 4`` for completion tokens).
    """

    def __init__(
        self,
        responses: Sequence[str],
        *,
        model: str = "scripted",
        prompt_tokens: int = 16,
    ) -> None:
        self._queue: list[str] = list(responses)
        self._model = model
        self._prompt_tokens = prompt_tokens
        #: Request transcripts (one entry per ``complete`` call) so tests
        #: can assert the loop fed tool observations back to the model.
        self.requests: list[list[ChatMessage]] = []

    @property
    def remaining(self) -> int:
        """Responses still queued."""
        return len(self._queue)

    async def complete(
        self,
        messages: Sequence[Any],
        *,
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        tools: Sequence[Any] | None = None,
        stop_sequences: Sequence[str] | None = None,
        **kwargs: Any,
    ) -> Result[Completion, LLMError]:
        """Pop the next scripted response (see `LLMClientProtocol`)."""
        self.requests.append(list(messages))
        if not self._queue:
            return Err(
                LLMError(
                    "ScriptedLLMClient exhausted: more completions were "
                    "requested than were scripted"
                )
            )
        text = self._queue.pop(0)
        completion_tokens = max(1, len(text) // 4)
        return Ok(
            Completion(
                content=text,
                model=model or self._model,
                usage={
                    "prompt_tokens": self._prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": self._prompt_tokens + completion_tokens,
                },
                finish_reason="stop",
                metadata={"scripted": True},
            )
        )
