"""SQS consumer: OrderCreated -> create the warehouse packaging request.

This is the event-driven counterpart of the inline
``order_service._trigger_warehouse_packaging`` call in the monolith.  It is
idempotent: the metadata row and each product row are conditional puts, so an
at-least-once SQS delivery cannot create duplicates.  A retry after a partial
write fills in the missing product rows instead of returning early.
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


def _put_if_absent(table, item: dict[str, Any]) -> None:
    try:
        table.put_item(
            Item=item,
            ConditionExpression="attribute_not_exists(orderId) AND attribute_not_exists(productId)",
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise


def _handle_record(record: dict[str, Any]) -> None:
    body = json.loads(record.get("body") or "{}")
    detail = body.get("detail") or {}
    order_id = detail.get("orderId")
    if not order_id:
        raise ValueError("OrderCreated event has no detail.orderId")

    order_response = _table("ORDERS_TABLE").get_item(Key={"orderId": order_id})
    order = order_response.get("Item")
    if not order:
        # The order should exist before the event is published.  Retrying
        # would not help, so acknowledge the message and log it loudly.
        logger.error("OrderCreated for missing order %s", order_id)
        return

    now = datetime.utcnow().isoformat()
    warehouse = _table("WAREHOUSE_TABLE")

    _put_if_absent(
        warehouse,
        {
            "orderId": order_id,
            "productId": "__metadata",
            "status": "NEW",
            "createdDate": now,
            "modifiedDate": now,
            "newDate": now,
        },
    )

    for product in order.get("products") or []:
        product_id = product.get("productId")
        if not product_id:
            continue
        _put_if_absent(
            warehouse,
            {
                "orderId": order_id,
                "productId": product_id,
                "quantity": int(product.get("quantity", 1)),
                "createdDate": now,
                "modifiedDate": now,
                "newDate": now,
            },
        )


def lambda_handler(event, context):
    failures = []
    for record in event.get("Records", []):
        try:
            _handle_record(record)
        except Exception as exc:  # noqa: BLE001 - report the record for retry
            logger.exception("warehouse-create failed for record %s: %s", record.get("messageId"), exc)
            failures.append({"itemIdentifier": record.get("messageId")})
    return {"batchItemFailures": failures}
