"""Bug B8 (design J): a stub with a `region` for a global service (IAM, Route 53, CloudFront). boto3 calls that Region
`aws-global`; its requests are signed for us-east-1, says botocore's endpoint data. For other services
(Billing) the endpoint rules say so."""

import boto3
import pytest

from mockkit import Kit, MockError

GLOBAL = {
    "iam": "ListUsers",
    "route53": "ListHostedZones",
    "cloudfront": "ListDistributions",
    "organizations": "ListRoots",
}


def kit(service, operation, region):
    k = Kit(settle=0, strict=False)
    k.load_doc({"aws": [{"service": service, "operation": operation, "region": region, "response": {}}]})
    return k


def call(service, operation, **client):
    import botocore

    return getattr(boto3.client(service, **client), botocore.xform_name(operation))()


@pytest.mark.parametrize("service", GLOBAL)
@pytest.mark.parametrize("client_region", ["us-east-1", "eu-west-1"])
def test_a_global_service_is_in_the_region_its_requests_are_signed_for(service, client_region):
    with kit(service, GLOBAL[service], "us-east-1"):
        assert call(service, GLOBAL[service], region_name=client_region)


def test_other_partitions_have_their_own():
    with kit("route53", "ListHostedZones", "cn-northwest-1"):
        assert call("route53", "ListHostedZones", region_name="cn-north-1")
    with kit("iam", "ListUsers", "us-gov-west-1"):
        assert call("iam", "ListUsers", region_name="us-gov-east-1")
    k = kit("iam", "ListUsers", "us-east-1")
    with k, k.expect_no_stub(), pytest.raises(MockError, match="the client is in cn-north-1"):
        call("iam", "ListUsers", region_name="cn-north-1")


def test_the_global_endpoint_of_sts_is_in_us_east_1():
    with kit("sts", "GetCallerIdentity", "us-east-1"):
        assert call("sts", "GetCallerIdentity", region_name="aws-global")
    with kit("sts", "GetCallerIdentity", "eu-west-1"):  # and the regional one where the client is
        assert call("sts", "GetCallerIdentity", region_name="eu-west-1")


@pytest.mark.parametrize(
    "service,operation,params,signed_for",
    [
        ("support", "DescribeCases", {}, "us-east-1"),
        ("billing", "ListBillingViews", {}, "us-east-1"),
        ("notificationscontacts", "ListEmailContacts", {}, "us-east-1"),
        ("taxsettings", "GetTaxRegistration", {}, "us-east-1"),
        ("route53-recovery-control-config", "ListClusters", {}, "us-west-2"),
        ("codecatalyst", "VerifySession", {}, "us-east-1"),  # a bearer token: not signed at all
    ],
)
def test_the_endpoint_rules_of_the_service_decide(service, operation, params, signed_for):
    import botocore

    client = boto3.client(service, region_name="eu-west-1")
    sent = []
    client.meta.events.register_first("before-call.*.*", lambda context, **_: sent.append(context.get("signing")))
    with kit(service, operation, signed_for):
        getattr(client, botocore.xform_name(operation))(**params)
    assert service == "codecatalyst" or sent[0]["region"] == signed_for  # what botocore would have signed with


def test_a_client_with_its_own_endpoint_signs_for_its_own_region():
    with kit("iam", "ListUsers", "eu-west-1"):
        assert call("iam", "ListUsers", region_name="eu-west-1", endpoint_url="http://localhost:4566")


@pytest.mark.parametrize(
    "service,region,right", [("iam", "eu-west-1", "us-east-1"), ("route53", "cn-north-1", "cn-northwest-1")]
)
def test_a_region_that_only_a_custom_endpoint_matches_is_noted(service, region, right):
    (note,) = kit(service, GLOBAL[service], region).notes()
    assert f"{service} is a global service: its calls count as {right}, so `region` {region} matches only" in note
    assert kit(service, GLOBAL[service], right).notes() == []
