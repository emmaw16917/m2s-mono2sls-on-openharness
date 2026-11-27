"""payment3p-preauth - POST /api/payment-3p/preauth.

Migrated from ecommerce/app/routes/payment_3p.py::preauth +
app/services/payment_service.py::preauth_payment + app/models/payment.py +
app/utils/validators.py::validate_card_number.

These five /api/payment-3p/* routes SIMULATE the external payment provider, so
they stay unauthenticated (blueprint auth='none', spec auth.classification=none,
DECISIONS D-8 / SI-3 of S1). The seven ordered 400 body checks run BEFORE any
table access; a business failure of preauth_payment maps to HTTP 500.
"""
import json
import logging
import os
import re
import uuid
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


def validate_card_number(card_number):
    """app/utils/validators.py::validate_card_number (16 digits)."""
    return re.match(r"^\d{16}$", card_number) is not None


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


def preauth_payment(card_number, amount):
    if not validate_card_number(card_number):
        return False, "Invalid card number format", ""
    if amount < 0:
        return False, "Amount must be non-negative", ""

    payment_token = str(uuid.uuid4())
    token = PaymentToken(
        payment_token=payment_token,
        amount=amount,
        status="AUTHORIZED",
        card_number_last4=card_number[-4:],
    )
    try:
        token.save()
        return True, "Payment pre-authorized", payment_token
    except Exception as exc:
        return False, "Failed to create payment token: %s" % str(exc), ""


def lambda_handler(event, context):
    try:
        data = _json_body(event)

        if not data:
            return _json_response(400, {"message": "Missing body in event"})
        if "cardNumber" not in data:
            return _json_response(400, {"message": "Missing 'cardNumber' in request body"})
        if not isinstance(data["cardNumber"], str):
            return _json_response(400, {"message": "'cardNumber' is not a string"})
        if len(data["cardNumber"]) != 16:
            return _json_response(400, {"message": "'cardNumber' is not 16 characters long"})
        if "amount" not in data:
            return _json_response(400, {"message": "Missing 'amount' in request body"})
        if not isinstance(data["amount"], int):
            return _json_response(400, {"message": "'amount' is not a number"})
        if data["amount"] < 0:
            return _json_response(400, {"message": "'amount' should be a positive number"})

        success, message, payment_token = preauth_payment(data["cardNumber"], data["amount"])

        if success:
            return _json_response(200, {"paymentToken": payment_token})
        return _json_response(500, {"message": message})
    except Exception as exc:
        logger.error("Unhandled exception: %s", exc)
        return _json_response(500, {"message": "An unexpected error occurred"})
