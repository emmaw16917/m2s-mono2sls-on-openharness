"""packaging-request-get - GET /api/warehouse/packaging-requests/{order_id}.

Migrated from ecommerce/app/routes/warehouse.py::get_packaging_request
(@warehouse_required) + app/services/warehouse_service.py::get_packaging_request
+ app/models/warehouse.py::PackagingRequest.get_by_order_id.

Role gate {'admin','warehouse'} (no relationship check to the order).
One Query on Key('orderId').eq(order_id), no Limit and no pagination: the
productId == '__metadata' row supplies status/createdDate/modifiedDate while
every other row folds into products=[{productId, quantity}] in query order
(never sorted). 404 in BOTH cases - zero rows, or product rows without a
metadata row. quantity is forced with int(item.get('quantity', 1)), so a
non-numeric string raises ValueError and surfaces as the 500 JSON (D-12/SI-8).
newDate is never exported.
"""
import json
import logging
import os
from datetime import datetime
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Key

logger = logging.getLogger()

ALLOWED_ROLES = ("admin", "warehouse")

_dynamodb_resource = None


def _dynamodb():
    global _dynamodb_resource
    if _dynamodb_resource is None:
        _dynamodb_resource = boto3.resource("dynamodb", region_name=os.environ.get("AWS_REGION"))
    return _dynamodb_resource


def _warehouse_table():
    return _dynamodb().Table(os.environ["WAREHOUSE_TABLE"])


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


class PackagingRequest:
    def __init__(self, order_id=None, status="NEW", products=None, created_date=None, modified_date=None):
        self.order_id = order_id
        self.status = status
        self.products = products or []
        self.created_date = created_date or datetime.utcnow().isoformat()
        self.modified_date = modified_date or datetime.utcnow().isoformat()

    def to_dict(self):
        return {
            "orderId": self.order_id,
            "status": self.status,
            "products": self.products,
            "createdDate": self.created_date,
            "modifiedDate": self.modified_date,
        }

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
            created_date=metadata.get("createdDate"),
            modified_date=metadata.get("modifiedDate"),
        )


def get_packaging_request(order_id):
    request = PackagingRequest.get_by_order_id(order_id)
    return request.to_dict() if request else None


def lambda_handler(event, context):
    try:
        role = _role(_claims(event))
        if role not in ALLOWED_ROLES:
            return _json_response(403, {"message": "Warehouse access required"})

        order_id = _path_param(event, "order_id")
        request_data = get_packaging_request(order_id)

        if not request_data:
            return _json_response(404, {"message": "Packaging request not found"})

        return _json_response(200, {"packagingRequest": request_data})
    except Exception as exc:
        logger.error("Unhandled exception: %s", exc)
        return _json_response(500, {"message": "An unexpected error occurred"})
