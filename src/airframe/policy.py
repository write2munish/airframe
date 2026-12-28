"""Policy-as-config front door: load strict YAML/JSON into a Harness (#34).

Compiles a declarative policy file into the exact same runtime objects
the code API builds (``HumanApprovalGate``, ``ApprovalRule``,
``BudgetTracker``, ``StallDetector``, ``Harness``) — no second engine,
no DSL. Code stays the source of truth; approval callbacks and custom
sensors remain code.

PyYAML is an optional extra (``pip install 'airframe-harness[yaml]'``)
so code-only users pay no new required dependency. JSON policies work
with the standard library.
"""

from __future__ import annotations

import json
import math
import numbers
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from airframe.governance.approval import (
    ApprovalDecision,
    ApprovalRule,
    HumanApprovalGate,
    UnclassifiedNumericPolicy,
    _normalise_amount_arguments,
    _strict_number,
    validate_unclassified_numeric,
)
from airframe.governance.budget import (
    BudgetTracker,
    StallDetector,
    _validate_money_amount,
    _validate_token_amount,
    _validate_ttl,
)
from airframe.governance.errors import (
    ALLOW_ALL_TOOLS,
    ApprovalRequest,
    AuditPolicy,
    _AllowAllTools,
    validate_audit_policy,
    validate_str_collection,
)
from airframe.telemetry import AirframeTracer

_YAML_INSTALL_HINT = (
    "Loading YAML policies requires the optional YAML extra: "
    "pip install 'airframe-harness[yaml]'"
)


def _strict_optional_number(
    value: Any,
    field_name: str,
    *,
    minimum: float | None = None,
    exclusive_minimum: bool = False,
) -> float | None:
    if value is None:
        return None
    return _strict_number(
        value, field_name, minimum=minimum, exclusive_minimum=exclusive_minimum
    )


class PolicyApprovalRule(BaseModel):
    """Strict YAML/JSON schema for one :class:`ApprovalRule`."""

    model_config = ConfigDict(extra="forbid")

    tool: str
    argument: str
    gt: float | None = None
    lt: float | None = None
    equals: Any = None
    allowed_auth_methods: list[str] | None = None

    @field_validator("tool", "argument")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must be a non-empty string")
        return value

    @field_validator("gt", "lt", mode="before")
    @classmethod
    def _strict_threshold(cls, value: Any, info: Any) -> float | None:
        return _strict_optional_number(value, f"rules[].{info.field_name}")

    @field_validator("allowed_auth_methods", mode="before")
    @classmethod
    def _strict_methods(cls, value: Any) -> list[str] | None:
        if value is None:
            return None
        return list(validate_str_collection(value, "allowed_auth_methods", allow_empty=False))


class PolicyApprovalConfig(BaseModel):
    """Strict schema for :class:`HumanApprovalGate` configuration."""

    model_config = ConfigDict(extra="forbid")

    sensitive_patterns: list[str] | None = None
    rules: list[PolicyApprovalRule] = Field(default_factory=list)
    max_auth_age_seconds: float | None = None
    require_identity: bool = False
    allowed_auth_methods: list[str] | None = None
    auth_method_amount_threshold: float | None = None
    auth_method_amount_argument: str | None = None
    amount_arguments: dict[str, str | list[str]] | None = None
    unclassified_numeric: UnclassifiedNumericPolicy | None = None

    @field_validator("sensitive_patterns", mode="before")
    @classmethod
    def _strict_patterns(cls, value: Any) -> list[str] | None:
        if value is None:
            return None
        return list(validate_str_collection(value, "sensitive_patterns"))

    @field_validator("allowed_auth_methods", mode="before")
    @classmethod
    def _strict_methods(cls, value: Any) -> list[str] | None:
        if value is None:
            return None
        return list(validate_str_collection(value, "allowed_auth_methods", allow_empty=False))

    @field_validator("max_auth_age_seconds", mode="before")
    @classmethod
    def _strict_max_age(cls, value: Any) -> float | None:
        return _strict_optional_number(
            value, "approval.max_auth_age_seconds", minimum=0.0, exclusive_minimum=True
        )

    @field_validator("auth_method_amount_threshold", mode="before")
    @classmethod
    def _strict_step_up(cls, value: Any) -> float | None:
        return _strict_optional_number(
            value, "approval.auth_method_amount_threshold", minimum=0.0
        )

    @field_validator("require_identity", mode="before")
    @classmethod
    def _strict_bool(cls, value: Any) -> bool:
        if not isinstance(value, bool):
            raise ValueError(
                f"approval.require_identity must be a bool, got {type(value).__name__}"
            )
        return value

    @field_validator("amount_arguments", mode="before")
    @classmethod
    def _strict_amounts(cls, value: Any) -> dict[str, str | list[str]] | None:
        if value is None:
            return None
        normalised = _normalise_amount_arguments(value, "approval.amount_arguments")
        return {k: list(v) for k, v in normalised.items()}

    @field_validator("unclassified_numeric", mode="before")
    @classmethod
    def _strict_unclassified(cls, value: Any) -> UnclassifiedNumericPolicy | None:
        if value is None:
            return None
        return validate_unclassified_numeric(value)


class PolicyBudgetConfig(BaseModel):
    """Strict schema for :class:`BudgetTracker` configuration."""

    model_config = ConfigDict(extra="forbid")

    max_tokens: int | None = None
    max_cost_usd: float | None = None
    reservation_ttl_seconds: float | None = 300.0
    pin_ttl_seconds: float | None = None

    @field_validator("max_tokens", mode="before")
    @classmethod
    def _strict_tokens(cls, value: Any) -> int | None:
        if value is None:
            return None
        return _validate_token_amount(value, "budget.max_tokens")

    @field_validator("max_cost_usd", mode="before")
    @classmethod
    def _strict_cost(cls, value: Any) -> float | None:
        if value is None:
            return None
        return _validate_money_amount(value, "budget.max_cost_usd")

    @field_validator("reservation_ttl_seconds", "pin_ttl_seconds", mode="before")
    @classmethod
    def _strict_ttl_field(cls, value: Any, info: Any) -> float | None:
        if value is None:
            return None
        return _validate_ttl(value, f"budget.{info.field_name}")


class PolicyStallConfig(BaseModel):
    """Strict schema for :class:`StallDetector` configuration."""

    model_config = ConfigDict(extra="forbid")

    stall_threshold: int = 3
    cooldown_seconds: float = 60.0

    @field_validator("stall_threshold", mode="before")
    @classmethod
    def _strict_threshold(cls, value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, numbers.Integral) or value < 1:
            raise ValueError("stall_detector.stall_threshold must be an integer >= 1")
        return int(value)

    @field_validator("cooldown_seconds", mode="before")
    @classmethod
    def _strict_cooldown(cls, value: Any) -> float:
        return _strict_number(value, "stall_detector.cooldown_seconds", minimum=0.0)


class PolicyConfig(BaseModel):
    """Top-level strict policy configuration compiled into a :class:`Harness`."""

    model_config = ConfigDict(extra="forbid")

    version: str | None = None
    allowed_tools: list[str] | Literal["ALLOW_ALL_TOOLS"]
    estimated_cost_usd: float = 0.0
    audit_policy: AuditPolicy = "fail_closed"
    trace: bool = True
    amount_arguments: dict[str, str | list[str]] | None = None
    unclassified_numeric: UnclassifiedNumericPolicy | None = None
    approval: PolicyApprovalConfig = Field(default_factory=PolicyApprovalConfig)
    budget: PolicyBudgetConfig | None = None
    stall_detector: PolicyStallConfig | None = None

    @field_validator("version")
    @classmethod
    def _valid_version(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("version must be a non-empty string or null")
        return value

    @field_validator("allowed_tools", mode="before")
    @classmethod
    def _strict_allowed(cls, value: Any) -> list[str] | Literal["ALLOW_ALL_TOOLS"]:
        if value == "ALLOW_ALL_TOOLS":
            return "ALLOW_ALL_TOOLS"
        return list(validate_str_collection(value, "allowed_tools"))

    @field_validator("estimated_cost_usd", mode="before")
    @classmethod
    def _strict_estimate(cls, value: Any) -> float:
        if isinstance(value, bool) or not isinstance(value, (numbers.Real, Decimal)):
            raise ValueError(
                f"estimated_cost_usd must be a number, got {type(value).__name__}"
            )
        if isinstance(value, Decimal):
            if not value.is_finite() or value < 0:
                raise ValueError("estimated_cost_usd must be finite and >= 0")
            return float(value)
        if not math.isfinite(value) or value < 0:
            raise ValueError("estimated_cost_usd must be finite and >= 0")
        return float(value)

    @field_validator("audit_policy", mode="before")
    @classmethod
    def _strict_audit(cls, value: Any) -> AuditPolicy:
        return validate_audit_policy(value)

    @field_validator("trace", mode="before")
    @classmethod
    def _strict_trace(cls, value: Any) -> bool:
        if not isinstance(value, bool):
            raise ValueError(f"trace must be a bool, got {type(value).__name__}")
        return value

    @field_validator("amount_arguments", mode="before")
    @classmethod
    def _strict_amounts(cls, value: Any) -> dict[str, str | list[str]] | None:
        if value is None:
            return None
        normalised = _normalise_amount_arguments(value, "amount_arguments")
        return {k: list(v) for k, v in normalised.items()}

    @field_validator("unclassified_numeric", mode="before")
    @classmethod
    def _strict_unclassified(cls, value: Any) -> UnclassifiedNumericPolicy | None:
        if value is None:
            return None
        return validate_unclassified_numeric(value)


def _reject_duplicate_json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in pairs:
        if key in out:
            raise ValueError(f"duplicate policy key {key!r}")
        out[key] = val
    return out


def _parse_yaml(raw_text: str) -> Any:
    try:
        import yaml
    except ImportError as exc:
        raise ImportError(_YAML_INSTALL_HINT) from exc

    class _NoDuplicateKeySafeLoader(yaml.SafeLoader):  # type: ignore[misc]
        pass

    def _construct_mapping(
        loader: yaml.SafeLoader, node: Any, deep: bool = False
    ) -> dict[Any, Any]:
        mapping: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node, deep=deep)
            if not isinstance(key, str):
                raise ValueError(
                    f"policy mapping keys must be strings, got {key!r}"
                )
            if key in mapping:
                raise ValueError(f"duplicate policy key {key!r}")
            mapping[key] = loader.construct_object(value_node, deep=deep)
        return mapping

    _NoDuplicateKeySafeLoader.add_constructor(
        yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
        _construct_mapping,
    )
    return yaml.load(raw_text, Loader=_NoDuplicateKeySafeLoader)  # noqa: S506


def load_policy(path: str | Path) -> PolicyConfig:
    """Load and strictly validate a YAML or JSON policy file.

    Raises ``FileNotFoundError`` when missing, ``ImportError`` when
    PyYAML is not installed for a YAML file, and ``ValueError`` (or
    Pydantic ``ValidationError``, a ``ValueError`` subclass) for unknown
    keys, duplicate keys, string-encoded numbers, or invalid bounds.
    """
    policy_path = Path(path)
    if not policy_path.is_file():
        raise FileNotFoundError(f"Policy file not found: '{policy_path}'")
    raw_text = policy_path.read_text(encoding="utf-8")
    suffix = policy_path.suffix.lower()
    if suffix == ".json":
        data = json.loads(raw_text, object_pairs_hook=_reject_duplicate_json_pairs)
    elif suffix in (".yaml", ".yml"):
        data = _parse_yaml(raw_text)
    else:
        raise ValueError(
            f"Unsupported policy file extension {suffix!r}; "
            "expected .yaml, .yml, or .json"
        )
    if not isinstance(data, Mapping):
        raise ValueError(
            f"Policy file must contain a mapping/object at top level, "
            f"got {type(data).__name__}"
        )
    return PolicyConfig.model_validate(dict(data))


def build_gate_from_policy(config: PolicyConfig) -> HumanApprovalGate:
    """Compile the approval section of a :class:`PolicyConfig` into a gate."""
    approval = config.approval
    rules = [
        ApprovalRule(
            tool=r.tool,
            argument=r.argument,
            gt=r.gt,
            lt=r.lt,
            equals=r.equals,
            allowed_auth_methods=r.allowed_auth_methods,
        )
        for r in approval.rules
    ]
    merged_amounts: dict[str, str | list[str]] = {}
    if approval.amount_arguments:
        merged_amounts.update(approval.amount_arguments)
    if config.amount_arguments:
        for tool, names in config.amount_arguments.items():
            existing = merged_amounts.get(tool)
            if existing is None:
                merged_amounts[tool] = names
            else:
                seq = [existing] if isinstance(existing, str) else list(existing)
                add = [names] if isinstance(names, str) else list(names)
                merged_amounts[tool] = list(dict.fromkeys(seq + add))
    unclassified = (
        config.unclassified_numeric
        if config.unclassified_numeric is not None
        else (approval.unclassified_numeric or "warn")
    )
    return HumanApprovalGate(
        sensitive_patterns=approval.sensitive_patterns,
        rules=rules,
        max_auth_age_seconds=approval.max_auth_age_seconds,
        require_identity=approval.require_identity,
        allowed_auth_methods=approval.allowed_auth_methods,
        auth_method_amount_threshold=approval.auth_method_amount_threshold,
        auth_method_amount_argument=approval.auth_method_amount_argument,
        amount_arguments=merged_amounts or None,
        unclassified_numeric=unclassified,
        policy_version=config.version,
    )


def build_harness_from_policy(
    config: PolicyConfig,
    *,
    approval_callback: Callable[[ApprovalRequest], bool | ApprovalDecision] | None = None,
    trace: bool | AirframeTracer | None = None,
    budget: BudgetTracker | None = None,
    stall_detector: StallDetector | None = None,
    audit_policy: AuditPolicy | None = None,
) -> Any:
    """Compile a validated :class:`PolicyConfig` into a :class:`Harness`."""
    from airframe.harness import Harness

    allowed: list[str] | _AllowAllTools = (
        ALLOW_ALL_TOOLS
        if config.allowed_tools == "ALLOW_ALL_TOOLS"
        else list(config.allowed_tools)
    )
    gate = build_gate_from_policy(config)
    effective_budget = budget
    if effective_budget is None and config.budget is not None:
        effective_budget = BudgetTracker(
            max_tokens=config.budget.max_tokens,
            max_cost_usd=config.budget.max_cost_usd,
            reservation_ttl_seconds=config.budget.reservation_ttl_seconds,
            pin_ttl_seconds=config.budget.pin_ttl_seconds,
        )
    effective_stall = stall_detector
    if effective_stall is None and config.stall_detector is not None:
        effective_stall = StallDetector(
            stall_threshold=config.stall_detector.stall_threshold,
            cooldown_seconds=config.stall_detector.cooldown_seconds,
        )
    effective_trace = config.trace if trace is None else trace
    effective_audit = config.audit_policy if audit_policy is None else audit_policy
    harness = Harness(
        allowed_tools=allowed,
        approval_gate=gate,
        approval_callback=approval_callback,
        budget=effective_budget,
        estimated_cost_usd=config.estimated_cost_usd,
        trace=effective_trace,
        stall_detector=effective_stall,
        audit_policy=effective_audit,
    )
    return harness
