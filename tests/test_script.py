import pytest

from backlog.script import (
    RewriteRule,
    Parameter as P,
    ScriptError,
    Text as T,
    fit_batch,
    inferred_arity,
    parse_argument,
    parse_script,
    hydrate,
    resolve_arity,
    validate,
)

N = RewriteRule.NO_CHANGE
DOT, SLASH, DSLASH, SLASHDOT = (
    RewriteRule.REMOVE_EXT,
    RewriteRule.BASENAME_ONLY,
    RewriteRule.DIRNAME_ONLY,
    RewriteRule.BASENAME_REMOVE_EXT,
)


@pytest.mark.parametrize(
    "src,want",
    [
        ("{}", [P(None, N)]),
        ("{.}", [P(None, DOT)]),
        ("{/}", [P(None, SLASH)]),
        ("{//}", [P(None, DSLASH)]),
        ("{/.}", [P(None, SLASHDOT)]),
        ("{2}", [P(2, N)]),
        ("{12/.}", [P(12, SLASHDOT)]),
        ("{100}", [P(100, N)]),
        ("out/{/.}.txt", [T("out/"), P(None, SLASHDOT), T(".txt")]),
        ("pre-{}", [T("pre-"), P(None, N)]),
        ("{1}{2}", [P(1, N), P(2, N)]),
        ("{1}-{2.}", [P(1, N), T("-"), P(2, DOT)]),
        ("--output_format", [T("--output_format")]),
        ("", []),
        # Not parameters: literal text.
        ("{x}", [T("{x}")]),
        ("{0}", [T("{0}")]),
        ("{01}", [T("{01}")]),
        ("{ }", [T("{ }")]),
        ("{..}", [T("{..}")]),
        ("{/./}", [T("{/./}")]),
        ("{.1}", [T("{.1}")]),
        ("a{b", [T("a{b")]),
        ("a}b", [T("a}b")]),
        ("awk '{print $1}'", [T("awk '{print $1}'")]),
        # Leftmost valid parameter wins.
        ("{{}}", [T("{"), P(None, N), T("}")]),
        ("{{}", [T("{"), P(None, N)]),
        ("{}}", [P(None, N), T("}")]),
    ],
)
def test_parse_argument(src, want):
    assert parse_argument(src) == want


@pytest.mark.parametrize(
    "rule,src,want",
    [
        (DOT, "dir/a.tar.gz", "dir/a.tar"),
        (DOT, "dir/a", "dir/a"),
        (DOT, ".bashrc", ".bashrc"),
        (DOT, "dir/.bashrc", "dir/.bashrc"),
        (DOT, "a.txt", "a"),
        (DOT, "/a.txt", "/a"),
        (DOT, "dir.d/a", "dir.d/a"),
        (SLASH, "dir/a.txt", "a.txt"),
        (SLASH, "a.txt", "a.txt"),
        (DSLASH, "dir/sub/a.txt", "dir/sub"),
        (DSLASH, "a.txt", "."),
        (SLASHDOT, "dir/a.tar.gz", "a.tar"),
        (N, "dir/a.txt", "dir/a.txt"),
    ],
)
def test_path_rules(rule, src, want):
    assert rule.apply(src) == want


def test_arity():
    assert inferred_arity(parse_script(["whisper", "{}"])) == 1
    assert inferred_arity(parse_script(["echo"])) == 1
    assert inferred_arity(parse_script(["cp", "{1}", "out/{2/.}.png"])) == 2
    s = parse_script(["python", "upscale.py", "{}"])
    assert resolve_arity(s, None) == 1
    assert resolve_arity(s, 2) == 2
    with pytest.raises(ScriptError):
        resolve_arity(parse_script(["{3}"]), 2)
    with pytest.raises(ScriptError):
        resolve_arity(s, 0)


def test_validate_batching():
    flat = parse_script(["whisper", "{}", "--output_format", "txt"])
    validate(flat, 1, 10, False)
    validate(flat, 1, None, True)
    validate(parse_script(["python", "upscale.py", "{}"]), 2, 20, False)
    # Unbatched: anything goes.
    validate(parse_script(["cp", "{1}", "pre-{2}"]), 2, None, False)
    with pytest.raises(ScriptError, match="multiple"):
        validate(flat, 2, 5, False)
    with pytest.raises(ScriptError, match="-n and -m"):
        validate(flat, 1, 10, True)
    with pytest.raises(ScriptError, match="positional"):
        validate(parse_script(["cp", "{1}", "{2}"]), 2, 10, False)
    with pytest.raises(ScriptError, match="standalone"):
        validate(parse_script(["echo", "pre-{}"]), 1, 10, False)
    with pytest.raises(ScriptError, match="standalone"):
        validate(parse_script(["echo", "out/{/.}.txt"]), 1, 10, False)
    with pytest.raises(ScriptError, match="needs a"):
        validate(parse_script(["echo", "hi"]), 1, 10, False)


def test_hydrate_single():
    s = parse_script(["ffmpeg", "-i", "{}", "out/{/.}.mp3"])
    assert hydrate(s, [["in/a.wav"]]) == ["ffmpeg", "-i", "in/a.wav", "out/a.mp3"]
    s = parse_script(["cp", "{1}", "{2//}/{1/.}.bak"])
    assert hydrate(s, [["src/x.txt", "dst/y.txt"]]) == ["cp", "src/x.txt", "dst/x.bak"]


def test_hydrate_batch():
    s = parse_script(["whisper", "{}", "--output_format", "txt"])
    assert hydrate(s, [["a.wav"], ["b.wav"], ["c.wav"]]) == [
        "whisper", "a.wav", "b.wav", "c.wav", "--output_format", "txt",
    ]
    s = parse_script(["python", "upscale.py", "{}"])
    assert hydrate(s, [["in/1.png", "out/1.png"], ["in/2.png", "out/2.png"]]) == [
        "python", "upscale.py", "in/1.png", "out/1.png", "in/2.png", "out/2.png",
    ]
    s = parse_script(["ls", "{/}"])
    assert hydrate(s, [["a/x"], ["b/y"]]) == ["ls", "x", "y"]


def test_fit_batch():
    s = parse_script(["echo", "{}"])
    batch = [["x" * 100] for _ in range(50)]
    assert fit_batch(s, batch, env={}, limit=10**6) == 50
    # Each task is ~109 bytes; 20 KiB margin + 1500 bytes leaves room for a handful.
    n = fit_batch(s, batch, env={}, limit=20 * 1024 + 1500)
    assert 5 <= n < 50
    assert fit_batch(s, [["x" * 10**6]], env={}, limit=1000) == 1
