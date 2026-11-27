"""delivery-start - POST /api/delivery/deliveries/{order_id}/start.

Migrated from ecommerce/app/routes/delivery.py::start_delivery (@delivery_required)
+ app/services/delivery_service.py::start_delivery + app/models/{delivery,order}.py.

Worker Lambda: the order status write is INLINED here, not a cross-Lambda invoke
and not a message (blueprint D-7 - both writes live in the same try so a failed
order write becomes 400 'Failed to start delivery: <err>' with the delivery row
already IN_PROGRESS; no rollback).

The request body is never read (any submitted body is ignored).
"""
import json
import logging
import os
from datetime import datetime
from decimal import Decimal

import boto3

logger = logging.getLogger()

ALLOWED_ROLES = ("admin", "delivery")

_dynamodb_resource = None


def _dynamodb():
    global _dynamodb_resource
    if _dynamodb_resource is None:
        _dynamodb_resource = boto3.resource("dynamodb", region_name=os.environ.get("AWS_REGION"))
    return _dynamodb_resource


def _delivery_table():
    return _dynamodb().Table(os.environ["DELIVERY_TABLE"])


def _orders_table():
    return _dynamodb().Table(os.environ["ORDERS_TABLE"])


def _claims(event):
    return ((event.get("requestContext") or {}).get("authorizer") or {}).get("claims") or {}


def _role(claims):
    role = claims.get("custom:role")
    if role is None:
        role = claims.get("role")
    return role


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


class Delivery:
    """app/models/delivery.py, only what start_delivery touches."""

    def __init__(self, order_id=None, status="NEW", address=None, created_date=None, modified_date=None):
        self.order_id = order_id
        self.status = status
        self.created_date = created_date or datetime.utcnow().isoformat()
        self.modified_date = modified_date or datetime.utcnow().isoformat()

    def update_status(self, new_status):
        table = _delivery_table()
        self.status = new_status
        self.modified_date = datetime.utcnow().isoformat()
        update_expression = "SET #status = :status, modifiedDate = :modified_date"
        expression_attribute_names = {"#status": "status"}
        expression_attribute_values = {
            ":status": new_status,
            ":modified_date": self.modified_date,
        }
        if new_status != "NEW":
            update_expression += " REMOVE isNew"
        table.update_item(
            Key={"orderId": self.order_id},
            UpdateExpression=update_expression,
            ExpressionAttributeNames=expression_attribute_names,
            ExpressionAttributeValues=expression_attribute_values,
        )

    @staticmethod
    def get_by_order_id(order_id):
        response = _delivery_table().get_item(Key={"orderId": order_id})
        if "Item" not in response:
            return None
        item = response["Item"]
        return Delivery(
            order_id=item.get("orderId"),
            status=item.get("status", "NEW"),
            address=item.get("address", {}),
            created_date=item.get("createdDate"),
            modified_date=item.get("modifiedDate"),
        )


class Order:
    """app/models/order.py, only what start_delivery touches (full-item write)."""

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

    def save(self):
        table = _orders_table()
        self.modified_date = datetime.utcnow().isoformat()
        item = {
            "orderId": self.order_id,
            "userId": self.user_id,
            "status": self.status,
            "address": self.get_address(),
            "products": self.products,
            "deliveryPrice": self.delivery_price,
            "total": self.total,
            "createdDate": self.created_date,
            "modifiedDate": self.modified_date,
        }
        if self.payment_token:
            item["paymentToken"] = self.payment_token
        table.put_item(Item=item)
        return self

    def update_status(self, new_status):
        self.status = new_status
        self.save()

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
            address=item.get("address", {}),
            products=item.get("products", []),
            delivery_price=item.get("deliveryPrice", 0),
            total=item.get("total", 0),
            payment_token=item.get("paymentToken"),
            created_date=item.get("createdDate"),
            modified_date=item.get("modifiedDate"),
        )


def start_delivery(order_id):
    delivery = Delivery.get_by_order_id(order_id)
    if not delivery:
        return False, "Delivery for order %s not found" % order_id
    if delivery.status != "NEW":
        return False, "Delivery is in status '%s', cannot start" % delivery.status

    try:
        delivery.update_status("IN_PROGRESS")
        order = Order.get_by_id(order_id)
        if order:
            order.update_status("IN_TRANSIT")
        return True, "Delivery started"
    except Exception as exc:
        return False, "Failed to start delivery: %s" % str(exc)


def lambda_handler(event, context):
    try:
        role = _role(_claims(event))
        if role not in ALLOWED_ROLES:
            return _json_response(403, {"message": "Delivery access required"})

        order_id = _path_param(event, "order_id")
        success, message = start_delivery(order_id)

        if success:
            return _json_response(200, {"success": True, "message": message})
        return _json_response(400, {"success": False, "message": message})
    except Exception as exc:
        logger.error("Unhandled exception: %s", exc)
        return _json_response(500, {"message": "An unexpected error occurred"})
