"""`mockkit.replace`: a Python function gives way for one test, with the checks that pytest's monkeypatch lacks."""

import asyncio
import sys
import threading

import boto3
import pytest

from mockkit import Kit, MockError

SHOP = """
import payment
from payment import charge
from payment import charge as take

class Declined(Exception): ...
class Cart:
    def total(self, tax=0): return 100 + tax
    @staticmethod
    def rate(country): return 19
    @classmethod
    def make(cls, n=1): return cls.__name__, n
class Big(Cart): ...
def buy(): return payment.charge("o-1", 500)
def buy_wrong(): return payment.charge("o-1")
def buy_direct(): return charge("o-1", 500), take("o-2", cents=1)
async def later(n): return n
async def wait(): return await later(2)
LIMIT = 5
"""


@pytest.fixture
def shop(tmp_path, monkeypatch):
    tmp_path.joinpath("payment.py").write_text('def charge(order, cents, *, tip=0): return f"{order}: {cents + tip}"\n')
    tmp_path.joinpath("shop_app.py").write_text(SHOP)
    monkeypatch.syspath_prepend(tmp_path)
    import shop_app

    yield shop_app
    for name in ("shop_app", "payment"):
        sys.modules.pop(name)


def test_returns_raises_runs_and_the_real_one_comes_back(shop):
    with Kit() as kit:
        kit.replace("payment.charge", returns="ok", times=1)
        assert shop.buy() == "ok"
        assert shop.buy() == "o-1: 500"  # times=1: then the real function
    with Kit() as kit:
        kit.replace("payment.charge", raises=shop.Declined("no"))
        with pytest.raises(shop.Declined, match="no"):
            shop.buy()
    with Kit() as kit:
        kit.replace("payment.charge", runs=lambda order, cents: (order, cents * 2))
        assert shop.buy() == ("o-1", 1000)
    with Kit() as kit:
        kit.replace("payment.charge")
        assert shop.buy() is None
    assert shop.buy() == "o-1: 500"
    assert shop.buy_direct() == ("o-1: 500", "o-2: 1")


def test_a_call_the_real_function_would_not_take_is_an_error(shop):
    """monkeypatch lets it pass."""
    with Kit() as kit:
        kit.replace("payment.charge", returns="ok", lenient=True)
        with pytest.raises(
            TypeError, match=r"payment.charge\(\) missing a required argument: 'cents'.*\(order, cents, \*"
        ):
            shop.buy_wrong()


def test_copies_made_by_an_import_are_replaced_too(shop):
    with Kit() as kit:
        r = kit.replace("payment.charge", returns="ok")
        assert shop.buy_direct() == ("ok", "ok")
        assert [c.request for c in r.calls] == [{"order": "o-1", "cents": 500}, {"order": "o-2", "cents": 1}]


def test_a_replacement_nobody_uses_fails_the_test(shop):
    with pytest.raises(MockError, match=r"unused test_replace.py:\d+: replace payment.charge: nobody called it"):
        with Kit(settle=0) as kit:
            kit.replace("payment.charge")
    with Kit(settle=0) as kit:
        kit.replace("payment.charge", lenient=True)


def test_a_late_use_from_a_thread_counts(shop):
    with Kit() as kit:
        kit.replace("payment.charge")
        threading.Timer(0.15, shop.buy).start()


def test_verify_and_in_order_know_it_among_the_calls_to_aws(shop):
    with Kit() as kit:
        kit.stub("sqs.ListQueues", {}, {})
        kit.replace("payment.charge")
        boto3.client("sqs", region_name="us-east-1").list_queues()
        shop.buy()
        shop.buy_direct()
        kit.verify("payment.charge", times=3)
        (first,) = kit.verify("payment.charge", match={"cents": lambda c: c > 400, "order": "o-1"}, at_least=2)[:1]
        kit.in_order("sqs.ListQueues", first)
        with pytest.raises(MockError, match="not in order"):
            kit.in_order(first, "sqs.ListQueues")
        with pytest.raises(MockError, match="match.cents: stub wants 7, request has 500"):
            kit.verify("payment.charge", match={"cents": 7})
        with pytest.raises(MockError, match="replaced in this test: payment.charge"):
            kit.verify("payment.chrage", times=0)
        with pytest.raises(MockError, match="plain= is for AWS"):
            kit.verify("payment.charge", plain=True, times=3)


def test_methods(shop):
    with Kit() as kit:
        a = kit.replace("shop_app.Cart.total", returns=1)
        b = kit.replace("shop_app.Cart.rate", returns=2)
        c = kit.replace("shop_app.Cart.make", runs=lambda cls, n=1: (cls.__name__, "fake", n))
        assert (shop.Cart().total(tax=5), shop.Cart.rate("DE"), shop.Cart().rate("DE")) == (1, 2, 2)
        assert (shop.Cart.make(3), shop.Big.make()) == (("Cart", "fake", 3), ("Big", "fake", 1))
        assert [x.calls[0].request for x in (a, b, c)] == [{"tax": 5}, {"country": "DE"}, {"n": 3}]
    assert (shop.Cart().total(5), shop.Cart.rate("DE"), shop.Big.make()) == (105, 19, ("Big", 1))


def test_an_inherited_method_is_replaced_in_the_class_that_was_named(shop):
    with Kit() as kit:
        kit.replace("shop_app.Big.total", returns=1)
        assert (shop.Big().total(), shop.Cart().total()) == (1, 100)
    assert shop.Big().total() == 100 and "total" not in vars(shop.Big)


def test_async_functions(shop):
    async def twice(n):
        return n * 2

    for more, expected in (({"returns": 9}, 9), ({"runs": twice}, 4), ({"runs": lambda n: n * 3}, 6)):
        with Kit() as kit:
            kit.replace("shop_app.later", times=1, **more)
            assert asyncio.run(shop.wait()) == expected
            assert asyncio.run(shop.wait()) == 2


def test_a_crash_after_the_real_function_did_its_work(shop):
    done = []
    with Kit() as kit:

        def dies(*args, **kwargs):
            done.append(real.original(*args, **kwargs))
            raise MemoryError

        real = kit.replace("payment.charge", runs=dies, times=1)
        with pytest.raises(MemoryError):
            shop.buy()
        assert shop.buy() == "o-1: 500"
    assert done == ["o-1: 500"]


def test_a_second_replacement_goes_before_the_first(shop):
    real = shop.payment.charge
    with Kit() as kit:
        kit.replace("payment.charge", returns="usual")
        kit.replace("payment.charge", returns="once", times=1)
        assert [shop.buy(), shop.buy()] == ["once", "usual"]
    assert shop.payment.charge is real and shop.charge is real


def test_a_reference_that_was_kept_leads_back(shop):
    with Kit() as kit:
        kit.replace("payment.charge", returns="ok")
        import payment

        kept = payment.charge
        assert kept("o", 1) == "ok" and kept.__name__ == "charge"
    assert kept("o", 1) == "o: 1"


@pytest.mark.parametrize(
    ("target", "why"),
    [
        ("payment", "takes the name of a function with its module"),
        ("payment.", "takes the name of a function with its module"),
        (3, "takes the name of a function with its module"),
        ("payment.chrage", "payment has no 'chrage'; did you mean 'charge'"),
        ("shop_app.Crat.total", "shop_app has no 'Crat'; did you mean 'Cart'"),
        ("no_such.thing", "no module 'no_such'"),
        ("shop_app.LIMIT", "is no function but 5; use pytest's monkeypatch.setattr"),
        ("boto3.client", "mockkit.stub"),
        ("time.sleep", 'sleep="skip"'),
        ("time.time", "clock.frozen"),
        ("datetime.datetime.now", "clock.frozen"),
    ],
)
def test_what_cannot_be_replaced_says_what_to_do(shop, target, why):
    with pytest.raises(MockError, match=why):
        Kit().replace(target)


def test_a_broken_import_is_not_hidden(tmp_path, monkeypatch):
    tmp_path.joinpath("broken_mod.py").write_text("import not_installed_here\n")
    monkeypatch.syspath_prepend(tmp_path)
    with pytest.raises(ModuleNotFoundError, match="not_installed_here"):
        Kit().replace("broken_mod.run")


@pytest.mark.parametrize("more", [{"returns": 1, "raises": ValueError}, {"times": 0}, {"times": True}])
def test_wrong_arguments(shop, more):
    with pytest.raises(MockError, match=r"test_replace.py:\d+: replace payment.charge: (give one|times must)"):
        Kit().replace("payment.charge", **more)
    assert shop.buy() == "o-1: 500"


def test_a_function_of_c_and_a_class(shop, tmp_path):
    with Kit() as kit:
        kit.replace("os.getcwd", returns="/here")
        kit.replace("smtplib.SMTP", returns="mail server")
        import os
        import smtplib

        assert (os.getcwd(), smtplib.SMTP("h", port=25)) == ("/here", "mail server")
        with pytest.raises(TypeError, match="hots"):
            smtplib.SMTP(hots="h")


def test_a_failed_test_shows_the_call(pytester):
    pytester.makepyfile(pay_mod="def charge(order, cents, password=None): ...\n")
    pytester.makepyfile(
        "import pay_mod\ndef test_x(mockkit):\n    mockkit.replace('pay_mod.charge')\n"
        "    pay_mod.charge('o-1', 5, password='p1')\n    assert 0\n"
    )
    text = pytester.runpytest("-p", "no:cacheprovider").stdout.str()
    assert '#1 pay_mod.charge {"order": "o-1", "cents": 5, "password": "***"}\n   answered by test_a_failed' in text
