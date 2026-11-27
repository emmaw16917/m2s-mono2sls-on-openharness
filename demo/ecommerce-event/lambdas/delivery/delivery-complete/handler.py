"""delivery-complete - POST /api/delivery/deliveries/{order_id}/complete.

Migrated from ecommerce/app/routes/delivery.py::complete_delivery (@delivery_required)
+ app/services/delivery_service.py::complete_delivery / _trigger_payment_processing
+ app/services/payment_service.py::process_payment + app/models/{delivery,order,payment}.py.

The post-delivery settlement is now event-driven: delivery update_item ->
COMPLETED (+ REMOVE isNew), then DeliveryCompleted is published to EventBridge.
The order-completion and payment-capture steps run in the Step Functions
settlement workflow, so this endpoint returns before they finish.  This is the
C1 variant; a settlement failure becomes a Step Functions failure / DLQ rather
than a 400 from this API request.  Body never read.
"""
import json
import logging
import os
from datetime import datetime
from decimal import Decimal

import boto3

logger = logging.getLogger()

ALLOWED_ROLES = ("admin", "delivery")

_dynamodb_resource = None


def _dynamodb():
    global _dynamodb_resource
    if _dynamodb_resource is None:
        _dynamodb_resource = boto3.resource("dynamodb", region_name=os.environ.get("AWS_REGION"))
    return _dynamodb_resource


def _table(env_var):
    return _dynamodb().Table(os.environ[env_var])


def _delivery_table():
    return _table("DELIVERY_TABLE")


def _orders_table():
    return _table("ORDERS_TABLE")


def _payment_3p_table():
    return _table("PAYMENT_3P_TABLE")


_events_client = None


def _events():
    global _events_client
    if _events_client is None:
        _events_client = boto3.client("events", region_name=os.environ.get("AWS_REGION"))
    return _events_client


def _publish_event(detail_type, detail):
    response = _events().put_events(
        Entries=[
            {
                "Source": "ecommerce.orders",
                "DetailType": detail_type,
                "Detail": json.dumps(detail, default=_json_default),
                "EventBusName": os.environ["EVENT_BUS_NAME"],
            }
        ]
    )
    if response.get("FailedEntryCount"):
        raise RuntimeError("EventBridge PutEvents failed: %s" % response.get("Entries"))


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


class Delivery:
    def __init__(self, order_id=None, status="NEW", created_date=None, modified_date=None):
        self.order_id = order_id
        self.status = status
        self.created_date = created_date or datetime.utcnow().isoformat()
        self.modified_date = modified_date or datetime.utcnow().isoformat()

    def update_status(self, new_status):
        table = _delivery_table()
        self.status = new_status
        self.modified_date = datetime.utcnow().isoformat()
        update_expression = "SET #status = :status, modifiedDate = :modified_date"
        if new_status != "NEW":
            update_expression += " REMOVE isNew"
        table.update_item(
            Key={"orderId": self.order_id},
            UpdateExpression=update_expression,
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={":status": new_status, ":modified_date": self.modified_date},
        )

    @staticmethod
    def get_by_order_id(order_id):
        response = _delivery_table().get_item(Key={"orderId": order_id})
        if "Item" not in response:
            return None
        item = response["Item"]
        return Delivery(
            order_id=item.get("orderId"),
            status=item.get("status", "NEW"),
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


def process_payment(payment_token):
    token = PaymentToken.get_by_token(payment_token)
    if not token:
        return False, "Payment token not found"
    if token.status != "AUTHORIZED":
        return False, "Payment token is in status '%s', cannot process" % token.status
    token.status = "PROCESSED"
    try:
        token.save()
        return True, "Payment processed"
    except Exception as exc:
        return False, "Failed to process payment: %s" % str(exc)


def _trigger_payment_processing(order):
    # [V2-02] was: order = Order.get_by_id(order_id) -- a second GetItem on the
    # row complete_delivery has just read and rewritten; it reuses that read.
    if not order or not order.payment_token:
        return
    # Result deliberately discarded (the monolith does not await/inspect it).
    process_payment(order.payment_token)


def complete_delivery(order_id):
    delivery = Delivery.get_by_order_id(order_id)
    if not delivery:
        return False, "Delivery for order %s not found" % order_id
    if delivery.status != "IN_PROGRESS":
        return False, "Delivery is in status '%s', cannot complete" % delivery.status

    try:
        delivery.update_status("COMPLETED")
        _publish_event("DeliveryCompleted", {"orderId": order_id})
        return True, "Delivery completed; settlement started"
    except Exception as exc:
        return False, "Failed to complete delivery: %s" % str(exc)


def lambda_handler(event, context):
    try:
        role = _role(_claims(event))
        if role not in ALLOWED_ROLES:
            return _json_response(403, {"message": "Delivery access required"})

        order_id = _path_param(event, "order_id")
        success, message = complete_delivery(order_id)

        if success:
            return _json_response(200, {"success": True, "message": message})
        return _json_response(400, {"success": False, "message": message})
    except Exception as exc:
        logger.error("Unhandled exception: %s", exc)
        return _json_response(500, {"message": "An unexpected error occurred"})
