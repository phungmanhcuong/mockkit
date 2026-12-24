"""Permissions (design I) and the Region and account of a declared resource (design J).

`deny`    actions the code may not do: `{"action": "dynamodb:PutItem", "resource": "arn:aws:dynamodb:*:*:table/orders"}`
`policy`  an IAM policy document: what it does not allow is refused, and a `Deny` in it wins

Both are asked before a stub or moto answers, and the code gets the service's own access-denied error. This is not
IAM: a policy's `Condition`, a resource's own policy, a boundary or an organisation's policy are not looked at.

moto has an evaluator too (off by default). It is not used: it sees only calls moto answers, wants users and keys made
in moto first, takes `?` and `.` as a regular expression, and lets everything through where a statement has
`NotResource`.

Which IAM action an operation needs is in `data/iam-actions.json`, made from AWS's service reference by
tools/iam_actions.py. How a request names its resource is read here; the ARN formats are those of
https://docs.aws.amazon.com/service-authorization/latest/reference/reference_policies_actions-resources-contextkeys.html"""

from __future__ import annotations

import difflib
import functools
import json
import os
import re
import threading
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import parse_qs, unquote, urlsplit

from botocore.exceptions import BotoCoreError

from .jsonnet import is_jsonnet
from .spec import MockError, read_file, read_text, unused

ACCOUNT = "123456789012"
DOCS = "docs/permissions.md"
ANY_SECRET = "-??????"  # the six characters Secrets Manager adds to a secret's name; a request may leave them out:
# https://docs.aws.amazon.com/secretsmanager/latest/userguide/auth-and-access_iam-policies.html


class Need(NamedTuple):
    """One permission a call must have."""

    action: str
    resource: str | None  # an ARN; "*" for an action without resource types; None: the request does not name it
    entry: int | None = None  # in a batch that answers each entry alone: which one
    shown: str | None = None  # how AWS's message names the resource, when it is not the ARN


@functools.cache
def _reference() -> dict[str, Any]:
    out: dict = json.loads((Path(__file__).parent / "data" / "iam-actions.json").read_text(encoding="utf-8"))
    return out


def prefix_of(service: str) -> str:
    """The IAM prefix of a boto3 service: `states` for stepfunctions."""
    return str(_reference()["prefix"].get(service, service))


def _action(service: str, op: str) -> str | None:
    """The action AWS always checks for the operation; None when its reference does not say which one that is."""
    if op in _reference()["unknown"].get(service, ()):
        return None
    return f"{prefix_of(service)}:{_reference()['action'].get(service, {}).get(op, op)}"


# -- what a request needs --------------------------------------------------------------------------------------
class _Place(NamedTuple):
    """Where a name in a request is looked up: the client's Region and account."""

    prefix: str
    partition: str
    region: str
    account: str

    def arn(self, name: Any, form: str = "{}", account: str | None = None) -> str:
        """The ARN of a name. A request may also give the ARN itself."""
        if str(name).startswith("arn:"):
            return str(name)
        return f"arn:{self.partition}:{self.prefix}:{self.region}:{account or self.account}:{form.format(name)}"


def _partition(region: str) -> str:
    from .aws import _SESSION

    try:
        return "*" if region == "*" else str(_SESSION.get_partition_for_region(region))
    except BotoCoreError:
        return "aws"


def _first(p: dict, at: _Place, forms: dict[str, str]) -> str | None:
    return next((at.arn(p[name], form) for name, form in forms.items() if p.get(name)), None)


def _table(p: dict, at: _Place) -> str | None:
    found = _first(p, at, _TABLE)
    if p.get("TableName") and p.get("IndexName") and found:
        return f"{found}/index/{p['IndexName']}"
    return found


_TABLE = {"TableName": "table/{}", "SourceTableName": "table/{}"} | dict.fromkeys(
    ("TableArn", "ResourceArn", "BackupArn", "ExportArn", "ImportArn", "SourceTableArn"), "{}"
)
_STATEMENT = re.compile(
    r"""\s*(?:EXISTS\s*\(\s*)?(SELECT\b.*?\bFROM|INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+"""
    r"""("[^"]+"|[\w.-]+)(?:\s*\.\s*("[^"]+"|[\w.-]+))?""",
    re.IGNORECASE | re.DOTALL,
)


def _partiql(statement: Any, at: _Place, entry: int | None = None) -> list[Need]:
    """https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/ql-iam.html"""
    m = _STATEMENT.match(str(statement))
    if not m:
        return []  # no PartiQL: DynamoDB refuses it whatever the permissions are
    verb, index = m.group(1).split()[0].capitalize(), m.group(3)
    table, _, dotted = m.group(2).strip('"').partition(".") if m.group(2)[0] != '"' else (m.group(2).strip('"'), "", "")
    index = index.strip('"') if index else dotted
    return [Need(f"dynamodb:PartiQL{verb}", at.arn(table, "table/{}") + (f"/index/{index}" if index else ""), entry)]


def _dynamodb(op: str, p: dict, at: _Place, action: str | None) -> list[Need]:
    if op == "ExecuteStatement":
        return _partiql(p.get("Statement"), at)
    if op == "ExecuteTransaction":
        return [n for s in p.get("TransactStatements", []) for n in _partiql(s.get("Statement"), at)]
    if op == "BatchExecuteStatement":
        return [n for i, s in enumerate(p.get("Statements", [])) for n in _partiql(s.get("Statement"), at, i)]
    if op in ("TransactWriteItems", "TransactGetItems"):  # each item needs the permission of the single call
        names = {"Get": "GetItem", "Put": "PutItem", "Update": "UpdateItem", "Delete": "DeleteItem"}
        names["ConditionCheck"] = "ConditionCheckItem"
        parts = [(k, v) for item in p.get("TransactItems", []) for k, v in item.items()]
        return [Need(f"dynamodb:{names[k]}", _table(v, at)) for k, v in parts if k in names]
    if action is None:
        return []
    if "RequestItems" in p:
        return [Need(action, at.arn(name, "table/{}")) for name in p["RequestItems"]]
    return [Need(action, _table(p, at))]


def _s3(op: str, p: dict, at: _Place, action: str | None) -> list[Need]:
    """https://docs.aws.amazon.com/AmazonS3/latest/userguide/using-with-s3-policy-actions.html"""
    bucket = str(p.get("Bucket", ""))
    if action is None:
        return []
    if not bucket or bucket.startswith("arn:"):  # an access point
        return [Need(action, None)]

    def need(verb: str, bucket: str, key: Any, version: Any, entry: int | None = None) -> Need:
        """With a version id S3 checks an action of its own: s3:GetObjectVersion, s3:DeleteObjectVersionTagging."""
        name = re.sub(r"^(s3:(?:Get|Put|Delete)Object)(|Acl|Tagging)$", r"\1Version\2", verb) if version else verb
        return Need(name, f"arn:{at.partition}:s3:::{bucket}/{key}", entry)

    if op == "DeleteObjects":
        objects = p.get("Delete", {}).get("Objects", [])
        return [need(action, bucket, o.get("Key"), o.get("VersionId"), i) for i, o in enumerate(objects)]
    if "Key" not in p:
        return [Need(action, f"arn:{at.partition}:s3:::{bucket}")]
    out = [need(action, bucket, p["Key"], p.get("VersionId"))]
    source = p.get("CopySource")
    if isinstance(source, str) and not source.startswith("arn"):
        path, _, query = source.lstrip("/").partition("?")
        source = {**dict(zip(("Bucket", "Key"), unquote(path).split("/", 1), strict=False)), **parse_qs(query)}
        source["VersionId"] = source.get("versionId")
    if isinstance(source, dict) and "Key" in source:  # a copy reads the source: s3:GetObject there
        out.insert(0, need("s3:GetObject", source["Bucket"], source["Key"], source.get("VersionId")))
    return out


def _sqs(op: str, p: dict, at: _Place) -> str | None:
    if "QueueUrl" in p:  # .../<account>/<name>, or just the name
        parts = urlsplit(str(p["QueueUrl"])).path.split("/")
        owner = parts[-2] if len(parts) > 1 and re.fullmatch(r"[0-9]{12}|\*", parts[-2]) else None
        return at.arn(parts[-1], account=owner)
    return _first(p, at, {"QueueName": "{}", "SourceArn": "{}"})


def _sns(op: str, p: dict, at: _Place) -> str | None:
    if "SubscriptionArn" in p:  # the topic's ARN and an id
        return str(p["SubscriptionArn"]).rsplit(":", 1)[0]
    if "PhoneNumber" in p and "TopicArn" not in p:
        return str(p["PhoneNumber"])
    return _first(p, at, dict.fromkeys(("TopicArn", "ResourceArn", "TargetArn", "Name"), "{}"))


def _lambda(op: str, p: dict, at: _Place) -> str | None:
    """A version or an alias is a resource of its own, `function:name:PROD`:
    https://docs.aws.amazon.com/lambda/latest/dg/lambda-api-permissions-ref.html"""
    name = str(p.get("FunctionName") or "")
    if p.get("UUID"):
        return at.arn(p["UUID"], "event-source-mapping:{}")
    if not name:
        return at.arn(p["Resource"]) if p.get("Resource") else None
    short = re.fullmatch(r"([0-9]{12}):function:(.+)", name)
    found = at.arn(short[2], "function:{}", short[1]) if short else at.arn(name, "function:{}")
    return f"{found}:{p['Qualifier']}" if p.get("Qualifier") and found.count(":") == 6 else found


def _events(op: str, p: dict, at: _Place) -> list[str | None]:
    """https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazoneventbridge.html"""
    if "Entries" in p:
        return [at.arn(e.get("EventBusName") or "default", "event-bus/{}") for e in p["Entries"]]
    if "EventBus" in op:
        return [at.arn(p.get("Name") or "default", "event-bus/{}")]
    rule = p.get("Rule") or (p.get("Name") if op.endswith("Rule") else None)
    if rule is None:
        return [at.arn(p["ResourceARN"]) if p.get("ResourceARN") else None]
    bus = str(p.get("EventBusName") or "default").rsplit("event-bus/", 1)[-1]
    return [at.arn(rule, "rule/{}" if bus == "default" else f"rule/{bus}/{{}}")]


def _ssm(op: str, p: dict, at: _Place) -> list[str | None]:
    """Parameters only. GetParametersByPath is checked for the path it names:
    https://docs.aws.amazon.com/systems-manager/latest/userguide/sysman-paramstore-access.html"""
    if "Parameter" not in op:
        return [at.arn(p["ResourceArn"]) if p.get("ResourceArn") else None]
    names = p.get("Names") or [p.get("Name") or p.get("Path") or ""]
    return [at.arn(n if n.startswith("arn:") else n.split(":")[0].lstrip("/"), "parameter/{}") for n in names]


def _kinesis(op: str, p: dict, at: _Place) -> str | None:
    if p.get("ConsumerName") and not p.get("ConsumerARN") and op != "RegisterStreamConsumer":
        return None  # a consumer's ARN ends in the time it was made
    forms = dict.fromkeys(("ConsumerARN", "ChannelARN", "ResourceARN", "StreamARN"), "{}")
    return _first(p, at, {**forms, "StreamName": "stream/{}", "ChannelName": "channel/{}"})


def _states(op: str, p: dict, at: _Place) -> str | None:
    if op in ("CreateStateMachine", "CreateActivity"):
        return at.arn(p.get("name"), f"{op[6].lower()}{op[7:]}:{{}}")
    names = ("stateMachineAliasArn", "stateMachineVersionArn", "stateMachineArn", "executionArn", "activityArn")
    return _first(p, at, dict.fromkeys((*names, "mapRunArn", "resourceArn"), "{}"))


_READERS: dict[str, Callable[[str, dict, _Place], Any]] = {
    "events": _events,
    "kinesis": _kinesis,
    "lambda": _lambda,
    "sns": _sns,
    "sqs": _sqs,
    "ssm": _ssm,
    "stepfunctions": _states,
}
READ = {*_READERS, "dynamodb", "s3", "secretsmanager"}  # services whose resource is read from the request


def _secret(action: str, name: Any, at: _Place, entry: int | None = None) -> Need:
    if str(name).startswith("arn:"):
        return Need(action, str(name), entry)
    return Need(action, at.arn(name, "secret:{}" + ANY_SECRET), entry, str(name))


def needs(service: str, op: str, p: dict, region: str, account: str = ACCOUNT) -> list[Need]:
    """The permissions a request needs. Empty: AWS's reference does not name the action, or none is needed."""
    if (service, op) == ("sts", "GetCallerIdentity"):
        return []  # https://docs.aws.amazon.com/STS/latest/APIReference/API_GetCallerIdentity.html
    at = _Place(prefix_of(service), _partition(region), region, account)
    action = _action(service, op)
    if action is not None and op in _reference()["no_resource"].get(service, ()):
        out = [Need(action, "*")]
        if op == "BatchGetSecretValue":  # and GetSecretValue for each secret; each fails alone:
            # https://docs.aws.amazon.com/secretsmanager/latest/apireference/API_BatchGetSecretValue.html
            get = "secretsmanager:GetSecretValue"
            out += [_secret(get, name, at, i) for i, name in enumerate(p.get("SecretIdList", []))]
        return out
    if service == "dynamodb":
        return _dynamodb(op, p, at, action)
    if service == "s3":
        return _s3(op, p, at, action)
    if action is None:
        return []
    if service == "secretsmanager":
        name = p.get("SecretId") or p.get("Name")
        return [_secret(action, name, at) if name else Need(action, None)]
    found = _READERS[service](op, p, at) if service in _READERS else None
    return [Need(action, r) for r in (found if isinstance(found, list) else [found])]


# -- patterns --------------------------------------------------------------------------------------------------
@functools.lru_cache(maxsize=4096)
def _name_like(pattern: str) -> re.Pattern[str]:
    """`*` and `?`, in any case: https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_policies_elements_action.html"""
    text = "".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in pattern)
    return re.compile(text, re.IGNORECASE)


@functools.lru_cache(maxsize=4096)
def _arn_like(pattern: str) -> re.Pattern[str]:
    """`*` stays inside its part between two colons, unless it is the last character of it:
    https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_policies_elements_resource.html"""
    text = re.sub(r"\\\*(?=:|$)", ".*", re.escape(pattern))
    return re.compile(text.replace(r"\*", "[^:]*").replace(r"\?", "[^:]"), re.DOTALL)


def _covers(pattern: str, arn: str) -> bool:
    if pattern == "*":
        return True
    if arn.endswith(ANY_SECRET):
        return _arns_meet(pattern, arn)
    return _arn_like(pattern).fullmatch(arn) is not None


@functools.lru_cache(maxsize=65536)
def _meet(a: str, b: str) -> bool:
    """Is there a text that both patterns fit? Row by row: can the first i signs of `a` and j of `b` end together."""
    row = [True] + [b[:j].strip("*") == "" for j in range(1, len(b) + 1)]
    for c in a:
        before, row = row, [row[0] and c == "*"]
        for j, d in enumerate(b):
            if "*" in (c, d):
                row.append(before[j + 1] or row[j] or before[j])
            else:
                row.append(before[j] and (c == d or "?" in (c, d)))
    return row[-1]


def _arns_meet(rule: str, arn: str) -> bool:
    """The same for two ARNs, part by part."""
    ours, theirs = rule.split(":", 5), arn.split(":", 5)
    ours += ["*"] * (len(theirs) - len(ours))  # `arn:aws:sqs:*` is short for all of them
    if theirs[2] == "s3" and "/" in ours[-1] and "/" not in theirs[-1]:
        return False  # a bucket's name has no slash
    return all(map(_meet, ours, theirs))


# -- can a rule ever match? ------------------------------------------------------------------------------------
_VERBS = ('SELECT * FROM "*"', 'INSERT INTO "*"', 'UPDATE "*"', 'DELETE FROM "*"')
_SAMPLES = {"QueueUrl": "https://sqs/*/*", "CopySource": "*/*"}
_ARNS = {  # what follows the account in an ARN a request gives; any text for the others
    "TableArn": "table/*",
    "SourceTableArn": "table/*",
    "StreamARN": "stream/*",
    "stateMachineArn": "stateMachine:*",
    "executionArn": "execution:*",
    "activityArn": "activity:*",
}


def _sample(shape: Any, service: str, full: bool, name: str = "", depth: int = 0) -> Any:
    """A request with `*` for every name in it: all members, or only the required ones."""
    kind = getattr(shape, "type_name", None)
    if kind == "structure" and depth < 5:
        return {
            k: _sample(m, service, full, k, depth + 1)
            for k, m in shape.members.items()
            if full or k in shape.required_members
        }
    if kind == "list":
        return [_sample(shape.member, service, full, name, depth + 1)]
    if kind == "map":
        return {"*": _sample(shape.value, service, full, name, depth + 1)}
    if name.lower().endswith("arn"):
        return f"arn:*:{prefix_of(service)}:*:*:{_ARNS.get(name, '*')}"
    return _SAMPLES.get(name, "*")


@functools.cache
def _possible(service: str) -> list[tuple[str, Need]]:
    """Every operation of the service with the permissions its requests can need, `*` for each name."""
    from .aws import service_model

    model, out = service_model(service), []
    for op in model.operation_names:
        shape = model.operation_model(op).input_shape
        for full in (True, False):
            sample = _sample(shape, service, full) or {}
            texts = [json.dumps(sample)]
            if '"Statement": "*"' in texts[0]:
                texts = [texts[0].replace('"Statement": "*"', f'"Statement": {json.dumps(v)}') for v in _VERBS]
            out += [(op, n) for t in texts for n in needs(service, op, json.loads(t), "*", "*")]
    return out


def _services(prefix: str) -> list[str]:
    from .aws import _SESSION

    return [s for s in _SESSION.get_available_services() if prefix_of(s) == prefix.lower()]


def _uses(action: str) -> list[tuple[str, str, Need]]:
    """What calls can need this action (a pattern): service, operation, permission."""
    services = sorted(READ) if action == "*" else _services(action.split(":")[0])
    like = _name_like(action)
    return [(s, op, n) for s in services for op, n in _possible(s) if like.fullmatch(n.action)]


def _is_action(text: Any) -> bool:
    return isinstance(text, str) and re.fullmatch(r"\*|[A-Za-z0-9-]+:[A-Za-z0-9*?]+", text) is not None


def _is_resource(text: Any) -> bool:
    return isinstance(text, str) and re.fullmatch(r"\*|arn:[^:]+:[^:]+:[^:]*:[^:]*:.+|arn:.*\*", text) is not None


def _check_rule(action: str, resource: str, src: str) -> None:
    """A rule no call can ever hit would look like a permission that is tested."""
    prefix, _, name = action.partition(":")
    if action != "*" and not _services(prefix):
        from .aws import _SESSION

        known = sorted({prefix_of(s) for s in _SESSION.get_available_services()})
        close = difflib.get_close_matches(prefix, known, n=3)
        raise MockError(f"{src}: no boto3 service has the IAM prefix {prefix!r}; did you mean {close}?")
    uses = _uses(action)
    if not uses:
        possible = [(op, n.action) for s in _services(prefix) for op, n in _possible(s)]
        instead = sorted({a for op, a in possible if op.lower() == name.lower()})
        if instead:
            raise MockError(f"{src}: AWS checks {name} for {' and '.join(instead)}; there is no action {action}")
        close = difflib.get_close_matches(action, sorted({a for _, a in possible}), n=3)
        raise MockError(
            f"{src}: no operation is checked for {action} here, so the rule could never match; did you mean {close}? "
            f"(what a call needs in addition, such as iam:PassRole or a tag's action, is not checked: {DOCS})"
        )
    if resource == "*":
        return
    if not any(s in READ for s, _, _ in uses):
        raise MockError(
            f"{src}: mockkit cannot tell from a request which resource a call to {uses[0][0]} uses, so for "
            f'{action} only "resource": "*" is accepted ({DOCS} lists the services it can tell)'
        )
    arns = sorted({n.resource for _, _, n in uses if n.resource is not None})
    if not any(_arns_meet(resource, arn) for arn in arns if arn != "*"):
        forms = ", ".join(a.replace("arn:*:", "arn:aws:", 1) for a in arns[:4]) or "a resource it cannot read"
        raise MockError(
            f"{src}: {resource} can never match: the resource of {action} is {forms}"
            + (' (an action without resource types takes only "*")' if arns == ["*"] else "")
        )


# -- loading ---------------------------------------------------------------------------------------------------
class Rules(NamedTuple):
    deny: list[dict]
    policy: list[dict] | None  # None: the document has none


def _several(value: Any) -> list:
    return value if isinstance(value, list) else [value]


def _statement(st: Any, src: str) -> dict:
    keys = {"Sid", "Effect", "Action", "NotAction", "Resource", "NotResource"}
    if not isinstance(st, dict):
        raise MockError(f"{src}: a statement must be an object, got {st!r}")
    if "Condition" in st:
        raise MockError(
            f"{src}: `Condition` is not evaluated here, and leaving it out would allow or deny more than AWS does. "
            f"Give the test a copy of the policy without this condition, and test the condition on AWS ({DOCS})"
        )
    if "Principal" in st or "NotPrincipal" in st:
        raise MockError(f"{src}: a policy with `Principal` belongs to a resource; `policy` is the role's own")
    if set(st) - keys:
        raise MockError(f"{src}: unknown key(s) {sorted(set(st) - keys)}; allowed {sorted(keys)}")
    if st.get("Effect") not in ("Allow", "Deny"):
        raise MockError(f"{src}: `Effect` is Allow or Deny, got {st.get('Effect')!r}")
    out = {"_src": src, "deny": st["Effect"] == "Deny"}
    for key, fits, what in (("Action", _is_action, "service:Action"), ("Resource", _is_resource, "an ARN")):
        given = [k for k in (key, f"Not{key}") if k in st]
        if len(given) != 1:
            raise MockError(f"{src}: needs one of `{key}` and `Not{key}`, has {given or 'none'}")
        values = _several(st[given[0]])
        wrong = [v for v in values if not fits(v)]
        if not values or wrong:
            raise MockError(f'{src}: `{given[0]}` takes "*" or {what}, `*` and `?` allowed; got {wrong or values!r}')
        if any("${" in v for v in values):
            raise MockError(f"{src}: policy variables are not filled in; write the value in the test's copy: {values}")
        out[key.lower()], out[f"not_{key.lower()}"] = values, given[0] != key
    return out


PLACEHOLDER = re.compile(r"\$\{(\w+)\}")  # Terraform's templatefile(); `${aws:username}` is IAM's own and stays


def _policy_file(path: Path, values: dict, name: str) -> Any:
    """The policy in a file. `values` fills in the `${name}` of a Terraform template, as templatefile() does, or the
    arguments of a Jsonnet file."""
    if is_jsonnet(path) and isinstance(values, dict):
        try:
            return read_file(path, values)
        except (OSError, ValueError) as e:
            raise MockError(f"{name}: policy: {path.name}: {e}") from None
    if not isinstance(values, dict) or not all(isinstance(v, str) for v in values.values()):
        raise MockError(f"{name}: policy: `values` maps the names in the file to text, got {values!r}")
    try:
        text = path.read_text(encoding="utf-8")
        wanted = set(PLACEHOLDER.findall(text))
        if wanted != set(values) and (values or "${" in text):
            missing, unknown = sorted(wanted - set(values)), sorted(set(values) - wanted)
            raise ValueError(f"`values` lacks {missing}" if missing else f"{path.name} has no {unknown}")
        return read_text(PLACEHOLDER.sub(lambda m: json.dumps(values[m.group(1)])[1:-1], text))
    except (OSError, ValueError) as e:
        raise MockError(f"{name}: policy: {path.name}: {e}") from None


def _policy(value: Any, name: str, base: Path) -> list[dict]:
    if isinstance(value, dict) and "file" in value:
        if set(value) - {"file", "values"} or not isinstance(value["file"], (str, Path)):
            raise MockError(
                f'{name}: a policy file is written {{"file": "role.json", "values": {{...}}}}; got {value!r}'
            )
        path = base / value["file"]
        value, name = _policy_file(path, value.get("values", {}), name), path.name
    elif isinstance(value, (str, Path)):
        path = base / value
        value, name = _policy_file(path, {}, name), path.name
    else:
        name = f"{name}#policy"
    if not isinstance(value, dict) or "Statement" not in value or set(value) - {"Version", "Id", "Statement"}:
        raise MockError(f"{name}: must be an IAM policy document: {{'Version': '2012-10-17', 'Statement': [...]}}")
    return [_statement(st, f"{name} Statement[{i}]") for i, st in enumerate(_several(value["Statement"]))]


def _deny(value: Any, name: str) -> list[dict]:
    if not isinstance(value, list):
        raise MockError(f'{name}: `deny` must be a list, e.g. [{{"action": "dynamodb:PutItem"}}]; got {value!r}')
    out = []
    for i, rule in enumerate(value):
        src = f"{name}#deny[{i}]"
        if not isinstance(rule, dict) or "action" not in rule or set(rule) - {"action", "resource", "lenient"}:
            raise MockError(f"{src}: a rule has `action`, and may have `resource` and `lenient`; got {rule!r}")
        action, resource, lenient = rule["action"], rule.get("resource", "*"), rule.get("lenient", False)
        if not _is_action(action):
            raise MockError(f'{src}: `action` is like "dynamodb:PutItem" (`*` and `?` allowed); got {action!r}')
        if not _is_resource(resource):
            raise MockError(f'{src}: `resource` is "*" or an ARN (`*` and `?` allowed); got {resource!r}')
        if not isinstance(lenient, bool):
            raise MockError(f"{src}: `lenient` must be true or false, got {lenient!r}")
        _check_rule(action, resource, src)
        where = f"{src} (deny {action}" + ("" if resource == "*" else f" on {resource}") + ")"
        out.append({"_src": where, "_used": 0, "action": action, "resource": resource, "lenient": lenient, "blind": []})
    return out


def rules(doc: dict, name: str, base: Path) -> Rules:
    """`deny` and `policy` of a mock document (or of the Kit's arguments), checked."""
    deny = _deny(doc["deny"], name) if doc.get("deny") is not None else []
    return Rules(deny, _policy(doc["policy"], name, base) if doc.get("policy") is not None else None)


# -- the answer ------------------------------------------------------------------------------------------------
class Role:
    """What one function may do: its policy, and which parts of it a call needed."""

    def __init__(self, name: str, policy: list[dict] | None) -> None:
        self.name, self.policy = name, policy  # None: nobody gave one, all is allowed; []: nothing is
        self.needed: set[tuple[str, str]] = set()  # (statement, action as the policy writes it)

    def unused(self) -> list[str]:
        """The actions the policy allows and no call needed."""
        return [
            f"{self.name}: {a} ({st['_src']})"
            for st in self.policy or ()
            if not st["deny"] and not st["not_action"]
            for a in st["action"]
            if (st["_src"], a) not in self.needed
        ]


class Access:
    """The rules of one mock."""

    def __init__(self) -> None:
        self.deny: list[dict] = []
        self.own = Role("the policy of the test", None)  # for every function that brings none of its own
        self.roles: dict[tuple[str, str], Role] = {}  # (function, policy) -> its role, kept to count what was needed
        self.homes: list[str] = []  # ARNs of declared resources that belong to another account
        self.notes: list[str] = []  # what the policy says and mockkit did not check
        self._thread = threading.local()  # .roles: those of the functions this thread is in, the innermost last. A
        self._thread.roles = []  # thread without it is none of the test's: a function started it, if one runs
        self._stacks: list[list[Role]] = []  # those of all threads that are in a function now
        self._lock = threading.Lock()

    @property
    def policy(self) -> list[dict] | None:
        return self.own.policy

    def role(self, name: str, policy: Any, base: Path) -> Role:
        """The role of the function `name`, from its policy document or the path of one."""
        key = name, json.dumps(policy, sort_keys=True, default=str)
        if key not in self.roles:
            role = Role(name, _policy(policy, name, base))
            self._note_blind(role.policy or [])
            return self.roles.setdefault(key, role)  # another thread may have been faster
        return self.roles[key]

    def lend(self) -> Callable[[], AbstractContextManager[None]]:
        """For threads that the test starts (`together`): each has the roles of this one while it runs."""
        mine = list(self._thread.__dict__.get("roles", ()))

        @contextmanager
        def borrowed() -> Iterator[None]:
            self._thread.roles = stack = list(mine)
            with self._lock:
                self._stacks += [stack] if stack else []
            try:
                yield
            finally:
                with self._lock:
                    self._stacks[:] = [s for s in self._stacks if s is not stack]

        return borrowed

    @contextmanager
    def as_role(self, role: Role | None = None) -> Iterator[None]:
        """What this thread runs in the block is the code under test, wherever it is written, with this role."""
        mine: list[Role] = self._thread.__dict__.setdefault("roles", [])
        with self._lock:
            if not mine:
                self._stacks.append(mine)
            mine.append(role or self.own)
        try:
            yield
        finally:
            with self._lock:
                mine.pop()
                if not mine:
                    self._stacks[:] = [s for s in self._stacks if s is not mine]

    @property
    def in_role(self) -> bool:
        mine = self._thread.__dict__.get("roles")
        return bool(self._stacks if mine is None else mine)

    @property
    def active(self) -> bool:
        return bool(self.deny or self.homes or any(r.policy is not None for r in self._now()))

    def _now(self) -> list[Role]:
        """The role this call has. In a thread that a function started itself: those of the functions that run now."""
        mine = self._thread.__dict__.get("roles")
        if mine:
            return [mine[-1]]
        with self._lock:
            return list(dict.fromkeys(s[-1] for s in self._stacks if s)) or [self.own]

    def spares(self, tests_own: Callable[[], bool]) -> bool:
        """The role is that of the code under test: calls the test makes itself are not refused."""
        return self.active and not self.in_role and tests_own()

    def spare(self, need: Need, call: str) -> None:
        """Remember which rule the test's own call would have met, for the message of an unused rule."""
        for rule in self.deny:
            if _name_like(rule["action"]).fullmatch(need.action):
                rule["spared"] = call

    def add(self, new: Rules) -> None:
        self.deny += new.deny
        if new.policy is not None:
            self.own.policy = [*(self.own.policy or []), *new.policy]
            self._note_blind(new.policy)

    def _note_blind(self, policy: list[dict]) -> None:
        for st in policy:
            names = [a for a in st["action"] if a != "*" and not _uses(a)]
            if names:
                self.note(
                    f"{st['_src']}: no call is checked for {', '.join(names)}: misspelled, or needed only in addition"
                )

    def note(self, text: str) -> None:
        if text not in self.notes:
            self.notes.append(text)

    def unused(self) -> list[str]:
        """Deny rules no call hit, as the end-of-test check names them."""
        silent = {r["_src"]: ", ".join(r["blind"]) for r in self.deny if r["blind"]}
        why = {src: f"; {calls} does not say which resource it uses" for src, calls in silent.items()}
        for r in self.deny:
            if "spared" in r:
                why[r["_src"]] = (
                    f"; {r['spared']} was called by the test itself, which is not under the role: put the call in "
                    f"`with mockkit.as_role():` ({DOCS})"
                )
        return [src + why.get(src, "") for src in unused(self.deny)]

    def unused_permissions(self) -> list[str]:
        """What the policies allow and no call of this test needed, one line for each action."""
        return [line for role in (self.own, *self.roles.values()) for line in role.unused()]

    def refuses(self, need: Need, call: str) -> tuple[str, str] | None:
        """Why the call may not do this: the end of AWS's message, and the rule."""
        for rule in self.deny:
            if _name_like(rule["action"]).fullmatch(need.action) is None:
                continue
            if rule["resource"] != "*" and need.resource is None:
                rule["blind"] = sorted({*rule["blind"], call})
            elif _covers(rule["resource"], need.resource or "*"):
                rule["_used"] += 1
                return f"because no identity-based policy allows the {need.action} action", rule["_src"]
        why = None
        for role in self._now():
            why = self._role_refuses(role, role.policy, need, call) if role.policy is not None else None
            if why is None:
                return None
        return why

    def _role_refuses(self, role: Role, policy: list[dict], need: Need, call: str) -> tuple[str, str] | None:
        allowed = []
        for st in policy:
            fits = [a for a in st["action"] if _name_like(a).fullmatch(need.action)]
            if bool(fits) == st["not_action"]:
                continue
            if need.resource is None and "*" not in st["resource"]:
                self.note(
                    f"{st['_src']}: {call} does not say which resource it uses, so its `Resource` was not checked"
                )
                allowed += [(st["_src"], a) for a in fits or ["*"] if not st["deny"]]
            elif any(_covers(r, need.resource or "*") for r in st["resource"]) != st["not_resource"]:
                if st["deny"]:
                    return "with an explicit deny in an identity-based policy", st["_src"]
                allowed += [(st["_src"], a) for a in fits or ["*"]]
        if allowed:
            role.needed.update(allowed)
            return None
        source = (
            ", ".join(dict.fromkeys(st["_src"].rsplit(" ", 1)[0] for st in policy)) or "a policy without statements"
        )
        by = "" if role is self.own else f"{role.name}: "
        return f"because no identity-based policy allows the {need.action} action", (
            f"{by}{source} (no statement allows it)"
        )

    def function(self) -> str:
        """The session name in AWS's message: Lambda uses the function's."""
        roles = self._now()
        return "mockkit" if len(roles) != 1 or roles[0] is self.own else roles[0].name


def _caller(client: Any, moto: bool) -> str:
    """The account of the client's keys. moto knows those that `sts.assume_role` gave out."""
    if not moto:
        return ACCOUNT
    from moto.iam.models import get_account_id_from

    key = getattr(getattr(getattr(client, "_request_signer", None), "_credentials", None), "access_key", None)
    return os.environ.get("MOTO_ACCOUNT_ID") or str(get_account_id_from(key or ""))


def _code(service: str) -> dict[str, Any]:
    """The code of the service's access-denied error. The status comes from the model or `data/error-status.json`."""
    from .aws import service_model

    if service == "sns":  # https://docs.aws.amazon.com/sns/latest/api/API_Publish.html
        return {"code": "AuthorizationError"}
    if service == "ec2":  # https://docs.aws.amazon.com/AWSEC2/latest/APIReference/errors-overview.html ("400-series";
        return {"code": "UnauthorizedOperation", "status": 403}  # the number 403 is unverified)
    meta = service_model(service).metadata
    if meta["protocol"] in ("query", "rest-xml") or "awsQueryCompatible" in meta:  # SQS and CloudWatch kept their codes
        return {"code": "AccessDenied"}
    return {"code": "AccessDeniedException"}


def _message(service: str, need: Need, why: str, account: str, partition: str, session: str) -> str:
    """https://docs.aws.amazon.com/IAM/latest/UserGuide/troubleshoot_access-denied.html . S3 puts the ARN in quotes
    (https://docs.aws.amazon.com/AmazonS3/latest/userguide/troubleshoot-403-errors.html). SQS writes the action in small
    letters and SNS its prefix in capitals: seen in users' reports, on no AWS page."""
    name = need.action
    name = name.lower() if service == "sqs" else name.replace("sns:", "SNS:", 1)
    arn = need.shown or need.resource
    where = "" if arn in (None, "*") else f' on resource: "{arn}"' if service == "s3" else f" on resource: {arn}"
    user = f"arn:{partition}:sts::{account}:assumed-role/mockkit-role/{session}"
    return f"User: {user} is not authorized to perform: {name}{where} {why.replace(need.action, name)}"


def _entries(op: str, p: dict, text: dict[int, str]) -> dict:
    """The answer of a batch whose entries are all refused: the call succeeds and each entry has its error."""
    if op == "DeleteObjects":  # code and text of https://docs.aws.amazon.com/AmazonS3/latest/API/API_DeleteObjects.html
        gone = [{k: o[k] for k in ("Key", "VersionId") if k in o} for o in p["Delete"]["Objects"]]
        return {"Errors": [{**o, "Code": "AccessDenied", "Message": "Access Denied"} for o in gone]}
    if op == "BatchExecuteStatement":
        # https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_BatchStatementError.html
        return {"Responses": [{"Error": {"Code": "AccessDenied", "Message": text[i]}} for i in sorted(text)]}
    names = p["SecretIdList"]
    code = "AccessDeniedException"
    return {"SecretValues": [], "Errors": [{"SecretId": names[i], "ErrorCode": code, "Message": text[i]} for i in text]}


def check(
    mocks: list[Access],
    service: str,
    op: str,
    params: dict,
    region: str,
    client: Any = None,
    moto: bool = False,
    spared: tuple[Access, ...] = (),
) -> dict | None:
    """None when the call is allowed. Otherwise its `error`, or the `response` of a batch whose entries fail alone, and
    `hint`: the rule that says so. `spared`: the mocks for which the test itself made this call."""
    mocks = [m for m in mocks if m.active]
    if not mocks:
        return None
    account, call = _caller(client, moto), f"{service}.{op}"
    wanted = needs(service, op, params, region, account)
    if not wanted and _action(service, op) is None:
        for m in mocks:
            if m not in spared and any(r.policy is not None for r in m._now()):
                m.note(f"{call} was not checked against the policy: AWS's reference does not say which action it needs")
    refused: dict[int, str] = {}
    hints: list[str] = []
    for need in wanted:
        home = next((h for m in mocks for h in m.homes if f"{need.resource}/".startswith(f"{h}/")), None)
        if home and home.split(":")[4] != account:
            why: tuple[str, str] | None = (
                f"because no resource-based policy allows the {need.action} action",
                f"{home} is declared in another account than the client's, {account}",
            )
        else:
            for m in spared:
                m.spare(need, call)
            why = next((r for m in mocks if m not in spared and (r := m.refuses(need, call)) is not None), None)
        if why is None:
            continue
        text = _message(service, need, why[0], account, _partition(region), mocks[-1].function())
        hint = f"mockkit access: {need.action} on {need.resource or '*'} is refused by {why[1]}"
        if need.entry is None:
            error = {"code": "403", "message": "Forbidden"} if call.startswith("s3.Head") else {}
            return {"error": {**_code(service), "message": text, **error}, "hint": hint}
        refused[need.entry] = text
        hints.append(hint)
    if not refused:
        return None
    entries = params.get("Statements") or params.get("SecretIdList") or params.get("Delete", {}).get("Objects", [])
    if len(refused) != len(entries):
        raise MockError(
            f"{call}: {len(refused)} of {len(entries)} entries are refused ({hints[0]}). AWS answers each entry alone; "
            f"mockkit does so only when all of them are refused. Split the batch in the test, or widen the rule"
        )
    return {"response": _entries(op, params, refused), "hint": hints[0]}


# -- Region and account of declared resources (design J) ---------------------------------------------------------
_KINDS = {"tables": "dynamodb:{}:{}:table/{}", "queues": "sqs:{}:{}:{}", "topics": "sns:{}:{}:{}"}
Places = dict[str, tuple[str | None, str | None]]


def places(res: dict, name: str) -> tuple[dict, Places]:
    """Take `region` and `account` out of the declared tables, queues and topics: the `resources` without them, and
    "tables.orders" -> (Region, account). A queue or topic that has one is written `{"name": "jobs", "region": ...}`."""
    found: Places = {}

    def take(kind: str, key: Any, spec: dict) -> dict:
        what = f"{name}: resources.{kind}.{key}"
        region, account = spec.get("region"), spec.get("account")
        if "region" in spec and not (isinstance(region, str) and re.fullmatch(r"[a-z]{2}(-[a-z]+)+-[0-9]", region)):
            raise MockError(f"{what}: `region` must be a Region name like 'us-east-1', got {region!r}")
        if "account" in spec and not (isinstance(account, str) and re.fullmatch(r"[0-9]{12}", account)):
            raise MockError(f"{what}: `account` must be 12 digits as text, got {account!r}")
        if region or account:
            found[f"{kind}.{key}"] = (region, account)
        return {k: v for k, v in spec.items() if k not in ("region", "account")}

    out = dict(res)
    if isinstance(res.get("tables"), dict):
        out["tables"] = {n: take("tables", n, t) if isinstance(t, dict) else t for n, t in res["tables"].items()}
    for kind in ("queues", "topics"):
        if not isinstance(res.get(kind), list):
            continue
        out[kind] = []
        for item in res[kind]:
            if isinstance(item, dict):
                left = take(kind, item.get("name"), item)
                if kind == "topics" and set(left) != {"name"}:
                    raise MockError(f"{name}: resources.{kind}: an object has name, region, account; got {item!r}")
                item = left["name"] if set(left) == {"name"} else left  # a queue has more options (scene.py reads them)
            out[kind].append(item)
    return out, found


@contextmanager
def at(where: Places, key: str) -> Iterator[str | None]:
    """The Region of a declared resource; inside the block moto works in its account."""
    region, account = where.get(key, (None, None))
    before = os.environ.get("MOTO_ACCOUNT_ID")
    if account:
        os.environ["MOTO_ACCOUNT_ID"] = account
    try:
        yield region
    finally:
        if account:
            os.environ.pop("MOTO_ACCOUNT_ID")
            if before is not None:
                os.environ["MOTO_ACCOUNT_ID"] = before


def homes(where: Places, region: str | None) -> list[str]:
    """The ARNs of the declared resources that name an account."""
    out = []
    for key, (own, account) in where.items():
        kind, _, name = key.partition(".")
        place = own or region or ""
        if account:
            out.append(f"arn:{_partition(place)}:" + _KINDS[kind].format(place, account, name))
    return out
