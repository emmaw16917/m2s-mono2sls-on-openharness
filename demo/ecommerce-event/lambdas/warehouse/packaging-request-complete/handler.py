"""packaging-request-complete - POST /api/warehouse/packaging-requests/{order_id}/complete.

Migrated from ecommerce/app/routes/warehouse.py::complete_packaging (@warehouse_required)
+ app/services/warehouse_service.py::complete_packaging / _trigger_delivery +
app/models/{warehouse,order,delivery}.py.

The delivery record creation is now event-driven: PackagingCompleted is
published to EventBridge and the delivery-create SQS consumer writes the NEW
Delivery row from the order's address snapshot.  This is the C1 variant, so a
delivery-write failure is retried/DLQ'd rather than returned as a 400 from
this API request.  The warehouse rows stay COMPLETED either way.
S5/R1: the per-product 'REMOVE newDate' updates inside update_status are issued
concurrently on a 10-thread pool (one Table per thread); the call set, the
per-row swallowed failures and the responses are unchanged.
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


def _delivery_table():
    return _table("DELIVERY_TABLE")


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
    """Read-only here; only the address snapshot is used by _trigger_delivery."""

    def __init__(self, order_id=None, address=None):
        self.order_id = order_id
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

    @staticmethod
    def get_by_id(order_id):
        response = _orders_table().get_item(Key={"orderId": order_id})
        if "Item" not in response:
            return None
        item = response["Item"]
        return Order(order_id=item.get("orderId"), address=item.get("address", {}))


class Delivery:
    def __init__(self, order_id=None, status="NEW", address=None, created_date=None, modified_date=None):
        self.order_id = order_id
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
        table = _delivery_table()
        self.modified_date = datetime.utcnow().isoformat()
        item = {
            "orderId": self.order_id,
            "status": self.status,
            "address": self.get_address(),
            "createdDate": self.created_date,
            "modifiedDate": self.modified_date,
        }
        if self.status == "NEW":
            item["isNew"] = "true"
        table.put_item(Item=item)
        return self


def _trigger_delivery(order_id):
    order = Order.get_by_id(order_id)
    if not order:
        return
    delivery = Delivery(order_id=order_id, status="NEW", address=order.get_address())
    delivery.save()


def complete_packaging(order_id):
    request = PackagingRequest.get_by_order_id(order_id)
    if not request:
        return False, "Packaging request for order %s not found" % order_id
    if request.status != "IN_PROGRESS":
        return False, "Packaging request is in status '%s', cannot complete" % request.status
    try:
        request.update_status("COMPLETED")
        _publish_event("PackagingCompleted", {"orderId": order_id})
        return True, "Packaging completed"
    except Exception as exc:
        return False, "Failed to complete packaging: %s" % str(exc)


def lambda_handler(event, context):
    try:
        role = _role(_claims(event))
        if role not in ALLOWED_ROLES:
            return _json_response(403, {"message": "Warehouse access required"})

        order_id = _path_param(event, "order_id")
        success, message = complete_packaging(order_id)

        if success:
            return _json_response(200, {"success": True, "message": message})
        return _json_response(400, {"success": False, "message": message})
    except Exception as exc:
        logger.error("Unhandled exception: %s", exc)
        return _json_response(500, {"message": "An unexpected error occurred"})
