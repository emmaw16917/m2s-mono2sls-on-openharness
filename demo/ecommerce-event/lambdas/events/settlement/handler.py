"""Step Functions task handler for post-delivery settlement.

Actions (selected by ``event["action"]``):
  * capture_payment   - AUTHORIZED -> PROCESSED on the payment-3p row
  * complete_order    - set the order status to COMPLETED
  * publish_completed - emit OrderCompleted
  * mark_failed       - set PAYMENT_FAILED and emit OrderFailed

The handler is idempotent: a redelivered Step Functions task or a duplicate
execution can safely observe an already-processed payment / already-completed
order and return success.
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
_events = None


def _table(env_name: str):
    global _dynamodb
    if _dynamodb is None:
        _dynamodb = boto3.resource("dynamodb", region_name=os.environ.get("AWS_REGION"))
    return _dynamodb.Table(os.environ[env_name])


def _events_client():
    global _events
    if _events is None:
        _events = boto3.client("events", region_name=os.environ.get("AWS_REGION"))
    return _events


def _publish(detail_type: str, order_id: str) -> None:
    response = _events_client().put_events(
        Entries=[
            {
                "Source": "ecommerce.orders",
                "DetailType": detail_type,
                "Detail": json.dumps({"orderId": order_id}),
                "EventBusName": os.environ["EVENT_BUS_NAME"],
            }
        ]
    )
    if response.get("FailedEntryCount"):
        raise RuntimeError("EventBridge PutEvents failed: %s" % response.get("Entries"))


def _get_order(order_id: str) -> dict[str, Any] | None:
    return _table("ORDERS_TABLE").get_item(Key={"orderId": order_id}).get("Item")


def _capture_payment(order_id: str) -> dict[str, Any]:
    order = _get_order(order_id)
    if not order:
        raise ValueError("order %s not found" % order_id)

    payment_token = order.get("paymentToken")
    if not payment_token:
        return {"ok": True, "skipped": "no paymentToken"}

    payment = _table("PAYMENT_3P_TABLE")
    item = payment.get_item(Key={"paymentToken": payment_token}).get("Item")
    if not item:
        raise ValueError("payment token %s not found" % payment_token)

    status = item.get("status")
    if status == "PROCESSED":
        return {"ok": True, "already": True}
    if status != "AUTHORIZED":
        raise ValueError("payment token %s is in status %s" % (payment_token, status))

    now = datetime.utcnow().isoformat()
    try:
        payment.update_item(
            Key={"paymentToken": payment_token},
            UpdateExpression="SET #status = :processed, modifiedDate = :now",
            ConditionExpression="#status = :authorized",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={":processed": "PROCESSED", ":now": now, ":authorized": "AUTHORIZED"},
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
        current = payment.get_item(Key={"paymentToken": payment_token}).get("Item") or {}
        if current.get("status") != "PROCESSED":
            raise
        return {"ok": True, "already": True}
    return {"ok": True, "paymentToken": payment_token}


def _complete_order(order_id: str) -> dict[str, Any]:
    now = datetime.utcnow().isoformat()
    try:
        _table("ORDERS_TABLE").update_item(
            Key={"orderId": order_id},
            UpdateExpression="SET #status = :completed, modifiedDate = :now",
            ConditionExpression="attribute_exists(orderId)",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={":completed": "COMPLETED", ":now": now},
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
        return {"ok": True, "already": True}
    return {"ok": True}


def _mark_failed(order_id: str) -> dict[str, Any]:
    now = datetime.utcnow().isoformat()
    try:
        _table("ORDERS_TABLE").update_item(
            Key={"orderId": order_id},
            UpdateExpression="SET #status = :failed, modifiedDate = :now",
            ConditionExpression="attribute_exists(orderId)",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={":failed": "PAYMENT_FAILED", ":now": now},
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
    _publish("OrderFailed", order_id)
    return {"ok": True, "status": "PAYMENT_FAILED"}


def _settle_inline(order_id: str) -> dict[str, Any]:
    """Single-Lambda settlement used by the inline A/B variant."""
    capture = _capture_payment(order_id)
    complete = _complete_order(order_id)
    _publish("OrderCompleted", order_id)
    return {"ok": True, "mode": "inline", "capture": capture, "complete": complete}


def lambda_handler(event, context):
    action = event.get("action")
    # EventBridge direct target (inline variant) sends an EventBridge event,
    # not the Step Functions task payload.
    detail = event.get("detail") or {}
    if not action and detail.get("orderId"):
        return _settle_inline(detail["orderId"])

    order_id = event.get("orderId")
    if not order_id:
        raise ValueError("settlement task has no orderId")
    if action == "capture_payment":
        return _capture_payment(order_id)
    if action == "complete_order":
        return _complete_order(order_id)
    if action == "publish_completed":
        _publish("OrderCompleted", order_id)
        return {"ok": True}
    if action == "mark_failed":
        return _mark_failed(order_id)
    raise ValueError("unknown settlement action %r" % action)
