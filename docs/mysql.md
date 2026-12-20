# MySQL and AWS MySQL (RDS, Aurora)

mockkit speaks MySQL's own wire protocol on `127.0.0.1`, so a MySQL client connects to it unchanged: PyMySQL,
mysql-connector, SQLAlchemy, aiomysql, and drivers in other languages. It does not run SQL. A stub names a statement
and gives the answer; a statement with no stub is an error the end-of-test check reports. (To run SQL, see
[mysql-simulator](https://github.com/phungmanhcuong/mysql-simulator).) Every row below is a test in
[`tests/test_mysql.py`](../tests/test_mysql.py).

## Which protocol works

| Protocol or feature | How | Status |
|---|---|---|
| Classic protocol, text (`COM_QUERY`) | `mysql` stubs | works: PyMySQL, mysql-connector (pure), SQLAlchemy, aiomysql |
| Binary protocol (prepared statements) | the same stubs; `match.params` checks the bound values | works: mysql-connector `prepared=True`; bound ints, floats, text, NULL, dates, times, decimals |
| Result sets, OK packets, errors | `columns` + `rows`, `affected_rows` + `last_insert_id`, `error` | works (error number, SQLSTATE, message) |
| Types | `INT BIGINT TINYINT SMALLINT FLOAT DOUBLE DECIMAL DATE DATETIME TIMESTAMP TIME VARCHAR TEXT JSON` | works in text and binary rows; clients convert them |
| `SET`, `BEGIN`, `COMMIT`, `ROLLBACK`, `USE`, `SELECT 1`, `SELECT @@var`, `SELECT VERSION()`, `SELECT DATABASE()`, ping | answered without a stub (a stub for the same statement wins) | works |
| TLS | `tls=True`; the client keeps certificate checking on | works: PyMySQL, mysql-connector |
| `require_secure_transport` | `require_tls=True`: a plain connection gets error 3159 | works |
| Authentication: `mysql_native_password`, `caching_sha2_password` | `users` with a password; a wrong password is error 1045 | works; a user whose plugin differs from the greeting's gets an auth switch |
| `mysql_clear_password` (RDS IAM tokens) | a user with `"plugin": "mysql_clear_password"`, a password that may be `{"$regex": ...}`; use TLS | works |
| Faults and slow answers | `fault: connection_reset`, `delay` | works |
| RDS and Aurora control plane | `mockkit.rds` builders: instances, clusters (writer / reader endpoints, Serverless v2, Data API flag), snapshots, errors, waiters | works, checked against botocore's models |
| RDS Data API (`rds-data`) | `ExecuteStatement`, `BatchExecuteStatement`, transactions; `data_api: true` on a `mysql` stub reuses its rows | works, including `formatRecordsAs: JSON` |
| Secrets Manager credentials | `rds.secret_stub(...)` | works |
| IAM database authentication | `rds.iam_user()` + `generate_db_auth_token`, TLS required | works; the token is read (user, 15-minute lifetime, shape; `host=` / `port=` check the endpoint) |
| Aurora behaviour | `flavor: "aurora"`, `role`, `instance_id`: `@@aurora_server_id`, `@@innodb_read_only`, `AURORA_VERSION()` | works |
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

`{mysql_host}`, `{mysql_port}` and `{mysql_url}` are filled in when the test starts. The server starts when a file has
`mysql` stubs or `mysql_server`. As for HTTP stubs, an unused stub or a statement nobody answered fails the test at
the end, with the reason each stub said no.

| Key | Meaning |
|---|---|
| `sql` | The statement. Whitespace and a final `;` are ignored; case counts. Use `?` for a prepared statement |
| `sql_regex` | `re.search` on the statement, instead of `sql` |
| `match` | `params` (a prepared statement's bound values, partial match), `database`, `user` |
| `columns` | Names, or `{"name", "type"}`; the type is guessed from the first row when left out |
| `rows` | A list of lists, or objects (then `columns` can go) |
| `affected_rows`, `last_insert_id`, `warnings` | The OK packet |
| `error` | `{"code", "state", "message"}`: the client raises its own exception for the number |
| `delay`, `fault` | Seconds before answering; `connection_reset` or `empty_response` |
| `data_api` | `true`: the Data API answers this statement too (see below) |
| `times`, `lenient`, `name`, `description` | As for the other stubs |

`mysql_server` takes `version`, `users` (`password`, `plugin`), `require_tls`, `default_plugin`, `flavor` (`mysql`, `rds`, `aurora`), `instance_id` and `role` (`writer` or `reader`).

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

`rds-data` `ExecuteStatement` for that SQL with the parameter `id = 1` answers `columnMetadata` and `records`
(`longValue`, `stringValue`, `isNull`, ...); an `error` becomes `BadRequestException`; `last_insert_id` becomes
`generatedFields`. A stub that either path used counts as used. For the rest (`BatchExecuteStatement`, transactions,
`formatRecordsAs: JSON`, other errors) use `rds.stub("rds-data", ...)` with `rds.execute_statement`, `rds.batch_execute`,
`rds.begin_transaction` and `rds.data_api_error`.

IAM authentication: `users={"app": rds.iam_user()}` with `tls=True, require_tls=True` accepts the token
`generate_db_auth_token` returns (and nothing else), as RDS does; a plain connection gets error 3159.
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
