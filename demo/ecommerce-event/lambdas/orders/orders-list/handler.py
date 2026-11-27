"""orders-list - GET /api/orders.

Migrated from ecommerce/app/routes/orders.py::get_orders +
app/services/order_service.py::get_user_orders + app/models/order.py (Worker Lambda).

Serverless adaptations: get_jwt_identity() -> claims['sub'] (the query is always
scoped to the caller, spec GET /api/orders#business_rules[0]); table name from
env; outer try/except reproduces the Flask global Exception handler (D-12).
"""
import json
import logging
import os
from datetime import datetime
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Key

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


def _int_arg(event, name, default):
    """request.args.get(name, default, type=int) equivalent: bad value -> default."""
    raw = (event.get("queryStringParameters") or {}).get(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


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


class Order:
    """Read-only projection of app/models/order.py (this endpoint never writes)."""

    def __init__(self, order_id=None, user_id=None, status="NEW", address=None, products=None,
                 delivery_price=0, total=0, payment_token=None, created_date=None, modified_date=None):
        self.order_id = order_id
        self.user_id = user_id
        self.status = status
        if address:
            self.address_name = address.get("name")
            self.address_company_name = address.get("companyName")
            self.address_street = address.get("streetAddress")
            self.address_post_code = address.get("postCode")
            self.address_city = address.get("city")
            self.address_state = address.get("state")
            self.address_country = address.get("country")
            self.address_phone = address.get("phoneNumber")
        else:
            self.address_name = None
            self.address_company_name = None
            self.address_street = None
            self.address_post_code = None
            self.address_city = None
            self.address_state = None
            self.address_country = None
            self.address_phone = None
        self.products = products or []
        self.delivery_price = delivery_price
        self.total = total
        self.payment_token = payment_token
        self.created_date = created_date or datetime.utcnow().isoformat()
        self.modified_date = modified_date or datetime.utcnow().isoformat()

    def get_address(self):
        return {
            "name": self.address_name,
            "companyName": self.address_company_name,
            "streetAddress": self.address_street,
            "postCode": self.address_post_code,
            "city": self.address_city,
            "state": self.address_state,
            "country": self.address_country,
            "phoneNumber": self.address_phone,
        }

    def get_products(self):
        return self.products

    def to_dict(self):
        return {
            "orderId": self.order_id,
            "userId": self.user_id,
            "status": self.status,
            "address": self.get_address(),
            "products": self.get_products(),
            "deliveryPrice": self.delivery_price,
            "total": self.total,
            "paymentToken": self.payment_token,
            "createdDate": self.created_date,
            "modifiedDate": self.modified_date,
        }

    @staticmethod
    def get_by_user_id(user_id, limit=100):
        response = _orders_table().query(
            IndexName="user-index",
            KeyConditionExpression=Key("userId").eq(user_id),
            Limit=limit,
            ScanIndexForward=False,
        )
        return [Order._from_dynamodb_item(item) for item in response.get("Items", [])]

    @staticmethod
    def _from_dynamodb_item(item):
        return Order(
            order_id=item.get("orderId"),
            user_id=item.get("userId"),
            status=item.get("status", "NEW"),
            address=item.get("address", {}),
            products=item.get("products", []),
            delivery_price=item.get("deliveryPrice", 0),
            total=item.get("total", 0),
            payment_token=item.get("paymentToken"),
            created_date=item.get("createdDate"),
            modified_date=item.get("modifiedDate"),
        )


def get_user_orders(user_id, limit=50):
    orders = Order.get_by_user_id(user_id, limit=limit)
    return [order.to_dict() for order in orders]


def lambda_handler(event, context):
    try:
        user_id = _claims(event).get("sub")
        limit = _int_arg(event, "limit", 50)
        orders = get_user_orders(user_id, limit=limit)
        return _json_response(200, {"orders": orders})
    except Exception as exc:
        logger.error("Unhandled exception: %s", exc)
        return _json_response(500, {"message": "An unexpected error occurred"})
