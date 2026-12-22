# MySQL and AWS MySQL (RDS, Aurora)

mockkit speaks MySQL's own wire protocol on `127.0.0.1`, so a MySQL client connects to it unchanged: PyMySQL,
mysql-connector, SQLAlchemy, aiomysql, and drivers in other languages. It does not run SQL. A stub names a statement
and gives the answer; a statement with no stub is an error the end-of-test check reports. (To run SQL, see
[mysql-simulator](https://github.com/phungmanhcuong/mysql-simulator).) Every row below is a test in
[`tests/test_mysql.py`](../tests/test_mysql.py), [`tests/test_mysql_state.py`](../tests/test_mysql_state.py),
[`tests/test_mysql_types.py`](../tests/test_mysql_types.py) or [`tests/test_data_api.py`](../tests/test_data_api.py).

## What is simulated, and what is not

| You want to test | mockkit | Use instead |
|---|---|---|
| A missing `commit()`, a rollback, the autocommit and in-transaction flags | yes | |
| A write that reaches a reader, a failover, a stale writer endpoint | yes | |
| Too many connections, a connection that breaks at login, in a result set or while idle in a pool | yes | |
| IAM tokens: wrong user, endpoint or Region, older than 15 minutes | yes; the signature is not verified | |
| How a driver maps errors and types | yes: SQLSTATE, BLOB, unsigned | |
| Whether the SQL is right: joins, constraints, isolation, locks, what a `SELECT` sees after an `INSERT` | **no** | a real MySQL or MariaDB |

SQL semantics need a real MySQL or MariaDB engine. Keep this server for faults, failover and authentication, which a
real engine cannot be told to do on request.

## Which protocol works

| Protocol or feature | How | Status |
|---|---|---|
| Classic protocol, text (`COM_QUERY`) | `mysql` stubs | works: PyMySQL, mysql-connector (pure), SQLAlchemy, aiomysql |
| Binary protocol (prepared statements) | the same stubs; `match.params` checks the bound values | works: mysql-connector `prepared=True`; bound ints, floats, text, NULL, dates, times, decimals |
| Result sets, OK packets, errors | `columns` + `rows`, `affected_rows` + `last_insert_id`, `error` | works (error number, SQLSTATE, message) |
| Types | `INT BIGINT TINYINT SMALLINT` (also with ` UNSIGNED`) `FLOAT DOUBLE DECIMAL DATE DATETIME TIMESTAMP TIME VARCHAR TEXT JSON BLOB BINARY VARBINARY` | works in text and binary rows; clients convert them. Bytes are base64 text in a mock file |
| SQLSTATE | an `error` without `state` gets the one of its number (1062: `23000`, 1213: `40001`, ...), else `HY000` (the [error reference](https://dev.mysql.com/doc/mysql-errors/8.0/en/server-error-reference.html) up to 3165) | works; mysql-connector picks its exception class from it |
| `SET`, `BEGIN`, `COMMIT`, `ROLLBACK`, `USE`, `SELECT 1`, `SELECT @@var`, `SELECT VERSION()`, `SELECT DATABASE()`, ping | answered without a stub (a stub for the same statement wins); a `@@var` mockkit does not know is error 1193: give the statement a stub | works; the flags follow, see [transactions](#transactions-a-missing-commit) |
| TLS | `tls=True`; the client keeps certificate checking on | works: PyMySQL, mysql-connector |
| `require_secure_transport` | `require_tls=True`: a plain connection gets error 3159 | works |
| Authentication: `mysql_native_password`, `caching_sha2_password` | `users` with a password; a wrong password is error 1045 | works; a user whose plugin differs from the greeting's gets an auth switch |
| `mysql_clear_password` (RDS IAM tokens) | a user with `"plugin": "mysql_clear_password"`, a password that may be `{"$regex": ...}`; use TLS | works |
| Faults and slow answers | `fault`, `after_rows`, `delay`, `connect`; `drop_connections()`, `down()`, the clock | works, see [faults](#faults-login-result-set-idle-connection) |
| RDS and Aurora control plane | `mockkit.rds` builders: instances, clusters (writer / reader endpoints, Serverless v2, Data API flag), snapshots, errors, waiters | works, checked against botocore's models |
| RDS Data API (`rds-data`) | `ExecuteStatement`, `BatchExecuteStatement`, transactions; `data_api: true` on a `mysql` stub reuses its rows | works, including `formatRecordsAs: JSON`, the 1 MiB limit and transaction ids |
| Secrets Manager credentials | `rds.secret_stub(name, value, pending=..., previous=...)` | works; answers by `VersionStage` and `VersionId` |
| IAM database authentication | `rds.iam_user()` + `generate_db_auth_token`, TLS required | works; the token is read (user, endpoint, Region, 15-minute lifetime, shape) |
| Aurora behaviour | `flavor: "aurora"`, `role`, `instance_id`: `@@aurora_server_id`, `@@innodb_read_only`, `AURORA_VERSION()`; a reader refuses writes; `failover()` | works, see [failover](#reader-writer-and-failover) |
| RDS Proxy, Performance Insights, RDS events | | AWS stubs only (`rds`, `pi`); no proxy behaviour |
| X Protocol (port 33060), compression, `LOAD DATA LOCAL`, multi-statements, server-side cursors, replication | | not supported |
| Packets over 16 MB | a 17 MB value in a result and in a statement | works (tested); `max_allowed_packet` is not enforced |

## A mock file

```json
{
  "mysql_server": {"users": {"app": {"password": "secret"}}},
  "mysql": [
    {
      "sql": "SELECT id, name, price FROM items WHERE id = 1",
      "columns": [{"name": "id", "type": "INT"}, "name", {"name": "price", "type": "DECIMAL"}],
      "rows": [[1, "kettle", "9.50"]]
    },
    {"sql": "INSERT INTO items (name) VALUES ('x')", "affected_rows": 1, "last_insert_id": 7},
    {"sql": "SELECT * FROM dup", "error": {"code": 1062, "state": "23000", "message": "Duplicate entry 'x'"}}
  ]
}
```

Point the code at the server with `env` placeholders:

```python
@pytest.mark.mockkit("mocks/orders.json", env={"DB_HOST": "{mysql_host}", "DB_PORT": "{mysql_port}"})
```

`{mysql_host}`, `{mysql_port}` and `{mysql_url}` are filled in when the test starts (`{mysql_reader_host}`,
`{mysql_reader_port}` and `{mysql_reader_url}` are the [reader](#reader-writer-and-failover)). The server starts when a file has
`mysql` stubs or `mysql_server`. As for HTTP stubs, an unused stub or a statement nobody answered fails the test at
the end, with the reason each stub said no.

| Key | Meaning |
|---|---|
| `sql` | The statement. Whitespace and a final `;` are ignored; case counts. Use `?` for a prepared statement |
| `sql_regex` | `re.search` on the statement, instead of `sql` |
| `connect` | `true`, instead of `sql`: the stub answers a login, with `error`, `fault` or `delay` |
| `match` | `params` (a prepared statement's bound values, partial match), `database`, `user` |
| `columns` | Names, or `{"name", "type"}`; the type is guessed from the first row when left out |
| `rows` | A list of lists, or objects (then `columns` can go) |
| `affected_rows`, `last_insert_id`, `warnings` | The OK packet |
| `error` | `{"code", "state", "message"}`: the client raises its own exception for the number; `state` follows from `code` |
| `delay`, `fault` | Seconds before answering; `connection_reset` or `empty_response` |
| `after_rows` | With `fault`: the connection breaks after this many rows of the answer |
| `data_api` | `true`: the Data API answers this statement too (see below) |
| `times`, `lenient`, `name`, `description` | As for the other stubs |

`mysql_server` takes `version`, `users` (`password`, `plugin`), `require_tls`, `default_plugin`, `flavor` (`mysql`, `rds`, `aurora`), `instance_id`,
`role` (`writer` or `reader`), `reader_instance_id` and `open_transactions` (`note`, `fail` or `ignore`).

## Transactions: a missing commit

PyMySQL, mysql-connector and aiomysql start with autocommit off, so a write without `commit()` is lost. mockkit follows
`BEGIN`, `COMMIT`, `ROLLBACK`, savepoints, `SET autocommit`, a connection reset and
[statements that commit by themselves](https://dev.mysql.com/doc/refman/8.0/en/implicit-commit.html) such as `CREATE TABLE`.
A connection that ends, or is still open at the end of the test, inside a transaction with writes is a missing commit. By
default it is listed under "mockkit notes" at the end of the run, and the test passes:

```text
test_orders.py::test_save: missing commit: connection 1 (user 'app') ended inside a transaction with writes, so a server keeps none of them:
  INSERT INTO orders (id) VALUES (1)
  a forgotten commit: call commit(), or turn autocommit on
  given up after an error: call rollback(), so that the code says it
```

| `"mysql_server": {"open_transactions": ...}` | A missing commit |
|---|---|
| `"note"` (default; `"fail"` in the next minor release) | is listed at the end of the run |
| `"fail"` | fails the test |
| `"ignore"` | says nothing |

The server cannot see why a client closed. `with pymysql.connect(...) as conn:` that an exception leaves early relies on
the close to roll back, which is correct. Call `rollback()` there, or keep `"note"`. A case in a `*.cases.json` file that
expects an error (`raises`) is never reported.

| To check | Use |
|---|---|
| What was saved, what was undone | `mockkit.mysql.committed`, `mockkit.mysql.rolled_back`: lists of statements (INSERT, UPDATE, DELETE, REPLACE, LOAD DATA) |
| One call | its `outcome` in `mockkit.mysql.calls`: `open`, `committed`, `rolled back`, `lost` |

- SQLAlchemy sends `ROLLBACK` when a connection goes back to its pool. A missing `commit()` is then an ordinary rollback:
  assert on `committed`.
- After a SQL error in the transaction, closing without `rollback()` is not reported, until the next write.
- A write whose stub has no `affected_rows`, or 0, tells the client that no row changed: it needs no commit. Give
  `affected_rows` to have it checked. The effect of `CALL` is not known.
- `SET SESSION TRANSACTION`, `SET TRANSACTION` and `SET SESSION name = value` are followed (`READ ONLY` refuses writes with
  1792, `wait_timeout` closes, `SELECT @@name` reads the value back); a value that is an expression is not computed.
- A `COMMIT` whose stub has a `fault` counts as committed; on a server the client cannot know.
- `MysqlMock` without a `Kit` has no end-of-test check: read `m.missing_commits()`.

## Faults: login, result set, idle connection

```json
{
  "mysql": [
    {"connect": true, "error": {"code": 1040, "message": "Too many connections"}, "times": 2},
    {"sql": "SELECT id FROM orders", "columns": ["id"], "rows": [[1], [2], [3]], "fault": "connection_reset", "after_rows": 2}
  ]
}
```

| When | How | The client sees |
|---|---|---|
| Login | a `connect` stub with `error`, `fault` or `delay` | the error (1040), 2013, or its connect timeout |
| Nobody listens | `with mockkit.mysql.down():` | 2003, connection refused; the same port works again afterwards |
| Instead of an answer | `fault` on the statement's stub | 2013 |
| In the middle of a result set | `fault` and `after_rows` | the first rows, then 2013 |
| Idle in a pool | `mockkit.mysql.drop_connections()` | 2006 or 2013 on the next statement |
| Idle for longer than `wait_timeout` (8 hours, or what `SET SESSION` said) | `mockkit.clock.advance(hours=9)` | the same (error 4031 is sent first, as MySQL 8.0.24 and later do) |

## Reader, writer and failover

A second endpoint with the other role starts when its address is asked for. It shares the stubs, the users and the calls.

```python
@pytest.mark.mockkit(
    "mocks/orders.json",
    env={"DB_WRITER_PORT": "{mysql_port}", "DB_READER_PORT": "{mysql_reader_port}"},
)
def test_orders_survive_a_failover(mockkit):
    orders.save("A-1")
    mockkit.mysql.failover()
    orders.save("A-2")  # fails with 1290 when the code goes on writing to the old writer
```

- A write on a reader gets error 1290 (`--read-only`), the answer the
  [Aurora guide](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/rds-proxy-endpoints.html) shows. It needs no
  stub. Aurora MySQL 3 is also reported to answer 1836; a stub with that `error` wins over the 1290. A write to a
  temporary table is refused too.
- `failover()` closes every live connection and swaps the roles. Each port stays with its instance, like an instance
  endpoint or a cluster endpoint whose DNS name still leads to the old writer. `@@innodb_read_only` and
  `@@aurora_server_id` tell which is which.
- Each call holds the `instance` that got it.

## On AWS: RDS, Aurora and the Data API

Code on AWS finds its database in three ways, and each has a stub:

```python
from mockkit import rds

stubs = [
    rds.describe_instances_stub(rds.db_instance("orders-1", host="{mysql_host}", port="{mysql_port}")),
    rds.secret_stub("prod/orders", rds.secret("app", "pw", "{mysql_host}", dbname="orders")),
]
```

`{mysql_host}` and `{mysql_port}` inside an AWS stub's response become the mock server's address when the test starts,
so code that asks `describe_db_instances` for the endpoint connects to mockkit. `rds.db_cluster(...)` gives writer
and reader endpoints, members, Serverless v2 capacity and `HttpEndpointEnabled`; `rds.creating_then_available(...)`
feeds a waiter; `rds.not_found(...)` and `rds.error(...)` are errors.

The Data API takes the same statement:

```json
{
  "mysql": [
    {
      "sql": "SELECT id, name FROM items WHERE id = :id",
      "match": {"params": {"id": 1}},
      "columns": [{"name": "id", "type": "BIGINT"}, "name"],
      "rows": [[1, "kettle"]],
      "data_api": true
    }
  ]
}
```

`rds-data` `ExecuteStatement` for that SQL with the parameter `id = 1` answers `records` (and `columnMetadata` when asked)
(`longValue`, `stringValue`, `isNull`, ...); an `error` becomes `BadRequestException`; `last_insert_id` becomes
`generatedFields`. A stub that either path used counts as used. For the rest (`BatchExecuteStatement`, transactions,
other errors) use `rds.stub("rds-data", ...)` with `rds.execute_statement`, `rds.batch_execute`,
`rds.begin_transaction` and `rds.data_api_error`.

| Data API rule | What mockkit does |
|---|---|
| `formatRecordsAs: JSON` | the twin answers `formattedRecords`, without `records` and `columnMetadata` |
| `includeResultMetadata` | `columnMetadata` is in the answer only when the request says `true` |
| [1 MiB of result](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/data-api.limitations.html) | the twin answers `UnsupportedResultException`, counted on the rows |
| `transactionId` | an id that was committed, rolled back or never begun gets `TransactionNotFoundException` (404). "Never begun" is checked when the test has a `BeginTransaction` stub. Off with `limits=False` |
| A paused Aurora Serverless database | `rds.paused_then_available(stub, pauses=1)`: `DatabaseResumingException`, then the stub. botocore does not retry it |
| Statuses | `rds.data_api_error(kind, text)` takes them from botocore's model: `DatabaseUnavailableException` is 504, which botocore retries |

IAM authentication: `users={"app": rds.iam_user()}` with `tls=True, require_tls=True` accepts the token
`generate_db_auth_token` returns (and nothing else), as RDS does; a plain connection gets error 3159. The token must be
made for the address of the mock server; `rds.iam_user(host=..., port=...)` names another endpoint, and its Region (or
`region=`) must be the one the token is signed for. `mockkit.clock.advance(minutes=16)` makes a token the code kept too
old, while one it makes afterwards is fresh, with or without
[`clock.frozen()`](flows.md#time). The reason of a refusal is in `mockkit.mysql.connections[-1]["iam_problem"]`
and under a failed test. (Tokens from aiobotocore are dated by the real clock.)

`flavor="aurora", role="reader"` makes `SELECT @@innodb_read_only` answer 1, which is what a driver checks to find the writer.

Tests: [`tests/test_rds.py`](../tests/test_rds.py).

## Python without a mock file

```python
from mockkit.mysql import MysqlMock

with MysqlMock([stub], tls=True, users={"app": {"password": "secret"}}) as m:
    conn = pymysql.connect(
        host=m.host, port=m.port, user="app", password="secret", ssl_ca=m.ca_cert, ssl_verify_cert=True
    )
```

`m.connections` lists who connected (user, database, TLS, plugin, `denied`), `m.calls` every statement, `m.unmatched`
those no stub answered.

## TLS

`@pytest.mark.mockkit(tls=True)` serves HTTPS and MySQL TLS with one throwaway CA; `{ca}` in `env=` is its PEM file.
Keep certificate checking on (`ssl_ca=` and `ssl_verify_cert=True` for PyMySQL, `ssl_ca=` for mysql-connector). PyMySQL
2.x starts TLS by itself when the server offers it; `ssl_disabled=True` forces a plain connection.

## As Given / When / Then

```python
def test_an_order_number_cannot_be_used_twice(story):
    story.given("order A-1 already exists", stub="orders/order_a1_already_exists")
    placed = story.when("a customer places order A-1 again", shop_db.create_order, "A-1", "Bob", "5.00")
    with story.then("the order is refused as a duplicate"):
        assert placed.raised(shop_db.DuplicateOrder)
```

Six stories: a lookup through the driver, the same lookup through the Data API from the same stub, a duplicate
order, a new order, IAM login over TLS, and a report that must run on an Aurora reader
([`examples/stories/test_orders_db.py`](../examples/stories/test_orders_db.py), living document:
[Orders database](stories.md#orders-database)). The code under test is
[`examples/howto/shop_db.py`](../examples/howto/shop_db.py). A `mysql_server` in a stub file (users, flavor, role) can be
loaded by a Given, as long as nothing has connected yet.

## Fails when

- A statement differs from the stub's by a value: `sql: stub has 'SELECT ... WHERE id = 1'`, and the code gets error 1105.
- A prepared statement's bound values differ from `match.params`.
- A client sends a `Decimal` through mysql-connector: it arrives as text (`"3.10"`), as against a real server.
- A Data API request has other `parameters` than the stub's: no stub answers it.
- The client does not trust the CA: the handshake fails before any statement.
