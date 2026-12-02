#!/bin/bash
# aws_stack.sh up|down : the small real stack fidelity/record.py aws needs. Everything tagged project=py-mockkit-lab.
set -u
R=ap-southeast-1; T=project=py-mockkit-lab; TABLE=mockkit-lab-orders; FN=mockkit-lab-pricing; ROLE=mockkit-lab-pricing-role
D=$(cd "$(dirname "$0")" && pwd)
if [ "$1" = up ]; then
  aws dynamodb create-table --region $R --table-name $TABLE --billing-mode PAY_PER_REQUEST \
    --attribute-definitions AttributeName=pk,AttributeType=S AttributeName=sk,AttributeType=S AttributeName=customer,AttributeType=S \
    --key-schema AttributeName=pk,KeyType=HASH AttributeName=sk,KeyType=RANGE \
    --global-secondary-indexes 'IndexName=by_customer,KeySchema=[{AttributeName=customer,KeyType=HASH}],Projection={ProjectionType=ALL}' \
    --tags Key=project,Value=py-mockkit-lab --query TableDescription.TableStatus --output text
  ARN=$(aws iam create-role --role-name $ROLE --tags Key=project,Value=py-mockkit-lab --query Role.Arn --output text \
    --assume-role-policy-document '{"Version":"2012-10-17","Statement":[{"Effect":"Allow","Principal":{"Service":"lambda.amazonaws.com"},"Action":"sts:AssumeRole"}]}')
  (cd "$D/pricing" && zip -q -j /tmp/claude-501/mockkit-pricing.zip app.py)
  for i in 1 2 3 4 5 6; do   # a new role takes a few seconds before Lambda can assume it
    aws lambda create-function --region $R --function-name $FN --runtime python3.13 --handler app.handler --role "$ARN" \
      --zip-file fileb:///tmp/claude-501/mockkit-pricing.zip --tags project=py-mockkit-lab --query State --output text 2>/dev/null && break
    sleep 10
  done
  aws dynamodb wait table-exists --region $R --table-name $TABLE
  aws lambda wait function-active-v2 --region $R --function-name $FN
  echo "up: table $TABLE, function $FN"
else
  aws lambda delete-function --region $R --function-name $FN
  aws iam delete-role --role-name $ROLE
  aws dynamodb delete-table --region $R --table-name $TABLE --query TableDescription.TableStatus --output text
  aws dynamodb wait table-not-exists --region $R --table-name $TABLE
  aws logs delete-log-group --region $R --log-group-name /aws/lambda/$FN 2>/dev/null
  echo "left with the tag:"; aws resourcegroupstaggingapi get-resources --region $R --tag-filters Key=project,Values=py-mockkit-lab --query 'ResourceTagMappingList[].ResourceARN' --output text
  aws iam get-role --role-name $ROLE >/dev/null 2>&1 && echo "role still there" || echo "role gone"
fi
