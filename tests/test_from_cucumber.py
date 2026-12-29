"""Learned from Cucumber: a step that does nothing does not pass (undefined steps), a story of words is planned
(pending steps), Background, And, tables, and the rule that a story is an example of."""

import pytest

HEAD = "import pytest\nfrom mockkit.story import Fact, feature\n"


@pytest.fixture
def run(pytester):
    """run(test source) -> the result, its output, and the document."""
    pytester.makeini("[pytest]\nmockkit_offline = true\nxfail_strict = true\n")

    def _run(source, *args):
        pytester.path.joinpath("test_it.py").write_text(HEAD + source)
        out = pytester.runpytest("-p", "no:cacheprovider", "--mockkit-stories=s.md", *args)
        page = pytester.path / "s.md"
        return out, out.stdout.str(), page.read_text() if page.exists() else ""

    return _run


# -- a step that does nothing ----------------------------------------------------------------------------------------

DONE = "    story.when('it is done', print, 'x')\n"


def test_a_then_without_with_fails_the_test(run):
    out, text, page = run(f"def test_x(story):\n{DONE}    story.then('999 kettles are left')\n")
    out.assert_outcomes(failed=1)  # the test itself, not an error after it
    assert "Then '999 kettles are left' did nothing: write `with story.then(...):`" in text
    assert "❌ Then 999 kettles are left" in text
    assert "- ❌ **Then** 999 kettles are left" in page


def test_a_when_without_an_action_fails_the_test(run):
    body = "    story.when('it is done')\n    with story.then('so'):\n        assert 1\n"
    out, text, page = run(f"def test_x(story):\n{body}")
    out.assert_outcomes(failed=1)
    assert "When 'it is done' did nothing: pass the action" in text
    assert "✅ Then so" in text and "- **Then** so" in page  # found at the end: the steps after it did run


@pytest.mark.parametrize(
    "block",
    [
        "with story.then('so'):\n        pass",
        "with story.then('so'):\n        ...",
        "with story.then('so'):\n        'to do'",
        "with story.then(\n        'so'\n    ):\n        pass",
        "with story.then('so'), open(__file__):\n        pass",
    ],
)
def test_an_empty_then_fails_the_test(run, block):
    out, text, _ = run(f"def test_x(story):\n{DONE}    {block}\n")
    out.assert_outcomes(failed=1)
    assert "Then 'so' checks nothing: its block is empty" in text


@pytest.mark.parametrize(
    "block",
    [
        "with story.then('so'):\n        assert 1",
        "with story.then('so'): assert 1",
        "with story.then('so'):\n        check()",
        "with story.then('so'):\n        pass\n        assert 1",
        "with open(__file__):\n        with story.then('so'):\n            check()",
        "then = story.then('so')\n    with then:\n        check()",
    ],
)
def test_a_then_that_does_something_passes(run, block):
    out, _, _ = run(f"def check():\n    pass\ndef test_x(story):\n{DONE}    {block}\n")
    out.assert_outcomes(passed=1)


def test_all_steps_that_do_nothing_are_named_at_once(run):
    body = "    x = 1\n    story.when('a')\n    story.then('b')\n    with story.then('c'):\n        pass\n"
    _, text, _ = run(f"def test_x(story):\n{body}")
    assert "When 'a' did nothing" in text and "Then 'b' did nothing" in text and "Then 'c' checks nothing" in text


def test_an_error_nobody_looked_at_is_said_first(run):
    body = "    story.when('it breaks', int, 'x')\n    with story.then('so'):\n        pass\n"
    _, text, _ = run(f"def test_x(story):\n{body}")
    assert "ValueError: invalid literal" in text and "checks nothing" not in text


def test_the_error_of_a_failed_test_stands(run):
    out, text, _ = run(f"def test_x(story):\n{DONE}    story.then('so')\n    assert 1 == 2\n")
    out.assert_outcomes(failed=1)
    assert "assert 1 == 2" in text and "did nothing" not in text


# -- planned ----------------------------------------------------------------------------------------------------------

WORDS = "    '''A customer gives kettles back.'''\n    story.given('a customer has 2 kettles')\n"
REST = "    story.when('the customer gives 1 back')\n    story.then('13 are in stock')\n"


def test_a_story_of_words_is_planned(run):
    out, text, page = run(f"def test_x(story):\n{WORDS}{REST}", "-rs")
    out.assert_outcomes(skipped=1)
    assert "planned: only words so far" in text
    assert (
        "### 🚧 A customer gives kettles back\n\n*Planned: nobody has built this yet.*\n\n- **Given** a customer"
        in page
    )
    assert "- **When** the customer gives 1 back\n- **Then** 13 are in stock" in page
    assert (
        "| ⏭️ Skipped | 🚧 Planned |\n|---|---:|---:|---:|---:|---:|---:|\n| General | 1 | 1 | 0 | 0 | 0 | 1 |" in page
    )


@pytest.mark.parametrize(
    "source",
    [
        f"class TestX:\n    def test_x(self, story):\n{WORDS}".replace("\n    ", "\n        ").replace(
            "        def", "    def"
        ),
        "@pytest.mark.parametrize('n', [1])\ndef test_x(story, n):\n    story.given(f'{n} kettle')\n",
        "def test_x(story):\n    story.given('these', table=[{'a': 1}])\n    pass\n",
        "async def test_x(story):\n    story.given('a')\n",
    ],
)
def test_also_planned(run, source):
    out, _, page = run(source)
    if "async" not in source:  # pytest without a plugin does not run it
        out.assert_outcomes(skipped=1)
        assert "🚧" in page


@pytest.mark.parametrize(
    ("body", "outcome"),
    [
        ("    story.given('a')\n    assert 1\n", "passed"),  # the check is plain code
        ("    story.given('a', run=lambda: 1)\n", "passed"),
        ("    n = 2\n    story.given(f'{n} kettles')\n    story.then('b')\n", "failed"),  # begun, and not done
        (f"{DONE}    story.then('b')\n", "failed"),
        ("    '''Only a title.'''\n", "passed"),
    ],
)
def test_not_planned(run, body, outcome):
    out, _, page = run(f"def test_x(story):\n{body}")
    out.assert_outcomes(**{outcome: 1})
    assert "🚧" not in page and "Planned" not in page  # no column either


def test_an_expected_failure_is_not_taken_for_a_plan(run):
    out, _, _ = run("@pytest.mark.xfail\ndef test_x(story):\n    story.given('a')\n")
    out.assert_outcomes(failed=1)  # strict: it passed


def test_planned_with_xdist(run):
    pytest.importorskip("xdist")
    source = f"@feature('S')\ndef test_x(story):\n{WORDS}@feature('S')\ndef test_y(story):\n{DONE}"
    assert run(source, "-n", "2")[2] == run(source, "-n", "0")[2]


# -- tables -----------------------------------------------------------------------------------------------------------

ROWS = "[{'product': 'kettle', 'qty': 12}, {'product': 'a|b'}, {'qty': None}]"


@pytest.mark.parametrize(
    "step",
    [
        f"story.given('these are in stock', table={ROWS}, run=lambda: 1)",
        f"story.given(Fact('these are in stock', table={ROWS}))",
        f"with story.then('these are in stock', table={ROWS}): assert 1",
    ],
)
def test_a_table_is_shown_under_its_step(run, step):
    out, text, page = run(f"def test_x(story):\n    {step}\n    assert 1 == 2\n")
    out.assert_outcomes(failed=1)
    assert (
        "in stock\n     | product | qty  |\n     | kettle  | 12   |\n     | a|b     |      |\n     |         | None |"
        in text
    )
    shown = "in stock\n\n  | product | qty |\n  |---|---|\n  | kettle | 12 |\n  | a\\|b |  |\n  |  | None |\n"
    assert shown in page


@pytest.mark.parametrize("table", ["[]", "{}", "[1]", "[{}]", "'x'", "({'a': 1},)"])
def test_a_table_is_a_list_of_dicts(run, table):
    _, text, _ = run(f"def test_x(story):\n    story.given('these', table={table})\n    assert 1\n")
    assert "'these': table= takes a list of dicts, one for each row; got" in text


def test_a_later_row_may_bring_a_new_column(run):
    _, _, page = run("def test_x(story):\n    story.given('these', table=[{'a': 1}, {'a': 2, 'b': 3}])\n    assert 1\n")
    assert "  | a | b |\n  |---|---|\n  | 1 |  |\n  | 2 | 3 |\n" in page


def test_a_fact_holds_its_own_table(run):
    _, text, _ = run("def test_x(story):\n    story.given(Fact('a'), table=[{'a': 1}])\n    assert 1\n")
    assert "TypeError: given(Fact(...), stub=... or table=...): put it inside the Fact" in text


# -- And, Background --------------------------------------------------------------------------------------------------


def test_and_for_the_same_word_again(run):
    body = "    story.given('a')\n    story.given('b')\n" + DONE + "    for t in 'cd':\n        with story.then(t):\n"
    _, text, page = run(f"def test_x(story):\n{body}            assert t != 'd'\n")
    assert "- **Given** a\n- **And** b\n- **When** it is done\n- **Then** c\n- ❌ **And** d\n" in page
    assert "✅ Given b" in text  # the report of a failed test names each step as it is written


SHOP = "@pytest.fixture\ndef shop(story):\n    story.given('the shop is open')\n    story.given('12 kettles')\n"


def test_what_fixtures_tell_is_the_background(run):
    source = f"{SHOP}def test_x(shop, story):\n{DONE}def test_y(shop, story):\n    story.given('rain')\n{DONE}"
    _, _, page = run(source)
    told = "- **Given** the shop is open\n- **And** 12 kettles\n\n### ✅ X\n"
    assert f"**Background**, true for every scenario here:\n\n{told}" in page
    assert page.count("the shop is open") == 1
    assert "### ✅ Y\n\n- **Given** rain\n- **When** it is done" in page


@pytest.mark.parametrize(
    "source",
    [
        f"{SHOP}def test_x(shop, story):\n{DONE}def test_y(story):\n{DONE}",  # one story does without
        f"{SHOP}@pytest.mark.parametrize('n', [1, 2])\ndef test_x(shop, story, n):\n{DONE}",  # only one story
        "".join(f"def test_{n}(story):\n    story.given('the shop is open')\n{DONE}" for n in "xy"),  # in the tests
    ],
)
def test_no_background(run, source):
    _, _, page = run(source)
    assert "Background" not in page and "- **Given** the shop is open" in page


def test_only_what_all_have_is_background(run):
    source = (
        "@pytest.fixture\ndef shop(story, request):\n    story.given('open')\n    story.given(request.node.name)\n"
        f"def test_x(shop, story):\n{DONE}def test_y(shop, story):\n{DONE}"
    )
    _, _, page = run(source)
    assert "here:\n\n- **Given** open\n\n### ✅ X\n\n- **Given** test_x\n" in page


def test_a_story_asked_for_inside_the_test_has_no_background(run):
    get = "    story = request.getfixturevalue('story')\n    story.given('open')\n"
    _, _, page = run("".join(f"def test_{n}(request):\n{get}{DONE}" for n in "xy"))
    assert "Background" not in page


# -- rules ------------------------------------------------------------------------------------------------------------


def test_stories_stand_under_their_rule(run):
    source = f"""
pytestmark = feature("Stock")

@feature(rule="B first, as in the file")
def test_b(story):
{DONE}
def test_free(story):
{DONE}
@feature(rule="A | second")
class TestA:
    def test_a1(self, story):
    {DONE}
    @feature("Other", rule="C")
    def test_c(self, story):
    {DONE}
    @feature("Third")
    def test_d(self, story):
    {DONE}
"""
    _, _, page = run(source)
    heads = [line for line in page.splitlines() if line.startswith("##")]
    assert heads == [
        *("## Other", "### Rule: C", "#### ✅ C"),
        *(
            "## Stock",
            "### ✅ Free",
            "### Rule: B first, as in the file",
            "#### ✅ B",
            "### Rule: A \\| second",
            "#### ✅ A1",
        ),
        *("## Third", "### ✅ D"),  # a rule belongs to the feature it was written for
    ]


def test_the_nearest_rule_counts(run):
    test = f"    @feature(rule='near')\n    def test_x(self, story):\n    {DONE}"
    _, _, page = run(f"pytestmark = feature('Stock', rule='far')\n@feature(rule='middle')\nclass TestA:\n{test}")
    assert "### Rule: near" in page and "middle" not in page and "far" not in page


@pytest.mark.parametrize("mark", ["feature('Stock', rul='x')", "feature('Stock', 'x')"])
def test_a_misspelled_feature_is_refused(run, mark):
    """It was ignored without a word."""
    out, text, _ = run(f"@{mark}\ndef test_x(story):\n{DONE}")
    out.assert_outcomes(errors=1)
    assert "feature(name, rule=...): unknown" in text
