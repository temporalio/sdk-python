import dataclasses
import datetime
import enum
import functools
import gc
import os
import pathlib
import pickle
import types
import typing
import uuid
import weakref
from collections.abc import Iterator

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
from temporalio.converter import DataConverter
from temporalio.worker import Worker
from temporalio.worker.workflow_sandbox._restrictions import (
    RestrictionContext,
    SandboxMatcher,
    _RestrictedProxy,
)
from tests.contrib.pydantic.activities import (
    PassedThroughModel,
    misc_objects_activity,
    passed_through_models_activity,
    plain_objects_activity,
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
    RoundTripPassedThroughModelsWorkflow,
    RoundTripPlainObjectsWorkflow,
    RoundTripPydanticObjectsWorkflow,
    _test_pydantic_model_with_strict_field,
    clone_objects,
)

# This metadata is not a plain value, so hints that contain it stay out of the
# shared cache. The tests of the converter cache limit need such hints, because
# the shared cache would keep an evicted hint and hide the eviction.
_LOCAL_ONLY_METADATA = object()
_MANY_TYPE_HINTS = tuple(
    typing.cast(
        type,
        typing.cast(object, typing.Annotated[list[int], index, _LOCAL_ONLY_METADATA]),
    )
    for index in range(1025)
)
_UNHASHABLE_TYPE_HINT = typing.cast(
    type, typing.cast(object, typing.Annotated[list[int], []])
)
_LOCAL_ONLY_TYPE_HINT = typing.cast(
    type, typing.cast(object, typing.Annotated[list[int], _LOCAL_ONLY_METADATA])
)


@pytest.fixture(autouse=True)
def isolated_shared_type_adapters() -> Iterator[None]:
    shared_type_adapter = temporalio.contrib.pydantic._shared_type_adapter
    shared_type_adapter.cache_clear()
    yield
    shared_type_adapter.cache_clear()


def _count_type_adapter_constructions(
    monkeypatch: pytest.MonkeyPatch,
) -> list[typing.Any]:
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
    return constructions


def _load_reimported_module() -> types.ModuleType:
    # The module is not in sys.modules, as with a module that a workflow
    # sandbox imports again.
    module = types.ModuleType("test_reimported_hint_models")
    source = (
        "import enum\n"
        "from pydantic import BaseModel\n\n"
        "class Model(BaseModel):\n"
        "    value: int\n\n"
        "class Color(enum.IntEnum):\n"
        "    RED = 1\n"
    )
    exec(compile(source, "test_reimported_hint_models.py", "exec"), module.__dict__)
    return module


def _function_local_model() -> type[BaseModel]:
    class LocalModel(BaseModel):
        value: int

    return LocalModel


class _CatModel(BaseModel):
    kind: typing.Literal["cat"]


class _DogModel(BaseModel):
    kind: typing.Literal["dog"]


class _Color(enum.IntEnum):
    RED = 1


class _PlainMetadata:
    def __init__(self, value: object) -> None:
        self.value = value


@dataclasses.dataclass(frozen=True)
class _DataclassMetadataWithExtraAttribute:
    value: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "extra", object())


class _FirstNamedModel(BaseModel):
    name: str


class _SecondNamedModel(BaseModel):
    name: str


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
            (_LOCAL_ONLY_TYPE_HINT, _MANY_TYPE_HINTS[0], _LOCAL_ONLY_TYPE_HINT),
            3,
        ),
        # The shared cache keeps a host hint that the local cache evicted
        (
            {"max_cached_type_adapters": 1},
            (list[int], _MANY_TYPE_HINTS[0], list[int]),
            2,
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


@pytest.mark.parametrize(
    ("make_type_hint", "expected"),
    [
        pytest.param(lambda: typing.Any, True, id="any"),
        pytest.param(lambda: list[int], True, id="list"),
        pytest.param(lambda: tuple[int, ...], True, id="variadic-tuple"),
        pytest.param(lambda: typing.Optional[int], True, id="optional"),  # type: ignore[reportDeprecated]
        pytest.param(lambda: dict[str, AliasModel] | None, True, id="pep604-union"),
        pytest.param(lambda: typing.Literal["a", 1, None], True, id="literal"),
        pytest.param(lambda: typing.Literal[_Color.RED], True, id="literal-host-enum"),
        pytest.param(
            lambda: typing.Annotated[
                _CatModel | _DogModel, pydantic.Discriminator("kind")
            ],
            True,
            id="discriminator",
        ),
        pytest.param(
            lambda: typing.Annotated[_CatModel | _DogModel, _PlainMetadata("kind")],
            True,
            id="plain-metadata",
        ),
        pytest.param(
            lambda: typing.Annotated[
                _CatModel | _DogModel, Field(discriminator="kind")
            ],
            False,
            id="field-info",
        ),
        pytest.param(
            lambda: typing.Annotated[int, _PlainMetadata(object())],
            False,
            id="metadata-with-object",
        ),
        pytest.param(
            lambda: typing.Annotated[int, _DataclassMetadataWithExtraAttribute(1)],
            False,
            id="dataclass-metadata-with-extra-attribute",
        ),
        pytest.param(
            lambda: typing.Annotated[
                str, pydantic.AfterValidator(functools.partial(str.strip))
            ],
            False,
            id="partial-validator",
        ),
        pytest.param(
            lambda: _load_reimported_module().Model, False, id="reimported-model"
        ),
        pytest.param(
            lambda: types.GenericAlias(list, _load_reimported_module().Model),
            False,
            id="list-of-reimported-model",
        ),
        pytest.param(
            lambda: typing.Literal[_load_reimported_module().Color.RED],
            False,
            id="literal-reimported-enum",
        ),
        pytest.param(_function_local_model, False, id="function-local-model"),
        pytest.param(lambda: "AliasModel", False, id="forward-ref"),
        pytest.param(
            lambda: _RestrictedProxy(
                "Path", pathlib.Path, RestrictionContext(), SandboxMatcher()
            ),
            False,
            id="restricted-proxy",
        ),
    ],
)
def test_is_host_type_hint(
    make_type_hint: typing.Callable[[], typing.Any], expected: bool
):
    assert temporalio.contrib.pydantic._is_host_type_hint(make_type_hint()) is expected


@pytest.mark.parametrize(
    ("max_cached_type_adapters", "expected_list_constructions", "expected_shared"),
    [(1024, 1, 1), (None, 1, 1), (0, 3, 0)],
)
def test_shared_type_adapter_cache_across_converters(
    monkeypatch: pytest.MonkeyPatch,
    max_cached_type_adapters: int | None,
    expected_list_constructions: int,
    expected_shared: int,
):
    constructions = _count_type_adapter_constructions(monkeypatch)
    reimported_model = _load_reimported_module().Model
    converters = [
        PydanticJSONPlainPayloadConverter(
            max_cached_type_adapters=max_cached_type_adapters
        )
        for _ in range(3)
    ]
    list_payload = converters[0].to_payload([1])
    model_payload = converters[0].to_payload(reimported_model(value=1))
    assert list_payload is not None
    assert model_payload is not None

    for converter in converters:
        assert converter.from_payload(list_payload, list[int]) == [1]
        assert converter.from_payload(
            model_payload, reimported_model
        ) == reimported_model(value=1)

    assert constructions.count(list[int]) == expected_list_constructions
    assert constructions.count(reimported_model) == 3
    assert (
        temporalio.contrib.pydantic._shared_type_adapter.cache_info().currsize
        == expected_shared
    )


def test_shared_type_adapter_cache_releases_reimported_classes():
    module = _load_reimported_module()
    model_ref = weakref.ref(module.Model)
    converter = PydanticJSONPlainPayloadConverter()
    payload = converter.to_payload(module.Model(value=1))
    assert payload is not None
    assert converter.from_payload(payload, module.Model) == module.Model(value=1)
    assert temporalio.contrib.pydantic._shared_type_adapter.cache_info().currsize == 0

    del module, converter, payload
    gc.collect()
    assert model_ref() is None


def test_shared_type_adapter_cache_keeps_union_member_order():
    first_union = typing.cast(
        type, typing.cast(object, _FirstNamedModel | _SecondNamedModel)
    )
    second_union = typing.cast(
        type, typing.cast(object, _SecondNamedModel | _FirstNamedModel)
    )
    # Python treats these unions as equal, so the shared cache must separate
    # them with another part of the key.
    assert first_union == second_union
    payload = PydanticJSONPlainPayloadConverter().to_payload({"name": "x"})
    assert payload is not None

    first = PydanticJSONPlainPayloadConverter().from_payload(payload, first_union)
    second = PydanticJSONPlainPayloadConverter().from_payload(payload, second_union)

    assert type(first) is _FirstNamedModel
    assert type(second) is _SecondNamedModel
    assert temporalio.contrib.pydantic._shared_type_adapter.cache_info().currsize == 2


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


async def test_workflows_share_type_adapters_for_host_type_hints(
    client: Client, monkeypatch: pytest.MonkeyPatch
):
    constructions = _count_type_adapter_constructions(monkeypatch)
    new_config = client.config()
    new_config["data_converter"] = DataConverter(
        payload_converter_class=PydanticPayloadConverter
    )
    client = Client(**new_config)
    task_queue_name = str(uuid.uuid4())
    orig_objects = [{"a": 1.0}, {"b": 2.0}]

    async with Worker(
        client,
        task_queue=task_queue_name,
        workflows=[RoundTripPlainObjectsWorkflow],
        activities=[plain_objects_activity],
    ):
        for _ in range(3):
            returned_objects = await client.execute_workflow(
                RoundTripPlainObjectsWorkflow.run,
                orig_objects,
                id=str(uuid.uuid4()),
                task_queue=task_queue_name,
            )
            assert returned_objects == orig_objects

    # The first workflow builds the adapter. The activity worker, the client,
    # and the other workflows get it from the shared cache.
    assert constructions.count(list[dict[str, float]]) == 1


async def test_workflows_share_type_adapters_for_passed_through_models(
    client: Client, monkeypatch: pytest.MonkeyPatch
):
    constructions = _count_type_adapter_constructions(monkeypatch)
    new_config = client.config()
    new_config["data_converter"] = DataConverter(
        payload_converter_class=PydanticPayloadConverter
    )
    client = Client(**new_config)
    task_queue_name = str(uuid.uuid4())
    orig_models = [PassedThroughModel(value=1), PassedThroughModel(value=2)]

    async with Worker(
        client,
        task_queue=task_queue_name,
        workflows=[RoundTripPassedThroughModelsWorkflow],
        activities=[passed_through_models_activity],
    ):
        for _ in range(3):
            returned_models = await client.execute_workflow(
                RoundTripPassedThroughModelsWorkflow.run,
                orig_models,
                id=str(uuid.uuid4()),
                task_queue=task_queue_name,
            )
            assert returned_models == orig_models

    # Compare by repr, because a class that the sandbox imports again has the
    # same repr as the host class but is not equal to it. Thus this count also
    # includes builds for sandbox classes.
    hint_repr = repr(list[PassedThroughModel])
    assert [repr(type_hint) for type_hint in constructions].count(hint_repr) == 1


async def test_shared_type_adapter_cache_excludes_sandbox_classes(
    client: Client, monkeypatch: pytest.MonkeyPatch
):
    constructions = _count_type_adapter_constructions(monkeypatch)
    shared_type_hints: list[typing.Any] = []
    shared_type_adapter = temporalio.contrib.pydantic._shared_type_adapter

    def record_shared_type_adapter(
        type_hint: typing.Any, type_hint_repr: str
    ) -> pydantic.TypeAdapter[typing.Any]:
        shared_type_hints.append(type_hint)
        return shared_type_adapter(type_hint, type_hint_repr)

    monkeypatch.setattr(
        temporalio.contrib.pydantic,
        "_shared_type_adapter",
        record_shared_type_adapter,
    )
    new_config = client.config()
    new_config["data_converter"] = DataConverter(
        payload_converter_class=PydanticPayloadConverter
    )
    client = Client(**new_config)
    task_queue_name = str(uuid.uuid4())
    orig_objects = make_list_of_pydantic_objects()

    async with Worker(
        client,
        task_queue=task_queue_name,
        workflows=[RoundTripPydanticObjectsWorkflow],
        activities=[pydantic_objects_activity],
    ):
        returned_objects = await client.execute_workflow(
            RoundTripPydanticObjectsWorkflow.run,
            orig_objects,
            id=str(uuid.uuid4()),
            task_queue=task_queue_name,
        )
    assert returned_objects == orig_objects

    # The workflow module imports the models again in the sandbox, so the
    # workflow builds adapters for hints that fail the host check outside the
    # sandbox. None of those hints may go to the shared cache.
    is_host_type_hint = temporalio.contrib.pydantic._is_host_type_hint
    assert any(not is_host_type_hint(type_hint) for type_hint in constructions)
    assert shared_type_hints
    assert all(is_host_type_hint(type_hint) for type_hint in shared_type_hints)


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
