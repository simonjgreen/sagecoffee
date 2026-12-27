from sagecoffee.errors import fault_label


def test_labels():
    assert fault_label(29120) == "Tank empty or missing"
    assert fault_label(31102) == "Low water"
    assert fault_label(77) is None
