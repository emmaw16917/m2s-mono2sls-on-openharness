"""order-get - GET /api/orders/{order_id}.

Migrated from ecommerce/app/routes/orders.py::get_order +
app/services/order_service.py::get_order + app/models/order.py (Worker Lambda).

Serverless adaptations: get_jwt_identity() -> claims['sub']; ownership check stays
business logic inside the Lambda (403 'Access denied', admin is NOT exempt);
table name from env; outer try/except reproduces the Flask global handler (D-12).
"""
import json
import logging
import os
from datetime import datetime
from decimal import Decimal

import boto3

logger = logging.getLogger()

_dynamodb_resource = None


def _dynamodb():
    global _dynamodb_resource
    if _dynamodb_resource is None:
        _dynamodb_resource = boto3.resource("dynamodb", region_name=os.environ.get("AWS_REGION"))
    return _dynamodb_resource


def _orders_table():
    return _dynamodb().Table(os.environ["ORDERS_TABLE"])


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


def _address_to_dict(address):
    if address:
        return {
            "name": address.get("name"),
            "companyName": address.get("companyName"),
            "streetAddress": address.get("streetAddress"),
            "postCode": address.get("postCode"),
            "city": address.get("city"),
            "state": address.get("state"),
            "country": address.get("country"),
            "phoneNumber": address.get("phoneNumber"),
        }
    return {
        "name": None,
        "companyName": None,
        "streetAddress": None,
        "postCode": None,
        "city": None,
        "state": None,
        "country": None,
        "phoneNumber": None,
    }


def _timestamp(value):
    return value or datetime.utcnow().isoformat()


def get_order(order_id):
    """Order.get_by_id(order_id).to_dict() (app/models/order.py)."""
    response = _orders_table().get_item(Key={"orderId": order_id})
    if "Item" not in response:
        return None
    item = response["Item"]
    return {
        "orderId": item.get("orderId"),
        "userId": item.get("userId"),
        "status": item.get("status", "NEW"),
        "address": _address_to_dict(item.get("address", {})),
        "products": item.get("products", []),
        "deliveryPrice": item.get("deliveryPrice", 0),
        "total": item.get("total", 0),
        "paymentToken": item.get("paymentToken"),
        "createdDate": _timestamp(item.get("createdDate")),
        "modifiedDate": _timestamp(item.get("modifiedDate")),
    }


def lambda_handler(event, context):
    try:
        user_id = _claims(event).get("sub")
        order_id = _path_param(event, "order_id")
        order = get_order(order_id)

        if not order:
            return _json_response(404, {"message": "Order not found"})

        if order["userId"] != user_id:
            return _json_response(403, {"message": "Access denied"})

        return _json_response(200, {"order": order})
    except Exception as exc:
        logger.error("Unhandled exception: %s", exc)
        return _json_response(500, {"message": "An unexpected error occurred"})
