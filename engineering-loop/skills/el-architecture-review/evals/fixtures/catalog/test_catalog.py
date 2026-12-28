from catalog import price_for, publish


def test_supplier_isolation():
    index = publish({"east": {"a": 5}, "west": {"b": 7}})
    assert price_for(index, "east", "a") == 5
    assert price_for(index, "west", "a") is None
