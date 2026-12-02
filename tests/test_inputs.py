import io

import pytest

from backlog import inputs


def test_argv_wins():
    assert inputs.tasks_from(["a", "b"], file=None, null=False, colsep=None, arity=1) == [["a"], ["b"]]


def test_stdin_lines_and_trailing_newline():
    stdin = io.StringIO("a\nb\n\nc\n")
    assert inputs.read_records([], None, False, stdin) == ["a", "b", "c"]


def test_null():
    stdin = io.StringIO("a b\0c\0")
    assert inputs.read_records([], None, True, stdin) == ["a b", "c"]


def test_file(tmp_path):
    p = tmp_path / "in.txt"
    p.write_text("x\ny\n")
    assert inputs.read_records([], str(p), False) == ["x", "y"]


def test_chunk_and_remainder():
    assert inputs.chunk(["a", "b", "c", "d"], 2) == [["a", "b"], ["c", "d"]]
    with pytest.raises(inputs.InputError, match="5 inputs do not divide into tasks of 2 arguments"):
        inputs.chunk(list("abcde"), 2)


def test_colsep_tab_and_regex():
    assert inputs.split_columns(["a\tb", "c\td"], r"\t", 2) == [["a", "b"], ["c", "d"]]
    assert inputs.split_columns(["a, b", "c ,d"], r"\s*,\s*", 2) == [["a", "b"], ["c", "d"]]
    with pytest.raises(inputs.InputError, match="line 2: 1 columns, expected 2"):
        inputs.split_columns(["a\tb", "c"], r"\t", 2)
    with pytest.raises(inputs.InputError, match="bad --colsep"):
        inputs.split_columns(["a"], "(", 1)
