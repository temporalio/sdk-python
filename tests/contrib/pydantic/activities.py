from datetime import datetime
from uuid import UUID

from pydantic import BaseModel

from temporalio import activity
from tests.contrib.pydantic.models import PydanticModels


class PassedThroughModel(BaseModel):
    value: int


@activity.defn
async def pydantic_objects_activity(
    models: list[PydanticModels],
) -> list[PydanticModels]:
    return models


@activity.defn
async def passed_through_models_activity(
    models: list[PassedThroughModel],
) -> list[PassedThroughModel]:
    return models


@activity.defn
async def plain_objects_activity(
    objects: list[dict[str, float]],
) -> list[dict[str, float]]:
    return objects


@activity.defn
async def misc_objects_activity(
    models: tuple[
        int,
        str,
        dict[str, float],
        list[dict[str, float]],
        tuple[dict[str, float]],
        datetime,
        UUID,
    ],
) -> tuple[
    int,
    str,
    dict[str, float],
    list[dict[str, float]],
    tuple[dict[str, float]],
    datetime,
    UUID,
]:
    return models
