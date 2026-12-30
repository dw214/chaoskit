"""Validation shared by the experiment parameter models."""

from pydantic import BaseModel, BeforeValidator, ConfigDict, StrictInt
from typing_extensions import Annotated


class ExperimentParams(BaseModel):
    """Reject misspelled fields and recheck mutable parameters before submission."""

    model_config = ConfigDict(extra="forbid", revalidate_instances="always")


def _parse_digits(value: object) -> object:
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return int(value)
    return value


# Older SDK versions accepted numeric strings. Never coerce booleans or floats.
CRDInteger = Annotated[StrictInt, BeforeValidator(_parse_digits)]
