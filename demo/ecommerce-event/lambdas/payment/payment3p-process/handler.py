"""payment3p-process - POST /api/payment-3p/processPayment.

Migrated from ecommerce/app/routes/payment_3p.py::process_payment +
app/services/payment_service.py::process_payment + app/models/payment.py.

Unauthenticated provider-simulation route (auth='none'). Capture is only allowed
from 'AUTHORIZED'; the authorized amount is kept unchanged (capture is for the
full authorized amount). BUSINESS FAILURES MAP TO HTTP 500 with
{'ok': false, 'message': ...}. Read-modify-write is deliberately NOT atomic
(no ConditionExpression), exactly as in the monolith; the GetItem is outside the
try so a read failure surfaces as the 500 JSON of D-12.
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


def _payment_3p_table():
    return _dynamodb().Table(os.environ["PAYMENT_3P_TABLE"])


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


def lambda_handler(event, context):
    try:
        data = _json_body(event)

        if not data:
            return _json_response(400, {"message": "Missing body in event"})
        if "paymentToken" not in data:
            return _json_response(400, {"message": "Missing 'paymentToken' in request body"})
        if not isinstance(data["paymentToken"], str):
            return _json_response(400, {"message": "'paymentToken' is not a string"})

        success, message = process_payment(data["paymentToken"])

        if success:
            return _json_response(200, {"ok": True})
        return _json_response(500, {"ok": False, "message": message})
    except Exception as exc:
        logger.error("Unhandled exception: %s", exc)
        return _json_response(500, {"message": "An unexpected error occurred"})
