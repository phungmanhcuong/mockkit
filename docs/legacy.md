# Code without tests

Old code is hard to test for two reasons: nobody knows where to begin, and it calls things that must not be called. This
page gives an order that works without changing the code first.

## Where to test

Ask the code:

```bash
mockkit scan src/
```

It reads the files and never runs them. The answer has three lists:

| List | Which functions | What to do |
|---|---|---|
| 1. Start here | Nobody in the files calls them, and they reach AWS, a web address or a database: Lambda handlers, jobs, commands | Test these first, through mockkit. What they do is what users see, so these tests stay true when the inside changes |
| 2. No mocks needed | They only calculate and decide | Test every branch directly, in [JSON](cases.md) or Python. This is where many tests are cheap |
| 3. Cut later | Rules between calls | Not yet. When list 1 has tests, move the rules into functions of their own; then they are in list 2 |

For each function of list 1 it says what to mock, what stands in the way with its line, and prints a first test.

The scan follows names, not types. It does not see calls through `getattr`, a registry or a library. A function that
gets a client as an argument is not put in list 2 when the scan is not sure.

## In which order

1. **Take one function from list 1**, and one usual case. Copy the printed test.
2. **Let mockkit write the stubs**: `pytest --mockkit-fill`, type the answers, run again ([setup](setup.md)). The stub file is
   now a list of everything the function does outside.
3. **Write down what it answers today**, right or wrong. Name a strange one `test_odd_...`, and ask somebody. Do not repair
   it in the same step.
4. **One test for each branch**, until a planted mistake in any line fails a test. Coverage shows the lines nobody ran.
5. **Now clean**: cut out the rules, one at a time. The tests of steps 3 and 4 do not change, and they stay green.
6. **Test the rules directly**, and repair the odd ones, each with its own change.

## What stands in the way, and how to get past it without a change

| In the code | In the test |
|---|---|
| A web address: `requests.post("https://pay.example.com/...")` | `hosts=["https://pay.example.com"]` on the marker, see [below](#addresses-written-into-the-code) |
| A database address: `pymysql.connect(host="db.internal")` | `hosts=["mysql://db.internal"]` |
| A boto3 client made when the file is loaded | Nothing: it is answered already |
| `os.environ["TABLE"]` read when the file is loaded | `env=` on the marker, and import the module inside the test |
| Something remembered between calls: a global, `@cache`, a single object | `importlib.reload(module)`, or set it back with `monkeypatch.setattr` |
| `datetime.now()`, `time.time()` | `with mockkit.clock.frozen():` ([time](flows.md#time)) |
| `time.sleep(30)` | `sleep="skip"` on the marker; `mockkit.waits` then says how long it would have slept ([reference](reference.md#nobody-waits)) |
| `uuid4()` in a request | `{"$regex": "..."}` in the stub, or no word about it |
| `except Exception: pass` | Check what is stored or sent. A call without a stub fails the test at its end, also when the code hid the error |
| A constructor that connects to everything | `hosts=`; or `object.__new__(Manager)` and set the two attributes that one method uses |
| A script without functions | `runpy.run_path("export.py", run_name="__main__")`, with `monkeypatch.setattr("sys.argv", [...])` |
| `sys.exit(3)` | `with pytest.raises(SystemExit) as end:` and check `end.value.code` |
| E-mail over SMTP, FTP, another database | `mockkit.replace("smtplib.SMTP", runs=Fake)`: mockkit does not speak these ([reference](reference.md#a-python-function-in-the-way)) |

## Addresses written into the code

```python
@pytest.mark.mockkit("mocks/paid.json", hosts=["https://pay.example.com"])
def test_a_charge():
    assert billing.charge("o-1", 4200) == "paid"
```

While the test runs, Python looks this name up and finds mockkit's server. With `https` the server shows a certificate for
the name from a CA made for this test, and the client is told to trust it, so it goes on checking certificates.

| Works | Does not |
|---|---|
| requests, httpx, urllib3, `urllib.request`; PyMySQL. Tested with http and https | A client that does not ask Python for the address: `curl` in a subprocess, `mysql.connector` with its C part |
| Several names. For one path at two companies, `"match": {"headers": {"host": "a.example.com"}}` | `http` and `https` names in one test: there is one server |
| Another port: `hosts=["http://old.example.com:8080"]` | An https client that chose its own certificates (`verify="ca.pem"`), or an `httpx.Client` made when the file is loaded |

Names of the test, its class and its module count together. The address of an AWS service is not needed here: boto3 is
answered in another way.

For new code, read the address from a variable and use [`env={"PAY_URL": "{url}"}`](setup.md).

## What not to do

- **Do not start with the inside.** A test for each small function of old code breaks with the first cleaning.
- **Do not mock your own functions.** Mock what leaves the process. Your own functions run for real, or the test proves little.
- **Do not repair while you write down.** Two changes at once, and a red test does not say which one it was.
- **Do not aim at 100 %.** Begin where a mistake costs money, or where the next change comes.

## Examples

In [mockkit-by-example](https://github.com/phungmanhcuong/mockkit-by-example): `legacy` has a Lambda function of 60 lines before
and after cleaning with the same tests, a class that connects in its constructor, and a script without functions.
`blueprint` shows the structure to aim for.
