"""A data converter for Pydantic v2.

To use, pass ``pydantic_data_converter`` as the ``data_converter`` argument to
:py:class:`temporalio.client.Client`:

.. code-block:: python

    client = Client(
        data_converter=pydantic_data_converter,
        ...
    )

Pydantic v1 is not supported.
"""

import collections
import enum
import functools
import sys
import threading
import types
import typing
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import TypeAdapter
from pydantic_core import SchemaSerializer, to_json
from pydantic_core.core_schema import any_schema

import temporalio.api.common.v1
from temporalio.converter import (
    CompositePayloadConverter,
    DataConverter,
    DefaultPayloadConverter,
    EncodingPayloadConverter,
    JSONPlainPayloadConverter,
)

# Capture host sys.modules at import time (outside workflow sandboxes, since
# temporalio is a passthrough package) so shareability checks can distinguish
# process-lifetime host types from per-workflow sandbox re-imports even while
# a sandbox's thread-local sys.modules override is active.
_HOST_SYS_MODULES: Mapping[str, types.ModuleType] = sys.modules
_NONE_TYPE: type[Any] = type(None)
_TYPE_ALIAS_TYPE: type[Any] | None = getattr(typing, "TypeAliasType", None)
_UNION_ORIGIN: Any = getattr(typing, "Union")
_SHAREABLE_PRIMITIVES = (bool, int, float, str, bytes)


def _resolve_host_object(module_name: str | None, qualname: str | None) -> Any:
    if not module_name or not qualname or "<locals>" in qualname:
        return None
    host_mod = _HOST_SYS_MODULES.get(module_name)
    if host_mod is None:
        return None
    obj: Any = host_mod
    for attr in qualname.split("."):
        obj = getattr(obj, attr, None)
        if obj is None:
            return None
    return obj


def _is_host_module_type(cls: Any) -> bool:
    if cls is _NONE_TYPE:
        return True
    if not issubclass(type(cls), type):
        return False
    return (
        _resolve_host_object(
            getattr(cls, "__module__", None), getattr(cls, "__qualname__", None)
        )
        is cls
    )


def _is_host_module_object(obj: Any) -> bool:
    return (
        _resolve_host_object(
            getattr(obj, "__module__", None),
            getattr(obj, "__qualname__", None) or getattr(obj, "__name__", None),
        )
        is obj
    )


def _is_shareable_metadata(obj: Any, seen: set[int]) -> bool:
    if obj is None or isinstance(obj, _SHAREABLE_PRIMITIVES):
        return True
    if isinstance(obj, enum.Enum):
        return _is_host_module_type(type(obj))
    if isinstance(obj, types.BuiltinFunctionType):
        return True
    if isinstance(obj, types.FunctionType):
        return _is_host_module_object(obj)
    if (
        issubclass(type(obj), type)
        or typing.get_origin(obj) is not None
        or isinstance(obj, typing.NewType)
        or (_TYPE_ALIAS_TYPE is not None and isinstance(obj, _TYPE_ALIAS_TYPE))
    ):
        return _is_shareable_type_hint(obj, seen)
    obj_id = id(obj)
    if obj_id in seen:
        return True
    seen.add(obj_id)
    if isinstance(obj, (tuple, frozenset)):
        return all(_is_shareable_metadata(item, seen) for item in obj)
    cls = type(obj)
    if not _is_host_module_type(cls):
        return False
    inst_dict = getattr(obj, "__dict__", None)
    slot_names: list[str] = []
    for base in cls.__mro__:
        raw_slots = getattr(base, "__slots__", ())
        if isinstance(raw_slots, str):
            raw_slots = (raw_slots,)
        for slot in raw_slots:
            if slot not in ("__dict__", "__weakref__"):
                slot_names.append(slot)
    if inst_dict is None and not slot_names:
        return cls.__module__ == "builtins"
    if inst_dict is not None:
        if not all(_is_shareable_metadata(v, seen) for v in inst_dict.values()):
            return False
    for slot in slot_names:
        sentinel = object()
        val = getattr(obj, slot, sentinel)
        if val is not sentinel and not _is_shareable_metadata(val, seen):
            return False
    return True


def _is_shareable_type_hint(hint: Any, seen: set[int] | None = None) -> bool:
    """Return True only when every type/object in ``hint`` lives in host modules.

    Sandbox-local re-imported classes, restricted proxies, forward references,
    and dynamically created classes return False so they remain confined to
    their per-workflow converter cache and can be garbage-collected on eviction.
    """
    if hint is Any or hint is None or hint is _NONE_TYPE or hint is Ellipsis:
        return True
    if isinstance(hint, (str, typing.ForwardRef)):
        return False
    if seen is None:
        seen = set()
    hint_id = id(hint)
    if hint_id in seen:
        return True
    seen.add(hint_id)

    origin = typing.get_origin(hint)
    if origin is not None:
        args = typing.get_args(hint)
        if origin is typing.Annotated:
            if not args or not _is_shareable_type_hint(args[0], seen):
                return False
            return all(_is_shareable_metadata(meta, seen) for meta in args[1:])
        if origin is typing.Literal:
            return all(
                arg is None
                or isinstance(arg, _SHAREABLE_PRIMITIVES)
                or (isinstance(arg, enum.Enum) and _is_host_module_type(type(arg)))
                for arg in args
            )
        if origin is _UNION_ORIGIN or origin is types.UnionType:
            return all(_is_shareable_type_hint(arg, seen) for arg in args)
        if not _is_shareable_type_hint(origin, seen):
            return False
        for arg in args:
            if isinstance(arg, list):
                if not all(_is_shareable_type_hint(item, seen) for item in arg):
                    return False
            elif not _is_shareable_type_hint(arg, seen):
                return False
        return True

    if issubclass(type(hint), type):
        return _is_host_module_type(hint)

    if isinstance(hint, typing.NewType):
        return _is_host_module_object(hint) and _is_shareable_type_hint(
            hint.__supertype__, seen
        )

    if _TYPE_ALIAS_TYPE is not None and isinstance(hint, _TYPE_ALIAS_TYPE):
        return _is_host_module_object(hint) and _is_shareable_type_hint(
            hint.__value__, seen
        )

    return False


class _SharedTypeAdapterCache:
    """Thread-safe bounded LRU cache shared across a worker's converters."""

    def __init__(self, maxsize: int | None) -> None:
        self._maxsize = maxsize
        self._entries: collections.OrderedDict[Any, TypeAdapter[Any]] = (
            collections.OrderedDict()
        )
        self._lock = threading.RLock()

    def get(self, key: Any) -> TypeAdapter[Any] | None:
        with self._lock:
            adapter = self._entries.get(key)
            if adapter is not None:
                self._entries.move_to_end(key)
            return adapter

    def get_or_create(
        self, key: Any, factory: Callable[[Any], TypeAdapter[Any]]
    ) -> TypeAdapter[Any]:
        with self._lock:
            adapter = self._entries.get(key)
            if adapter is not None:
                self._entries.move_to_end(key)
                return adapter
            adapter = factory(key)
            self._entries[key] = adapter
            if self._maxsize is not None and len(self._entries) > self._maxsize:
                self._entries.popitem(last=False)
            return adapter

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


# Note that in addition to the implementation in this module, _RestrictedProxy
# implements __get_pydantic_core_schema__ so that pydantic unwraps proxied types.


@dataclass
class ToJsonOptions:
    """Options for converting to JSON with pydantic.

    ``by_alias`` defaults to ``True`` so the options path keeps the same wire
    format as the default converter, which follows ``pydantic_core.to_json``.
    Set it to ``False`` to serialize under field names instead. Models whose
    fields use ``serialization_alias`` without an alias that validation
    accepts need ``False`` to round-trip, since ``validate_json`` never reads
    serialization aliases.
    """

    exclude_unset: bool = False
    by_alias: bool = True


class PydanticJSONPlainPayloadConverter(EncodingPayloadConverter):
    """Pydantic JSON payload converter.

    Supports conversion of all types supported by Pydantic to and from JSON.

    In addition to Pydantic models, these include all `json.dump`-able types,
    various non-`json.dump`-able standard library types such as dataclasses,
    types from the datetime module, sets, UUID, etc, and custom types composed
    of any of these.

    Pickling preserves the cache size limit but excludes cached type adapters.

    See https://docs.pydantic.dev/latest/api/standard_library_types/
    """

    def __init__(
        self,
        to_json_options: ToJsonOptions | None = None,
        *,
        max_cached_type_adapters: int | None = 1024,
    ) -> None:
        """Create a new payload converter.

        Args:
            to_json_options: Options for serializing values to JSON.
            max_cached_type_adapters: Maximum number of type adapters to
                cache, with least-recently-used eviction. Defaults to 1024.
                If ``None``, the cache is unbounded. If zero, caching is
                disabled. Inside a workflow worker, adapters for host-module
                (passthrough) type hints are shared across cached workflow
                instances up to this bound, while sandbox-local and dynamic
                type hints stay confined to each workflow's converter cache.
        """
        if max_cached_type_adapters is not None and max_cached_type_adapters < 0:
            raise ValueError("max_cached_type_adapters cannot be negative")
        # Match the defaults of pydantic_core.to_json so that the options only
        # change what they control
        self._schema_serializer = SchemaSerializer(
            any_schema(), config={"ser_json_inf_nan": "constants"}
        )
        self._to_json_options = to_json_options
        self._type_adapter: functools._lru_cache_wrapper[TypeAdapter[Any]] = (
            functools.lru_cache(maxsize=max_cached_type_adapters)(TypeAdapter)
        )
        self._shared_type_adapter: _SharedTypeAdapterCache | None = None

    def _attach_shared_type_adapter_cache(self, worker_caches: dict[Any, Any]) -> None:
        """Attach a worker-scoped cache for host/passthrough type hints."""
        maxsize = self._type_adapter.cache_info().maxsize
        if maxsize == 0:
            return
        key = (type(self), maxsize)
        cache = worker_caches.get(key)
        if cache is None:
            cache = worker_caches.setdefault(key, _SharedTypeAdapterCache(maxsize))
        self._shared_type_adapter = cache

    def __getstate__(self) -> dict[str, Any]:
        """Pickle without the type adapter cache, whose wrapper is not picklable."""
        state = self.__dict__.copy()
        state["_type_adapter"] = self._type_adapter.cache_info().maxsize
        state.pop("_shared_type_adapter", None)
        return state

    def __setstate__(self, state: dict[str, Any]) -> None:
        """Restore state with an empty type adapter cache."""
        vars(self).update(state)
        self._type_adapter = functools.lru_cache(maxsize=state["_type_adapter"])(
            TypeAdapter
        )
        self._shared_type_adapter = None

    @property
    def encoding(self) -> str:
        """See base class."""
        return "json/plain"

    def to_payload(self, value: Any) -> temporalio.api.common.v1.Payload | None:
        """See base class.

        Uses ``pydantic_core.to_json`` to serialize ``value`` to JSON.

        See
        https://docs.pydantic.dev/latest/api/pydantic_core/#pydantic_core.to_json.
        """
        data = (
            self._schema_serializer.to_json(
                value,
                by_alias=self._to_json_options.by_alias,
                exclude_unset=self._to_json_options.exclude_unset,
            )
            if self._to_json_options
            else to_json(value)
        )
        return temporalio.api.common.v1.Payload(
            metadata={"encoding": self.encoding.encode()}, data=data
        )

    def from_payload(
        self,
        payload: temporalio.api.common.v1.Payload,
        type_hint: type | None = None,
    ) -> Any:
        """See base class.

        Uses ``pydantic.TypeAdapter.validate_json`` to construct an
        instance of the type specified by ``type_hint`` from the JSON payload.
        Type adapters are cached per hashable type hint; see
        ``max_cached_type_adapters`` on the constructor.

        See
        https://docs.pydantic.dev/latest/api/type_adapter/#pydantic.type_adapter.TypeAdapter.validate_json.
        """
        _type_hint = type_hint if type_hint is not None else Any
        type_adapter: TypeAdapter[Any]
        shared = self._shared_type_adapter
        if shared is not None:
            try:
                cached = shared.get(_type_hint)
                if cached is not None:
                    return cached.validate_json(payload.data)
                if _is_shareable_type_hint(_type_hint):
                    type_adapter = shared.get_or_create(_type_hint, TypeAdapter)
                    return type_adapter.validate_json(payload.data)
            except TypeError:
                # Distinguish an unhashable hint (bypass both caches) from a
                # TypeError raised while constructing the adapter (re-raise).
                try:
                    hash(_type_hint)
                except TypeError:
                    return TypeAdapter(_type_hint).validate_json(payload.data)
                raise
        try:
            type_adapter = self._type_adapter(_type_hint)
        except TypeError:
            # Distinguish an unhashable hint (bypass the cache) from a
            # TypeError raised while constructing the adapter (re-raise).
            try:
                hash(_type_hint)
            except TypeError:
                type_adapter = TypeAdapter(_type_hint)
            else:
                raise
        return type_adapter.validate_json(payload.data)


class PydanticPayloadConverter(CompositePayloadConverter):
    """Payload converter for payloads containing pydantic model instances.

    JSON conversion is replaced with a converter that uses
    :py:class:`PydanticJSONPlainPayloadConverter`.
    """

    def __init__(
        self,
        to_json_options: ToJsonOptions | None = None,
        *,
        max_cached_type_adapters: int | None = 1024,
    ) -> None:
        """Initialize object.

        Args:
            to_json_options: Options for serializing values to JSON.
            max_cached_type_adapters: Maximum number of type adapters to
                cache, with least-recently-used eviction. Defaults to 1024.
                If ``None``, the cache is unbounded. If zero, caching is
                disabled.

                To configure this through a :py:class:`DataConverter`, use a
                nullary subclass as the payload converter class::

                    class MyPayloadConverter(PydanticPayloadConverter):
                        def __init__(self) -> None:
                            super().__init__(max_cached_type_adapters=128)

                    my_data_converter = DataConverter(
                        payload_converter_class=MyPayloadConverter
                    )
        """
        json_payload_converter = PydanticJSONPlainPayloadConverter(
            to_json_options,
            max_cached_type_adapters=max_cached_type_adapters,
        )
        super().__init__(
            *(
                c
                if not isinstance(c, JSONPlainPayloadConverter)
                else json_payload_converter
                for c in DefaultPayloadConverter.default_encoding_payload_converters
            )
        )


pydantic_data_converter = DataConverter(
    payload_converter_class=PydanticPayloadConverter
)
"""Pydantic data converter.

Supports conversion of all types supported by Pydantic to and from JSON.

In addition to Pydantic models, these include all `json.dump`-able types,
various non-`json.dump`-able standard library types such as dataclasses,
types from the datetime module, sets, UUID, etc, and custom types composed
of any of these.

To use, pass as the ``data_converter`` argument of :py:class:`temporalio.client.Client`
"""
