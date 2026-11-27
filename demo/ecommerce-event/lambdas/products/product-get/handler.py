"""product-get - GET /api/products/{product_id}.

Migrated from ecommerce/app/routes/products.py::get_product +
app/services/product_service.py::get_product + app/models/product.py.

Public route (auth='none'). Exactly one strongly-consistent GetItem on the
productId primary key (the category-index GSI is NOT used); 404
{'message': 'Product not found'} only when the Item key is absent; 200 with the
full nine-key to_dict() (package always width/length/height/weight, quantity never).
Pictures are plain URL strings stored on the item - there is no file storage (D-9).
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


def _products_table():
    return _dynamodb().Table(os.environ["PRODUCTS_TABLE"])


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


def _package_to_dict(package):
    """Product.get_package(): four fixed keys, None for absent attributes."""
    if package:
        return {
            "width": package.get("width"),
            "length": package.get("length"),
            "height": package.get("height"),
            "weight": package.get("weight"),
        }
    return {"width": None, "length": None, "height": None, "weight": None}


def _timestamp(value):
    return value or datetime.utcnow().isoformat()


def _product_to_dict(item):
    return {
        "productId": item.get("productId"),
        "name": item.get("name"),
        "category": item.get("category"),
        "price": item.get("price"),
        "package": _package_to_dict(item.get("package", {})),
        "tags": item.get("tags") or [],
        "pictures": item.get("pictures") or [],
        "createdDate": _timestamp(item.get("createdDate")),
        "modifiedDate": _timestamp(item.get("modifiedDate")),
    }


def get_product(product_id):
    """Product.get_by_id(product_id).to_dict() (app/models/product.py)."""
    response = _products_table().get_item(Key={"productId": product_id})
    if "Item" not in response:
        return None
    return _product_to_dict(response["Item"])


def lambda_handler(event, context):
    try:
        product_id = _path_param(event, "product_id")
        product = get_product(product_id)

        if not product:
            return _json_response(404, {"message": "Product not found"})

        return _json_response(200, {"product": product})
    except Exception as exc:
        logger.error("Unhandled exception: %s", exc)
        return _json_response(500, {"message": "An unexpected error occurred"})
