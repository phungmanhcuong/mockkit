Sample Lambda events from AWS SAM CLI (github.com/aws/aws-sam-cli, `samcli/lib/generated_sample_events/events`,
Apache-2.0), unchanged. `tests/test_flow.py` compares mockkit's events with their fields and types.

Files added for `tests/test_sources.py`, read on 22 Dec 2026, unchanged except that a documentation page's own
placeholder braces are removed:

| File | From |
|---|---|
| `DynamoDBUpdate.json`, `Kinesis.json`, `AwsProxy.json`, `HttpApi.json`, `ALBRequest.json`, `S3Delete.json` | [aws-sam-cli at 6972d33](https://github.com/aws/aws-sam-cli/tree/6972d3322e7403504d124922ee24a1caebd1528f/samcli/lib/generated_sample_events/events) (Apache-2.0) |
| `docs-S3Put.json`, `docs-S3TestEvent.json` | [S3: event message structure](https://docs.aws.amazon.com/AmazonS3/latest/userguide/notification-content-structure.html), version 2.7; the SAM samples are version 2.0 |
| `docs-RestApi.json` | [API Gateway: Lambda proxy integrations](https://docs.aws.amazon.com/apigateway/latest/developerguide/set-up-lambda-proxy-integrations.html) |
| `docs-FunctionUrl.json` | [Lambda: invoking function URLs](https://docs.aws.amazon.com/lambda/latest/dg/urls-invocation.html) |
| `docs-DynamoDBFailure.json` | [Lambda: discarded DynamoDB records](https://docs.aws.amazon.com/lambda/latest/dg/services-dynamodb-errors.html) |
| `docs-KinesisFailure.json` | [Lambda: discarded Kinesis records](https://docs.aws.amazon.com/lambda/latest/dg/kinesis-on-failure-destination.html) |
| `powertools-AlbMultiValue.json`, `powertools-FunctionUrlGet.json`, `powertools-Scheduler.json` | [powertools-lambda-python at c7013b2, tests/events](https://github.com/aws-powertools/powertools-lambda-python/tree/c7013b25551843f63a2e502ba507dfd9da33817d/tests/events) (MIT-0), for what the two sources above do not show |
