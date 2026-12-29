"""Mock files in Jsonnet: read wherever mockkit reads JSON, filled with `values`, and never written."""

import json
import sys
from decimal import Decimal

import boto3
import pytest

from mockkit import Kit, MockError, openapi
from mockkit.cli import main
from mockkit.spec import load

pytestmark = pytest.mark.usefixtures("weak_stubs")  # the stubs here are weak on purpose

ORDER = """
local shop = import 'shop.libsonnet';
function(status='paid', n=1) {
  aws: [shop.get('o-%d' % i, status) for i in std.range(1, n)],
}
"""
SHOP = """
{
  get(id, status):: {
    service: 'dynamodb', operation: 'GetItem', plain: true, match: { Key: { pk: id } },
    response: { Item: { pk: id, status: status } },
  },
}
"""
APP = """
import boto3

def status(order_id="o-1"):
    key = {"pk": {"S": order_id}}
    return boto3.client("dynamodb").get_item(TableName="orders", Key=key)["Item"]["status"]["S"]
"""


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")

    def write(**files):
        for name, text in files.items():
            path = tmp_path / name.replace("__", "/").replace("_DOT_", ".")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text if isinstance(text, str) else json.dumps(text))
        return tmp_path

    return write


@pytest.fixture
def shop(folder):
    return folder(order_DOT_jsonnet=ORDER, shop_DOT_libsonnet=SHOP)


def status(order_id="o-1"):
    item = boto3.client("dynamodb").get_item(TableName="orders", Key={"pk": {"S": order_id}})["Item"]
    return item["status"]["S"]


# -- reading ----------------------------------------------------------------------------------------------------------


def test_imports_loops_and_default_arguments(shop):
    with Kit("order.jsonnet", base=shop, settle=0):
        assert status() == "paid"


def test_values_fill_the_arguments(shop):
    with Kit("order.jsonnet", base=shop, settle=0, values={"status": 'a "b" é', "n": 2}):
        assert [status("o-1"), status("o-2")] == ['a "b" é'] * 2


def test_load_takes_values_and_an_unused_stub_names_the_file(shop):
    with pytest.raises(MockError, match=r"unused stub order.jsonnet#aws\[1\]"):
        with Kit(base=shop, settle=0) as kit:
            kit.load("order.jsonnet", values={"n": 2})
            assert status() == "paid"


def test_fractions_are_the_same_as_in_json(folder):
    base = folder(
        a_DOT_jsonnet="{description: 'x', env: {A: 'b'}, resources: {tables: {t: [{pk: 'a', price: 19.99}]}}}"
    )
    with Kit("a.jsonnet", base=base, settle=0, apply_env=False) as kit:
        assert kit.items("t") == [{"pk": "a", "price": Decimal("19.99")}]


@pytest.mark.parametrize(
    "text, values, said",
    [
        ("{\n  aws: [}\n", None, r"a.jsonnet:2:9"),
        ("{ aws: error 'no stock' }", None, r"no stock\n.*a.jsonnet:1:8"),
        ("import 'gone.libsonnet'", None, r"gone.libsonnet"),
        ("function(status) {}", None, r"(?i)missing argument.*status"),
        ("function(status='paid') {}", {"state": "paid"}, r"no parameter state"),
        ("{ aws: [] }", {"state": "paid"}, r"no mock file takes them; write function\("),
        ("function(x=1) {}", {"x": {1, 2}}, r"values must be JSON"),
        ("function(x=1) {}", {"x": float("nan")}, r"values must be JSON"),
        ("{ aws: [], aws: [] }", None, r"(?i)duplicate field"),
        ("{ asw: [] }", None, r"unknown top-level key\(s\) \['asw'\]"),
        ("{ env: { A: 12345678901234567890 } }", None, r"number 12345678901234567168 is too large .* write it as text"),
        ("{ env: { A: -9007199254740993 } }", None, r"is too large"),
        ("[]", None, r"top level must be an object"),
    ],
)
def test_a_mistake_says_what_and_where(folder, text, values, said):
    with pytest.raises(MockError, match=said) as e:
        Kit("a.jsonnet", base=folder(a_DOT_jsonnet=text), values=values)
    assert "RUNTIME ERROR" not in str(e.value) and "\t" not in str(e.value)


def test_the_largest_whole_number_that_is_exact(folder):
    doc = load(
        folder(a_DOT_jsonnet="{ resources: { tables: { t: [{ pk: 'a', n: 9007199254740991 }] } } }") / "a.jsonnet"
    )
    assert doc["resources"]["tables"]["t"][0]["n"] == 9007199254740991


def test_a_missing_file_and_values_for_json(folder):
    base = folder(a_DOT_json={"aws": []})
    with pytest.raises(MockError, match="No such file"):
        Kit("gone.jsonnet", base=base)
    with pytest.raises(MockError, match="no mock file takes them"):
        Kit("a.json", base=base, values={"x": 1})
    with pytest.raises(MockError, match=r"a.json takes no values \['x'\]"):
        Kit(base=base).load("a.json", values={"x": 1})


def test_values_go_to_the_files_that_take_them(shop, folder):
    folder(world_DOT_json={"env": {"A": "1"}}, more_DOT_jsonnet="{ env: { B: '2' } }")
    files = ("world.json", "order.jsonnet", "more.jsonnet")
    with Kit(*files, base=shop, settle=0, apply_env=False, values={"status": "new"}) as kit:
        assert status() == "new"
        assert kit.environment() == {"A": "1", "B": "2"}


def test_without_the_package_only_jsonnet_fails(folder, monkeypatch):
    base = folder(a_DOT_jsonnet="{}", b_DOT_json={"env": {"A": "1"}})
    monkeypatch.setitem(sys.modules, "_gojsonnet", None)
    monkeypatch.setitem(sys.modules, "_jsonnet", None)
    assert Kit("b.json", base=base).environment() == {"A": "1"}
    with pytest.raises(MockError, match=r'install "mockkit\[jsonnet\]"'):
        Kit("a.jsonnet", base=base)


# -- the other files --------------------------------------------------------------------------------------------------


def test_json_and_jsonnet_include_each_other(folder):
    base = folder(
        a_DOT_json={"include": "deep/b.jsonnet", "env": {"A": "a"}},
        deep__b_DOT_jsonnet="{ include: 'c.json', env: { A: 'b', B: 'b' } }",
        deep__c_DOT_json={"env": {"B": "c", "C": "c"}},
    )
    assert Kit("a.json", base=base).environment() == {"A": "a", "B": "b", "C": "c"}


def test_response_file(folder):
    stub = {"service": "ssm", "operation": "GetParameter", "response_file": "p.jsonnet"}
    base = folder(a_DOT_json={"aws": [stub]}, p_DOT_jsonnet="{ Parameter: { Value: 'v-' + 1 } }")
    with Kit("a.json", base=base, settle=0):
        assert boto3.client("ssm").get_parameter(Name="x")["Parameter"]["Value"] == "v-1"


ROLE = """
function(table='orders') {
  Version: '2012-10-17',
  Statement: [{ Effect: 'Allow', Action: ['dynamodb:GetItem'], Resource: 'arn:aws:dynamodb:*:*:table/' + table }],
}
"""


@pytest.mark.parametrize(
    "policy, allowed",
    [
        ("role.jsonnet", True),
        ({"file": "role.jsonnet", "values": {"table": "orders"}}, True),
        ({"file": "role.jsonnet", "values": {"table": "prices"}}, False),
    ],
)
def test_a_role(shop, folder, policy, allowed):
    folder(role_DOT_jsonnet=ROLE)
    with Kit("order.jsonnet", base=shop, settle=0, policy=policy, strict=False) as kit:
        with kit.as_role():
            if allowed:
                assert status() == "paid"
            else:
                with pytest.raises(Exception, match="AccessDenied"):
                    status()


def test_a_mistake_in_a_role(folder):
    with pytest.raises(MockError, match="policy: role.jsonnet: .*no parameter tabel"):
        Kit(base=folder(role_DOT_jsonnet=ROLE), policy={"file": "role.jsonnet", "values": {"tabel": "x"}})


def test_an_openapi_document(folder):
    spec = "{ openapi: '3.0.0', paths: { ['/' + p]: {} for p in ['a', 'b'] } }"
    base = folder(api_DOT_jsonnet=spec, bad_DOT_jsonnet="{")
    assert list(openapi.load_spec(base / "api.jsonnet")["paths"]) == ["/a", "/b"]
    with pytest.raises(MockError, match="bad.jsonnet:1"):
        openapi.load_spec(base / "bad.jsonnet")


# -- the command line -------------------------------------------------------------------------------------------------


def test_render_and_check(shop, capsys):
    file = str(shop / "order.jsonnet")
    assert main(["render", file, "--value", "status=new=1", "--value", "n=2"]) == 0
    stubs = json.loads(capsys.readouterr().out)["aws"]
    assert [s["response"]["Item"] for s in stubs] == [{"pk": f"o-{i}", "status": "new=1"} for i in (1, 2)]
    assert main(["check", file, "--value", "n=0"]) == 0
    assert main(["render", file, "--value", "state=new"]) == 2
    assert "no parameter state" in capsys.readouterr().err
    assert main(["render", file, "--value", "status"]) == 2
    assert "name=value" in capsys.readouterr().err


def test_doctor_lists_jsonnet(shop, capsys):
    assert main(["doctor", str(shop)]) == 0
    assert "order.jsonnet: no recording header" in capsys.readouterr().out


# -- in pytest --------------------------------------------------------------------------------------------------------


@pytest.fixture
def proj(pytester, monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    pytester.makepyfile(app=APP)

    def run(*args, files, test, passed=0, failed=0, errors=0):
        pytester.makepyfile(test_app="import app, pytest\n\n" + test)
        for name, text in files.items():
            path = pytester.path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        result = pytester.runpytest_subprocess("-p", "no:cacheprovider", *args)
        result.assert_outcomes(passed=passed, failed=failed, errors=errors)
        return result.stdout.str()

    return run


FILES = {"mocks/order.jsonnet": ORDER, "mocks/shop.libsonnet": SHOP}


def test_one_file_for_many_variants(proj):
    test = """
@pytest.mark.parametrize("want", [
    pytest.param(s, marks=pytest.mark.mockkit("mocks/order.jsonnet", values={"status": s})) for s in ("paid", "new")])
def test_status(want):
    assert app.status() == want
"""
    proj(files=FILES, test=test, passed=2)


def test_values_of_one_marker_do_not_reach_the_files_of_another(proj):
    test = """
pytestmark = pytest.mark.mockkit("mocks/world.jsonnet")

@pytest.mark.mockkit("mocks/order.jsonnet", values={"status": "new"})
def test_status():
    assert app.status() == "new"
"""
    proj(files={**FILES, "mocks/world.jsonnet": "function(size=1) { env: { SIZE: '%d' % size } }"}, test=test, passed=1)


OWN = {"mocks/test_app/test_status.jsonnet": "function(s='paid') { aws: [(import '../shop.libsonnet').get('o-1', s)] }"}
OWN["mocks/shop.libsonnet"] = SHOP


def test_found_by_the_name_of_the_test(proj):
    proj(files=OWN, test="@pytest.mark.mockkit\ndef test_status():\n    assert app.status() == 'paid'\n", passed=1)


def test_found_by_name_with_values(proj):
    test = "@pytest.mark.mockkit(values={'s': 'new'})\ndef test_status():\n    assert app.status() == 'new'\n"
    proj(files=OWN, test=test, passed=1)


def test_values_without_a_file_are_a_mistake(proj):
    out = proj(files={}, test="@pytest.mark.mockkit(values={'s': 1})\ndef test_status():\n    pass\n", errors=1)
    assert "values= needs a mock file" in out
    out = proj(files={}, test="@pytest.mark.mockkit(values=['s'])\ndef test_status():\n    pass\n", errors=1)
    assert "values= needs a mock file" in out
    test = "@pytest.mark.mockkit('mocks/order.jsonnet', values=['s'])\ndef test_status():\n    pass\n"
    assert "values= takes a dict" in proj(files=FILES, test=test, errors=1)


def test_the_same_name_twice_is_a_mistake(proj):
    files = {**OWN, "mocks/test_app/test_status.json": "{}"}
    out = proj(files=files, test="@pytest.mark.mockkit\ndef test_status():\n    pass\n", errors=1)
    assert "test_status.json and test_status.jsonnet have the same name; keep one" in out


def test_an_unused_file_is_named_and_an_imported_one_is_used(proj):
    test = "@pytest.mark.mockkit\ndef test_status():\n    assert app.status() == 'paid'\n"
    own = "local r = import 'recorded.json'; local l = import 'lib.libsonnet'; { aws: [l.first(r)] }"
    stub = {"service": "dynamodb", "operation": "GetItem", "response": {"Item": {"status": {"S": "paid"}}}}
    files = {
        "mocks/test_app/test_status.jsonnet": own,
        "mocks/test_app/recorded.json": json.dumps({"aws": [stub]}),
        "mocks/test_app/lib.libsonnet": "{ first(r):: r.aws[0], more:: import 'deep.jsonnet' }",
        "mocks/test_app/deep.jsonnet": "{}",
    }
    proj(files=files, test=test, passed=1)
    out = proj(files={"mocks/test_app/test_stauts.jsonnet": "{}"}, test=test, errors=1)
    assert "no test in test_app.py uses ['test_stauts.jsonnet']" in out


def test_a_file_only_some_values_include_is_used(proj):
    test = """
@pytest.mark.parametrize("name", [
    pytest.param(n, marks=pytest.mark.mockkit(values={"name": n})) for n in ("a", "b")])
def test_status(name, mockkit):
    assert mockkit.environment() == {"NAME": name}
"""
    folder = "mocks/test_app/"
    files = {folder + "test_status.jsonnet": "function(name) { include: name + '.json' }"}
    files |= {f"{folder}{n}.json": json.dumps({"env": {"NAME": n}}) for n in "ab"}
    proj(files=files, test=test, passed=2)


def test_a_story_finds_its_stub(proj):
    test = """
@pytest.mark.parametrize("name", ["order", "mocks/order.jsonnet"])
def test_status(story, name):
    story.given("a paid order", stub=name)
    assert story.when("we ask", app.status).value == "paid"
"""
    proj(files=FILES, test=test, passed=2)


CASES = """
{
  call: 'app:double',
  cases: [{ name: 'double of %d' % n, input: [n], output_file: 'out.jsonnet' } for n in [2, 3]],
}
"""


def test_cases(proj, pytester):
    pytester.makepyfile(app="def double(n):\n    return {'n': 2 * n}\n")
    files = {"x.cases.jsonnet": CASES, "out.jsonnet": "{ n: 2 * 2 }"}
    out = proj(files=files, test="", passed=1, failed=1)
    assert "x.cases.jsonnet: case 'double of 3'" in out and "output.n: expected 4, got 6" in out


def test_a_mistake_in_a_cases_file(proj):
    out = proj(files={"x.cases.jsonnet": "{\n  cases: [}"}, test="", errors=1)
    assert "x.cases.jsonnet:2:11" in out and "not valid JSON" not in out


# -- never written ----------------------------------------------------------------------------------------------------

EMPTY = "// my comment\n{ aws: [] }\n"


def test_fill_prints_what_to_copy(proj, pytester):
    test = "@pytest.mark.mockkit('mocks/a.jsonnet')\ndef test_status():\n    app.status()\n"
    out = proj("--mockkit-fill", files={"mocks/a.jsonnet": EMPTY}, test=test, failed=1)
    assert (pytester.path / "mocks/a.jsonnet").read_text() == EMPTY
    assert "mockkit does not write into Jsonnet. Copy into a.jsonnet:" in out
    copied = json.loads(out.split("Copy into a.jsonnet:\n")[1].split("\n}")[0] + "\n}")
    assert copied["aws"][0]["operation"] == "GetItem" and "$todo" in copied["aws"][0]["response"]
    # copied but not filled in: counted, and not offered again
    out = proj("--mockkit-fill", files={"mocks/a.jsonnet": json.dumps(copied)}, test=test, failed=1)
    assert "mocks/a.jsonnet: 1 $todo left" in out and "Copy into" not in out


def test_record_is_refused_before_any_call(folder):
    base = folder(a_DOT_jsonnet=EMPTY)
    for name in ("a.jsonnet", "new.jsonnet"):
        with pytest.raises(MockError, match="record into a .json file and `import` it"):
            Kit(name, base=base, record=True)
    assert (base / "a.jsonnet").read_text() == EMPTY
