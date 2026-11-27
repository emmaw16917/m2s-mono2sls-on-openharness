"""packaging-request-start - POST /api/warehouse/packaging-requests/{order_id}/start.

Migrated from ecommerce/app/routes/warehouse.py::start_packaging (@warehouse_required)
+ app/services/warehouse_service.py::start_packaging + app/models/warehouse.py::
PackagingRequest.update_status.

Role gate {'admin','warehouse'}; a missing request and a non-NEW request are BOTH
400 with success=false (no separate 404/409 branch). Only the warehouse table is
touched - unlike delivery-start the order row stays NEW (spec business_rules[4]).
Writes: update_item the '__metadata' row to IN_PROGRESS with REMOVE newDate, then
one update_item REMOVE newDate per product row guarded by
ConditionExpression Attr('newDate').exists(), each inside its own try/except that
swallows the failure silently (monolith behaviour, kept). S5/R1: those per-row
calls are issued concurrently on a 10-thread pool (one Table per thread); the
call set, the per-row failure granularity and the responses stay as before. A status-write exception
becomes 400 'Failed to start packaging: <err>' with the already-cleaned rows kept.
The request body is ignored.
"""
import json
import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor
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


# [R1] One pool per execution environment, reused by warm invocations; at most
# 10 threads, botocore's default connection pool size.
_POOL = ThreadPoolExecutor(max_workers=10)
_local = threading.local()


def _thread_warehouse_table():
    # boto3 resources are not thread-safe: one Table per pool thread.
    if not hasattr(_local, "warehouse_table"):
        _local.warehouse_table = boto3.resource(
            "dynamodb", region_name=os.environ.get("AWS_REGION")
        ).Table(os.environ["WAREHOUSE_TABLE"])
    return _local.warehouse_table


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

    def update_status(self, new_status):
        table = _warehouse_table()
        self.status = new_status
        self.modified_date = datetime.utcnow().isoformat()
        update_expression = "SET #status = :status, modifiedDate = :modified_date"
        expression_attribute_values = {
            ":status": new_status,
            ":modified_date": self.modified_date,
        }
        if new_status != "NEW":
            update_expression += " REMOVE newDate"
        table.update_item(
            Key={"orderId": self.order_id, "productId": "__metadata"},
            UpdateExpression=update_expression,
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues=expression_attribute_values,
        )
        if new_status != "NEW":
            def remove_new_date(product):
                # [R1] The loop body, unchanged: one product row, its own
                # Table for this thread, and the same swallowed failure.
                try:
                    _thread_warehouse_table().update_item(
                        Key={"orderId": self.order_id, "productId": product["productId"]},
                        UpdateExpression="REMOVE newDate",
                        ConditionExpression=Attr("newDate").exists(),
                    )
                except Exception:
                    # Ignore error if newDate does not exist (monolith behaviour).
                    pass

            # [R1] The product rows are items with pairwise different keys, and
            # the original loop already swallowed every per-row failure and
            # carried on: run the calls on the pool and wait for all of them.
            # Same calls, same per-row failure granularity, same return value.
            list(_POOL.map(remove_new_date, self.products))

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


def start_packaging(order_id):
    request = PackagingRequest.get_by_order_id(order_id)
    if not request:
        return False, "Packaging request for order %s not found" % order_id
    if request.status != "NEW":
        return False, "Packaging request is in status '%s', cannot start" % request.status
    try:
        request.update_status("IN_PROGRESS")
        return True, "Packaging started"
    except Exception as exc:
        return False, "Failed to start packaging: %s" % str(exc)


def lambda_handler(event, context):
    try:
        role = _role(_claims(event))
        if role not in ALLOWED_ROLES:
            return _json_response(403, {"message": "Warehouse access required"})

        order_id = _path_param(event, "order_id")
        success, message = start_packaging(order_id)

        if success:
            return _json_response(200, {"success": True, "message": message})
        return _json_response(400, {"success": False, "message": message})
    except Exception as exc:
        logger.error("Unhandled exception: %s", exc)
        return _json_response(500, {"message": "An unexpected error occurred"})
