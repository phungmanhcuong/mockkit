"""Write src/mockkit/data/iam-actions.json from AWS's service reference: which IAM action each operation of botocore is
checked against, where that is not simply the operation's own name.
https://docs.aws.amazon.com/service-authorization/latest/reference/service-reference.html
Run: uv run python tools/iam_actions.py   (needs the network; reads about 480 small public files)"""

import json
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

import botocore.session

INDEX = "https://servicereference.us-east-1.amazonaws.com/"
OUT = Path(__file__).resolve().parent.parent / "src/mockkit/data/iam-actions.json"
# services whose resource mockkit reads from the request (src/mockkit/access.py)
RESOURCES = {
    "dynamodb",
    "events",
    "kinesis",
    "lambda",
    "s3",
    "secretsmanager",
    "sns",
    "sqs",
    "ssm",
    "stepfunctions",
    "textract",
}
# where the reference lists several actions and none has the operation's name: the one that is always needed, and the
# page that says so. dynamodb's PartiQL and transactions depend on the request: access.py reads it.
S3 = "https://docs.aws.amazon.com/AmazonS3/latest/userguide/using-with-s3-policy-actions.html"
BEDROCK = "https://docs.aws.amazon.com/bedrock/latest/APIReference/API_runtime_"
ALWAYS = {
    ("s3", "CreateMultipartUpload"): ("PutObject", S3),
    ("s3", "CopyObject"): ("PutObject", S3),  # and GetObject on the source: access.py
    ("s3", "UploadPartCopy"): ("PutObject", S3),
    ("s3", "DeleteObjects"): ("DeleteObject", S3),
    ("s3", "GetObjectAttributes"): ("GetObject", S3),
    ("s3", "HeadObject"): ("GetObject", S3),
    ("s3", "ListObjects"): ("ListBucket", S3),
    ("s3", "ListObjectsV2"): ("ListBucket", S3),
    ("bedrock-runtime", "Converse"): ("InvokeModel", BEDROCK + "Converse.html"),
    ("bedrock-runtime", "ConverseStream"): ("InvokeModelWithResponseStream", BEDROCK + "ConverseStream.html"),
}


def fetch(url: str) -> list | dict:
    with urllib.request.urlopen(url, timeout=60) as r:
        return json.load(r)


def one_action(op: str, prefix: str, listed: list[str] | None, known: set[str]) -> str | None:
    """The action an operation always needs, or None when the reference does not say which one that is. The reference
    lists every action a call may need: tags, `iam:PassRole`, an ACL. The one with the operation's name is the one it
    always needs."""
    if listed is None:  # no mapping for this operation (the page says so of some services)
        return op if op in known else None
    own = [a.split(":")[1] for a in listed if a.startswith(prefix + ":")]
    same = [a for a in own if a.lower() == op.lower()]
    if same:
        return same[0]
    return own[0] if len(own) == 1 else None


def build(files: list[dict]) -> dict:
    session = botocore.session.get_session()
    known = {f["Name"]: {a["Name"]: a.get("Resources", []) for a in f["Actions"]} for f in files}
    listed: dict[str, dict[str, list[str] | None]] = {}
    homes: dict[str, str] = {}
    for f in files:
        for op in f.get("Operations", []):
            actions = op.get("AuthorizedActions")
            names = None if actions is None else [f"{a['Service']}:{a['Name']}" for a in actions]
            for sdk in op.get("SDK", []):
                if sdk["Package"] == "Boto3":
                    listed.setdefault(sdk["Name"], {})[op["Name"]] = names
                    homes[sdk["Name"]] = f["Name"]
    prefixes, actions_of, unknown, no_resource = {}, {}, {}, {}
    for service in session.get_available_services():
        model = session.get_service_model(service)
        ops = listed.get(service, {})
        votes = Counter(a.split(":")[0] for names in ops.values() for a in names or () if not a.startswith("iam:Pass"))
        home = homes.get(service, model.signing_name)
        prefix = home if home in votes or not votes else votes.most_common(1)[0][0]
        if prefix != service:
            prefixes[service] = prefix
        for op in model.operation_names:
            always = ALWAYS.get((service, op))
            action = always[0] if always else one_action(op, prefix, ops.get(op), set(known.get(prefix, ())))
            if action is None:
                unknown.setdefault(service, []).append(op)
            elif action != op:
                actions_of.setdefault(service, {})[op] = action
            if service in RESOURCES and action is not None and not known[prefix].get(action):
                no_resource.setdefault(service, []).append(op)
    return {
        "source": "https://docs.aws.amazon.com/service-authorization/latest/reference/service-reference.html",
        "files": INDEX,
        "read": f"{date.today()}",
        "botocore": botocore.__version__,
        "prefix": prefixes,
        "always": {f"{s}.{op}": page for (s, op), (_, page) in ALWAYS.items()},
        "action": actions_of,
        "no_resource": no_resource,
        "unknown": unknown,
    }


def main() -> None:
    with ThreadPoolExecutor(8) as pool:
        files = list(pool.map(lambda e: fetch(e["url"]), fetch(INDEX)))
    doc = build(files)
    lines = [f" {json.dumps(k)}: {json.dumps(v)}" for k, v in doc.items() if not isinstance(v, dict)]
    for key in ("prefix", "always", "action", "no_resource", "unknown"):
        rows = ",\n".join(f"  {json.dumps(k)}: {json.dumps(v)}" for k, v in sorted(doc[key].items()))
        lines.append(f" {json.dumps(key)}: {{\n{rows}\n }}")
    OUT.write_text("{\n" + ",\n".join(lines) + "\n}\n", encoding="utf-8")


if __name__ == "__main__":
    main()
