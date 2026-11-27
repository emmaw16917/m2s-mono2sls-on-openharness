"""payment-validate - POST /api/payment/validate.

Migrated from ecommerce/app/routes/payment.py::validate_payment +
app/services/payment_service.py::validate_payment -> check_payment +
app/models/payment.py::PaymentToken.get_by_token.

SI-7 (blueprint metadata.spec_resolutions): although the extracted
data_access list for this endpoint is empty, its own business_rules[1]/[5] and
the source chain perform EXACTLY ONE GetItem on the payment-3p table, so
PAYMENT_3P_TABLE is used and no write happens here.

@jwt_required() is mounted but the handler never reads the identity (any logged-in
user may probe any token - kept as-is); the gateway answers the anonymous 401 (D-6).
Every business outcome is HTTP 200 {'ok': bool}; only a missing body/key is 400.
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


def validate_payment(payment_token, total):
    valid, _ = check_payment(payment_token, total)
    return valid


def lambda_handler(event, context):
    try:
        data = _json_body(event)

        if not data or "paymentToken" not in data or "total" not in data:
            return _json_response(400, {"message": "Missing paymentToken or total"})

        valid = validate_payment(data["paymentToken"], data["total"])

        return _json_response(200, {"ok": valid})
    except Exception as exc:
        logger.error("Unhandled exception: %s", exc)
        return _json_response(500, {"message": "An unexpected error occurred"})
