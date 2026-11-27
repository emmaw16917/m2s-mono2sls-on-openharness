"""payment3p-check - POST /api/payment-3p/check.

Migrated from ecommerce/app/routes/payment_3p.py::check +
app/services/payment_service.py::check_payment + app/models/payment.py.

Unauthenticated provider-simulation route (auth='none'). The ordered 400 body
validations run first, then EXACTLY ONE GetItem. Unlike the sibling endpoints a
business failure is still HTTP 200 with {'ok': false, 'message': ...} - never 4xx.
"""
import json
import logging
import os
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
    """Read-only projection of app/models/payment.py (this endpoint never writes)."""

    def __init__(self, payment_token=None, amount=None, status="AUTHORIZED"):
        self.payment_token = payment_token
        self.amount = amount
        self.status = status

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
        )


def check_payment(payment_token, amount):
    token = PaymentToken.get_by_token(payment_token)
    if not token:
        return False, "Payment token not found"
    if token.status != "AUTHORIZED":
        return False, "Payment token is in status '%s'" % token.status
    token_amount = int(token.amount) if isinstance(token.amount, (Decimal, str)) else token.amount
    amount = int(amount) if isinstance(amount, (Decimal, str)) else amount
    if token_amount < amount:
        return False, "Insufficient authorized amount: %s < %s" % (token_amount, amount)
    return True, "Payment token is valid"


def lambda_handler(event, context):
    try:
        data = _json_body(event)

        if not data:
            return _json_response(400, {"message": "Missing body in event"})
        if "paymentToken" not in data:
            return _json_response(400, {"message": "Missing 'paymentToken' in request body"})
        if not isinstance(data["paymentToken"], str):
            return _json_response(400, {"message": "'paymentToken' is not a string"})
        if "amount" not in data:
            return _json_response(400, {"message": "Missing 'amount' in request body"})
        if not isinstance(data["amount"], int):
            return _json_response(400, {"message": "'amount' is not a number"})
        if data["amount"] < 0:
            return _json_response(400, {"message": "'amount' should be a positive number"})

        valid, message = check_payment(data["paymentToken"], data["amount"])

        if valid:
            return _json_response(200, {"ok": True})
        return _json_response(200, {"ok": False, "message": message})
    except Exception as exc:
        logger.error("Unhandled exception: %s", exc)
        return _json_response(500, {"message": "An unexpected error occurred"})
