"""
Warehouse Model
Manages packaging requests and inventory
"""
from datetime import datetime
from app.db import get_warehouse_table


class PackagingRequest:
    """Packaging Request Model"""
    
    def __init__(self, order_id=None, status='NEW', products=None,
                 created_date=None, modified_date=None):
        """Initialize packaging request object"""
        self.order_id = order_id
        self.status = status
        self.products = products or []
        self.created_date = created_date or datetime.utcnow().isoformat()
        self.modified_date = modified_date or datetime.utcnow().isoformat()
    
    def to_dict(self):
        """Convert to dictionary format"""
        return {
            'orderId': self.order_id,
            'status': self.status,
            'products': self.products,
            'createdDate': self.created_date,
            'modifiedDate': self.modified_date
        }
    
    def save(self):
        """Save packaging request to DynamoDB"""
        table = get_warehouse_table()
        self.modified_date = datetime.utcnow().isoformat()
        
        products = {p['productId']:int(p.get('quantity',1)) for p in self.products}
        item = self.to_dict()
        item['products'] = [dict(productId=k,quantity=products[k]) for k in sorted(products)]
        if self.status=='NEW':
            item['isNew']='true'
        table.put_item(Item=item)
        return self

    @staticmethod
    def get_by_order_id(order_id):
        item = get_warehouse_table().get_item(Key={'orderId':order_id}).get('Item')
        if item:
            for product in item['products']:
                product['quantity']=int(product['quantity'])
            return PackagingRequest(order_id,item['status'],item['products'],item['createdDate'],item['modifiedDate'])

    @staticmethod
    def get_new_requests(limit=100):
        items=get_warehouse_table().query(IndexName='pending',KeyConditionExpression='isNew = :n',ExpressionAttributeValues={':n':'true'},Limit=limit)['Items']
        return [PackagingRequest(item['orderId']) for item in items]

    def update_status(self, new_status):
        self.status=new_status
        self.save()

    def __repr__(self):
        return f'<PackagingRequest {self.order_id}>'


# Alias for backward compatibility
class PackagingProduct:
    """Product in packaging request (for compatibility)"""
    
    def __init__(self, product_id, quantity=1):
        self.product_id = product_id
        self.quantity = quantity
    
    def to_dict(self):
        return {
            'productId': self.product_id,
            'quantity': self.quantity
        }
    
    def __repr__(self):
        return f'<PackagingProduct {self.product_id}>'
