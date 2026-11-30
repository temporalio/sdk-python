import pytest

from temporalio.common import SearchAttributeKey
from temporalio.converter._search_attributes import encode_typed_search_attribute_value


@pytest.mark.parametrize("value", [True, False])
def test_encode_integer_search_attribute_rejects_boolean(value: bool) -> None:
    key = SearchAttributeKey.for_int("ItemCount")

    with pytest.raises(TypeError, match="not suitable for indexed value type"):
        encode_typed_search_attribute_value(key, value)


def test_encode_zero_integer_and_false_boolean_search_attributes() -> None:
    integer = encode_typed_search_attribute_value(
        SearchAttributeKey.for_int("ItemCount"), 0
    )
    boolean = encode_typed_search_attribute_value(
        SearchAttributeKey.for_bool("Reviewed"), False
    )

    assert integer.metadata["type"] == b"Int"
    assert integer.data == b"0"
    assert boolean.metadata["type"] == b"Bool"
    assert boolean.data == b"false"
