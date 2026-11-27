"""payment3p-update-amount - POST /api/payment-3p/updateAmount.

Migrated from ecommerce/app/routes/payment_3p.py::update_amount +
app/services/payment_service.py::update_payment_amount + app/models/payment.py.

Unauthenticated provider-simulation route (auth='none'). Ordered 400 body
validations, then GetItem, the 'AUTHORIZED' guard and the DECREASE-ONLY rule.
Every business failure is HTTP 400 here (process/cancel use 500) - keep the
difference. Read-modify-write stays non-atomic as in the monolith.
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

        success, message = update_payment_amount(data["paymentToken"], data["amount"])

        if success:
            return _json_response(200, {"ok": True})
        return _json_response(400, {"ok": False, "message": message})
    except Exception as exc:
        logger.error("Unhandled exception: %s", exc)
        return _json_response(500, {"message": "An unexpected error occurred"})
