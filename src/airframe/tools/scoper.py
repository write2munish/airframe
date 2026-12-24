"""Phase-based tool scoping and context diet budgeting (FR-4)."""

from __future__ import annotations

import warnings

from airframe.governance.errors import validate_str_collection
from airframe.tools.registry import ToolPhase, ToolRegistry, ToolSpec


class ToolScopeExceededError(ValueError):
    """Raised when a workflow phase binds more tools than the allowed context-diet cap."""
    pass


class ContextDietWarning(UserWarning):
    """Warning emitted when guide/prompt token footprint exceeds recommended ceilings."""
    pass


class ContextBudgetExceededError(RuntimeError):
    """Raised in strict mode when guide/prompt token footprint breaches ceiling."""
    pass


class ScopedToolInjector:
    """Enforces phase-scoped tool whitelists (max 3-5 active tools per phase)."""

    def __init__(
        self,
        registry: ToolRegistry,
        max_tools_per_phase: int = 5,
    ) -> None:
        if isinstance(max_tools_per_phase, bool) or not isinstance(
            max_tools_per_phase, int
        ) or max_tools_per_phase < 0:
            raise ValueError(
                "max_tools_per_phase must be a non-negative int, "
                f"got {max_tools_per_phase!r}"
            )
        self.registry = registry
        self.max_tools_per_phase = max_tools_per_phase
        self._phase_bindings: dict[ToolPhase, list[str]] = {
            "discovery": [],
            "execution": [],
            "verification": [],
        }

    def _bindings(self, phase: ToolPhase) -> list[str]:
        try:
            return self._phase_bindings[phase]
        except KeyError:
            raise ValueError(
                f"unknown phase {phase!r}; expected one of "
                f"{sorted(self._phase_bindings)}"
            ) from None

    def bind_phase(self, phase: ToolPhase, tool_names: list[str]) -> list[ToolSpec]:
        """Bind a bounded list of tools to a specific workflow phase."""
        self._bindings(phase)
        # Copy in: later mutation of the caller's list must not
        # rewrite the binding.
        unique_names = list(dict.fromkeys(
            validate_str_collection(tool_names, "tool_names")
        ))
        if len(unique_names) > self.max_tools_per_phase:
            raise ToolScopeExceededError(
                f"Phase '{phase}' attempts to bind {len(unique_names)} tools, "
                f"exceeding the maximum ceiling of {self.max_tools_per_phase}."
            )

        specs: list[ToolSpec] = []
        for name in unique_names:
            # Deep copy: mutating a returned spec must not rewrite
            # registry metadata.
            specs.append(self.registry.get(name).spec.model_copy(deep=True))

        self._phase_bindings[phase] = list(unique_names)
        return specs

    def get_tools_for_phase(self, phase: ToolPhase) -> list[ToolSpec]:
        """Return ToolSpec objects scoped to the active phase."""
        return self.registry.list_specs(list(self._bindings(phase)))

    def get_tool_names(self, phase: ToolPhase) -> list[str]:
        """Return bound tool names for the active phase."""
        # Copy out: mutating the result must not rewrite the binding.
        return list(self._bindings(phase))

    def render_phase_guidance(self, phase: ToolPhase) -> str:
        """Render scoped tool schemas for prompt injection in the active phase."""
        names = list(self._bindings(phase))
        if not names:
            return "[]"
        return self.registry.to_prompt_schema(names)


class ContextBudgeter:
    """Measures prompt/guide token footprints to enforce lean context diets."""

    def __init__(
        self,
        max_guide_tokens: int = 4000,
        strict: bool = False,
    ) -> None:
        if isinstance(max_guide_tokens, bool) or not isinstance(
            max_guide_tokens, int
        ) or max_guide_tokens < 0:
            raise ValueError(
                "max_guide_tokens must be a non-negative int, "
                f"got {max_guide_tokens!r}"
            )
        self.max_guide_tokens = max_guide_tokens
        self.strict = strict

    @staticmethod
    def estimate_tokens(text: str) -> int:
        """Estimate token footprint (~4 characters per token)."""
        if not text:
            return 0
        return max(1, len(text) // 4)

    def check_guide(self, guide_text: str, name: str = "guide") -> int:
        """Validate guide token footprint, warning or raising if oversized."""
        tokens = self.estimate_tokens(guide_text)
        if tokens > self.max_guide_tokens:
            msg = (
                f"Context diet warning: '{name}' consumes ~{tokens} tokens, "
                f"exceeding recommended ceiling of {self.max_guide_tokens} tokens."
            )
            if self.strict:
                raise ContextBudgetExceededError(msg)
            warnings.warn(msg, ContextDietWarning, stacklevel=2)
        return tokens
