"""Tests for quadkit.ai.exceptions."""

from __future__ import annotations

import pytest


class TestAIPackageException:
    """Tests for quadkit.ai.exceptions.AIError."""

    def test_ai_error_is_instantiable(self) -> None:
        from quadkit.ai.exceptions import AIError

        err = AIError("something went wrong in AI")
        assert "something went wrong" in str(err)

    def test_ai_error_is_subclass_of_contracts_base(self) -> None:
        from quadkit.ai.exceptions import AIError
        from quadkit.contracts.ai.exceptions import AIError as ContractsAIError
        from quadkit.contracts.exceptions import QuadkitError

        assert issubclass(AIError, ContractsAIError)
        assert issubclass(AIError, QuadkitError)

    def test_ai_error_has_error_code(self) -> None:
        from quadkit.ai.exceptions import AIError

        assert AIError._code == "QK_ERR_AI_005"

    def test_ai_error_can_be_raised_and_caught(self) -> None:
        from quadkit.ai.exceptions import AIError
        from quadkit.contracts.exceptions import QuadkitError

        with pytest.raises(QuadkitError):
            raise AIError("test error")
