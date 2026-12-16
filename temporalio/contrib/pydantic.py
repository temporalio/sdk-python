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

import dataclasses
import enum
import functools
import types
import typing
from dataclasses import dataclass
from typing import Any

from pydantic import TypeAdapter
from pydantic_core import SchemaSerializer, to_json
from pydantic_core.core_schema import any_schema

import temporalio.api.common.v1
import temporalio.workflow
from temporalio.converter import (
    CompositePayloadConverter,
    DataConverter,
    DefaultPayloadConverter,
    EncodingPayloadConverter,
    JSONPlainPayloadConverter,
)

_PLAIN_VALUE_TYPES = frozenset({str, int, float, bool, bytes, type(None)})
_UNION_ORIGINS = frozenset({typing.Union, types.UnionType})  # type: ignore[reportDeprecated]


def _is_host_type_hint(type_hint: Any) -> bool:
    """Whether all classes and metadata in ``type_hint`` come from outside the sandbox.

    A wrong True keeps the objects of a sandbox in the shared cache after the
    workflow ends. Thus this check returns False for all forms that it does
    not know.
    """
    if (
        type_hint is Any
        or type_hint is None
        or type_hint is type(None)
        or type_hint is Ellipsis
    ):
        return True
    origin = typing.get_origin(type_hint)
    if origin is None:
        return isinstance(
            type_hint, type
        ) and temporalio.workflow.unsafe.is_host_object(type_hint)
    args = typing.get_args(type_hint)
    if origin is typing.Literal:
        # Use the exact type, because the class of an IntEnum or StrEnum
        # member is a subclass of int or str.
        return all(
            type(arg) in _PLAIN_VALUE_TYPES
            or (
                isinstance(arg, enum.Enum)
                and temporalio.workflow.unsafe.is_host_object(type(arg))
            )
            for arg in args
        )
    if origin is typing.Annotated:
        # Pydantic reads the metadata of Annotated[T, *metadata] to build the
        # adapter, and the adapter keeps references to it.
        return _is_host_type_hint(args[0]) and all(
            _is_plain_metadata(metadata) for metadata in args[1:]
        )
    if origin not in _UNION_ORIGINS and not temporalio.workflow.unsafe.is_host_object(
        origin
    ):
        return False
    return all(_is_host_type_hint(arg) for arg in args)


def _is_plain_metadata(metadata: Any) -> bool:
    """Whether one ``Annotated`` metadata object is safe to keep after a workflow.

    The shared cache keeps each type hint as a key, and each adapter keeps a
    reference to the metadata. If the metadata refers to a sandbox object, the
    cache keeps that sandbox in memory. Thus this check accepts only metadata
    whose full state it can read and confirm.
    """
    # Use the exact type, because a subclass of str or int can come from a
    # sandbox.
    if type(metadata) in _PLAIN_VALUE_TYPES:
        return True
    if isinstance(metadata, type):
        return temporalio.workflow.unsafe.is_host_object(metadata)
    if not temporalio.workflow.unsafe.is_host_object(type(metadata)):
        return False
    # A host class can have an instance whose attributes refer to sandbox
    # objects. Read all attributes. Reject objects with slots or other state
    # that this check cannot read.
    if dataclasses.is_dataclass(metadata):
        values = [getattr(metadata, f.name) for f in dataclasses.fields(metadata)]
        # A dataclass can also keep values in attributes that are not fields.
        values.extend(getattr(metadata, "__dict__", {}).values())
    elif hasattr(metadata, "__dict__") and not hasattr(type(metadata), "__slots__"):
        values = list(vars(metadata).values())
    else:
        return False
    # Accept only plain values. Nested objects, functions, and containers can
    # refer to sandbox objects at any depth.
    return all(type(value) in _PLAIN_VALUE_TYPES for value in values)


@functools.lru_cache(maxsize=4096)
def _shared_type_adapter(type_hint: Any, type_hint_repr: str) -> TypeAdapter[Any]:
    del type_hint_repr
    return TypeAdapter(type_hint)


def _resolve_type_adapter(type_hint: Any) -> TypeAdapter[Any]:
    try:
        # Python treats unions that differ only in member order as equal, but
        # pydantic tries the members in order. The repr keeps the order, so
        # such unions get different entries in the shared cache.
        type_hint_repr = repr(type_hint) if _is_host_type_hint(type_hint) else None
    except Exception:
        # The check reads attributes of user objects. A failure must not stop
        # decoding, so the adapter stays in the cache of this converter only.
        type_hint_repr = None
    if type_hint_repr is None:
        return TypeAdapter(type_hint)
    return _shared_type_adapter(type_hint, type_hint_repr)


def _new_type_adapter_cache(
    maxsize: int | None,
) -> "functools._lru_cache_wrapper[TypeAdapter[Any]]":
    if maxsize == 0:
        return functools.lru_cache(maxsize=0)(TypeAdapter)
    return functools.lru_cache(maxsize=maxsize)(_resolve_type_adapter)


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
            max_cached_type_adapters: Maximum number of type adapters in the
                cache of this converter instance, with least-recently-used
                eviction. Defaults to 1024. If ``None``, this cache has no
                limit. If zero, the converter caches no adapters and does not
                use the shared cache. Each workflow run creates its own
                converter instance, so in a workflow this limit applies to
                each run.

                All converters in the process also share a second cache. The
                shared cache holds adapters only for type hints whose classes
                and metadata come from modules outside the workflow sandbox.
                Thus, cached workflows do not each build their own adapter
                for the same type hint. The shared cache holds at most 4096
                adapters, with least-recently-used eviction. This setting
                does not change that limit. The number of entries depends on
                the number of different type hints that the process decodes,
                not on the number of workflow runs.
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
            _new_type_adapter_cache(max_cached_type_adapters)
        )

    def __getstate__(self) -> dict[str, Any]:
        """Pickle without the type adapter cache, whose wrapper is not picklable."""
        state = self.__dict__.copy()
        state["_type_adapter"] = self._type_adapter.cache_info().maxsize
        return state

    def __setstate__(self, state: dict[str, Any]) -> None:
        """Restore state with an empty type adapter cache."""
        vars(self).update(state)
        self._type_adapter = _new_type_adapter_cache(state["_type_adapter"])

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
            max_cached_type_adapters: Maximum number of type adapters in the
                cache of this converter instance, with least-recently-used
                eviction. Defaults to 1024. If ``None``, this cache has no
                limit. If zero, the converter caches no adapters and does not
                use the shared cache. Refer to
                :py:class:`PydanticJSONPlainPayloadConverter` for the shared
                cache and for the effect of this limit in workflows.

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
