from conformance.report import OUT, render


def test_the_parity_table_is_current():
    assert OUT.read_text(encoding="utf-8") == render(), "run `python -m conformance.report`"
