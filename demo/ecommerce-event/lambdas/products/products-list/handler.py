"""products-list - GET /api/products.

Migrated from ecommerce/app/routes/products.py::get_products +
app/services/product_service.py::get_products + app/models/product.py.

Public catalog route (auth='none'): no identity code at all. One Scan with
Limit only - no FilterExpression and no LastEvaluatedKey follow-up; the response
order is the scan order (never sorted). 'limit' non-integer falls back to 100.
A Scan failure has no explicit handler branch and surfaces as the 500 JSON (D-12).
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


class Product:
    def __init__(self, product_id=None, name=None, category=None, price=None, package=None,
                 tags=None, pictures=None, created_date=None, modified_date=None):
        self.product_id = product_id
        self.name = name
        self.category = category
        self.price = price
        self.package_width = package.get("width") if package else None
        self.package_length = package.get("length") if package else None
        self.package_height = package.get("height") if package else None
        self.package_weight = package.get("weight") if package else None
        self.tags = tags or []
        self.pictures = pictures or []
        self.created_date = created_date or datetime.utcnow().isoformat()
        self.modified_date = modified_date or datetime.utcnow().isoformat()

    def get_package(self):
        return {
            "width": self.package_width,
            "length": self.package_length,
            "height": self.package_height,
            "weight": self.package_weight,
        }

    def get_tags(self):
        return self.tags

    def get_pictures(self):
        return self.pictures

    def to_dict(self, include_quantity=False, quantity=1):
        result = {
            "productId": self.product_id,
            "name": self.name,
            "category": self.category,
            "price": self.price,
            "package": self.get_package(),
            "tags": self.get_tags(),
            "pictures": self.get_pictures(),
            "createdDate": self.created_date,
            "modifiedDate": self.modified_date,
        }
        if include_quantity:
            result["quantity"] = quantity
        return result

    @staticmethod
    def get_all(limit=100):
        response = _products_table().scan(Limit=limit)
        return [Product._from_dynamodb_item(item) for item in response.get("Items", [])]

    @staticmethod
    def _from_dynamodb_item(item):
        return Product(
            product_id=item.get("productId"),
            name=item.get("name"),
            category=item.get("category"),
            price=item.get("price"),
            package=item.get("package", {}),
            tags=item.get("tags", []),
            pictures=item.get("pictures", []),
            created_date=item.get("createdDate"),
            modified_date=item.get("modifiedDate"),
        )


def get_products(limit=100):
    products = Product.get_all(limit=limit)
    return [product.to_dict() for product in products]


def lambda_handler(event, context):
    try:
        limit = _int_arg(event, "limit", 100)
        products = get_products(limit=limit)
        return _json_response(200, {"products": products})
    except Exception as exc:
        logger.error("Unhandled exception: %s", exc)
        return _json_response(500, {"message": "An unexpected error occurred"})
