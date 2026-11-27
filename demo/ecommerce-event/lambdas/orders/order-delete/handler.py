"""order-delete - DELETE /api/orders/{order_id}.

Migrated from ecommerce/app/routes/orders.py::delete_order +
app/services/order_service.py::delete_order / _handle_order_deleted +
app/services/payment_service.py::cancel_payment + app/models/{order,warehouse,payment}.py.

The cleanup ORDER of the monolith is itself observable and is kept as three
synchronous inline steps inside one try block (blueprint D-7):
  1. warehouse: delete '__metadata' then one delete_item per product row (N+1)
  2. payment-3p: cancel_payment (its (success, message) is DISCARDED)
  3. orders: delete_item (last, no ConditionExpression)
A raised exception becomes 400 'Failed to delete order: <err>' while the earlier
steps are NOT rolled back - which is exactly why no async step may be inserted.
"""
import json
import logging
import os
from datetime import datetime
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Key

logger = logging.getLogger()

# ---------------------------------------------------------------------------
# DynamoDB access (replaces ecommerce/app/db.py)
# ---------------------------------------------------------------------------
_dynamodb_resource = None


def _dynamodb():
    global _dynamodb_resource
    if _dynamodb_resource is None:
        _dynamodb_resource = boto3.resource("dynamodb", region_name=os.environ.get("AWS_REGION"))
    return _dynamodb_resource


def _table(env_var):
    return _dynamodb().Table(os.environ[env_var])


def _orders_table():
    return _table("ORDERS_TABLE")


def _warehouse_table():
    return _table("WAREHOUSE_TABLE")


def _payment_3p_table():
    return _table("PAYMENT_3P_TABLE")


# ---------------------------------------------------------------------------
# Event helpers / response helper
# ---------------------------------------------------------------------------
def _claims(event):
    return ((event.get("requestContext") or {}).get("authorizer") or {}).get("claims") or {}


def _path_param(event, name):
    return (event.get("pathParameters") or {}).get(name)


def _json_default(value):
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    raise TypeError("Object of type %s is not JSON serializable" % type(value).__name__)


def _json_response(status_code, payload):
    return {
        "statusCode": status_code,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(payload, default=_json_default),
    }


# ---------------------------------------------------------------------------
# Models (only what this route touches)
# ---------------------------------------------------------------------------
class Order:
    """Only the attributes this route reads (orderId/userId/status/paymentToken)."""

    def __init__(self, order_id=None, user_id=None, status="NEW", payment_token=None):
        self.order_id = order_id
        self.user_id = user_id
        self.status = status
        self.payment_token = payment_token

    def to_dict(self):
        return {
            "orderId": self.order_id,
            "userId": self.user_id,
            "status": self.status,
            "paymentToken": self.payment_token,
        }

    @staticmethod
    def get_by_id(order_id):
        response = _orders_table().get_item(Key={"orderId": order_id})
        if "Item" not in response:
            return None
        item = response["Item"]
        return Order(
            order_id=item.get("orderId"),
            user_id=item.get("userId"),
            status=item.get("status", "NEW"),
            payment_token=item.get("paymentToken"),
        )


class PackagingRequest:
    def __init__(self, order_id=None, status="NEW", products=None):
        self.order_id = order_id
        self.status = status
        self.products = products or []

    @staticmethod
    def get_by_order_id(order_id):
        response = _warehouse_table().query(KeyConditionExpression=Key("orderId").eq(order_id))
        items = response.get("Items", [])
        if not items:
            return None
        metadata = None
        products = []
        for item in items:
            if item.get("productId") == "__metadata":
                metadata = item
            else:
                products.append({
                    "productId": item.get("productId"),
                    "quantity": int(item.get("quantity", 1)),
                })
        if not metadata:
            return None
        return PackagingRequest(
            order_id=order_id,
            status=metadata.get("status", "NEW"),
            products=products,
        )


class PaymentToken:
    def __init__(self, payment_token=None, amount=None, status="AUTHORIZED", card_number_last4=None,
                 created_date=None, modified_date=None):
        self.payment_token = payment_token
        self.amount = amount
        self.status = status
        self.card_number_last4 = card_number_last4
        self.created_date = created_date or datetime.utcnow().isoformat()
        self.modified_date = modified_date or datetime.utcnow().isoformat()

    def save(self):
        table = _payment_3p_table()
        self.modified_date = datetime.utcnow().isoformat()
        item = {
            "paymentToken": self.payment_token,
            "amount": self.amount,
            "status": self.status,
            "createdDate": self.created_date,
            "modifiedDate": self.modified_date,
        }
        if self.card_number_last4:
            item["cardNumberLast4"] = self.card_number_last4
        table.put_item(Item=item)
        return self

    @staticmethod
    def get_by_token(payment_token):
        response = _payment_3p_table().get_item(Key={"paymentToken": payment_token})
        if "Item" not in response:
            return None
        item = response["Item"]
        return PaymentToken(
            payment_token=item.get("paymentToken"),
            amount=item.get("amount"),
            status=item.get("status", "AUTHORIZED"),
            card_number_last4=item.get("cardNumberLast4"),
            created_date=item.get("createdDate"),
            modified_date=item.get("modifiedDate"),
        )


def cancel_payment(payment_token):
    """app/services/payment_service.py::cancel_payment (result discarded by caller)."""
    token = PaymentToken.get_by_token(payment_token)
    if not token:
        return False, "Payment token not found"
    if token.status == "CANCELLED":
        return True, "Payment already cancelled"
    token.status = "CANCELLED"
    try:
        token.save()
        return True, "Payment cancelled"
    except Exception as exc:
        return False, "Failed to cancel payment: %s" % str(exc)


# ---------------------------------------------------------------------------
# app/services/order_service.py
# ---------------------------------------------------------------------------
def _handle_order_deleted(order_id, payment_token):
    packaging_request = PackagingRequest.get_by_order_id(order_id)
    if packaging_request and packaging_request.status == "NEW":
        table = _warehouse_table()
        table.delete_item(Key={"orderId": order_id, "productId": "__metadata"})
        for product in packaging_request.products:
            table.delete_item(Key={"orderId": order_id, "productId": product["productId"]})

    if payment_token:
        cancel_payment(payment_token)


def get_order(order_id):
    order = Order.get_by_id(order_id)
    return order.to_dict() if order else None


def delete_order(order_id):
    order = Order.get_by_id(order_id)
    if not order:
        return False, "Order not found"

    if order.status != "NEW":
        return False, "Cannot delete order in status '%s'" % order.status

    try:
        _handle_order_deleted(order_id, order.payment_token)
        table = _orders_table()
        table.delete_item(Key={"orderId": order_id})
        return True, "Order deleted"
    except Exception as exc:
        return False, "Failed to delete order: %s" % str(exc)


# ---------------------------------------------------------------------------
# Handler
# ---------------------------------------------------------------------------
def lambda_handler(event, context):
    try:
        user_id = _claims(event).get("sub")
        order_id = _path_param(event, "order_id")

        order = get_order(order_id)
        if not order:
            return _json_response(404, {"success": False, "message": "Order not found"})

        if order["userId"] != user_id:
            return _json_response(403, {"success": False, "message": "Access denied"})

        success, message = delete_order(order_id)

        if success:
            return _json_response(200, {"success": True, "message": message})
        return _json_response(400, {"success": False, "message": message})
    except Exception as exc:
        logger.error("Unhandled exception: %s", exc)
        return _json_response(500, {"message": "An unexpected error occurred"})
