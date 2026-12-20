# Setting up the AWS side of the conformance suite

Needed once, in a sandbox account (not one with production data). Nothing here was created for you.

1. An IAM OIDC identity provider for `token.actions.githubusercontent.com`.
2. A role the workflow assumes, trusting only this repository, branch `main` and the environment
   `conformance-aws` (`token.actions.githubusercontent.com:sub` = `repo:phungmanhcuong/mockkit:environment:conformance-aws`).
3. A policy for that role: create, use and delete SQS queues, DynamoDB tables, SNS topics, EventBridge `PutEvents` on the
   default bus, and `tag:GetResources`, all in `us-east-1`; add Lambda and IAM role actions only when Lambda cases need them.
   Limit destructive actions to resources tagged `mockkit-conformance=1` (condition `aws:ResourceTag/mockkit-conformance`).
4. In the repository: an environment `conformance-aws` (deployment branches: `main` only) and a variable
   `CONFORMANCE_ROLE_ARN` with the role's ARN.
5. A budget alarm on the account. The cases are billed per request and run for seconds; measure the first run.

Recording by hand with your own credentials: `python -m conformance.record [rule ...]`, then
`python -m conformance.leftovers` to check nothing is left behind.
