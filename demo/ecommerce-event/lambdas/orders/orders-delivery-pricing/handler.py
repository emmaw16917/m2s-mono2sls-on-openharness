"""orders-delivery-pricing - POST /api/orders/delivery-pricing.

Migrated from ecommerce/app/routes/orders.py::get_delivery_pricing +
app/services/delivery_pricing.py::calculate_delivery_price.

Pure computation: this Lambda touches NO DynamoDB table (blueprint D-11 /
spec POST /api/orders/delivery-pricing#data_access=[]), hence no table env vars
and no DynamoDB client here. @jwt_required() is mounted on the monolith route
without the handler ever reading the identity, so auth stays 'required' but no
identity code is written (D-6: the gateway answers the 401).

spec resolution SI-11: 'products': null is NOT coerced to [] (TypeError -> 500),
'address': null raises AttributeError -> 500, 'products': [] returns pricing 0.
"""
import json
import logging
import math
from decimal import Decimal

logger = logging.getLogger()


# ---------------------------------------------------------------------------
# Event helpers / response helper
# ---------------------------------------------------------------------------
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


# ---------------------------------------------------------------------------
# app/services/delivery_pricing.py (verbatim constants and maths)
# ---------------------------------------------------------------------------
# 50*50*50 cm cube
BOX_VOLUME = 500 * 500 * 500
# 12kg per box
BOX_WEIGHT = 12000

# Country shipping fees (in cents). 'PO' is the monolith's literal entry for
# Poland, so a 'PL' address falls into the '*' tier (spec business_rules[3]).
COUNTRY_SHIPPING_FEES = {
    "DK": 0, "FI": 0, "NO": 0, "SE": 0,
    "AT": 1000, "BE": 1000, "BG": 1000, "CY": 1000,
    "CZ": 1000, "DE": 1000, "EE": 1000, "ES": 1000,
    "FR": 1000, "GR": 1000, "HR": 1000, "HU": 1000,
    "IE": 1000, "IT": 1000, "LT": 1000, "LU": 1000,
    "LV": 1000, "MT": 1000, "NL": 1000, "PO": 1000,
    "PT": 1000, "RO": 1000, "SI": 1000, "SK": 1000,
    "CA": 1500, "US": 1500,
    "*": 2500,
}


def count_boxes(packages):
    def to_int(val):
        if isinstance(val, (Decimal, str)):
            return int(val)
        return val

    volume = sum([
        to_int(p.get("width", 0)) * to_int(p.get("length", 0)) * to_int(p.get("height", 0))
        for p in packages
    ])
    weight = sum([to_int(p.get("weight", 0)) for p in packages])
    return max(math.ceil(volume / BOX_VOLUME), math.ceil(weight / BOX_WEIGHT))


def get_shipping_cost(address):
    country = address.get("country", "")
    return COUNTRY_SHIPPING_FEES.get(country, COUNTRY_SHIPPING_FEES["*"])


def calculate_delivery_price(products, address):
    packages = []
    for product in products:
        quantity = product.get("quantity", 1)
        if isinstance(quantity, (Decimal, str)):
            quantity = int(quantity)
        package = product.get("package", {})
        for _ in range(quantity):
            packages.append(package)
    boxes = count_boxes(packages)
    cost_per_box = get_shipping_cost(address)
    return boxes * cost_per_box


# ---------------------------------------------------------------------------
# Handler
# ---------------------------------------------------------------------------
def lambda_handler(event, context):
    try:
        data = _json_body(event)

        if not data or "products" not in data or "address" not in data:
            return _json_response(400, {"message": "Missing products or address"})

        pricing = calculate_delivery_price(data["products"], data["address"])

        return _json_response(200, {"pricing": pricing})
    except Exception as exc:
        logger.error("Unhandled exception: %s", exc)
        return _json_response(500, {"message": "An unexpected error occurred"})
