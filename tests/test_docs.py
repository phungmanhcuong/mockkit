"""The docs must not drift from the code: links resolve, quoted code equals the files it shows, quoted messages come
from real runs, and generated pages equal what tools/gen_docs.py produces now."""

import json
import re
import sys
from pathlib import Path

import boto3
import pytest

from mockkit import AwsMock, MockError

ROOT = Path(__file__).resolve().parent.parent
PAGES = [
    ROOT / "README.md",
    ROOT / "CHANGELOG.md",
    ROOT / "CONTRIBUTING.md",
    ROOT / "SECURITY.md",
    *sorted((ROOT / "docs").glob("*.md")),
]
sys.path.insert(0, str(ROOT / "tools"))
import gen_docs  # noqa: E402


def anchors(page: Path) -> set[str]:
    text = page.read_text()
    heads = {re.sub(r"[^\w\- ]", "", h.strip().lower()).replace(" ", "-") for h in re.findall(r"^#+ (.+)$", text, re.M)}
    return heads | set(re.findall(r'<a id="([^"]+)"', text))


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.relative_to(ROOT).as_posix())
def test_links_and_images_resolve(page):
    text = page.read_text()
    targets = re.findall(r"\]\(([^)\s]+)\)", text) + re.findall(r'(?:src|srcset|href)="([^"]+)"', text)
    for t in targets:
        if t.startswith(("http://", "https://", "mailto:")):
            continue
        path, _, frag = t.partition("#")
        target = (page.parent / path).resolve() if path else page
        assert target.exists(), f"{page.name}: broken link {t}"
        if frag and target.suffix == ".md":
            assert frag in anchors(target), f"{page.name}: no anchor #{frag} in {target.name}"


def test_readme_code_blocks_equal_the_files_they_show():
    text = (ROOT / "README.md").read_text()
    blocks = re.findall(r"<!-- (file|function): ([^ ]+) -->\n```\w*\n(.*?)\n```", text, re.S)
    assert len(blocks) == 5
    for kind, ref, code in blocks:
        if kind == "file":
            assert code == (ROOT / ref).read_text().rstrip(), ref
        else:
            file, name = ref.split("::")
            assert code == gen_docs.functions(ROOT / file)[name], ref


@pytest.mark.parametrize("page", ["docs/flows.md", "docs/mockito.md", "docs/setup.md", "docs/which-mock.md"])
def test_guides_show_the_real_examples(page):
    quoted = re.findall(r"<!-- function: ([^ ]+) -->\n```python\n(.*?)\n```", (ROOT / page).read_text(), re.S)
    assert quoted
    for ref, code in quoted:
        file, name = ref.split("::")
        assert code == gen_docs.functions(ROOT / file)[name], ref


def test_message_quoted_in_the_docs_is_real(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    quoted = "match.Key.pk.S: stub wants 'SKU#kettle', request has 'kettle'"
    assert quoted in (ROOT / "README.md").read_text() and quoted in (ROOT / "docs/getting-started.md").read_text()
    stub = {
        "service": "dynamodb",
        "operation": "GetItem",
        "plain": True,
        "match": {"Key": {"pk": "SKU#kettle"}},
        "response": {},
    }
    table = boto3.resource("dynamodb", region_name="ap-southeast-1").Table("inventory")
    with AwsMock([stub]), pytest.raises(MockError) as e:
        table.get_item(Key={"pk": "kettle"})
    assert quoted in str(e.value)


@pytest.mark.parametrize("path", list(gen_docs.outputs()), ids=lambda p: p.relative_to(ROOT).as_posix())
def test_generated_docs_are_up_to_date(path):
    assert path.read_text() == gen_docs.outputs()[path], f"run: uv run python tools/gen_docs.py ({path.name})"


def test_cookbook_lists_every_example_test():
    names = {
        n
        for f in ("test_howto.py", "test_cookbook.py", "test_cookbook_module.py")
        for n in gen_docs.functions(ROOT / "examples/howto" / f)
        if n.startswith("test_")
    }
    listed = {t.split("::")[1] for r in gen_docs.RECIPES for t in r[6]}
    assert names - listed == set(), f"example tests missing from the cookbook: {sorted(names - listed)}"


def test_living_document_matches_the_story_examples():
    """docs/stories.md is what `pytest examples/stories examples/flows --mockkit-stories=docs/stories.md` writes now."""
    import subprocess

    out = ROOT / "docs" / "stories.md"
    fresh = ROOT / "docs" / ".stories.check.md"  # same folder: links are relative to the document
    try:
        r = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "-p",
                "no:cacheprovider",
                "examples/stories",
                "examples/flows",
                f"--mockkit-stories={fresh}",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        assert r.returncode == 0, r.stdout[-2000:]
        assert fresh.read_text() == out.read_text(), (
            "run: uv run pytest examples/stories examples/flows --mockkit-stories=docs/stories.md"
        )
    finally:
        fresh.unlink(missing_ok=True)


def test_the_auto_guide_shows_the_real_files():
    text = (ROOT / "docs/auto.md").read_text()
    blocks = re.findall(r"<!-- file: ([^ ]+) -->\n```\w*\n(.*?)\n```", text, re.S)
    assert len(blocks) == 4
    for ref, code in blocks:
        assert code == (ROOT / ref).read_text().rstrip(), ref


def _auto_project(pytester, monkeypatch):
    import shutil

    shutil.copytree(ROOT / "examples/auto", pytester.path, dirs_exist_ok=True)
    monkeypatch.syspath_prepend(pytester.path)
    for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_DEFAULT_REGION"):
        monkeypatch.delenv(k, raising=False)
    for name in ("orders", "test_orders"):
        monkeypatch.delitem(sys.modules, name, raising=False)


def test_the_auto_example_passes_with_only_its_ini_and_its_mock_files(pytester, monkeypatch):
    _auto_project(pytester, monkeypatch)
    pytester.runpytest_subprocess("-q", "-p", "no:cacheprovider").assert_outcomes(passed=2)


def test_the_auto_guide_failure_message_and_the_misspelled_file_are_real(pytester, monkeypatch):
    _auto_project(pytester, monkeypatch)
    guide = (ROOT / "docs/auto.md").read_text()
    f = pytester.path / "mocks/test_orders/test_ship.json"
    app = pytester.path / "orders.py"  # a bug: the order is queued but its status is never updated
    app.write_text(app.read_text().replace("    table.update_item(", "    return 'queued'\n    table.update_item("))
    out = pytester.runpytest_subprocess("-q", "-p", "no:cacheprovider", "-k", "test_ship")
    out.assert_outcomes(failed=1, deselected=1)
    shown = 'expect.tables.orders: the table holds [{"pk": "o-1", "status": "paid"}]'
    assert shown in guide and shown in out.stdout.str()
    assert '  the file says [{"pk": "o-1", "status": "shipping"}]' in guide
    f.rename(f.with_name("test_shpi.json"))
    out = pytester.runpytest_subprocess("-q", "-p", "no:cacheprovider")
    assert "no test in test_orders.py uses ['test_shpi.json']" in out.stdout.str()


def _setup_project(pytester, monkeypatch):
    """examples/setup copied as a project of its own: its pytest.ini (mockkit_offline) is the only setup."""
    import shutil

    shutil.copytree(ROOT / "examples/setup", pytester.path, dirs_exist_ok=True)
    monkeypatch.syspath_prepend(pytester.path)
    for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_DEFAULT_REGION"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_PROFILE", "prod")  # offline removes it; a real profile is never used
    for name in ("worker", "shipping", "test_worker", "test_shipping"):
        monkeypatch.delitem(sys.modules, name, raising=False)


def test_the_setup_example_passes_with_only_its_ini(pytester, monkeypatch):
    _setup_project(pytester, monkeypatch)
    pytester.runpytest_inprocess("-q", "-p", "no:cacheprovider").assert_outcomes(passed=2)


def test_the_setup_guide_first_fill_run_is_real(pytester, monkeypatch):
    _setup_project(pytester, monkeypatch)
    for f in (pytester.path / "mocks").iterdir():
        f.unlink()
    out = pytester.runpytest_inprocess("-q", "-p", "no:cacheprovider", "--mockkit-fill", "-k", "one_job")
    out.assert_outcomes(failed=1)
    assert "added 1 stub to mocks/one_job.json (1 $todo left)" in out.stdout.str()
    (stub,) = json.loads((pytester.path / "mocks/one_job.json").read_text())["aws"]
    assert stub["operation"] == "ReceiveMessage"
    assert (
        stub["match"]["QueueUrl"] == "https://sqs.ap-southeast-1.amazonaws.com/123456789012/jobs"
    )  # as the guide shows
    assert "Messages[{MessageId, ReceiptHandle" in stub["response"]["$todo"]
