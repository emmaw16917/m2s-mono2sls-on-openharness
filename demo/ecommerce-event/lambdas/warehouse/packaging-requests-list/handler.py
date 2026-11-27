"""packaging-requests-list - GET /api/warehouse/packaging-requests.

Migrated from ecommerce/app/routes/warehouse.py::get_new_packaging_requests
(@warehouse_required) + app/services/warehouse_service.py::get_new_packaging_requests
+ app/models/warehouse.py::PackagingRequest.get_new_requests.

Role gate {'admin','warehouse'} stays business logic (D-5) -> 403
'Warehouse access required' before any table access.
Read path kept as in the monolith: one Scan filtered on the request-level
'__metadata' row with status 'NEW' (the product-index / orderId-new-index GSIs
are NOT used), Limit from 'limit' (default 50, non-integer falls back), no
pagination, scan order preserved - then ONE Query per hit order id (N+1) whose
loaded object is discarded except for the id, and ids whose request lost its
metadata row are silently skipped. Response: {'packagingRequestIds': [...]}.
"""
import json
import logging
import os
from datetime import datetime
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Attr, Key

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


class PackagingRequest:
    def __init__(self, order_id=None, status="NEW", products=None, created_date=None, modified_date=None):
        self.order_id = order_id
        self.status = status
        self.products = products or []
        self.created_date = created_date or datetime.utcnow().isoformat()
        self.modified_date = modified_date or datetime.utcnow().isoformat()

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

    @staticmethod
    def get_new_requests(limit=100):
        table = _warehouse_table()
        response = table.scan(
            FilterExpression=Attr("productId").eq("__metadata") & Attr("status").eq("NEW"),
            Limit=limit,
        )
        order_ids = [item["orderId"] for item in response.get("Items", [])]
        requests = []
        for order_id in order_ids:
            request = PackagingRequest.get_by_order_id(order_id)
            if request:
                requests.append(request)
        return requests


def get_new_packaging_requests(limit=50):
    requests = PackagingRequest.get_new_requests(limit=limit)
    return [req.order_id for req in requests]


def lambda_handler(event, context):
    try:
        role = _role(_claims(event))
        if role not in ALLOWED_ROLES:
            return _json_response(403, {"message": "Warehouse access required"})

        limit = _int_arg(event, "limit", 50)
        request_ids = get_new_packaging_requests(limit=limit)
        return _json_response(200, {"packagingRequestIds": request_ids})
    except Exception as exc:
        logger.error("Unhandled exception: %s", exc)
        return _json_response(500, {"message": "An unexpected error occurred"})
