"""SQS consumer: PackagingCompleted -> create the NEW delivery record.

Event-driven counterpart of ``warehouse_service._trigger_delivery``.  The
delivery row is a conditional put keyed by orderId; duplicate SQS deliveries
are acknowledged without changing an existing delivery.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from typing import Any

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

_dynamodb = None


def _table(env_name: str):
    global _dynamodb
    if _dynamodb is None:
        _dynamodb = boto3.resource("dynamodb", region_name=os.environ.get("AWS_REGION"))
    return _dynamodb.Table(os.environ[env_name])


def _handle_record(record: dict[str, Any]) -> None:
    body = json.loads(record.get("body") or "{}")
    detail = body.get("detail") or {}
    order_id = detail.get("orderId")
    if not order_id:
        raise ValueError("PackagingCompleted event has no detail.orderId")

    order = _table("ORDERS_TABLE").get_item(Key={"orderId": order_id}).get("Item")
    if not order:
        logger.error("PackagingCompleted for missing order %s", order_id)
        return

    now = datetime.utcnow().isoformat()
    item = {
        "orderId": order_id,
        "status": "NEW",
        "address": order.get("address") or {},
        "createdDate": now,
        "modifiedDate": now,
        "isNew": "true",
    }
    try:
        _table("DELIVERY_TABLE").put_item(
            Item=item,
            ConditionExpression="attribute_not_exists(orderId)",
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
        logger.info("delivery already exists for order %s", order_id)


def lambda_handler(event, context):
    failures = []
    for record in event.get("Records", []):
        try:
            _handle_record(record)
        except Exception as exc:  # noqa: BLE001 - report the record for retry
            logger.exception("delivery-create failed for record %s: %s", record.get("messageId"), exc)
            failures.append({"itemIdentifier": record.get("messageId")})
    return {"batchItemFailures": failures}
