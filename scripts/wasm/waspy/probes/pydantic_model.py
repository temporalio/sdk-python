from pydantic import BaseModel


class Input(BaseModel):
    value: int


def main() -> None:
    payload = Input.model_validate_json('{"value":"41"}')
    print(payload.value + 1)


if __name__ == "__main__":
    main()
