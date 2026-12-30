"""
DynamoDB data storage layer
Provides database operations using AWS DynamoDB
"""
import uuid
import os
from datetime import datetime
from typing import Dict, List, Optional
from decimal import Decimal
import boto3
from boto3.dynamodb.conditions import Key, Attr


class DataStorage:
    """DynamoDB data storage for flights, bookings, loyalty points, and users"""
    
    def __init__(self):
        aws_region = os.environ.get('AWS_REGION', 'us-east-1')
        self.dynamodb = boto3.resource('dynamodb', region_name=aws_region)
        
        stage = os.environ.get('STAGE', 'dev')
        self.flight_table_name = os.environ.get('FLIGHT_TABLE_NAME', f'Airline-Flight-{stage}')
        self.booking_table_name = os.environ.get('BOOKING_TABLE_NAME', f'Airline-Booking-{stage}')
        self.loyalty_table_name = os.environ.get('LOYALTY_TABLE_NAME', f'Airline-Loyalty-{stage}')
        self.users_table_name = os.environ.get('USERS_TABLE_NAME', f'Airline-Users-{stage}')
        
        self.flight_table = self.dynamodb.Table(self.flight_table_name)
        self.booking_table = self.dynamodb.Table(self.booking_table_name)
        self.loyalty_table = self.dynamodb.Table(self.loyalty_table_name)
        self.users_table = self.dynamodb.Table(self.users_table_name)
        
        self._init_sample_data()
    
    def _python_obj_to_dynamodb(self, obj):
        """Convert Python objects to DynamoDB compatible format (float to Decimal)"""
        if isinstance(obj, float):
            return Decimal(str(obj))
        elif isinstance(obj, dict):
            return {k: self._python_obj_to_dynamodb(v) for k, v in obj.items()}
        elif isinstance(obj, list):
            return [self._python_obj_to_dynamodb(item) for item in obj]
        return obj
    
    def _scan_all(self, table, **kwargs) -> List[dict]:
        """Run a paginated DynamoDB scan across all pages (avoids 1 MB truncation)."""
        items: List[dict] = []
        scan_kwargs = dict(kwargs)
        while True:
            response = table.scan(**scan_kwargs)
            items.extend(response.get('Items', []))
            last_key = response.get('LastEvaluatedKey')
            if not last_key:
                break
            scan_kwargs['ExclusiveStartKey'] = last_key
        return items

    def _dynamodb_to_python_obj(self, obj):
        """Convert DynamoDB objects to Python format (Decimal to int/float)"""
        if isinstance(obj, Decimal):
            # Convert to int if it's a whole number, otherwise float
            if obj % 1 == 0:
                return int(obj)
            return float(obj)
        elif isinstance(obj, dict):
            return {k: self._dynamodb_to_python_obj(v) for k, v in obj.items()}
        elif isinstance(obj, list):
            return [self._dynamodb_to_python_obj(item) for item in obj]
        return obj
    
    def _init_sample_data(self):
        """Initialize with sample flight data if table is empty"""
        try:
            # Check if flights already exist
            response = self.flight_table.scan(Limit=1)
            if response.get('Items'):
                # Data already exists, skip initialization
                return
            
            sample_flights = [
                {
                    'id': 'FL001',
                    'departureDate': '2025-11-10',
                    'departureAirportCode': 'LAX',
                    'departureAirportName': 'Los Angeles International',
                    'departureCity': 'Los Angeles',
                    'departureLocale': 'America/Los_Angeles',
                    'arrivalDate': '2025-11-10',
                    'arrivalAirportCode': 'SFO',
                    'arrivalAirportName': 'San Francisco International',
                    'arrivalCity': 'San Francisco',
                    'arrivalLocale': 'America/Los_Angeles',
                    'ticketPrice': 150,
                    'ticketCurrency': 'USD',
                    'flightNumber': 1001,
                    'seatCapacity': 100,
                    'maximumSeating': 100
                },
                {
                    'id': 'FL002',
                    'departureDate': '2025-11-12',
                    'departureAirportCode': 'JFK',
                    'departureAirportName': 'John F Kennedy International',
                    'departureCity': 'New York',
                    'departureLocale': 'America/New_York',
                    'arrivalDate': '2025-11-12',
                    'arrivalAirportCode': 'LAX',
                    'arrivalAirportName': 'Los Angeles International',
                    'arrivalCity': 'Los Angeles',
                    'arrivalLocale': 'America/Los_Angeles',
                    'ticketPrice': 300,
                    'ticketCurrency': 'USD',
                    'flightNumber': 2002,
                    'seatCapacity': 150,
                    'maximumSeating': 150
                }
            ]
            
            # Insert sample flights
            for flight in sample_flights:
                flight_item = self._python_obj_to_dynamodb(flight)
                self.flight_table.put_item(Item=flight_item)
                
        except Exception as e:
            print(f"Warning: Could not initialize sample data: {str(e)}")
    
    # Flight operations
    def get_flight(self, flight_id: str) -> Optional[dict]:
        """Get flight by ID"""
        try:
            response = self.flight_table.get_item(Key={'id': flight_id})
            if 'Item' in response:
                return self._dynamodb_to_python_obj(response['Item'])
            return None
        except Exception as e:
            print(f"Error getting flight {flight_id}: {str(e)}")
            return None
    
    def get_flights_by_schedule(self, departure_code: str, arrival_code: str, 
                                departure_date: str) -> List[dict]:
        """Get flights matching schedule criteria"""
        try:
            # Use paginated scan with filter expression (for small datasets)
            # For production, consider using GSI (Global Secondary Index)
            items = self._scan_all(
                self.flight_table,
                FilterExpression=Attr('departureAirportCode').eq(departure_code) &
                                Attr('arrivalAirportCode').eq(arrival_code) &
                                Attr('departureDate').eq(departure_date)
            )
            return [self._dynamodb_to_python_obj(item) for item in items]
        except Exception as e:
            print(f"Error searching flights: {str(e)}")
            return []
    
    def reserve_flight_seat(self, flight_id: str) -> bool:
        """Decrease available seat capacity"""
        try:
            # Use atomic counter decrement with condition
            response = self.flight_table.update_item(
                Key={'id': flight_id},
                UpdateExpression='SET seatCapacity = seatCapacity - :dec',
                ConditionExpression='seatCapacity > :zero AND attribute_exists(id)',
                ExpressionAttributeValues={
                    ':dec': 1,
                    ':zero': 0
                },
                ReturnValues='UPDATED_NEW'
            )
            return True
        except self.dynamodb.meta.client.exceptions.ConditionalCheckFailedException:
            raise ValueError(f"Flight {flight_id} is fully booked or does not exist")
        except Exception as e:
            raise ValueError(f"Failed to reserve seat: {str(e)}")
    
    def release_flight_seat(self, flight_id: str) -> bool:
        """Increase available seat capacity"""
        try:
            # First get the flight to check maximum capacity
            flight = self.get_flight(flight_id)
            if not flight:
                raise ValueError(f"Flight {flight_id} does not exist")
            
            # Use atomic counter increment with condition
            response = self.flight_table.update_item(
                Key={'id': flight_id},
                UpdateExpression='SET seatCapacity = seatCapacity + :inc',
                ConditionExpression='seatCapacity < :max',
                ExpressionAttributeValues={
                    ':inc': 1,
                    ':max': flight['maximumSeating']
                },
                ReturnValues='UPDATED_NEW'
            )
            return True
        except self.dynamodb.meta.client.exceptions.ConditionalCheckFailedException:
            raise ValueError(f"Cannot release seat, already at maximum capacity")
        except Exception as e:
            raise ValueError(f"Failed to release seat: {str(e)}")
    
    # Booking operations
    def create_booking(self, booking_data: dict) -> dict:
        """Create a new booking"""
        booking_id = str(uuid.uuid4())
        booking = {
            'id': booking_id,
            'bookingOutboundFlightId': booking_data['outboundFlightId'],
            'checkedIn': False,
            'customer': booking_data['customerId'],
            'paymentToken': booking_data['chargeId'],
            'status': 'UNCONFIRMED',
            'createdAt': datetime.now().isoformat(),
            'bookingReference': None
        }
        
        try:
            booking_item = self._python_obj_to_dynamodb(booking)
            self.booking_table.put_item(Item=booking_item)
            return self._dynamodb_to_python_obj(booking)
        except Exception as e:
            raise ValueError(f"Failed to create booking: {str(e)}")
    
    def get_booking(self, booking_id: str) -> Optional[dict]:
        """Get booking by ID"""
        try:
            response = self.booking_table.get_item(Key={'id': booking_id})
            if 'Item' in response:
                return self._dynamodb_to_python_obj(response['Item'])
            return None
        except Exception as e:
            print(f"Error getting booking {booking_id}: {str(e)}")
            return None
    
    def update_booking_status(self, booking_id: str, status: str, 
                             booking_reference: Optional[str] = None) -> dict:
        """Update booking status"""
        try:
            update_expr = 'SET #status = :status'
            expr_attr_names = {'#status': 'status'}
            expr_attr_values = {':status': status}
            
            if booking_reference:
                update_expr += ', bookingReference = :ref'
                expr_attr_values[':ref'] = booking_reference
            
            response = self.booking_table.update_item(
                Key={'id': booking_id},
                UpdateExpression=update_expr,
                ExpressionAttributeNames=expr_attr_names,
                ExpressionAttributeValues=expr_attr_values,
                ConditionExpression='attribute_exists(id)',
                ReturnValues='ALL_NEW'
            )
            
            return self._dynamodb_to_python_obj(response['Attributes'])
        except self.dynamodb.meta.client.exceptions.ConditionalCheckFailedException:
            raise ValueError(f"Booking {booking_id} not found")
        except Exception as e:
            raise ValueError(f"Failed to update booking: {str(e)}")
    
    def get_bookings_by_customer(self, customer_id: str, status: Optional[str] = None) -> List[dict]:
        """Get bookings for a customer, optionally filtered by status"""
        try:
            # Use scan with filter (for small datasets)
            # For production, consider using GSI on customer field
            filter_expr = Attr('customer').eq(customer_id)
            if status:
                filter_expr = filter_expr & Attr('status').eq(status)
            
            items = self._scan_all(self.booking_table, FilterExpression=filter_expr)
            return [self._dynamodb_to_python_obj(item) for item in items]
        except Exception as e:
            print(f"Error getting bookings for customer {customer_id}: {str(e)}")
            return []
    
    # Loyalty operations
    def add_loyalty_points(self, customer_id: str, points: int) -> dict:
        """Add loyalty points for a customer"""
        loyalty_id = str(uuid.uuid4())
        loyalty_entry = {
            'id': loyalty_id,
            'customerId': customer_id,
            'points': points,
            'flag': 'active',
            'date': datetime.now().isoformat()
        }
        
        try:
            loyalty_item = self._python_obj_to_dynamodb(loyalty_entry)
            self.loyalty_table.put_item(Item=loyalty_item)
            return self._dynamodb_to_python_obj(loyalty_entry)
        except Exception as e:
            raise ValueError(f"Failed to add loyalty points: {str(e)}")
    
    def get_loyalty_points(self, customer_id: str) -> int:
        """Get total active loyalty points for a customer"""
        try:
            items = self._scan_all(
                self.loyalty_table,
                FilterExpression=Attr('customerId').eq(customer_id) &
                                Attr('flag').eq('active')
            )
            total = 0
            for item in items:
                points = item.get('points', 0)
                total += int(points)
            
            return total
        except Exception as e:
            print(f"Error getting loyalty points for {customer_id}: {str(e)}")
            return 0
    
    # User operations
    def get_user(self, sub: str) -> Optional[dict]:
        """Get user by sub (primary key)"""
        try:
            response = self.users_table.get_item(Key={'sub': sub})
            if 'Item' in response:
                return response['Item']
            return None
        except Exception as e:
            print(f"Error getting user {sub}: {str(e)}")
            return None
    
    def get_user_by_email(self, email: str) -> Optional[dict]:
        """Get user by email (scan-based lookup)"""
        try:
            items = self._scan_all(
                self.users_table,
                FilterExpression=Attr('email').eq(email)
            )
            return items[0] if items else None
        except Exception as e:
            print(f"Error getting user by email {email}: {str(e)}")
            return None
    
    def create_user(self, user: dict) -> dict:
        """Create a new user record"""
        try:
            self.users_table.put_item(
                Item=user,
                ConditionExpression='attribute_not_exists(#sub)',
                ExpressionAttributeNames={'#sub': 'sub'}
            )
            return user
        except self.dynamodb.meta.client.exceptions.ConditionalCheckFailedException:
            raise ValueError(f"User with ID {user['sub']} already exists")
        except Exception as e:
            raise ValueError(f"Failed to create user: {str(e)}")
    
    def update_user_groups(self, sub: str, groups: list):
        """Update user's group membership"""
        try:
            self.users_table.update_item(
                Key={'sub': sub},
                UpdateExpression='SET groups = :groups',
                ExpressionAttributeValues={':groups': groups}
            )
        except Exception as e:
            print(f"Error updating user groups for {sub}: {str(e)}")
    
    def get_all_users(self) -> List[dict]:
        """Get all users"""
        try:
            return self._scan_all(self.users_table)
        except Exception as e:
            print(f"Error getting all users: {str(e)}")
            return []


# Global storage instance
storage = DataStorage()
