"""AWS-hosted MySQL: answers shaped like RDS, Aurora, the RDS Data API and Secrets Manager.

Each function returns a plain dict. The `*_stub` functions return AWS stubs (`AwsMock([...])`, or the `aws` list of a
mock document); mockkit checks them against botocore's own models when they load, so a wrong key fails the test at
once. `data_api_twin`, and `secret_stub` with `pending` or `previous`, pick the answer from the request: they hold a
function, so they are for Python, not for a JSON file.
The wire protocol itself (a driver connecting to the endpoint) is `mockkit.mysql`."""

from __future__ import annotations

import base64
import json
import re
import threading
from collections.abc import Callable
from decimal import Decimal
from typing import Any

from .mysql import BINARY_TYPES

ACCOUNT, REGION = "123456789012", "ap-southeast-1"

# --- control plane: RDS and Aurora -------------------------------------------------------------------------------


def db_instance(
    identifier: str,
    *,
    engine: str = "mysql",
    version: str = "8.0.36",
    status: str = "available",
    host: str | None = None,
    port: int = 3306,
    instance_class: str = "db.t4g.micro",
    cluster: str | None = None,
    multi_az: bool = False,
    iam_auth: bool = True,
    storage_gb: int = 20,
    master_user: str = "admin",
    region: str = REGION,
    account: str = ACCOUNT,
) -> dict:
    """One `DBInstances` entry. `host` defaults to an RDS-style name; pass the mock server's host to connect."""
    body: dict = {
        "DBInstanceIdentifier": identifier,
        "DBInstanceClass": instance_class,
        "Engine": engine,
        "EngineVersion": version,
        "DBInstanceStatus": status,
        "MasterUsername": master_user,
        "AllocatedStorage": 1 if engine.startswith("aurora") else storage_gb,
        "MultiAZ": multi_az,
        "StorageEncrypted": True,
        "IAMDatabaseAuthenticationEnabled": iam_auth,
        "DBInstanceArn": f"arn:aws:rds:{region}:{account}:db:{identifier}",
        "DbiResourceId": "db-" + identifier.upper().replace("-", "")[:26],
        "AvailabilityZone": f"{region}a",
        "PubliclyAccessible": False,
        "AutoMinorVersionUpgrade": True,
    }
    if status == "available":
        body["Endpoint"] = {
            "Address": host or f"{identifier}.c0mockkit.{region}.rds.amazonaws.com",
            "Port": port,
            "HostedZoneId": "Z2MOCKKITZONE",
        }
    if cluster:
        body["DBClusterIdentifier"] = cluster
    return body


def db_cluster(
    identifier: str,
    *,
    engine: str = "aurora-mysql",
    version: str = "8.0.mysql_aurora.3.05.2",
    status: str = "available",
    host: str | None = None,
    reader_host: str | None = None,
    port: int = 3306,
    members: list[str] | None = None,
    writer: str | None = None,
    serverless_v2: tuple[float, float] | None = None,
    data_api: bool = False,
    iam_auth: bool = True,
    master_user: str = "admin",
    region: str = REGION,
    account: str = ACCOUNT,
) -> dict:
    """One `DBClusters` entry (Aurora MySQL). `serverless_v2=(min, max)` ACUs; `data_api` turns the HTTP endpoint on."""
    members = members or [f"{identifier}-1"]
    writer = writer or members[0]
    body: dict = {
        "DBClusterIdentifier": identifier,
        "Engine": engine,
        "EngineVersion": version,
        "Status": status,
        "MasterUsername": master_user,
        "Port": port,
        "MultiAZ": len(members) > 1,
        "StorageEncrypted": True,
        "IAMDatabaseAuthenticationEnabled": iam_auth,
        "HttpEndpointEnabled": data_api,
        "DBClusterArn": f"arn:aws:rds:{region}:{account}:cluster:{identifier}",
        "DbClusterResourceId": "cluster-" + identifier.upper().replace("-", "")[:20],
        "DBClusterMembers": [
            {
                "DBInstanceIdentifier": m,
                "IsClusterWriter": m == writer,
                "DBClusterParameterGroupStatus": "in-sync",
                "PromotionTier": 1,
            }  # fmt: skip
            for m in members
        ],
    }
    if status == "available":
        body["Endpoint"] = host or f"{identifier}.cluster-c0mockkit.{region}.rds.amazonaws.com"
        body["ReaderEndpoint"] = reader_host or f"{identifier}.cluster-ro-c0mockkit.{region}.rds.amazonaws.com"
    if serverless_v2:
        body["ServerlessV2ScalingConfiguration"] = {"MinCapacity": serverless_v2[0], "MaxCapacity": serverless_v2[1]}
    return body


def db_snapshot(identifier: str, instance: str, *, status: str = "available", engine: str = "mysql") -> dict:
    return {
        "DBSnapshotIdentifier": identifier,
        "DBInstanceIdentifier": instance,
        "Engine": engine,
        "Status": status,
        "SnapshotType": "manual",
        "DBSnapshotArn": f"arn:aws:rds:{REGION}:{ACCOUNT}:snapshot:{identifier}",
    }


def error(code: str, message: str, status: int = 400) -> dict:
    """An error for an AWS stub: `{"error": ...}` goes in the stub as is."""
    return {"code": code, "message": message, "status": status}


def not_found(identifier: str) -> dict:
    return error("DBInstanceNotFound", f"DBInstance {identifier} not found.", 404)


def stub(service: str, operation: str, response: dict | None = None, err: dict | None = None, **match: Any) -> dict:
    out: dict = {"service": service, "operation": operation}
    if match:
        out["match"] = match
    out.update({"error": err} if err else {"response": response or {}})
    return out


def describe_instances_stub(*instances: dict, **match: Any) -> dict:
    return stub("rds", "DescribeDBInstances", {"DBInstances": list(instances)}, **match)


def describe_clusters_stub(*clusters: dict, **match: Any) -> dict:
    return stub("rds", "DescribeDBClusters", {"DBClusters": list(clusters)}, **match)


def creating_then_available(instance: dict) -> list[dict]:
    """Stubs for a waiter: `creating` once, then `available` (a stubbed waiter does not sleep)."""
    creating = {**instance, "DBInstanceStatus": "creating"}
    creating.pop("Endpoint", None)
    name = instance["DBInstanceIdentifier"]
    return [
        {**describe_instances_stub(creating, DBInstanceIdentifier=name), "times": 1},
        describe_instances_stub(instance, DBInstanceIdentifier=name),
    ]


# --- Secrets Manager: the credentials code reads before it connects ---------------------------------------------------


def secret(
    username: str,
    password: str,
    host: str,
    port: int | str = 3306,
    dbname: str | None = None,
    engine: str = "mysql",
    cluster: str | None = None,
) -> dict:
    """The JSON an RDS-managed secret holds (also what a rotation Lambda writes). `{mysql_host}` and
    `{mysql_port}` become the mock server's address, as in every AWS answer."""
    body: dict = {"username": username, "password": password, "engine": engine, "host": host, "port": port}
    if dbname:
        body["dbname"] = dbname
    if cluster:
        body["dbClusterIdentifier"] = cluster
    return body


def secret_stub(
    name: str, value: dict, *, pending: dict | None = None, previous: dict | None = None, **match: Any
) -> dict:
    """`GetSecretValue` for this secret. `value` is the AWSCURRENT version, which a request that names no version gets;
    `pending` (AWSPENDING, during a rotation) and `previous` (AWSPREVIOUS) are the others. With one of them, a
    request may name a `VersionStage`, a `VersionId` or both, which must then be the same version; for a version that is
    not there the answer is ResourceNotFoundException. With `value` alone every request gets it.
    Source: docs.aws.amazon.com/secretsmanager/latest/apireference/API_GetSecretValue.html"""
    arn = f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:{name}-AbCdEf"
    versions = [
        {"ARN": arn, "Name": name, "VersionId": f"mockkit-{stage.lower():-<24}", "SecretString": json.dumps(v),
         "VersionStages": [stage]}
        for stage, v in (("AWSCURRENT", value), ("AWSPENDING", pending), ("AWSPREVIOUS", previous))
        if v is not None
    ]  # fmt: skip
    out = stub("secretsmanager", "GetSecretValue", versions[0], SecretId=match.pop("SecretId", name), **match)
    if len(versions) == 1:
        return out  # plain data, for a JSON file too: it answers whatever version the request names
    return {**out, "_choose": _secret_version, "_versions": versions}


def _secret_version(entry: dict, request: dict) -> dict:
    version, stage = request.get("VersionId"), request.get("VersionStage")
    if version is None and stage is None:
        stage = "AWSCURRENT"
    for v in entry["_versions"]:
        if version in (None, v["VersionId"]) and (stage is None or stage in v["VersionStages"]):
            return {"response": v}
    named = ", ".join(f"{k} {x}" for k, x in (("VersionId", version), ("VersionStage", stage)) if x is not None)
    text = (
        f"Secrets Manager can't find the resource that you asked for. (mockkit: the stub has no version with {named})"
    )
    return {"error": error("ResourceNotFoundException", text)}


# --- RDS Data API (`rds-data`): Aurora's HTTP endpoint ---------------------------------------------------------

_JDBC = {"TINYINT": -6, "SMALLINT": 5, "INT": 4, "BIGINT": -5, "FLOAT": 7, "DOUBLE": 8, "DECIMAL": 3, "VARCHAR": 12,
         "TEXT": -1, "DATE": 91, "TIME": 92, "DATETIME": 93, "TIMESTAMP": 93, "JSON": 12,
         "BLOB": -4, "BINARY": -2, "VARBINARY": -3}  # fmt: skip


def field(value: Any) -> dict:
    """A Python value as a Data API `Field`."""
    if value is None:
        return {"isNull": True}
    if isinstance(value, bool):
        return {"booleanValue": value}
    if isinstance(value, int):
        return {"longValue": value}
    if isinstance(value, float):
        return {"doubleValue": value}
    if isinstance(value, bytes):
        return {"blobValue": value}
    if isinstance(value, (list, tuple)):
        return {"arrayValue": {"stringValues": [str(v) for v in value]}}
    return {
        "stringValue": str(value)
        if isinstance(value, Decimal)
        else value
        if isinstance(value, str)
        else json.dumps(value)
    }


def parameter(name: str, value: Any, type_hint: str | None = None) -> dict:
    """A `parameters` entry of `ExecuteStatement`, for `match`."""
    out = {"name": name, "value": field(value)}
    if type_hint:
        out["typeHint"] = type_hint
    return out


def _kind_of(sample: Any) -> str:
    if isinstance(sample, bool):
        return "TINYINT"
    if isinstance(sample, int):
        return "BIGINT"
    return "DOUBLE" if isinstance(sample, float) else "VARCHAR"


def execute_statement(
    columns: list[str | tuple[str, str]] | None = None,
    rows: list[list] | None = None,
    *,
    updated: int = 0,
    generated: list | None = None,
    as_json: bool = False,
    table: str = "",
    schema: str = "",
) -> dict:
    """An `ExecuteStatement` answer. `columns`: names or (name, MySQL type); `generated`: new auto-increment ids.
    `as_json` is the answer to `formatRecordsAs: JSON`: `formattedRecords`, no `records` and no `columnMetadata`."""
    out: dict = {"numberOfRecordsUpdated": updated}
    if generated:
        out["generatedFields"] = [field(g) for g in generated]
    if columns is None:
        return out
    names = [c if isinstance(c, str) else c[0] for c in columns]
    rows = rows or []
    kinds = []
    for i, c in enumerate(columns):
        if not isinstance(c, str):
            kinds.append(c[1].upper())
            continue
        sample = next((r[i] for r in rows if r[i] is not None), None)
        kinds.append(_kind_of(sample))
    if as_json:
        out["formattedRecords"] = json.dumps([dict(zip(names, r, strict=True)) for r in rows], default=_json_value)
        return out
    out["columnMetadata"] = [
        {"name": n, "label": n, "typeName": k, "type": _JDBC.get(k.removesuffix(" UNSIGNED"), 12), "nullable": 1,
         "isSigned": k not in ("VARCHAR", *BINARY_TYPES) and not k.endswith(" UNSIGNED"),
         "isAutoIncrement": False, "isCaseSensitive": k in ("VARCHAR", "TEXT"), "isCurrency": False,
         "precision": 0, "scale": 0, "tableName": table, "schemaName": schema, "arrayBaseColumnType": 0}
        for n, k in zip(names, kinds, strict=True)
    ]  # fmt: skip
    out["records"] = [[field(v) for v in r] for r in rows]
    return out


def _json_value(v: Any) -> str:
    return blob(v) if isinstance(v, bytes) else str(v)


def batch_execute(*generated: list, count: int | None = None) -> dict:
    """A `BatchExecuteStatement` answer: one `updateResults` entry per parameter set."""
    sets = [{"generatedFields": [field(g) for g in ids]} if ids else {} for ids in generated]
    return {"updateResults": sets if count is None else (sets + [{}] * count)[:count]}


def begin_transaction(transaction_id: str = "mockkit-tx-1") -> dict:
    return {"transactionId": transaction_id}


def data_api_error(kind: str, message: str) -> dict:
    """A Data API error, with the status botocore's model gives it: DatabaseErrorException and BadRequestException (SQL
    and constraint errors) 400, ForbiddenException 403, TransactionNotFoundException 404, DatabaseUnavailableException
    504 (botocore retries it), ServiceUnavailableError 503, InternalServerErrorException 500, ..."""
    from .aws import service_model

    shape = service_model("rds-data").shape_for_error_code(kind)
    status = shape.metadata.get("error", {}).get("httpStatusCode", 400) if shape is not None else 400
    return error(kind, message, int(status))


def paused_then_available(then: dict, pauses: int = 1) -> list[dict]:
    """Stubs for an Aurora Serverless database that was paused: DatabaseResumingException for the first `pauses` calls,
    then the stub `then` (from `execute_statement_stub`, or `stub("rds-data", "BeginTransaction", ...)`). botocore does
    not retry this error; the code must."""
    text = (  # docs.aws.amazon.com/rdsdataservice/latest/APIReference/API_ExecuteStatement.html
        "A request was cancelled because the Aurora Serverless DB instance was paused. The Data API request "
        "automatically resumes the DB instance. Wait a few seconds and try again."
    )
    asked = {k: then[k] for k in ("service", "operation", "match", "region") if k in then}
    return [{**asked, "error": data_api_error("DatabaseResumingException", text), "times": pauses}, then]


class DataApiTransactions:
    """Which `transactionId`s are open. An id that was committed or rolled back is gone, and so is one that no
    BeginTransaction gave out, when the test has a BeginTransaction stub (without one, ids come from the test itself).
    AWS answers TransactionNotFoundException (404), "The transaction ID wasn't found."
    (docs.aws.amazon.com/rdsdataservice/latest/APIReference/API_CommitTransaction.html)."""

    def __init__(self) -> None:
        self._open: dict[str, int] = {}  # how often each id was begun and not finished: a stub may give one id twice
        self._lock = threading.Lock()

    def refuse(self, service: str, operation: str, request: dict, entries: list[dict]) -> dict | None:
        tx = request.get("transactionId") if service == "rds-data" else None
        if not tx:
            return None
        with self._lock:
            count = self._open.get(tx)
        begins = any(e["service"] == "rds-data" and e["operation"] == "BeginTransaction" for e in entries)
        if count or (count is None and not begins):
            return None
        why = "it was already committed or rolled back" if count == 0 else "no BeginTransaction call returned it"
        return data_api_error(
            "TransactionNotFoundException",
            f"The transaction ID wasn't found. (mockkit: {tx!r} in {operation}: {why}; switch off with limits=False)",
        )

    def follow(self, service: str, operation: str, request: dict, status: int, answer: dict) -> None:
        if service != "rds-data" or status >= 300:
            return
        with self._lock:
            if operation == "BeginTransaction" and answer.get("transactionId"):
                self._open[answer["transactionId"]] = self._open.get(answer["transactionId"], 0) + 1
            elif operation in ("CommitTransaction", "RollbackTransaction"):
                self._open[request["transactionId"]] = max(self._open.get(request["transactionId"], 1) - 1, 0)


def execute_statement_stub(
    sql: str,
    response: dict | None = None,
    err: dict | None = None,
    *,
    parameters: list[dict] | None = None,
    **match: Any,
) -> dict:
    """`rds-data` `ExecuteStatement` for this SQL (`:name` placeholders), optionally with these parameters."""
    if parameters is not None:
        match["parameters"] = {"$unordered": parameters}
    return stub("rds-data", "ExecuteStatement", response or {"numberOfRecordsUpdated": 0}, err, sql=sql, **match)


def blob(data: bytes) -> str:
    """Bytes as the text a mock file can hold."""
    return base64.b64encode(data).decode()


# --- IAM database authentication --------------------------------------------------------------------------------------

IAM_TOKEN = {"$regex": r"X-Amz-Signature=[0-9a-f]{64}"}  # a pattern alone: kept for mock files that name it
IAM_TOKEN_LIFETIME = 900  # seconds; the token's own X-Amz-Expires says the same
CLOCK_SKEW = 300  # a token dated this far ahead is refused


def iam_user(
    extra: dict | None = None, *, host: str | None = None, port: int | None = None, region: str | None = None
) -> dict:
    """A `mysql_server.users` entry for a user that logs in with an RDS IAM token (needs TLS, as on RDS). The token is
    read: it must be made for this user and for this server's address, be at most 15 minutes old (`kit.clock.advance`
    makes it older) and have the shape `generate_db_auth_token` gives. `host` / `port` name another endpoint, when the
    code makes its token for the RDS name. The Region it is signed for must be `region`, or the one in the RDS name."""
    want = {k: v for k, v in {"host": host, "port": port, "region": region}.items() if v is not None}
    return {"password": {"$iam_token": want}, "plugin": "mysql_clear_password", **(extra or {})}


def iam_token_problem(token: str, user: str, want: dict, now: float | tuple[float, ...] | None = None) -> str | None:
    """Why this is not a valid RDS IAM token for `user` (None: valid). Shape read from `aws rds generate-db-auth-token`:
    `host:port/?Action=connect&DBUser=...&X-Amz-Date=...&X-Amz-Expires=900&...&X-Amz-Signature=<64 hex>`. The signature
    is checked for its form only: mockkit holds no credentials to recompute it."""
    import time
    from datetime import datetime, timezone
    from urllib.parse import parse_qs

    endpoint, _, query = token.removeprefix("https://").partition("/?")
    q = {k: v[0] for k, v in parse_qs(query).items()}
    if not query or q.get("Action") != "connect" or ":" not in endpoint:
        return f"not an RDS IAM token (Action={q.get('Action')!r}; expected host:port/?Action=connect&...)"
    host, _, port = endpoint.rpartition(":")
    if q.get("DBUser") != user:
        return f"the token is for DBUser {q.get('DBUser')!r}, not {user!r}"
    if not re.fullmatch(r"[0-9a-f]{64}", q.get("X-Amz-Signature", "")):
        return "the token has no valid X-Amz-Signature"
    if "host" in want and host != want["host"]:
        return f"the token is for host {host!r}, not {want['host']!r}"
    if "port" in want and port != str(want["port"]):
        return f"the token is for port {port}, not {want['port']}"
    scope = q.get("X-Amz-Credential", "").split("/")  # key/date/region/rds-db/aws4_request
    named = re.search(r"\.([a-z0-9-]+)\.rds\.amazonaws\.com(\.cn)?$", host)
    region = want.get("region") or (named.group(1) if named and len(scope) == 5 else None)
    if region and (len(scope) != 5 or scope[2:4] != [region, "rds-db"]):
        return f"the token is signed for {'/'.join(scope[2:4]) or 'no Region'}, not {region}/rds-db"
    try:
        made = datetime.strptime(q["X-Amz-Date"], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).timestamp()
        lifetime = int(q.get("X-Amz-Expires", IAM_TOKEN_LIFETIME))
    except (KeyError, ValueError):
        return "the token has no readable X-Amz-Date / X-Amz-Expires"
    nows = now if isinstance(now, tuple) else (time.time() if now is None else now,)
    age = min((n - made for n in nows), key=abs)  # several: see Clock.moments
    if age > min(lifetime, IAM_TOKEN_LIFETIME):
        return f"the token expired ({int(age)} s old; it lives {IAM_TOKEN_LIFETIME} s)"
    if age < -CLOCK_SKEW:
        return f"the token is dated {int(-age)} s in the future"
    return None


# --- one stub for the driver and for the Data API ------------------------------------------------------------------

RESPONSE_LIMIT = 1024 * 1024  # docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/data-api.limitations.html


def data_api_twin(entry: dict) -> dict:
    """The `rds-data` `ExecuteStatement` stub for a `mysql` stub with `"data_api": true`: the same statement, the same
    rows, in the Data API's shape. `match.params` that is an object (`{"id": 7}`) becomes the named `parameters`.
    `formatRecordsAs` and `includeResultMetadata` in the request are followed; a result over 1 MiB is refused."""
    from .mysql import Result

    sql_match: Any = entry["sql"] if "sql" in entry else {"$regex": entry["sql_regex"]}
    match: dict = {"sql": sql_match}
    params = entry.get("match", {}).get("params")
    if isinstance(params, dict):
        match["parameters"] = {"$unordered": [parameter(k, v) for k, v in params.items()]}
    out: dict = {"service": "rds-data", "operation": "ExecuteStatement", "match": match, "lenient": True}
    if "error" in entry:
        e = entry["error"]
        out["error"] = data_api_error("BadRequestException", e.get("message", "mockkit error"))
    else:
        r = Result(entry)
        columns: list[str | tuple[str, str]] = [(c.name, c.kind) for c in r.columns]
        size = sum(map(len, r.text_rows()))

        def answer(as_json: bool = False) -> dict:
            generated = [r.last_id] if r.last_id else None
            return execute_statement(columns or None, r.rows, updated=r.affected, generated=generated, as_json=as_json)

        out["response"] = answer()
        out["_choose"] = _twin_answer(answer, size)
    for key in ("times", "name"):
        if key in entry:
            out[key] = entry[key] if key == "times" else f"{entry[key]}#data_api"
    return out


def _twin_answer(answer: Callable[[bool], dict], size: int) -> Callable[[dict, dict], dict]:
    def choose(_: dict, request: dict) -> dict:
        if size > RESPONSE_LIMIT:
            text = f"The size was too large. (mockkit: {size} bytes; the Data API returns at most 1 MiB)"
            return {"error": data_api_error("UnsupportedResultException", text)}
        body = answer(request.get("formatRecordsAs") == "JSON")
        if request.get("includeResultMetadata") is not True:
            body.pop("columnMetadata", None)
        return {"response": body}

    return choose
