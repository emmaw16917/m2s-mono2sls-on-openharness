"""order-update - PUT /api/orders/{order_id}.

Migrated from ecommerce/app/routes/orders.py::update_order +
app/services/order_service.py::update_order (+ validate_products /
validate_delivery_price / cleanup_products / _handle_order_products_changed /
_handle_order_total_changed) + app/services/payment_service.py::
update_payment_amount + app/models/{order,product,warehouse,payment}.py.

Both cross-domain side effects stay SYNCHRONOUS INLINE inside the single try
block (blueprint D-7): the warehouse rewrite and the payment-amount decrease.
The decrease swallows its own failure (logging.warning only) so the response is
still 200, while any raised exception becomes 400 'Failed to update order: <err>'
with the already-committed order put_item NOT rolled back.

The monolith reads the order twice on this route (handler ownership check +
service re-read); that duplicate GetItem is kept on purpose.
"""
import json
import logging
import math
import os
from datetime import datetime
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Key

logger = logging.getLogger()

# ---------------------------------------------------------------------------
# DynamoDB access (replaces ecommerce/app/db.py)
# ---------------------------------------------------------------------------
_dynamodb_resource = None


def _dynamodb():
    global _dynamodb_resource
    if _dynamodb_resource is None:
        _dynamodb_resource = boto3.resource("dynamodb", region_name=os.environ.get("AWS_REGION"))
    return _dynamodb_resource


def _table(env_var):
    return _dynamodb().Table(os.environ[env_var])


def _orders_table():
    return _table("ORDERS_TABLE")


def _products_table():
    return _table("PRODUCTS_TABLE")


def _warehouse_table():
    return _table("WAREHOUSE_TABLE")


def _payment_3p_table():
    return _table("PAYMENT_3P_TABLE")


# ---------------------------------------------------------------------------
# Event helpers / response helper
# ---------------------------------------------------------------------------
def _json_body(event):
    body = event.get("body")
    if body is None or isinstance(body, (dict, list)):
        return body
    return json.loads(body)


def _claims(event):
    return ((event.get("requestContext") or {}).get("authorizer") or {}).get("claims") or {}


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


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------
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

    @staticmethod
    def get_by_id(product_id):
        response = _products_table().get_item(Key={"productId": product_id})
        if "Item" not in response:
            return None
        item = response["Item"]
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


class Order:
    def __init__(self, order_id=None, user_id=None, status="NEW", address=None, products=None,
                 delivery_price=0, total=0, payment_token=None, created_date=None, modified_date=None):
        self.order_id = order_id
        self.user_id = user_id
        self.status = status
        if address:
            self.address_name = address.get("name")
            self.address_company_name = address.get("companyName")
            self.address_street = address.get("streetAddress")
            self.address_post_code = address.get("postCode")
            self.address_city = address.get("city")
            self.address_state = address.get("state")
            self.address_country = address.get("country")
            self.address_phone = address.get("phoneNumber")
        else:
            self.address_name = None
            self.address_company_name = None
            self.address_street = None
            self.address_post_code = None
            self.address_city = None
            self.address_state = None
            self.address_country = None
            self.address_phone = None
        self.products = products or []
        self.delivery_price = delivery_price
        self.total = total
        self.payment_token = payment_token
        self.created_date = created_date or datetime.utcnow().isoformat()
        self.modified_date = modified_date or datetime.utcnow().isoformat()

    def get_address(self):
        return {
            "name": self.address_name,
            "companyName": self.address_company_name,
            "streetAddress": self.address_street,
            "postCode": self.address_post_code,
            "city": self.address_city,
            "state": self.address_state,
            "country": self.address_country,
            "phoneNumber": self.address_phone,
        }

    def get_products(self):
        return self.products

    def set_products(self, products_list):
        self.products = products_list

    def to_dict(self):
        return {
            "orderId": self.order_id,
            "userId": self.user_id,
            "status": self.status,
            "address": self.get_address(),
            "products": self.get_products(),
            "deliveryPrice": self.delivery_price,
            "total": self.total,
            "paymentToken": self.payment_token,
            "createdDate": self.created_date,
            "modifiedDate": self.modified_date,
        }

    def save(self):
        table = _orders_table()
        self.modified_date = datetime.utcnow().isoformat()
        item = {
            "orderId": self.order_id,
            "userId": self.user_id,
            "status": self.status,
            "address": self.get_address(),
            "products": self.products,
            "deliveryPrice": self.delivery_price,
            "total": self.total,
            "createdDate": self.created_date,
            "modifiedDate": self.modified_date,
        }
        if self.payment_token:
            item["paymentToken"] = self.payment_token
        table.put_item(Item=item)
        return self

    @staticmethod
    def get_by_id(order_id):
        response = _orders_table().get_item(Key={"orderId": order_id})
        if "Item" not in response:
            return None
        item = response["Item"]
        return Order(
            order_id=item.get("orderId"),
            user_id=item.get("userId"),
            status=item.get("status", "NEW"),
            address=item.get("address", {}),
            products=item.get("products", []),
            delivery_price=item.get("deliveryPrice", 0),
            total=item.get("total", 0),
            payment_token=item.get("paymentToken"),
            created_date=item.get("createdDate"),
            modified_date=item.get("modifiedDate"),
        )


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


class PaymentToken:
    def __init__(self, payment_token=None, amount=None, status="AUTHORIZED", card_number_last4=None,
                 created_date=None, modified_date=None):
        self.payment_token = payment_token
        self.amount = amount
        self.status = status
        self.card_number_last4 = card_number_last4
        self.created_date = created_date or datetime.utcnow().isoformat()
        self.modified_date = modified_date or datetime.utcnow().isoformat()

    def save(self):
        table = _payment_3p_table()
        self.modified_date = datetime.utcnow().isoformat()
        item = {
            "paymentToken": self.payment_token,
            "amount": self.amount,
            "status": self.status,
            "createdDate": self.created_date,
            "modifiedDate": self.modified_date,
        }
        if self.card_number_last4:
            item["cardNumberLast4"] = self.card_number_last4
        table.put_item(Item=item)
        return self

    @staticmethod
    def get_by_token(payment_token):
        response = _payment_3p_table().get_item(Key={"paymentToken": payment_token})
        if "Item" not in response:
            return None
        item = response["Item"]
        return PaymentToken(
            payment_token=item.get("paymentToken"),
            amount=item.get("amount"),
            status=item.get("status", "AUTHORIZED"),
            card_number_last4=item.get("cardNumberLast4"),
            created_date=item.get("createdDate"),
            modified_date=item.get("modifiedDate"),
        )


# ---------------------------------------------------------------------------
# app/services/delivery_pricing.py
# ---------------------------------------------------------------------------
BOX_VOLUME = 500 * 500 * 500
BOX_WEIGHT = 12000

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
# app/services/payment_service.py (update_payment_amount only)
# ---------------------------------------------------------------------------
def update_payment_amount(payment_token, new_amount):
    token = PaymentToken.get_by_token(payment_token)
    if not token:
        return False, "Payment token not found"
    if token.status != "AUTHORIZED":
        return False, "Payment token is in status '%s', cannot update" % token.status
    token_amount = int(token.amount) if isinstance(token.amount, (Decimal, str)) else token.amount
    new_amount = int(new_amount) if isinstance(new_amount, (Decimal, str)) else new_amount
    if new_amount > token_amount:
        return False, "New amount %s exceeds authorized amount %s" % (new_amount, token_amount)
    token.amount = new_amount
    try:
        token.save()
        return True, "Payment amount updated"
    except Exception as exc:
        return False, "Failed to update payment amount: %s" % str(exc)


# ---------------------------------------------------------------------------
# app/services/order_service.py
# ---------------------------------------------------------------------------
def _normalize_value(value):
    if isinstance(value, Decimal):
        return int(value)
    if isinstance(value, str) and value.isdigit():
        return int(value)
    if isinstance(value, dict):
        return {k: _normalize_value(v) for k, v in value.items()}
    return value


def _values_equal(val1, val2):
    return _normalize_value(val1) == _normalize_value(val2)


def validate_products(products):
    invalid_products = []
    reasons = []
    for user_product in products:
        product_id = user_product.get("productId")
        if not product_id:
            invalid_products.append(user_product)
            reasons.append("Missing productId")
            continue
        db_product = Product.get_by_id(product_id)
        if db_product is None:
            invalid_products.append(user_product)
            reasons.append("Product '%s' not found" % product_id)
            continue
        required_fields = ["name", "package", "price"]
        for field in required_fields:
            if field not in user_product:
                invalid_products.append(user_product)
                reasons.append("Missing '%s' in product '%s'" % (field, product_id))
                break
            if field == "package":
                db_value = db_product.get_package()
            else:
                db_value = getattr(db_product, field)
            user_value = user_product[field]
            if not _values_equal(user_value, db_value):
                invalid_products.append(user_product)
                reasons.append(
                    "Invalid value for '%s': want '%s', got '%s' in product '%s'"
                    % (field, db_value, user_value, product_id)
                )
                break
    if invalid_products:
        return False, ". ".join(reasons), invalid_products
    return True, "All products are valid", []


def validate_delivery_price(products, address, claimed_price):
    actual_price = calculate_delivery_price(products, address)
    if actual_price != claimed_price:
        return False, "Wrong delivery price: got %s, expected %s" % (claimed_price, actual_price)
    return True, "The delivery price is valid"


def cleanup_products(products):
    cleaned = []
    for product in products:
        price = product["price"]
        if isinstance(price, (str, Decimal)):
            price = int(price)
        quantity = product.get("quantity", 1)
        if isinstance(quantity, (str, Decimal)):
            quantity = int(quantity)
        cleaned.append({
            "productId": product["productId"],
            "name": product["name"],
            "package": product["package"],
            "price": price,
            "quantity": quantity,
        })
    return cleaned


def _handle_order_products_changed(order_id, old_products, new_products):
    packaging_request = PackagingRequest.get_by_order_id(order_id)
    if not packaging_request:
        return
    if packaging_request.status != "NEW":
        return
    new_packaging_products = [
        {"productId": product["productId"], "quantity": int(product.get("quantity", 1))}
        for product in new_products
    ]
    packaging_request.products = new_packaging_products
    packaging_request.save()


def _handle_order_total_changed(order_id, payment_token, old_total, new_total):
    if new_total < old_total:
        success, message = update_payment_amount(payment_token, new_total)
        if not success:
            # The monolith only logs this failure and still answers 200 (SI-6/D-7).
            logger.warning("Failed to update payment amount for order %s: %s", order_id, message)


def get_order(order_id):
    order = Order.get_by_id(order_id)
    return order.to_dict() if order else None


def update_order(order_id, order_data):
    order = Order.get_by_id(order_id)
    if not order:
        return False, "Order not found", {"errors": ["Order not found"]}

    if order.status != "NEW":
        message = "Cannot modify order in status '%s'" % order.status
        return False, message, {"errors": [message]}

    old_total = order.total
    old_products = order.get_products()

    if "products" in order_data:
        products = order_data["products"]
        valid, message, invalid_products = validate_products(products)
        if not valid:
            return False, message, {"errors": [message], "products": invalid_products}
        cleaned_products = cleanup_products(products)
        order.set_products(cleaned_products)

    if "deliveryPrice" in order_data:
        delivery_price = order_data["deliveryPrice"]
        if isinstance(delivery_price, (str, Decimal)):
            delivery_price = int(delivery_price)
        valid, message = validate_delivery_price(order.get_products(), order.get_address(), delivery_price)
        if not valid:
            return False, message, {"errors": [message]}
        order.delivery_price = delivery_price

    new_total = sum([p["price"] * p.get("quantity", 1) for p in order.get_products()]) + order.delivery_price
    order.total = new_total

    try:
        order.save()
        if order.get_products() != old_products:
            _handle_order_products_changed(order_id, old_products, order.get_products())
        if new_total != old_total:
            _handle_order_total_changed(order_id, order.payment_token, old_total, new_total)
        return True, "Order updated", order.to_dict()
    except Exception as exc:
        return False, "Failed to update order: %s" % str(exc), {"errors": [str(exc)]}


# ---------------------------------------------------------------------------
# Handler
# ---------------------------------------------------------------------------
def lambda_handler(event, context):
    try:
        user_id = _claims(event).get("sub")
        order_id = _path_param(event, "order_id")

        order = get_order(order_id)
        if not order:
            return _json_response(404, {"success": False, "message": "Order not found"})

        if order["userId"] != user_id:
            return _json_response(403, {"success": False, "message": "Access denied"})

        data = _json_body(event)
        if not data:
            return _json_response(400, {"success": False, "message": "Missing request body"})

        success, message, result = update_order(order_id, data)

        if success:
            return _json_response(200, {"success": True, "message": message, "order": result})
        return _json_response(400, {"success": False, "message": message, **result})
    except Exception as exc:
        logger.error("Unhandled exception: %s", exc)
        return _json_response(500, {"message": "An unexpected error occurred"})
