from pydantic import BaseModel, field_validator


class Input(BaseModel):
    value: int

    @field_validator("value")
    @classmethod
    def positive(cls, value: int) -> int:
        return abs(value)


def main() -> None:
    payload = Input(value=-41)
    print(payload.value)


if __name__ == "__main__":
    main()
