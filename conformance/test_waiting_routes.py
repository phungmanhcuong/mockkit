"""The waiting cases about routing, seen by a flow's consumer: what AWS's documentation says each time. It is no
substitute for a snapshot (see test_waiting.py); it says that mockkit's own corrections of moto hold in a flow.

https://docs.aws.amazon.com/eventbridge/latest/APIReference/API_PutRule.html
https://docs.aws.amazon.com/AmazonS3/latest/userguide/notification-how-to-event-types-and-destinations.html
https://docs.aws.amazon.com/AmazonS3/latest/userguide/notification-content-structure.html"""

import pytest

from conformance import cases as _cases  # noqa: F401
from conformance.flow_mode import flow_target
from conformance.framework import CASES, observe_case, services_of

DOCUMENTED = {
    "events.rule.disabled-does-not-deliver": {"delivered": ["after", "before"]},
    "events.rule.pattern-selects": {"delivered": ["match"]},
    "s3.event.copy": {"events": [["from", "ObjectCreated:Put"], ["to", "ObjectCreated:Copy"]]},
    "s3.event.delete": {"removed": [[k, "ObjectRemoved:Delete"] for k in "abc"], "object_keys": ["key", "sequencer"]},
    "s3.event.multipart-upload": {"events": ["ObjectCreated:CompleteMultipartUpload"]},
}


@pytest.mark.parametrize("rule", DOCUMENTED)
def test_a_flow_consumer_is_handed_what_the_documentation_says(rule):
    seen = observe_case(CASES[rule], flow_target(rule, services_of(CASES[rule])))
    assert {k: seen[k] for k in DOCUMENTED[rule]} == DOCUMENTED[rule]
