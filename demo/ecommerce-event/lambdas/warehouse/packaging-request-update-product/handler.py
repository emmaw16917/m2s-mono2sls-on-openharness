"""packaging-request-update-product - PUT /api/warehouse/packaging-requests/{order_id}/products.

Migrated from ecommerce/app/routes/warehouse.py::update_packaging_product
(@warehouse_required) + app/services/warehouse_service.py::update_packaging_product
+ app/models/warehouse.py::PackagingRequest.save.

Role gate {'admin','warehouse'}. 400 {'success': false, 'message': 'Missing
productId or quantity'} when either key is absent (existence only) or the body is
null/{}; status must be IN_PROGRESS; the three failures share one shape with
different messages. The FIRST matching product entry is overwritten with
int(quantity) and the loop breaks (duplicate productIds only update the first).
int() of a non-numeric string raises OUTSIDE the try -> 500 JSON (SI-8).
Persistence is PackagingRequest.save() = put_item of the '__metadata' row followed
by one put_item per product row (full overwrite, N+1, no conditional update); since
the status is IN_PROGRESS the rows are written WITHOUT newDate. save() failures ->
400 'Failed to update product: <err>' with previously written rows kept. The orders
table is neither read nor written, so the order's own product list is NOT synced.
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


def _json_body(event):
    body = event.get("body")
    if body is None or isinstance(body, (dict, list)):
        return body
    return json.loads(body)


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

    def save(self):
        table = _warehouse_table()
        self.modified_date = datetime.utcnow().isoformat()
        metadata_item = {
            "orderId": self.order_id,
            "productId": "__metadata",
            "status": self.status,
            "createdDate": self.created_date,
            "modifiedDate": self.modified_date,
        }
        if self.status == "NEW":
            metadata_item["newDate"] = self.created_date
        table.put_item(Item=metadata_item)
        for product in self.products:
            product_item = {
                "orderId": self.order_id,
                "productId": product["productId"],
                "quantity": int(product.get("quantity", 1)),
                "createdDate": self.created_date,
                "modifiedDate": self.modified_date,
            }
            if self.status == "NEW":
                product_item["newDate"] = self.created_date
            table.put_item(Item=product_item)
        return self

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


def update_packaging_product(order_id, product_id, quantity):
    request = PackagingRequest.get_by_order_id(order_id)
    if not request:
        return False, "Packaging request for order %s not found" % order_id
    if request.status != "IN_PROGRESS":
        return False, "Packaging request is in status '%s', cannot update" % request.status

    found = False
    for product in request.products:
        if product["productId"] == product_id:
            product["quantity"] = int(quantity)
            found = True
            break

    if not found:
        return False, "Product %s not found in packaging request" % product_id

    try:
        request.save()
        return True, "Product quantity updated"
    except Exception as exc:
        return False, "Failed to update product: %s" % str(exc)


def lambda_handler(event, context):
    try:
        role = _role(_claims(event))
        if role not in ALLOWED_ROLES:
            return _json_response(403, {"message": "Warehouse access required"})

        order_id = _path_param(event, "order_id")
        data = _json_body(event)

        if not data or "productId" not in data or "quantity" not in data:
            return _json_response(400, {"success": False, "message": "Missing productId or quantity"})

        success, message = update_packaging_product(order_id, data["productId"], data["quantity"])

        if success:
            return _json_response(200, {"success": True, "message": message})
        return _json_response(400, {"success": False, "message": message})
    except Exception as exc:
        logger.error("Unhandled exception: %s", exc)
        return _json_response(500, {"message": "An unexpected error occurred"})
