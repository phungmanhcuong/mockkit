"""The code under test: a report job. Its role may read the orders and write reports, nothing else."""

import boto3


def write_report(day: str) -> int:
    orders = boto3.resource("dynamodb").Table("orders").scan()["Items"]
    boto3.client("s3").put_object(Bucket="reports", Key=f"{day}.csv", Body="\n".join(o["pk"] for o in orders))
    return len(orders)


def close_order(order: str) -> None:
    """Somebody added this later and forgot the role's policy."""
    boto3.resource("dynamodb").Table("orders").delete_item(Key={"pk": order})
