"""packaging-request-fail - POST /api/warehouse/packaging-requests/{order_id}/fail.

Migrated from ecommerce/app/routes/warehouse.py::fail_packaging (@warehouse_required)
+ app/services/warehouse_service.py::fail_packaging / _trigger_payment_cancellation
+ app/services/payment_service.py::cancel_payment + app/models/{warehouse,order,payment}.py.

NO status precondition: an existing request can always be failed, so repeating the
call on a COMPLETED request succeeds again and re-refunds. Inline serial writes in
ONE try (blueprint D-7, no rollback):
  1. warehouse '__metadata' update_item -> FAILED (+ REMOVE newDate, plus one
     update_item REMOVE newDate per product row with per-row swallowed failures)
  2. orders put_item (whole item) -> PACKAGING_FAILED, only when the row exists
  3. the refund reads the order AGAIN for paymentToken and put_items the token to
     CANCELLED (a PROCESSED token is still overwritten, SI-5); its result is
     discarded, so a missing token still yields 200 success=true
'reason' is optional, defaults to 'Packaging failed' and is unused anywhere on the
chain - never persisted, never affects the message. Body may be absent.
S5/R1: the per-product 'REMOVE newDate' updates inside update_status are issued
concurrently on a 10-thread pool (one Table per thread); the call set, the
per-row swallowed failures and the responses are unchanged. The order/refund
steps after them stay sequential (each one feeds the next).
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


def _table(env_var):
    return _dynamodb().Table(os.environ[env_var])


def _warehouse_table():
    return _table("WAREHOUSE_TABLE")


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


def _orders_table():
    return _table("ORDERS_TABLE")


def _payment_3p_table():
    return _table("PAYMENT_3P_TABLE")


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

    def update_status(self, new_status):
        self.status = new_status
        self.save()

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


def cancel_payment(payment_token):
    token = PaymentToken.get_by_token(payment_token)
    if not token:
        return False, "Payment token not found"
    if token.status == "CANCELLED":
        return True, "Payment already cancelled"
    token.status = "CANCELLED"
    try:
        token.save()
        return True, "Payment cancelled"
    except Exception as exc:
        return False, "Failed to cancel payment: %s" % str(exc)


def _trigger_payment_cancellation(order_id, reason):
    order = Order.get_by_id(order_id)
    if not order or not order.payment_token:
        return
    # 'reason' is part of the monolith signature but unused on this chain; the
    # refund result is discarded as well.
    cancel_payment(order.payment_token)


def fail_packaging(order_id, reason="Packaging failed"):
    request = PackagingRequest.get_by_order_id(order_id)
    if not request:
        return False, "Packaging request for order %s not found" % order_id

    try:
        request.update_status("FAILED")
        order = Order.get_by_id(order_id)
        if order:
            order.update_status("PACKAGING_FAILED")
        _trigger_payment_cancellation(order_id, reason)
        return True, "Packaging marked as failed and refund initiated"
    except Exception as exc:
        return False, "Failed to mark packaging as failed: %s" % str(exc)


def lambda_handler(event, context):
    try:
        role = _role(_claims(event))
        if role not in ALLOWED_ROLES:
            return _json_response(403, {"message": "Warehouse access required"})

        order_id = _path_param(event, "order_id")
        data = _json_body(event) or {}
        reason = data.get("reason", "Packaging failed")

        success, message = fail_packaging(order_id, reason)

        if success:
            return _json_response(200, {"success": True, "message": message})
        return _json_response(400, {"success": False, "message": message})
    except Exception as exc:
        logger.error("Unhandled exception: %s", exc)
        return _json_response(500, {"message": "An unexpected error occurred"})
