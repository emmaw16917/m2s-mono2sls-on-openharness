"""products-by-category - GET /api/products/category/{category}.

Migrated from ecommerce/app/routes/products.py::get_products_by_category +
app/services/product_service.py::get_products_by_category + app/models/product.py.

Public route (auth='none'). Query on the category-index GSI with
Key('category').eq(category) - exact, case-sensitive, path parameter used
verbatim; Limit from 'limit' (default 100, non-integer falls back), no
pagination; an unknown category is 200 with an empty array, never 404.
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


def _products_table():
    return _dynamodb().Table(os.environ["PRODUCTS_TABLE"])


def _path_param(event, name):
    return (event.get("pathParameters") or {}).get(name)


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


def _package_to_dict(package):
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


def get_products_by_category(category, limit=100):
    """Product.get_by_category(...).to_dict() for every item, in index order."""
    response = _products_table().query(
        IndexName="category-index",
        KeyConditionExpression=Key("category").eq(category),
        Limit=limit,
    )
    return [_product_to_dict(item) for item in response.get("Items", [])]


def lambda_handler(event, context):
    try:
        category = _path_param(event, "category")
        limit = _int_arg(event, "limit", 100)
        products = get_products_by_category(category, limit=limit)
        return _json_response(200, {"products": products})
    except Exception as exc:
        logger.error("Unhandled exception: %s", exc)
        return _json_response(500, {"message": "An unexpected error occurred"})
