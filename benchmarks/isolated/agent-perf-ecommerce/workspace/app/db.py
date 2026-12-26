from storage import get_table

def get_users_table():
    return get_table('USERS')

def get_warehouse_table():
    return get_table('WAREHOUSE')

def get_delivery_table():
    return get_table('DELIVERY')

def get_orders_table():
    return get_table('ORDERS')

def get_payment_3p_table():
    return get_table('PAYMENT_3P')
