"""delivery-list - GET /api/delivery/deliveries.

Migrated from ecommerce/app/routes/delivery.py::get_new_deliveries (behind the
@delivery_required decorator) + app/services/delivery_service.py::get_new_deliveries
+ app/models/delivery.py.

Split of responsibilities after migration (DECISIONS D-5/D-6):
  * authentication (401 for anonymous / invalid token) is answered by API Gateway;
  * the ROLE authorization of the monolith decorator stays business logic here:
    claims['custom:role'] (falling back to the monolith's bare 'role' claim)
    must be in {'admin', 'delivery'} else 403 'Delivery access required'.
    The check runs before any table access (sdk_calls total is 0 on 403).
"""
import json
import logging
import os
from datetime import datetime
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Attr, Key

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
    """Delivery.to_dict(): five keys, isNew never exported."""
    return {
        "orderId": item.get("orderId"),
        "status": item.get("status", "NEW"),
        "address": _address_to_dict(item.get("address", {})),
        "createdDate": _timestamp(item.get("createdDate")),
        "modifiedDate": _timestamp(item.get("modifiedDate")),
    }


def get_new_deliveries(limit=50):
    """Delivery.get_new_deliveries, read through the sparse GSI (SI-13/REQ-4):
    Query new-deliveries-index on isNew == 'true' instead of scanning the whole
    table. The status == 'NEW' filter is kept (SI-13 decision (5)) so a row that
    left NEW but has not been removed from the index yet can never be returned,
    and Limit=limit stays in this single call with no LastEvaluatedKey follow-up.
    """
    response = _delivery_table().query(
        IndexName="new-deliveries-index",
        KeyConditionExpression=Key("isNew").eq("true"),
        FilterExpression=Attr("status").eq("NEW"),
        Limit=limit,
    )
    return [_delivery_to_dict(item) for item in response.get("Items", [])]


def lambda_handler(event, context):
    try:
        role = _role(_claims(event))
        if role not in ALLOWED_ROLES:
            return _json_response(403, {"message": "Delivery access required"})

        limit = _int_arg(event, "limit", 50)
        deliveries = get_new_deliveries(limit=limit)
        return _json_response(200, {"deliveries": deliveries})
    except Exception as exc:
        logger.error("Unhandled exception: %s", exc)
        return _json_response(500, {"message": "An unexpected error occurred"})
