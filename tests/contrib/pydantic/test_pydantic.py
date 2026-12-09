import dataclasses
import datetime
import os
import pathlib
import pickle
import typing
import uuid

import pydantic
import pytest
from pydantic import BaseModel, Field, ValidationError

import temporalio.contrib.pydantic
from temporalio.client import Client
from temporalio.contrib.pydantic import (
    PydanticJSONPlainPayloadConverter,
    PydanticPayloadConverter,
    pydantic_data_converter,
)
from temporalio.worker import Worker
from temporalio.worker.workflow_sandbox._restrictions import (
    RestrictionContext,
    SandboxMatcher,
    _RestrictedProxy,
)
from tests.contrib.pydantic.activities import (
    misc_objects_activity,
    pydantic_objects_activity,
)
from tests.contrib.pydantic.models import (
    PydanticModels,
    PydanticModelWithStrictField,
    make_dataclass_objects,
    make_list_of_pydantic_objects,
)
from tests.contrib.pydantic.workflows import (
    CloneObjectsWorkflow,
    ComplexCustomTypeWorkflow,
    ComplexCustomUnionTypeWorkflow,
    DatetimeUsageWorkflow,
    InstantiateModelsWorkflow,
    NoTypeAnnotationsWorkflow,
    PydanticModelUsageWorkflow,
    PydanticModelWithStrictFieldWorkflow,
    RoundTripMiscObjectsWorkflow,
    RoundTripPydanticObjectsWorkflow,
    _test_pydantic_model_with_strict_field,
    clone_objects,
)

_MANY_TYPE_HINTS = tuple(
    typing.cast(type, typing.cast(object, typing.Annotated[list[int], index]))
    for index in range(1025)
)
_UNHASHABLE_TYPE_HINT = typing.cast(
    type, typing.cast(object, typing.Annotated[list[int], []])
)


@pytest.mark.parametrize("populate_cache", [False, True])
def test_pydantic_json_converter_pickle(populate_cache: bool):
    class Model(BaseModel):
        value: int
        default: int = 0

    converter = PydanticJSONPlainPayloadConverter(
        temporalio.contrib.pydantic.ToJsonOptions(exclude_unset=True),
        max_cached_type_adapters=2,
    )
    value = Model(value=1)
    payload = converter.to_payload(value)
    assert payload is not None
    if populate_cache:
        assert converter.from_payload(payload, Model) == value
    cache_info = converter._type_adapter.cache_info()

    restored = pickle.loads(pickle.dumps(converter))

    assert converter._type_adapter.cache_info() == cache_info
    assert restored._type_adapter.cache_info().maxsize == 2
    assert restored._type_adapter.cache_info().currsize == 0
    assert restored.to_payload(value) == payload
    assert payload.data == b'{"value":1}'
    assert restored.from_payload(payload, Model) == value
    assert restored.from_payload(payload, Model) == value
    assert restored._type_adapter.cache_info().hits == 1


class AliasModel(BaseModel):
    order_id: int = pydantic.Field(default=-1, alias="orderId")
    note: str = ""
    ratio: float = 1.0
    wait: datetime.timedelta = datetime.timedelta(seconds=1)
    data: bytes = b"data"


@pytest.mark.parametrize(
    "value",
    [
        AliasModel(orderId=7),
        float("inf"),
        float("-inf"),
        float("nan"),
        [float("inf"), 1.5, float("nan")],
        {"ratio": float("inf")},
        {"wait": datetime.timedelta(minutes=1), "data": b"data"},
    ],
)
def test_to_json_options_wire_format_matches_default(value: object):
    default_payload = PydanticJSONPlainPayloadConverter().to_payload(value)
    for options in (
        temporalio.contrib.pydantic.ToJsonOptions(),
        temporalio.contrib.pydantic.ToJsonOptions(exclude_unset=False),
    ):
        options_payload = PydanticJSONPlainPayloadConverter(options).to_payload(value)
        assert default_payload is not None
        assert options_payload is not None
        assert options_payload.data == default_payload.data


def test_to_json_options_exclude_unset_keeps_aliases():
    converter = PydanticJSONPlainPayloadConverter(
        temporalio.contrib.pydantic.ToJsonOptions(exclude_unset=True)
    )
    payload = converter.to_payload(AliasModel(orderId=7))
    assert payload is not None
    assert payload.data == b'{"orderId":7}'
    assert converter.from_payload(payload, AliasModel) == AliasModel(orderId=7)


async def test_pydantic_data_converter_pickle():
    restored = pickle.loads(pickle.dumps(pydantic_data_converter))
    value = {"a": 1}
    assert await restored.decode(await restored.encode([value]), [dict]) == [value]


@pytest.mark.parametrize(
    (
        "converter_kwargs",
        "type_hints",
        "expected_type_adapter_constructions",
    ),
    [
        # Default caches repeated hints
        ({}, (list[int], list[int]), 1),
        # Zero disables caching
        ({"max_cached_type_adapters": 0}, (list[int], list[int]), 2),
        # Unhashable hints bypass the cache
        ({}, (_UNHASHABLE_TYPE_HINT, _UNHASHABLE_TYPE_HINT), 2),
        # Default bound is 1024: 1025 distinct hints evict the first
        ({}, _MANY_TYPE_HINTS + (_MANY_TYPE_HINTS[0],), 1026),
        # None is unbounded: no eviction
        (
            {"max_cached_type_adapters": None},
            _MANY_TYPE_HINTS + (_MANY_TYPE_HINTS[0],),
            1025,
        ),
        # Explicit bound evicts least recently used
        (
            {"max_cached_type_adapters": 1},
            (list[int], _MANY_TYPE_HINTS[0], list[int]),
            3,
        ),
    ],
)
def test_type_adapter_reuse(
    monkeypatch: pytest.MonkeyPatch,
    converter_kwargs: dict[str, typing.Any],
    type_hints: tuple[type, ...],
    expected_type_adapter_constructions: int,
):
    actual_type_adapter = pydantic.TypeAdapter
    type_adapter_constructions = 0

    def counting_type_adapter(
        type_hint: typing.Any,
    ) -> pydantic.TypeAdapter[typing.Any]:
        nonlocal type_adapter_constructions
        type_adapter_constructions += 1
        return actual_type_adapter(type_hint)

    monkeypatch.setattr(
        "temporalio.contrib.pydantic.TypeAdapter", counting_type_adapter
    )
    converter = PydanticJSONPlainPayloadConverter(**converter_kwargs)
    payload = converter.to_payload([1])
    assert payload is not None
    for type_hint in type_hints:
        assert converter.from_payload(payload, type_hint) == [1]
    assert type_adapter_constructions == expected_type_adapter_constructions


@pytest.mark.parametrize(
    ("max_cached_type_adapters", "expected_type_adapter_constructions"),
    [(None, 1), (0, 2)],
)
def test_composite_converter_forwards_type_adapter_cache_size(
    monkeypatch: pytest.MonkeyPatch,
    max_cached_type_adapters: int | None,
    expected_type_adapter_constructions: int,
):
    actual_type_adapter = pydantic.TypeAdapter
    type_adapter_constructions = 0

    def counting_type_adapter(
        type_hint: typing.Any,
    ) -> pydantic.TypeAdapter[typing.Any]:
        nonlocal type_adapter_constructions
        type_adapter_constructions += 1
        return actual_type_adapter(type_hint)

    monkeypatch.setattr(
        "temporalio.contrib.pydantic.TypeAdapter", counting_type_adapter
    )
    converter = PydanticPayloadConverter(
        max_cached_type_adapters=max_cached_type_adapters
    )
    payloads = converter.to_payloads([[1], [2]])
    assert converter.from_payloads(payloads, [list[int], list[int]]) == [[1], [2]]
    assert type_adapter_constructions == expected_type_adapter_constructions


def test_type_adapter_reuse_across_threads_with_deferred_build():
    import concurrent.futures

    class DeferredModel(BaseModel):
        model_config = pydantic.ConfigDict(defer_build=True)
        value: int

    converter = PydanticJSONPlainPayloadConverter()
    payload = converter.to_payload(DeferredModel(value=1))
    assert payload is not None

    def decode() -> DeferredModel:
        return converter.from_payload(payload, DeferredModel)

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(lambda _: decode(), range(64)))
    assert all(result == DeferredModel(value=1) for result in results)


def test_type_adapter_cache_distinguishes_reimported_classes():
    # The workflow sandbox re-imports user modules, producing distinct class
    # objects with identical names. Class hints hash by identity, so each
    # world's class must get its own cache slot and validate to itself.
    import types

    source = "from pydantic import BaseModel\n\nclass Foo(BaseModel):\n    name: str\n"

    def load_module() -> types.ModuleType:
        module = types.ModuleType("test_reimported_models")
        exec(compile(source, "test_reimported_models.py", "exec"), module.__dict__)
        return module

    foo_outside = load_module().Foo
    foo_sandbox = load_module().Foo
    assert foo_outside is not foo_sandbox
    assert hash(foo_outside) != hash(foo_sandbox)

    # Worst case: one converter shared across both worlds (the real sandbox
    # creates a separate converter per workflow instance).
    converter = PydanticJSONPlainPayloadConverter()
    payload = converter.to_payload(foo_outside(name="x"))
    assert payload is not None
    decoded_outside = converter.from_payload(payload, foo_outside)
    decoded_sandbox = converter.from_payload(payload, foo_sandbox)
    assert type(decoded_outside) is foo_outside
    assert type(decoded_sandbox) is foo_sandbox


@pytest.mark.parametrize(
    "converter_type",
    [PydanticJSONPlainPayloadConverter, PydanticPayloadConverter],
)
def test_type_adapter_cache_rejects_negative_size(converter_type: type):
    with pytest.raises(ValueError, match="max_cached_type_adapters cannot be negative"):
        converter_type(max_cached_type_adapters=-1)


async def test_instantiation_outside_sandbox():
    make_list_of_pydantic_objects()


async def test_instantiation_inside_sandbox(client: Client):
    new_config = client.config()
    new_config["data_converter"] = pydantic_data_converter
    client = Client(**new_config)
    task_queue_name = str(uuid.uuid4())

    async with Worker(
        client,
        task_queue=task_queue_name,
        workflows=[InstantiateModelsWorkflow],
    ):
        await client.execute_workflow(
            InstantiateModelsWorkflow.run,
            id=str(uuid.uuid4()),
            task_queue=task_queue_name,
        )


@pytest.mark.parametrize("typed", [True, False])
async def test_round_trip_pydantic_objects(client: Client, typed: bool):
    new_config = client.config()
    new_config["data_converter"] = pydantic_data_converter
    client = Client(**new_config)
    task_queue_name = str(uuid.uuid4())

    orig_objects = make_list_of_pydantic_objects()

    async with Worker(
        client,
        task_queue=task_queue_name,
        workflows=[RoundTripPydanticObjectsWorkflow],
        activities=[pydantic_objects_activity],
    ):
        if typed:
            returned_objects = await client.execute_workflow(
                RoundTripPydanticObjectsWorkflow.run,
                orig_objects,
                id=str(uuid.uuid4()),
                task_queue=task_queue_name,
            )
        else:
            returned_objects = await client.execute_workflow(
                "RoundTripPydanticObjectsWorkflow",
                orig_objects,
                id=str(uuid.uuid4()),
                task_queue=task_queue_name,
                result_type=list[PydanticModels],
            )

    assert returned_objects == orig_objects
    for o in returned_objects:
        o._check_instance()


async def test_round_trip_misc_objects(client: Client):
    new_config = client.config()
    new_config["data_converter"] = pydantic_data_converter
    client = Client(**new_config)
    task_queue_name = str(uuid.uuid4())

    orig_objects = (
        7,
        "7",
        {"7": 7.0},
        [{"7": 7.0}],
        ({"7": 7.0},),
        datetime.datetime(2025, 1, 2, 3, 4, 5),
        uuid.uuid4(),
    )

    async with Worker(
        client,
        task_queue=task_queue_name,
        workflows=[RoundTripMiscObjectsWorkflow],
        activities=[misc_objects_activity],
    ):
        returned_objects = await client.execute_workflow(
            RoundTripMiscObjectsWorkflow.run,
            orig_objects,
            id=str(uuid.uuid4()),
            task_queue=task_queue_name,
        )
    assert returned_objects == orig_objects


async def test_clone_objects_outside_sandbox():
    clone_objects(make_list_of_pydantic_objects())


async def test_clone_objects_in_sandbox(client: Client):
    new_config = client.config()
    new_config["data_converter"] = pydantic_data_converter
    client = Client(**new_config)
    task_queue_name = str(uuid.uuid4())

    orig_objects = make_list_of_pydantic_objects()

    async with Worker(
        client,
        task_queue=task_queue_name,
        workflows=[CloneObjectsWorkflow],
    ):
        returned_objects = await client.execute_workflow(
            CloneObjectsWorkflow.run,
            orig_objects,
            id=str(uuid.uuid4()),
            task_queue=task_queue_name,
        )
    assert returned_objects == orig_objects
    for o in returned_objects:
        o._check_instance()


async def test_complex_custom_type(client: Client):
    new_config = client.config()
    new_config["data_converter"] = pydantic_data_converter
    client = Client(**new_config)
    task_queue_name = str(uuid.uuid4())

    orig_dataclass_objects = make_dataclass_objects()
    orig_pydantic_objects = make_list_of_pydantic_objects()

    async with Worker(
        client,
        task_queue=task_queue_name,
        workflows=[ComplexCustomTypeWorkflow],
        activities=[pydantic_objects_activity],
    ):
        (
            returned_dataclass_objects,
            returned_pydantic_objects,
        ) = await client.execute_workflow(
            ComplexCustomTypeWorkflow.run,
            (orig_dataclass_objects, orig_pydantic_objects),
            id=str(uuid.uuid4()),
            task_queue=task_queue_name,
        )
    assert orig_dataclass_objects == returned_dataclass_objects
    assert orig_pydantic_objects == returned_pydantic_objects
    for o in returned_pydantic_objects:
        o._check_instance()


async def test_complex_custom_union_type(client: Client):
    new_config = client.config()
    new_config["data_converter"] = pydantic_data_converter
    client = Client(**new_config)
    task_queue_name = str(uuid.uuid4())

    orig_dataclass_objects = make_dataclass_objects()
    orig_pydantic_objects = make_list_of_pydantic_objects()
    orig_objects = orig_dataclass_objects + orig_pydantic_objects
    import random

    random.shuffle(orig_objects)

    async with Worker(
        client,
        task_queue=task_queue_name,
        workflows=[ComplexCustomUnionTypeWorkflow],
        activities=[pydantic_objects_activity],
    ):
        returned_objects = await client.execute_workflow(
            ComplexCustomUnionTypeWorkflow.run,
            orig_objects,
            id=str(uuid.uuid4()),
            task_queue=task_queue_name,
        )
    returned_dataclass_objects = []
    returned_pydantic_objects: list[BaseModel] = []
    for o in returned_objects:
        if dataclasses.is_dataclass(o):
            returned_dataclass_objects.append(o)
        elif isinstance(o, BaseModel):
            returned_pydantic_objects.append(o)
        else:
            raise TypeError(f"Unexpected type: {type(o)}")
    assert sorted(orig_dataclass_objects, key=lambda o: o.__class__.__name__) == sorted(
        returned_dataclass_objects, key=lambda o: o.__class__.__name__
    )
    assert sorted(orig_pydantic_objects, key=lambda o: o.__class__.__name__) == sorted(
        returned_pydantic_objects, key=lambda o: o.__class__.__name__
    )
    for o2 in returned_pydantic_objects:
        o2._check_instance()  # type: ignore


async def test_pydantic_model_usage_in_workflow(client: Client):
    new_config = client.config()
    new_config["data_converter"] = pydantic_data_converter
    client = Client(**new_config)
    task_queue_name = str(uuid.uuid4())

    async with Worker(
        client,
        task_queue=task_queue_name,
        workflows=[PydanticModelUsageWorkflow],
    ):
        await client.execute_workflow(
            PydanticModelUsageWorkflow.run,
            id=str(uuid.uuid4()),
            task_queue=task_queue_name,
        )


async def test_datetime_usage_in_workflow(client: Client):
    new_config = client.config()
    new_config["data_converter"] = pydantic_data_converter
    client = Client(**new_config)
    task_queue_name = str(uuid.uuid4())

    async with Worker(
        client,
        task_queue=task_queue_name,
        workflows=[DatetimeUsageWorkflow],
    ):
        await client.execute_workflow(
            DatetimeUsageWorkflow.run,
            id=str(uuid.uuid4()),
            task_queue=task_queue_name,
        )


def test_pydantic_model_with_strict_field_outside_sandbox():
    _test_pydantic_model_with_strict_field(
        PydanticModelWithStrictField(
            strict_field=datetime.datetime(2025, 1, 2, 3, 4, 5)
        )
    )


async def test_pydantic_model_with_strict_field_inside_sandbox(client: Client):
    client_config = client.config()
    client_config["data_converter"] = pydantic_data_converter
    client = Client(**client_config)
    tq = str(uuid.uuid4())
    async with Worker(
        client,
        workflows=[PydanticModelWithStrictFieldWorkflow],
        task_queue=tq,
    ):
        orig = PydanticModelWithStrictField(
            strict_field=datetime.datetime(2025, 1, 2, 3, 4, 5)
        )
        result = await client.execute_workflow(
            PydanticModelWithStrictFieldWorkflow.run,
            orig,
            id=str(uuid.uuid4()),
            task_queue=tq,
        )
        assert result == orig


async def test_no_type_annotations(client: Client):
    new_config = client.config()
    new_config["data_converter"] = pydantic_data_converter
    client = Client(**new_config)
    task_queue_name = str(uuid.uuid4())
    async with Worker(
        client,
        task_queue=task_queue_name,
        workflows=[NoTypeAnnotationsWorkflow],
    ):
        result = await client.execute_workflow(
            "NoTypeAnnotationsWorkflow",
            (7,),
            id=str(uuid.uuid4()),
            task_queue=task_queue_name,
        )
    assert result == [7]


async def test_validation_error(client: Client):
    new_config = client.config()
    new_config["data_converter"] = pydantic_data_converter
    client = Client(**new_config)
    task_queue_name = str(uuid.uuid4())

    async with Worker(
        client,
        task_queue=task_queue_name,
        workflows=[NoTypeAnnotationsWorkflow],
    ):
        with pytest.raises(pydantic.ValidationError):
            await client.execute_workflow(
                "NoTypeAnnotationsWorkflow",
                "not-an-int",
                id=str(uuid.uuid4()),
                task_queue=task_queue_name,
                result_type=tuple[int],
            )


class RestrictedProxyFieldsModel(BaseModel):
    path_field: pathlib.Path
    uuid_field: uuid.UUID
    datetime_field: datetime.datetime


def test_model_instantiation_from_restricted_proxy_values():
    restricted_path_cls = _RestrictedProxy(
        "Path",
        pathlib.Path,
        RestrictionContext(),
        SandboxMatcher(),
    )
    restricted_uuid_cls = _RestrictedProxy(
        "uuid",
        uuid.UUID,
        RestrictionContext(),
        SandboxMatcher(),
    )
    restricted_datetime_cls = _RestrictedProxy(
        "datetime",
        datetime.datetime,
        RestrictionContext(),
        SandboxMatcher(),
    )

    restricted_path = restricted_path_cls("test/path")
    restricted_uuid = restricted_uuid_cls(bytes=os.urandom(16), version=4)
    restricted_datetime = restricted_datetime_cls(2025, 1, 2, 3, 4, 5)

    assert type(restricted_path) is _RestrictedProxy
    assert type(restricted_uuid) is _RestrictedProxy
    assert type(restricted_datetime) is not _RestrictedProxy
    p = RestrictedProxyFieldsModel(
        path_field=restricted_path,  # type: ignore
        uuid_field=restricted_uuid,  # type: ignore
        datetime_field=restricted_datetime,  # type: ignore
    )
    assert p.path_field == restricted_path
    assert p.uuid_field == restricted_uuid
    assert p.datetime_field == restricted_datetime


# A serialization_alias changes only the emitted key, never the keys
# validate_json accepts, so the default by-alias wire format (which keeps
# alias models round-trippable, matching pydantic_core.to_json) cannot
# round-trip such a field. ToJsonOptions(by_alias=False) restores the
# round-trip by serializing under field names instead.
class SerializationAliasModel(BaseModel):
    name: str = Field(..., serialization_alias="username")


def test_pydantic_json_converter_keeps_serialization_alias_by_default() -> None:
    user = SerializationAliasModel(name="John Doe")

    converter = PydanticJSONPlainPayloadConverter()
    payload = converter.to_payload(user)
    assert payload is not None
    assert payload.data == b'{"username":"John Doe"}'
    with pytest.raises(ValidationError):
        converter.from_payload(payload, SerializationAliasModel)


def test_to_json_options_by_alias_false_round_trips_serialization_alias() -> None:
    user = SerializationAliasModel(name="John Doe")

    converter = PydanticJSONPlainPayloadConverter(
        temporalio.contrib.pydantic.ToJsonOptions(by_alias=False)
    )
    payload = converter.to_payload(user)
    assert payload is not None
    assert payload.data == b'{"name":"John Doe"}'
    assert converter.from_payload(payload, SerializationAliasModel) == user


def test_shared_type_adapter_cache_shares_host_types_and_isolates_sandbox_classes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import gc
    import types
    import weakref

    from agents.items import TResponseStreamEvent
    from openai.types.responses import (
        Response,
        ResponseCompletedEvent,
        ResponseOutputMessage,
        ResponseOutputText,
    )

    from temporalio.worker._workflow import _attach_shared_payload_converter_caches

    actual_type_adapter = pydantic.TypeAdapter
    constructions: list[typing.Any] = []

    def counting_type_adapter(
        type_hint: typing.Any,
    ) -> pydantic.TypeAdapter[typing.Any]:
        constructions.append(type_hint)
        return actual_type_adapter(type_hint)

    monkeypatch.setattr(
        "temporalio.contrib.pydantic.TypeAdapter", counting_type_adapter
    )

    worker_caches: dict[typing.Any, typing.Any] = {}

    def make_workflow_converter(
        max_cached_type_adapters: int | None = 1024,
    ) -> PydanticPayloadConverter:
        conv = PydanticPayloadConverter(
            max_cached_type_adapters=max_cached_type_adapters
        )
        _attach_shared_payload_converter_caches(conv, worker_caches)
        return conv

    # Host-module types (including wide Annotated discriminated unions like
    # list[TResponseStreamEvent]) are built once and shared across converters.
    completed = ResponseCompletedEvent(
        type="response.completed",
        sequence_number=0,
        response=Response(
            id="resp_1",
            created_at=0,
            model="test-model",
            object="response",
            output=[
                ResponseOutputMessage(
                    id="msg_1",
                    type="message",
                    role="assistant",
                    status="completed",
                    content=[
                        ResponseOutputText(
                            type="output_text", text="hi", annotations=[]
                        )
                    ],
                )
            ],
            parallel_tool_calls=False,
            tool_choice="auto",
            tools=[],
            status="completed",
        ),
    )
    conv1 = make_workflow_converter()
    conv2 = make_workflow_converter()
    conv3 = make_workflow_converter()
    event_payloads = conv1.to_payloads([[completed]])
    alias_payloads = conv1.to_payloads([AliasModel(orderId=42)])
    for conv in (conv1, conv2, conv3):
        decoded_events = conv.from_payloads(
            event_payloads,
            [typing.cast(type, typing.cast(object, list[TResponseStreamEvent]))],
        )
        assert len(decoded_events[0]) == 1
        assert decoded_events[0][0].type == "response.completed"
        assert conv.from_payloads(alias_payloads, [AliasModel]) == [
            AliasModel(orderId=42)
        ]
    assert constructions == [list[TResponseStreamEvent], AliasModel]

    # Sandbox-local re-imported classes, function-local classes, restricted proxies,
    # forward refs, and sandbox-local Annotated validators stay in the per-workflow
    # converter cache so they never pin dead sandbox worlds in worker_caches.
    source = "from pydantic import BaseModel\n\nclass SandboxFoo(BaseModel):\n    name: str\n"

    def load_sandbox_class() -> type[BaseModel]:
        mod = types.ModuleType("sandbox_ephemeral_models")
        exec(compile(source, "sandbox_ephemeral_models.py", "exec"), mod.__dict__)
        return mod.SandboxFoo

    class LocalModel(BaseModel):
        value: int

    def local_validator(v: str) -> str:
        return v

    annotated_local = typing.cast(
        type,
        typing.cast(
            object, typing.Annotated[str, pydantic.AfterValidator(local_validator)]
        ),
    )
    restricted_path_cls = _RestrictedProxy(
        "Path", pathlib.Path, RestrictionContext(), SandboxMatcher()
    )

    sandbox_foo_1 = load_sandbox_class()
    sandbox_foo_1_ref = weakref.ref(sandbox_foo_1)
    sandbox_conv = make_workflow_converter()
    foo_payloads = sandbox_conv.to_payloads([sandbox_foo_1(name="a")])
    assert sandbox_conv.from_payloads(foo_payloads, [sandbox_foo_1]) == [
        sandbox_foo_1(name="a")
    ]
    assert sandbox_conv.from_payloads(foo_payloads, [sandbox_foo_1]) == [
        sandbox_foo_1(name="a")
    ]
    local_payloads = sandbox_conv.to_payloads([LocalModel(value=1)])
    assert sandbox_conv.from_payloads(local_payloads, [LocalModel]) == [
        LocalModel(value=1)
    ]
    str_payloads = sandbox_conv.to_payloads(["ok"])
    assert sandbox_conv.from_payloads(str_payloads, [annotated_local]) == ["ok"]
    assert not temporalio.contrib.pydantic._is_shareable_type_hint(restricted_path_cls)
    assert not temporalio.contrib.pydantic._is_shareable_type_hint("AliasModel")

    # Shared cache still holds only the 2 host-module hints.
    shared_cache = next(iter(worker_caches.values()))
    assert len(shared_cache) == 2

    # Dropping the workflow converter and class allows GC of the sandbox class
    # (clear test's constructions log so it does not pin the class itself).
    constructions.clear()
    del sandbox_conv, sandbox_foo_1, foo_payloads
    gc.collect()
    assert sandbox_foo_1_ref() is None

    # Sandbox-local types must not evict hot host types even when maxsize=1.
    tiny_caches: dict[typing.Any, typing.Any] = {}
    tiny_conv = PydanticPayloadConverter(max_cached_type_adapters=1)
    _attach_shared_payload_converter_caches(tiny_conv, tiny_caches)
    constructions.clear()
    int_payloads = tiny_conv.to_payloads([[1]])
    assert tiny_conv.from_payloads(int_payloads, [list[int]]) == [[1]]
    assert tiny_conv.from_payloads(local_payloads, [LocalModel]) == [
        LocalModel(value=1)
    ]
    assert tiny_conv.from_payloads(int_payloads, [list[int]]) == [[1]]
    assert constructions == [list[int], LocalModel]

    # max_cached_type_adapters=0 disables both local and shared caching.
    zero_caches: dict[typing.Any, typing.Any] = {}
    zero_1 = PydanticPayloadConverter(max_cached_type_adapters=0)
    zero_2 = PydanticPayloadConverter(max_cached_type_adapters=0)
    _attach_shared_payload_converter_caches(zero_1, zero_caches)
    _attach_shared_payload_converter_caches(zero_2, zero_caches)
    assert zero_caches == {}
    constructions.clear()
    assert zero_1.from_payloads(int_payloads, [list[int]]) == [[1]]
    assert zero_2.from_payloads(int_payloads, [list[int]]) == [[1]]
    assert constructions == [list[int], list[int]]

    # Pickling drops the worker-scoped shared cache cleanly.
    restored = pickle.loads(pickle.dumps(conv1))
    json_conv = restored.converters[b"json/plain"]
    assert isinstance(json_conv, PydanticJSONPlainPayloadConverter)
    assert json_conv._shared_type_adapter is None


def test_shared_type_adapter_cache_across_threads_with_deferred_build() -> None:
    import concurrent.futures

    from temporalio.worker._workflow import _attach_shared_payload_converter_caches

    worker_caches: dict[typing.Any, typing.Any] = {}
    converters = []
    for _ in range(8):
        conv = PydanticPayloadConverter()
        _attach_shared_payload_converter_caches(conv, worker_caches)
        converters.append(conv)

    payloads = converters[0].to_payloads([AliasModel(orderId=9)])

    def decode(conv: PydanticPayloadConverter) -> AliasModel:
        return conv.from_payloads(payloads, [AliasModel])[0]

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(decode, converters * 8))
    assert all(result == AliasModel(orderId=9) for result in results)


async def test_worker_shares_type_adapter_cache_across_cached_workflows(
    client: Client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actual_type_adapter = pydantic.TypeAdapter
    constructions: list[typing.Any] = []

    def counting_type_adapter(
        type_hint: typing.Any,
    ) -> pydantic.TypeAdapter[typing.Any]:
        constructions.append(type_hint)
        return actual_type_adapter(type_hint)

    monkeypatch.setattr(
        "temporalio.contrib.pydantic.TypeAdapter", counting_type_adapter
    )

    new_config = client.config()
    new_config["data_converter"] = pydantic_data_converter
    client = Client(**new_config)
    task_queue_name = str(uuid.uuid4())
    orig_objects = (
        7,
        "7",
        {"7": 7.0},
        [{"7": 7.0}],
        ({"7": 7.0},),
        datetime.datetime(2025, 1, 2, 3, 4, 5),
        uuid.uuid4(),
    )

    # RoundTripMiscObjectsWorkflow decodes host/stdlib types inside the sandbox;
    # three separate cached workflow instances must construct each shared hint once.
    async with Worker(
        client,
        task_queue=task_queue_name,
        workflows=[RoundTripMiscObjectsWorkflow],
        activities=[misc_objects_activity],
        max_cached_workflows=10,
    ):
        for _ in range(3):
            returned = await client.execute_workflow(
                RoundTripMiscObjectsWorkflow.run,
                orig_objects,
                id=str(uuid.uuid4()),
                task_queue=task_queue_name,
            )
            assert returned == orig_objects

    # Outside client/activity converter builds once, and all 3 workflow instances
    # share one worker-scoped adapter instead of building 3 separate copies.
    workflow_tuple_hint = tuple[
        int,
        str,
        dict[str, float],
        list[dict[str, float]],
        tuple[dict[str, float]],
        datetime.datetime,
        uuid.UUID,
    ]
    assert constructions.count(workflow_tuple_hint) <= 2
