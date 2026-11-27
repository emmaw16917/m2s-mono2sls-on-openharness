"""delivery-get - GET /api/delivery/deliveries/{order_id}.

Migrated from ecommerce/app/routes/delivery.py::get_delivery (@delivery_required)
+ app/services/delivery_service.py::get_delivery + app/models/delivery.py.

Role gate {'admin','delivery'} kept as business logic (D-5) -> 403
'Delivery access required'. One GetItem keyed ONLY by the path order_id: there is
no ownership/relationship check (any delivery staff may read any delivery), the
status is not filtered (IN_PROGRESS/COMPLETED/FAILED also return 200) and a
missing status attribute reads back as 'NEW'. 404 only when the row is absent.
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


def _delivery_to_dict(item):
    return {
        "orderId": item.get("orderId"),
        "status": item.get("status", "NEW"),
        "address": _address_to_dict(item.get("address", {})),
        "createdDate": _timestamp(item.get("createdDate")),
        "modifiedDate": _timestamp(item.get("modifiedDate")),
    }


def get_delivery(order_id):
    """Delivery.get_by_order_id(...).to_dict()."""
    response = _delivery_table().get_item(Key={"orderId": order_id})
    if "Item" not in response:
        return None
    return _delivery_to_dict(response["Item"])


def lambda_handler(event, context):
    try:
        role = _role(_claims(event))
        if role not in ALLOWED_ROLES:
            return _json_response(403, {"message": "Delivery access required"})

        order_id = _path_param(event, "order_id")
        delivery = get_delivery(order_id)

        if not delivery:
            return _json_response(404, {"message": "Delivery not found"})

        return _json_response(200, {"delivery": delivery})
    except Exception as exc:
        logger.error("Unhandled exception: %s", exc)
        return _json_response(500, {"message": "An unexpected error occurred"})
