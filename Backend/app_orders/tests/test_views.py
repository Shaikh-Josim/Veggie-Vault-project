import copy
import json
import logging
import uuid
from typing import cast
from unittest.mock import patch

from django.core.serializers.json import DjangoJSONEncoder
from django.test import TestCase
from django.urls import reverse
from rest_framework.response import Response
from rest_framework import status
from rest_framework.test import APIClient
from razorpay.errors import SignatureVerificationError

from app_users.models import User, Profile
from app_products.models import Product, Cart
from app_locations.models import Location
from app_orders.models import OrderedItem, Orders, Payment
from base.tests.test_data import user1_data, location1_data, profile1_data, product1_data, cart1_data, order1_data, order4_data, ordereditem1_data, get_payment_signature, get_webhook_signature
from base.helpers import pop_update_dict_data

logger = logging.getLogger('app_orders')

#run tests with 
##$env:PYTHONUNBUFFERED=1; python .\manage.py test app_orders.tests.test_views.OrderViewTest --debug-mode
class OrderViewTest(TestCase):

    dummy_razorpay_order = {
        "id": "order_test123456789",
        "entity": "order",
        "amount": 50000,
        "amount_paid": 0,
        "amount_due": 50000,
        "currency": "INR",
        "receipt": "receipt_test_123",
        "status": "created",
        "attempts": 0,
        "notes": {},
        "created_at": 1755840000,
        }

    dummy_payment_fetch_data = {
        "id": "pay_Test123456789",
        "entity": "payment",
        "amount": 50000,          
        "currency": "INR",
        "status": "captured",     # Can be 'created', 'authorized', 'captured', or 'failed'
        "order_id": "order_4",
        "invoice_id": None,
        "international": False,
        "method": "upi",          # Can be 'card', 'netbanking', 'wallet', 'upi'
        "amount_refunded": 0,
        "refund_status": None,
        "captured": True,
        "description": "Purchase Description",
        "card_id": None,
        "bank": None,
        "wallet": None,
        "vpa": "success@razorpay", # UPI ID if method is upi
        "email": "test@example.com",
        "contact": "+919999999999",
        "notes": [],
        "fee": 1180,
        "tax": 180,
        "error_code": None,
        "error_description": None,
        "created_at": 1618924372
    }

    dummy_payment_refund_data = {
        "id": "rfnd_R7GTH3oiaXMUQE", # Refund ID (`rfnd_...`)           
        "entity": "refund",
        "amount": 50000, # Refunded amount (paise)          
        "base_amount": 50000,
        "currency": "INR",
        "payment_id": "pay_Test123456789", # Original payment ID              
        "receipt": None,
        "notes": {}, # Your metadata                    
        "acquirer_data": {  # Bank reference (ARN/RRN/UTR)     
            "arn": None  # Could also be rrn/utr depending on payment method and processing stage
        },
        "created_at": 1755622126, #Unix timestamp                   
        "batch_id": None,
        "status": "pending", # `pending`, `processed`, `failed` 
        "speed_requested": "optimum", # `normal` or `optimum`            
        "speed_processed": "instant" # Actual processing speed          
    }

    webhook_response_data = {
        "entity": "event",
        "account_id": "acc_TEST123456789",
        "event": "order.paid",
        "contains": [
            "payment",
            "order"
        ],
        "payload": {
            "payment": {
            "entity": {
                "id": 'pay_Test123456789',
                "entity": "payment",
                "amount": 50000,
                "currency": "INR",
                "status": "captured",
                "order_id": "order_TEST123456789",
                "method": "upi"
            }
            },
            "order": {
            "entity": {
                "id": 'order_4',
                "entity": "order",
                "amount": 50000,
                "amount_paid": 50000,
                "currency": "INR",
                "status": "paid"
            }
            }
        },
        "created_at": 1750000000
    }
    
    payment_verify_data = {
        "razorpay_order_id": "",
        "razorpay_payment_id": "",
        "razorpay_signature": ""
    }

    def setUp(self) -> None:
        self.client = APIClient()
        self.user = User.objects.create(**user1_data)
        self.create_order_idempotency_key = str(uuid.uuid4())
        self.refresh_token, self.access_token = self.get_tokens()

    def get_tokens(self):
        url = reverse('login')
        response = cast(Response, self.client.post(url, user1_data))
        data = response.data or {}
        return data['refresh'], data['access'] 

    


    # run this func test with
    # $env:PYTHONUNBUFFERED=1; python .\manage.py test app_orders.tests.test_views.OrderViewTest.test_list_ordereditems --debug-mode
    def test_list_ordereditems(self):
        logger.info("\n---------- ORDERED ITEMS LIST VIEW TEST----------")

        print("\n========== LIST OF PRODUCTS ==========")
        url = reverse('list-ordered-items') 
        response1 = cast(Response, self.client.get(url, HTTP_AUTHORIZATION = 'Bearer '+ self.access_token))
        print(f"response: {response1}, data: {json.dumps(response1.data, indent=2, sort_keys=False, cls=DjangoJSONEncoder)}")

        
        self.assertEqual(response1.status_code, status.HTTP_200_OK)
        print('TEST PASSED SUCCESSFULLY!!')

    # run this func test with
    # $env:PYTHONUNBUFFERED=1; python .\manage.py test app_orders.tests.test_views.OrderViewTest.test_create_order --debug-mode
    def test_create_order(self):
        logger.info("\n---------- CREATE ORDER VIEW TEST----------")
        location = Location.objects.create(**location1_data)
        profile = Profile.objects.create(user = self.user, **profile1_data)
        profile.location.add(location)
        product = Product.objects.create(**product1_data) 
        cart = Cart.objects.create(profile = profile, product = product, **cart1_data)

        url = reverse('create-order') 
        with patch("app_orders.services.razorpay_client") as mock_client:
            mock_client.order.create.return_value = self.dummy_razorpay_order
            response1 = cast(Response, self.client.post(url, data= order1_data , content_type='application/json', HTTP_AUTHORIZATION = 'Bearer '+ self.access_token, HTTP_X_IDEMPOTENCY_KEY= self.create_order_idempotency_key))
        
        print(f"response: {response1}, data: {json.dumps(response1.data, indent=2, sort_keys=False, cls=DjangoJSONEncoder)}")

        
        self.assertEqual(response1.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response1.data["message"],"order created successfully")

        # Offline orders should not return Razorpay credentials.
        self.assertNotIn("order_id", response1.data)
        self.assertNotIn("merchant_key", response1.data)
        self.assertNotIn("data", response1.data)

        # The cart should be empty after successful offline checkout.
        self.assertFalse(Cart.objects.filter(profile=profile).exists())
        print('TEST PASSED SUCCESSFULLY!!')





    # run this func test with
    # $env:PYTHONUNBUFFERED=1; python .\manage.py test app_orders.tests.test_views.OrderViewTest.test_payment_verify --debug-mode
    def test_payment_verify(self):
        logger.info("\n---------- PAYMENT VERIFY VIEW TEST----------")
        location = Location.objects.create(**location1_data)
        profile = Profile.objects.create(user = self.user, **profile1_data)
        profile.location.add(location)
        product = Product.objects.create(**product1_data) 
        cart = Cart.objects.create(profile = profile, product = product, **cart1_data)
        order = Orders.objects.create(consumer = profile, **order4_data)
        ordereditem = OrderedItem.objects.create(order = order, ordered_item = product, **ordereditem1_data)

        self.payment_verify_data = pop_update_dict_data(self.payment_verify_data,
            overrides= {
                "razorpay_order_id": order.razorpay_order_id,
                "razorpay_payment_id": self.dummy_payment_fetch_data['id'],
                "razorpay_signature": get_payment_signature(order.razorpay_order_id, self.dummy_payment_fetch_data['id'])
            }
        )

        url = reverse('verify-payment') 
        with patch("app_orders.views.razorpay_client") as mock_client:
            mock_client.payment.fetch.return_value = self.dummy_payment_fetch_data

            response1 = cast(Response, self.client.post(url, data= self.payment_verify_data , content_type='application/json', HTTP_AUTHORIZATION = 'Bearer '+ self.access_token, HTTP_X_IDEMPOTENCY_KEY= self.create_order_idempotency_key))
        
        print(f"response: {response1}, data: {json.dumps(response1.data, indent=2, sort_keys=False, cls=DjangoJSONEncoder)}")
        
        self.assertEqual(response1.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(response1.data['message'], 'order payment is done successfully') #type: ignore
        print('TEST PASSED SUCCESSFULLY!!')
    
    # run this func test with
    # $env:PYTHONUNBUFFERED=1; python .\manage.py test app_orders.tests.test_views.OrderViewTest.test_razorpay_webhook --debug-mode
    def test_razorpay_webhook(self):
        logger.info("\n---------- RAZORPAY WEBHOOK VIEW TEST----------")
        location = Location.objects.create(**location1_data)
        profile = Profile.objects.create(user = self.user, **profile1_data)
        profile.location.add(location)
        product = Product.objects.create(**product1_data) 
        cart = Cart.objects.create(profile = profile, product = product, **cart1_data)
        order = Orders.objects.create(consumer = profile, **order4_data)
        ordereditem = OrderedItem.objects.create(order = order, ordered_item = product, **ordereditem1_data)

        url = reverse("razorpay-webhook")
        with patch("app_orders.views.razorpay_client") as mock_client:
            mock_client.payment.fetch.return_value = self.dummy_payment_fetch_data

            response1 = cast(Response, self.client.post(
                    url, 
                    data=self.webhook_response_data, 
                    format='json', 
                    HTTP_AUTHORIZATION='Bearer ' + self.access_token,
                    HTTP_X_IDEMPOTENCY_KEY= self.create_order_idempotency_key,
                    HTTP_X_RAZORPAY_SIGNATURE= get_webhook_signature(webhook_data= self.webhook_response_data), 
                ))
        
        print(f"response: {response1}, data: {json.dumps(response1.data, indent=2, sort_keys=False, cls=DjangoJSONEncoder)}")
        
        self.assertEqual(response1.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(response1.data['message'], 'order payment is done successfully') #type: ignore
        print('TEST PASSED SUCCESSFULLY!!')


    # run this func test with
    # $env:PYTHONUNBUFFERED=1; python .\manage.py test app_orders.tests.test_views.OrderViewTest.test_webhook_failed_payment_without_order_entity_restores_inventory_and_cart --debug-mode
    def test_webhook_failed_payment_without_order_entity_restores_inventory_and_cart(self):
        logger.info("\n---------- FAILED PAYMENT WEBHOOK TEST ----------")

        # 1. Create customer and product
        location = Location.objects.create(**location1_data)
        profile = Profile.objects.create(user=self.user, **profile1_data)
        profile.location.add(location)

        product = Product.objects.create(
            **pop_update_dict_data(
                copy.deepcopy(product1_data),
                overrides={"stock": 75}
            )
        )

        # Customer already has 25 units in cart.
        Cart.objects.create(
            profile=profile,
            product=product,
            **cart1_data
        )

        # 2. Create an unpaid order containing 25 units.
        order = Orders.objects.create(
            consumer=profile,
            **order4_data
        )

        OrderedItem.objects.create(
            order=order,
            ordered_item=product,
            **pop_update_dict_data(
                copy.deepcopy(ordereditem1_data),
                overrides={
                    "item_status": "pending",
                    "quantity": 25
                }
            )
        )

        # 3. Prepare a failed-payment webhook.
        webhook_data = copy.deepcopy(self.webhook_response_data)
        webhook_data["event"] = "payment.failed"

        payment_entity = webhook_data["payload"]["payment"]["entity"]
        payment_entity["order_id"] = order.razorpay_order_id
        payment_entity["status"] = "failed"

        # Simulate Razorpay sending payment.failed without an order entity.
        webhook_data["payload"].pop("order", None)

        # 4. Send webhook to our API.
        url = reverse("razorpay-webhook")

        with patch("app_orders.views.razorpay_client") as mock_client:
            mock_client.payment.fetch.return_value = self.dummy_payment_fetch_data

            response = cast(Response, self.client.post(
                url,
                data=webhook_data,
                format="json",
                HTTP_X_RAZORPAY_SIGNATURE=get_webhook_signature(
                    webhook_data=webhook_data
                ),
            ))

        # 5. Refresh database objects to get updated values.
        product.refresh_from_db()
        order.refresh_from_db()

        # 6. Verify stock restoration.
        self.assertEqual(product.stock, 100)

        # 7. Verify cart restoration (25 existing + 25 restored).
        cart_item = Cart.objects.get(profile=profile, product=product)
        self.assertEqual(cart_item.quantity, 50)

        # 8. Verify payment status.
        payment = Payment.objects.get(
            razorpay_payment_id=payment_entity["id"]
        )
        self.assertEqual(payment.payment_status, Payment.Status.FAILED)

        # 9. Verify restored order items are removed.
        self.assertFalse(
            OrderedItem.objects.filter(order=order).exists()
        )

        # 10. Verify webhook acknowledgement.
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        print("FAILED PAYMENT WEBHOOK TEST PASSED!")

    # run this func test with
    # $env:PYTHONUNBUFFERED=1; python .\manage.py test app_orders.tests.test_views.OrderViewTest.test_webhook_rejects_missing_signature --debug-mode
    def test_webhook_rejects_missing_signature(self):
        logger.info("\n---------- MISSING WEBHOOK SIGNATURE TEST ----------")

        # 1. Prepare webhook data.
        webhook_data = copy.deepcopy(self.webhook_response_data)

        # 2. Send webhook without a signature.
        url = reverse("razorpay-webhook")

        with patch("app_orders.views.razorpay_client") as mock_client:
            response = cast(Response, self.client.post(
                url,
                data=webhook_data,
                format="json",
            ))

        # 3. Verify webhook rejection.
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        # 4. Verify signature validation was not called.
        mock_client.utility.verify_webhook_signature.assert_not_called()

        print("MISSING WEBHOOK SIGNATURE TEST PASSED!")

    # run this func test with
    # $env:PYTHONUNBUFFERED=1; python .\manage.py test app_orders.tests.test_views.OrderViewTest.test_webhook_rejects_invalid_signature --debug-mode
    def test_webhook_rejects_invalid_signature(self):
        logger.info("\n---------- INVALID WEBHOOK SIGNATURE TEST ----------")

        # 1. Prepare webhook data.
        webhook_data = copy.deepcopy(self.webhook_response_data)

        # 2. Send webhook with an invalid signature.
        url = reverse("razorpay-webhook")

        with patch("app_orders.views.razorpay_client") as mock_client:
            mock_client.utility.verify_webhook_signature.side_effect = SignatureVerificationError("Invalid webhook signature")

            response = cast(Response, self.client.post(
                url,
                data=webhook_data,
                format="json",
                HTTP_X_RAZORPAY_SIGNATURE="invalid-signature",
            ))

        # 3. Verify webhook rejection.
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        # 4. Verify signature validation was called.
        mock_client.utility.verify_webhook_signature.assert_called_once()

        print("INVALID WEBHOOK SIGNATURE TEST PASSED!")

    # run this func test with
    # $env:PYTHONUNBUFFERED=1; python .\manage.py test app_orders.tests.test_views.OrderViewTest.test_duplicate_failed_payment_webhook_does_not_restore_twice --debug-mode
    def test_duplicate_failed_payment_webhook_does_not_restore_twice(self):
        logger.info("\n---------- DUPLICATE FAILED WEBHOOK TEST ----------")

        # 1. Create customer, product and existing cart.
        location = Location.objects.create(**location1_data)
        profile = Profile.objects.create(user=self.user, **profile1_data)
        profile.location.add(location)

        product = Product.objects.create(**pop_update_dict_data(copy.deepcopy(product1_data), overrides={"stock": 75}))

        Cart.objects.create(profile=profile, product=product, **cart1_data)

        # 2. Create an unpaid order with 25 pending units.
        order = Orders.objects.create(consumer=profile, **order4_data)

        OrderedItem.objects.create(
            order=order,
            ordered_item=product,
            **pop_update_dict_data(
                copy.deepcopy(ordereditem1_data),
                overrides={
                    "item_status": "pending",
                    "quantity": 25
                }
            )
        )

        # 3. Prepare one failed-payment webhook.
        webhook_data = copy.deepcopy(self.webhook_response_data)
        webhook_data["event"] = "payment.failed"

        payment_entity = webhook_data["payload"]["payment"]["entity"]
        payment_entity["order_id"] = order.razorpay_order_id
        payment_entity["status"] = "failed"

        url = reverse("razorpay-webhook")
        signature = get_webhook_signature(webhook_data=webhook_data)

        # 4. Deliver the same webhook twice.
        with patch("app_orders.views.razorpay_client") as mock_client:
            mock_client.payment.fetch.return_value = self.dummy_payment_fetch_data

            response1 = cast(Response, self.client.post(url, data=webhook_data, format="json", HTTP_X_RAZORPAY_SIGNATURE=signature,))

            response2 = cast(Response, self.client.post(url, data=webhook_data, format="json", HTTP_X_RAZORPAY_SIGNATURE=signature))

        # 5. Read the latest database values.
        product.refresh_from_db()

        cart_item = Cart.objects.get(profile=profile, product=product)

        # 6. First delivery should restore stock and cart.
        self.assertEqual(response1.status_code, status.HTTP_200_OK)
        self.assertEqual(product.stock, 100)
        self.assertEqual(cart_item.quantity, 50)

        # 7. Second delivery must not restore anything again.
        self.assertIn(response2.status_code, (status.HTTP_200_OK, status.HTTP_202_ACCEPTED))
        self.assertEqual(product.stock, 100)
        self.assertEqual(cart_item.quantity, 50)

        # 8. Confirm only one payment record exists.
        self.assertEqual(Payment.objects.filter(razorpay_payment_id=payment_entity["id"]).count(), 1)

        print("DUPLICATE FAILED WEBHOOK TEST PASSED!")
