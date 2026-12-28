"""Tool Registry: zero-decorator introspection and Pydantic schema generation for workflow tools."""

from __future__ import annotations

import ast
import asyncio
import contextvars
import importlib.util
import inspect
import json
import logging
import sys
import threading
import typing
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, create_model

from airframe.governance.errors import validate_str_collection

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



async def run_in_daemon_thread(
    fn: Callable[..., Any], *args: Any,
    _pending_kind: str = "tool", **kwargs: Any,
) -> Any:
    """Run a sync callable off the event loop on a daemon thread.

    ``asyncio.to_thread`` uses the loop's executor: non-daemon
    threads that delay interpreter/asyncio shutdown while an
    orphaned (cancelled-away-from) tool keeps running (#70).
    A daemon thread cannot hold the process hostage.

    On cancellation the thread keeps running (it cannot be
    killed); the pending future is attached to the CancelledError
    as ``_airframe_pending_future`` so the caller can hold budget
    settlement until the worker outcome is known instead of
    refunding spend that is still happening.
    """
    loop = asyncio.get_running_loop()
    future: asyncio.Future[Any] = loop.create_future()

    def _complete(result: Any, error: BaseException | None) -> None:
        if future.done():
            return
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(result)

    def _run() -> None:
        try:
            result = fn(*args, **kwargs)
        except BaseException as err:  # noqa: BLE001 - propagated
            error: BaseException | None = err
            result = None
        else:
            error = None
        try:
            loop.call_soon_threadsafe(_complete, result, error)
        except RuntimeError:
            pass  # loop closed; nobody is waiting any more

    ctx = contextvars.copy_context()
    threading.Thread(
        target=lambda: ctx.run(_run),
        name="airframe-sync-tool", daemon=True,
    ).start()
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError as err:
        # Retrieve the eventual exception even if nobody settles
        # from it, so it never logs as never-retrieved.
        future.add_done_callback(
            lambda f: None if f.cancelled() else f.exception()
        )
        err._airframe_pending_future = future  # type: ignore[attr-defined]
        err._airframe_pending_kind = _pending_kind  # type: ignore[attr-defined]
        raise


def is_async_callable(fn: Callable[..., Any]) -> bool:
    """True for async functions and objects with async ``__call__``."""
    if inspect.iscoroutinefunction(fn):
        return True
    call = getattr(type(fn), "__call__", None)
    return inspect.iscoroutinefunction(call)


@dataclass
class RegisteredTool:
    """In-memory binding of a ToolSpec, runtime callable, and Pydantic validation model."""

    spec: ToolSpec
    fn: Callable[..., Any]
    args_model: type[BaseModel]
    # Args-model field name -> real parameter name, for parameters
    # Pydantic cannot use verbatim (``_private`` becomes a private
    # attribute, ``model_dump`` is a protected namespace). Those are
    # modelled under an internal name with the real name as alias.
    field_aliases: dict[str, str] = field(default_factory=dict)
    # Defaulted non-JSON injected dependencies excluded from the args
    # model. Agent-supplied values for these names must never
    # override the injected default, even on a ``**kwargs`` tool.
    protected_params: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        # Copy mutable state so caller-side mutation cannot alias in.
        self.field_aliases = dict(self.field_aliases)
        self.protected_params = frozenset(self.protected_params)

    def coerce_arguments(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Validate/coerce raw arguments exactly as execution will.

        The one coercion path (#61): ``Harness.check`` and the runner
        both use this, so a dry run can never disagree with the call
        (nested models stay models; Decimal stays Decimal).
        Raises the Pydantic validation error on invalid input.
        """
        if not isinstance(arguments, dict):
            raise TypeError(
                f"arguments for tool {self.spec.name!r} must be a dict, "
                f"got {type(arguments).__name__}"
            )
        protected_found: list[str] = []
        for raw_key in arguments:
            if not isinstance(raw_key, str):
                continue
            canon_key = "".join(
                ch for ch in unicodedata.normalize("NFKC", raw_key)
                if unicodedata.category(ch) != "Cf"
            ).strip()
            if raw_key in self.protected_params or canon_key in self.protected_params:
                protected_found.append(raw_key)
        if protected_found:
            protected = sorted(set(protected_found))
            raise ValueError(
                f"argument(s) {protected} for tool {self.spec.name!r} "
                "are injected dependencies and cannot be supplied by "
                "the caller"
            )
        model = self.args_model(**arguments)
        # Read __dict__, not getattr: a parameter named e.g.
        # ``model_dump``/``copy`` must yield the supplied value,
        # never the BaseModel method it shadows.
        values = model.__dict__
        call_kwargs = {
            self.field_aliases.get(name, name): values[name]
            for name in type(model).model_fields
            if name in values
        }
        for key, value in (model.__pydantic_extra__ or {}).items():
            if key not in self.protected_params:
                call_kwargs[key] = value
        return call_kwargs

    async def invoke(self, call_kwargs: dict[str, Any]) -> Any:
        """Call the tool, binding parameters by name to prevent positional shift (#106).

        Leaves ``POSITIONAL_OR_KEYWORD`` parameters as keywords whenever no
        non-empty ``*args`` is supplied, so skipping a protected injected
        dependency or optional parameter can never shift ``amount`` into a
        different slot. Fails closed if a parameter is omitted before a later
        positional-only argument or non-empty ``*args``.
        """
        kwargs = dict(call_kwargs)
        positional: list[Any] = []
        try:
            params: list[inspect.Parameter] = list(
                inspect.signature(self.fn).parameters.values()
            )
        except (TypeError, ValueError):
            params = []

        var_pos_param = next(
            (p for p in params if p.kind is inspect.Parameter.VAR_POSITIONAL),
            None,
        )
        var_pos_values: tuple[Any, ...] = ()
        if var_pos_param is not None:
            raw_var = kwargs.pop(var_pos_param.name, ()) or ()
            var_pos_values = tuple(raw_var)

        if var_pos_param is not None and var_pos_values:
            # Passing non-empty *args requires every preceding positional slot
            # to be filled in exact signature order; never skip a missing
            # (e.g. protected) parameter and shift subsequent values into it.
            for param in params:
                if param.kind is inspect.Parameter.VAR_POSITIONAL:
                    positional.extend(var_pos_values)
                    break
                if param.kind in (
                    inspect.Parameter.POSITIONAL_ONLY,
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                ):
                    if param.name not in kwargs:
                        raise ValueError(
                            f"cannot unpack *{var_pos_param.name} for tool "
                            f"{self.spec.name!r} because preceding parameter "
                            f"{param.name!r} is omitted (would shift positional binding)"
                        )
                    positional.append(kwargs.pop(param.name))
        else:
            missing_pos_only: str | None = None
            for param in params:
                if param.kind is inspect.Parameter.POSITIONAL_ONLY:
                    if param.name in kwargs:
                        if missing_pos_only is not None:
                            raise ValueError(
                                f"cannot pass positional-only parameter "
                                f"{param.name!r} for tool {self.spec.name!r} "
                                f"because preceding parameter {missing_pos_only!r} "
                                "is omitted (would shift positional binding)"
                            )
                        positional.append(kwargs.pop(param.name))
                    else:
                        missing_pos_only = param.name
                # Leave POSITIONAL_OR_KEYWORD in kwargs so Python binds strictly
                # by name — omitting a protected/default param can never shift it.

        if is_async_callable(self.fn):
            output = self.fn(*positional, **kwargs)
        else:
            # Sync tools run in a daemon worker thread: a slow/
            # blocking tool must not freeze the event loop, and
            # an orphaned thread must not delay shutdown.
            # Cancellation propagates with the pending future
            # attached; the thread may still complete its side
            # effect, so settlement waits for its outcome (#70).
            output = await run_in_daemon_thread(
                self.fn, *positional, **kwargs
            )
        if inspect.isawaitable(output):
            output = await output
        return output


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


def _needs_alias(param_name: str) -> bool:
    """True if Pydantic cannot model this parameter name verbatim.

    Leading-underscore names become private attributes (silently
    ungoverned), ``model_*`` names hit the protected namespace, and
    names shadowing BaseModel members (``copy``, ``schema``...) are
    ambiguous under attribute access.
    """
    return (
        param_name.startswith("_")
        or param_name.startswith("model_")
        or hasattr(BaseModel, param_name)
    )


def _build_args_model(
    tool_name: str, fn: Callable[..., Any]
) -> tuple[type[BaseModel], list[str], dict[str, str], frozenset[str]]:
    """Build a Pydantic args validation model from a Python function's signature."""
    try:
        hints = typing.get_type_hints(fn)
    except Exception:
        try:
            # Callable instance: hints live on __call__.
            hints = typing.get_type_hints(type(fn).__call__)
        except Exception:
            logger.warning(
                "get_type_hints failed for tool %r; falling back to raw "
                "annotations", tool_name, exc_info=True,
            )
            hints = {}

    sig = inspect.signature(fn)
    fields: dict[str, Any] = {}
    required_params: list[str] = []
    field_aliases: dict[str, str] = {}
    protected_params: set[str] = set()
    has_var_keyword = any(
        param.kind is inspect.Parameter.VAR_KEYWORD
        for param in sig.parameters.values()
    )

    def add_field(param_name: str, annotation: Any, default: Any) -> None:
        if not _needs_alias(param_name):
            fields[param_name] = (annotation, default)
            return
        internal = f"airframe_param_{param_name.lstrip('_') or 'value'}"
        suffix = 2
        while internal in fields or internal in sig.parameters:
            internal = f"airframe_param_{param_name.lstrip('_') or 'value'}_{suffix}"
            suffix += 1
        field_aliases[internal] = param_name
        fields[internal] = (
            annotation,
            Field(default, alias=param_name),
        )

    for param_name, param in sig.parameters.items():
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            continue
        if param.kind is inspect.Parameter.VAR_POSITIONAL:
            # Governable: *args arrive as one tuple field and are
            # reconstructed positionally at invocation.
            add_field(param_name, tuple[Any, ...], ())
            continue

        ann = hints.get(param_name, param.annotation)
        if ann is inspect.Parameter.empty:
            ann = Any
        elif isinstance(ann, str):
            # Unresolved forward reference (e.g. a locally-defined
            # model under `from __future__ import annotations`):
            # validate as Any rather than crash on first use.
            try:
                globals_ns = getattr(fn, "__globals__", None) or getattr(
                    type(fn).__call__, "__globals__", {}
                )
                ann = eval(ann, globals_ns)  # noqa: S307 - own annotation
            except Exception:
                logger.warning(
                    "could not resolve annotation %r for %s.%s; "
                    "validating as Any", ann, tool_name, param_name,
                    exc_info=True,
                )
                ann = Any

        # Skip non-JSON-serializable injected dependencies with defaults (e.g. client: AsyncClient | None = None).
        # Record them as protected: an agent-supplied extra argument
        # with the same name must not override the injected default
        # (on a **kwargs tool it would otherwise flow straight in).
        if param.default is not inspect.Parameter.empty and not _is_json_schema_friendly(ann):
            protected_params.add(param_name)
            continue

        if param.default is inspect.Parameter.empty:
            add_field(param_name, ann, ...)
            required_params.append(param_name)
        else:
            add_field(param_name, ann, param.default)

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
    try:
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
    except Exception as exc:
        raise ValueError(
            f"cannot build argument model for tool {tool_name!r} "
            f"(parameters: {sorted(sig.parameters)}): {exc}"
        ) from exc
    try:
        model_cls.model_rebuild(_types_namespace=namespace)
    except Exception:
        logger.warning(
            "args model rebuild failed for tool %r; validation may "
            "defer to first use", tool_name, exc_info=True,
        )
    return model_cls, required_params, field_aliases, frozenset(protected_params)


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
        tool_name: str = name or getattr(fn, "__name__", type(fn).__name__)
        if tool_name in self._tools and not overwrite:
            raise ValueError(f"Tool '{tool_name}' is already registered.")

        doc = inspect.getdoc(fn) or ""
        desc = description if description is not None else (doc.splitlines()[0] if doc else "")

        (
            args_model, required_params, field_aliases, protected_params,
        ) = _build_args_model(tool_name, fn)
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
            is_async=is_async_callable(fn),
            required_params=required_params,
            input_schema=input_schema,
        )
        self._tools[tool_name] = RegisteredTool(
            spec=spec, fn=fn, args_model=args_model,
            field_aliases=field_aliases,
            protected_params=protected_params,
        )
        # Deep copy: mutating the returned spec must not rewrite
        # the registry's own metadata/schema.
        return spec.model_copy(deep=True)

    def load_from_file(
        self,
        file_path: str | Path,
        default_phase: ToolPhase = "execution",
        allowed_names: list[str] | None = None,
        overwrite: bool = False,
    ) -> list[ToolSpec]:
        """Dynamically import a tools.py file and register its top-level public functions.

        Fails loudly instead of silently overwriting: duplicate
        top-level definitions in the file, names already registered
        (unless ``overwrite=True``), and ``allowed_names`` entries
        that name no loadable function all raise, and a failed load
        registers nothing.
        """
        allowed: list[str] | None = None
        if allowed_names is not None:
            # Bare string would substring-match (allowed_names="pay"
            # loads pay* tools): reject like other policy lists.
            allowed = list(dict.fromkeys(validate_str_collection(
                allowed_names, "allowed_names"
            )))
        path = Path(file_path).resolve()
        if not path.is_file():
            raise FileNotFoundError(f"Tools module not found at '{path}'")

        # Duplicate top-level defs: the module namespace keeps only
        # the last, so the earlier tool would vanish silently.
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, SyntaxError, ValueError) as exc:
            raise ImportError(
                f"Failed to load tools module '{path}': "
                f"{type(exc).__name__}: {exc}"
            ) from exc
        defined: list[str] = [
            node.name for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and not node.name.startswith("_")
            and (allowed is None or node.name in allowed)
        ]
        duplicates = sorted({n for n in defined if defined.count(n) > 1})
        if duplicates:
            raise ValueError(
                f"tools module '{path}' defines {duplicates} more "
                "than once; refusing to silently keep only the last "
                "definition"
            )

        # Unique module name per load: reloading a changed file (or
        # two same-stem files) must not collide in sys.modules.
        module_name = (
            f"airframe_dynamic_tools_{path.stem}_{uuid.uuid4().hex}"
        )
        spec = importlib.util.spec_from_file_location(module_name, path)
        if spec is None or spec.loader is None:
            raise ImportError(f"Could not create module spec for '{path}'")

        module = importlib.util.module_from_spec(spec)
        # Register before exec: dataclasses/typing in the file look
        # their module up in sys.modules during class creation.
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        except Exception as exc:
            sys.modules.pop(module_name, None)
            raise ImportError(
                f"Failed to load tools module '{path}': "
                f"{type(exc).__name__}: {exc}"
            ) from exc

        candidates: dict[str, Any] = {}
        for attr_name, obj in inspect.getmembers(module, inspect.isfunction):
            if attr_name.startswith("_"):
                continue
            if getattr(obj, "__module__", None) != module.__name__:
                continue
            if allowed is not None and attr_name not in allowed:
                continue
            candidates[attr_name] = obj

        if allowed is not None:
            missing = [n for n in allowed if n not in candidates]
            if missing:
                raise ValueError(
                    f"allowed_names {missing} do not name loadable "
                    f"public functions in '{path}'"
                )
        already = sorted(n for n in candidates if n in self._tools)
        if already and not overwrite:
            raise ValueError(
                f"tool(s) {already} from '{path}' are already "
                "registered; pass overwrite=True to replace them"
            )

        # Atomic: a registration failure mid-file restores the
        # registry exactly as it was.
        previous = {
            n: self._tools[n] for n in candidates if n in self._tools
        }
        loaded_specs: list[ToolSpec] = []
        try:
            for attr_name, obj in candidates.items():
                loaded_specs.append(self.register(
                    obj, name=attr_name, phase=default_phase,
                    overwrite=overwrite,
                ))
        except Exception:
            for attr_name in candidates:
                if attr_name in previous:
                    self._tools[attr_name] = previous[attr_name]
                else:
                    self._tools.pop(attr_name, None)
            raise
        return loaded_specs

    def get(self, name: str) -> RegisteredTool:
        """Retrieve a RegisteredTool by name."""
        if name not in self._tools:
            raise ToolNotFoundError(f"Tool '{name}' is not registered.")
        return self._tools[name]

    def unregister(self, name: str) -> bool:
        """Remove a tool registration; True if one was present.

        Used by the MCP adapter's LRU registration cache: an
        evicted name re-registers on its next call (#70 round 7).
        """
        return self._tools.pop(name, None) is not None

    def __contains__(self, name: str) -> bool:
        return name in self._tools

    def list_specs(self, names: list[str] | None = None) -> list[ToolSpec]:
        """Return ToolSpec metadata for all tools or a filtered whitelist."""
        if names is not None:
            names = list(validate_str_collection(names, "names"))
        if names is None:
            return [
                entry.spec.model_copy(deep=True)
                for entry in self._tools.values()
            ]
        missing = [n for n in names if n not in self._tools]
        if missing:
            logger.warning(
                "list_specs: unknown tool names ignored: %s", missing
            )
        return [
            self.get(n).spec.model_copy(deep=True)
            for n in names if n in self._tools
        ]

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
