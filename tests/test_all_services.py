"""Every operation of every boto3 service goes through mockkit (tests/aws_walk.py), and docs/services.md says
what that run found. The page is written by the script, so its numbers cannot drift from the code."""

import aws_walk


def test_every_operation_and_the_services_page():
    rows = aws_walk.walk_all(workers=4)
    failed = [r for r in rows if r[3] == "FAIL"]
    assert not failed, failed[:5]
    assert len(rows) > 19_000
    assert sum(r[3] in (aws_walk.OK, aws_walk.STREAM) for r in rows) / len(rows) > 0.99
    readme = (aws_walk.ROOT / "README.md").read_text(encoding="utf-8")
    services = len({r[0] for r in rows})
    assert f"all {len(rows):,} operations of {services} services" in readme, "the README quotes these numbers"
    fresh = aws_walk.page(rows)
    assert aws_walk.PAGE.read_text(encoding="utf-8") == fresh, (
        "docs/services.md is out of date: run `uv run python tests/aws_walk.py --write`"
    )
