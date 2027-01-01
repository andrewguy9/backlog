import pytest

from backlog import constraints


def test_good_string_returns_one_constraint():
    (c,) = constraints.parse("type=cpu,ram=64")
    assert c.metadata["type"] == "cpu" and c.resources["ram"] == 64


def test_bad_string_raises_value_error(capsys):
    with pytest.raises(ValueError) as exc:
        constraints.parse("bogus")
    assert "bogus" in str(exc.value)
    assert not str(exc.value).startswith("error:")
    assert capsys.readouterr().err == ""
