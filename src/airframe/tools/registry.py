"""Tool Registry: zero-decorator introspection and Pydantic schema generation for workflow tools."""

from __future__ import annotations

import importlib.util
import inspect
import json
import logging
import typing
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, create_model

ToolPhase = Literal["discovery", "execution", "verification"]

logger = logging.getLogger(__name__)


class ToolNotFoundError(KeyError):
    """Raised when a requested tool name is not registered."""
    pass


class ToolSpec(BaseModel):
    """Serializable metadata and JSON schema describing an executable tool."""

    name: str
    description: str = ""
    phase: ToolPhase = "execution"
    is_async: bool = False
    required_params: list[str] = Field(default_factory=list)
    input_schema: dict[str, Any] = Field(default_factory=dict)


@dataclass
class RegisteredTool:
    """In-memory binding of a ToolSpec, runtime callable, and Pydantic validation model."""

    spec: ToolSpec
    fn: Callable[..., Any]
    args_model: type[BaseModel]

    def coerce_arguments(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Validate/coerce raw arguments exactly as execution will.

        The one coercion path (#61): ``Harness.check`` and the runner
        both use this, so a dry run can never disagree with the call
        (nested models stay models; Decimal stays Decimal).
        Raises the Pydantic validation error on invalid input.
        """
        model = self.args_model(**arguments)
        call_kwargs = {
            name: getattr(model, name) for name in type(model).model_fields
        }
        call_kwargs.update(model.__pydantic_extra__ or {})
        return call_kwargs


def _is_json_schema_friendly(annotation: Any) -> bool:
    """True if Pydantic can validate/JSON-schema this annotation.

    Literal[...] must not be skipped: a defaulted Literal parameter
    dropped from the args model accepts any value via extra args.
    """
    if annotation is inspect.Parameter.empty or annotation is Any:
        return True
    origin = typing.get_origin(annotation)
    if origin is Literal:
        return True
    if origin is not None:
        args = typing.get_args(annotation)
        return all(_is_json_schema_friendly(a) for a in args if a is not type(None))
    if annotation in (
        str, int, float, bool, list, dict, type(None),
        datetime, date, Decimal, UUID,
    ):
        return True
    if isinstance(annotation, type) and issubclass(
        annotation, (BaseModel, Enum)
    ):
        return True
    return False


def _build_args_model(tool_name: str, fn: Callable[..., Any]) -> tuple[type[BaseModel], list[str]]:
    """Build a Pydantic args validation model from a Python function's signature."""
    try:
        hints = typing.get_type_hints(fn)
    except Exception:
        logger.warning(
            "get_type_hints failed for tool %r; falling back to raw "
            "annotations", tool_name, exc_info=True,
        )
        hints = {}

    sig = inspect.signature(fn)
    fields: dict[str, Any] = {}
    required_params: list[str] = []
    has_var_keyword = any(
        param.kind is inspect.Parameter.VAR_KEYWORD
        for param in sig.parameters.values()
    )

    for param_name, param in sig.parameters.items():
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue

        ann = hints.get(param_name, param.annotation)
        if ann is inspect.Parameter.empty:
            ann = Any
        elif isinstance(ann, str):
            # Unresolved forward reference (e.g. a locally-defined
            # model under `from __future__ import annotations`):
            # validate as Any rather than crash on first use.
            try:
                ann = eval(ann, fn.__globals__)  # noqa: S307 - own annotation
            except Exception:
                logger.warning(
                    "could not resolve annotation %r for %s.%s; "
                    "validating as Any", ann, tool_name, param_name,
                    exc_info=True,
                )
                ann = Any

        # Skip non-JSON-serializable injected dependencies with defaults (e.g. client: AsyncClient | None = None)
        if param.default is not inspect.Parameter.empty and not _is_json_schema_friendly(ann):
            continue

        if param.default is inspect.Parameter.empty:
            fields[param_name] = (ann, ...)
            required_params.append(param_name)
        else:
            fields[param_name] = (ann, param.default)

    # Locally-defined nested models need a rebuild namespace, or
    # Pydantic defers and fails on first use.
    namespace: dict[str, Any] = {}
    for ann, _default in fields.values():
        stack = [ann]
        while stack:
            item = stack.pop()
            if isinstance(item, type):
                namespace[item.__name__] = item
            stack.extend(typing.get_args(item))
    model_cls = create_model(
        f"{tool_name}_Args",
        # Unknown arguments are a validation error, not a pass-through,
        # unless the tool itself accepts **kwargs.
        __config__=ConfigDict(
            arbitrary_types_allowed=True,
            extra="allow" if has_var_keyword else "forbid",
        ),
        **fields,
    )
    try:
        model_cls.model_rebuild(_types_namespace=namespace)
    except Exception:
        logger.warning(
            "args model rebuild failed for tool %r; validation may "
            "defer to first use", tool_name, exc_info=True,
        )
    return model_cls, required_params


class ToolRegistry:
    """Registry storing discoverable tools and generating LLM-ready schemas."""

    def __init__(self) -> None:
        self._tools: dict[str, RegisteredTool] = {}

    def register(
        self,
        fn: Callable[..., Any],
        name: str | None = None,
        description: str | None = None,
        phase: ToolPhase = "execution",
        overwrite: bool = False,
    ) -> ToolSpec:
        """Register a sync or async Python function as an executable tool."""
        tool_name = name or fn.__name__
        if tool_name in self._tools and not overwrite:
            raise ValueError(f"Tool '{tool_name}' is already registered.")

        doc = inspect.getdoc(fn) or ""
        desc = description if description is not None else (doc.splitlines()[0] if doc else "")

        args_model, required_params = _build_args_model(tool_name, fn)
        try:
            input_schema = args_model.model_json_schema()
        except Exception:
            # Locally-defined nested models validate fine but cannot
            # always render JSON schema; never fail registration —
            # but say so, don't swallow it (#61).
            logger.warning(
                "JSON schema generation failed for tool %r; "
                "registering with empty input_schema", tool_name,
                exc_info=True,
            )
            input_schema = {}

        spec = ToolSpec(
            name=tool_name,
            description=desc,
            phase=phase,
            is_async=inspect.iscoroutinefunction(fn),
            required_params=required_params,
            input_schema=input_schema,
        )
        self._tools[tool_name] = RegisteredTool(spec=spec, fn=fn, args_model=args_model)
        return spec

    def load_from_file(
        self,
        file_path: str | Path,
        default_phase: ToolPhase = "execution",
        allowed_names: list[str] | None = None,
    ) -> list[ToolSpec]:
        """Dynamically import a tools.py file and register its top-level public functions."""
        path = Path(file_path).resolve()
        if not path.is_file():
            raise FileNotFoundError(f"Tools module not found at '{path}'")

        module_name = f"airframe_dynamic_tools_{path.parent.name.replace('-', '_')}_{path.stem}"
        spec = importlib.util.spec_from_file_location(module_name, path)
        if spec is None or spec.loader is None:
            raise ImportError(f"Could not create module spec for '{path}'")

        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        loaded_specs: list[ToolSpec] = []
        for attr_name, obj in inspect.getmembers(module, inspect.isfunction):
            if attr_name.startswith("_"):
                continue
            if getattr(obj, "__module__", None) != module.__name__:
                continue
            if allowed_names is not None and attr_name not in allowed_names:
                continue
            tool_spec = self.register(obj, name=attr_name, phase=default_phase, overwrite=True)
            loaded_specs.append(tool_spec)

        return loaded_specs

    def get(self, name: str) -> RegisteredTool:
        """Retrieve a RegisteredTool by name."""
        if name not in self._tools:
            raise ToolNotFoundError(f"Tool '{name}' is not registered.")
        return self._tools[name]

    def __contains__(self, name: str) -> bool:
        return name in self._tools

    def list_specs(self, names: list[str] | None = None) -> list[ToolSpec]:
        """Return ToolSpec metadata for all tools or a filtered whitelist."""
        if names is None:
            return [entry.spec for entry in self._tools.values()]
        missing = [n for n in names if n not in self._tools]
        if missing:
            logger.warning(
                "list_specs: unknown tool names ignored: %s", missing
            )
        return [self.get(n).spec for n in names if n in self._tools]

    def to_prompt_schema(self, names: list[str] | None = None) -> str:
        """Render registered tool specifications as compact JSON for model prompts."""
        specs = [
            {
                "name": s.name,
                "description": s.description,
                "parameters": s.input_schema,
            }
            for s in self.list_specs(names)
        ]
        return json.dumps(specs, indent=2)
