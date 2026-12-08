import copy

from unittest.mock import patch
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django.db import connection
from django.db.models import Q
from freezegun import freeze_time


from django.utils.crypto import get_random_string
from django.test import TestCase
from rest_framework.test import APIClient
from requests.exceptions import Timeout

from base.exceptions import CreateError, UpdateError
from app_users.models import User, Profile
from app_products.models import Product, Cart
from app_locations.models import Location
from app_orders.models import Orders, OrderedItem, Payment, Refund
from app_orders.services import OrderCreationService
from base.tests.test_data import user1_data, profile1_data, location1_data, product1_data, product2_data, cart1_data, cart2_data, order1_data, order4_data, ordereditem1_data, ordereditem2_data, payment1_data
from base.helpers import pop_update_dict_data



import logging

logger = logging.getLogger('app_orders')

# $env:PYTHONUNBUFFERED=1; python .\manage.py test app_orders.tests.test_cases.OrderOperationsTest --debug-mode
class OrderServiceTest(TestCase):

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
    
    dummy_razorpay_refund = {
        "id": "rfnd_test123456789",
        "entity": "refund",
        "amount": 50000,
        "currency": "INR",
        "payment_id": "payment_1",
        "notes": {},
        "receipt": None,
        "acquirer_data": {},
        "created_at": 1755889200,
        "status": "processed",
    }

    # run this func test with
    # $env:PYTHONUNBUFFERED=1; python .\manage.py test app_orders.tests.test_services.OrderServiceTest.test_create_razorpay_order --debug-mode
    def test_create_razorpay_order(self):
        logger.info("\n----------CREATE RAZORPAY ORDER SERVICE TEST----------")

        with patch("app_orders.services.razorpay_client") as mock_client:
            mock_client.order.create.return_value = self.dummy_razorpay_order
            data = OrderCreationService.create_razorpay_order(amount= 500) 

            self.assertEqual(data['id'], self.dummy_razorpay_order.get('id'))
            print(' TEST PASSED SUCCESSFULLY!!')  

    # run this func test with
    # $env:PYTHONUNBUFFERED=1; python .\manage.py test app_orders.tests.test_services.OrderServiceTest.test_refund_expired_order_payment --debug-mode

    def test_refund_expired_order_payment(self):
        logger.info("\n----------REFUND EXPIRED ORDER PAYMENT SERVICE TEST----------")

        # 1. Create the required database objects.
        self.user = User.objects.create(**user1_data)
        self.location = Location.objects.create(**location1_data)
        self.profile = Profile.objects.create(user=self.user, **profile1_data)
        self.profile.location.add(self.location)
        self.product = Product.objects.create(**product1_data)
        self.order = Orders.objects.create(consumer=self.profile, **order1_data)
        self.payment = Payment.objects.create(order=self.order, **payment1_data)

        # 2. Mock Razorpay's refund API response.
        with patch("app_orders.services.razorpay_client") as mock_client:
            mock_client.payment.refund.return_value = self.dummy_razorpay_refund

            # 3. Execute the refund service.
            OrderCreationService.refund_expired_order_payment(
                razorpay_payment_id=self.payment.razorpay_payment_id
            )

            # 4. Verify the refund record was saved correctly.
            refund = Refund.objects.get(
                razorpay_refund_id=self.dummy_razorpay_refund["id"]
            )

            # 5. Verify Razorpay was called exactly once with the correct arguments.
            mock_client.payment.refund.assert_called_once_with(
                self.payment.razorpay_payment_id,
                {},
                headers={
                    "X-Refund-Idempotency": str(refund.uid)
                }
            )

        # 6. Verify the refund ID, amount, and status.
        self.assertEqual(
            refund.razorpay_refund_id,
            self.dummy_razorpay_refund["id"]
        )
        self.assertEqual(
            refund.refund_status,
            Refund.Status.PROCESSED
        )
        self.assertEqual(
            refund.refund_amount,
            self.dummy_razorpay_refund["amount"]
        )

        # 7. Verify the payment record was updated.
        self.payment.refresh_from_db()
        self.assertEqual(
            self.payment.payment_status,
            Payment.Status.REFUNDED
        )

        logger.info("TEST PASSED SUCCESSFULLY!!!")


    def test_refund_expired_order_payment_retry_after_timeout(self):
        logger.info("\n----------REFUND RETRY AFTER TIMEOUT TEST----------")

        # 1. Create the required database objects.
        self.user = User.objects.create(**user1_data)
        self.location = Location.objects.create(**location1_data)
        self.profile = Profile.objects.create(user=self.user, **profile1_data)
        self.profile.location.add(self.location)
        self.product = Product.objects.create(**product1_data)
        self.order = Orders.objects.create(consumer=self.profile, **order1_data)
        self.payment = Payment.objects.create(order=self.order, **payment1_data)

        # 2. Simulate a timeout on the first attempt and success on the second.
        with patch("app_orders.services.razorpay_client") as mock_client:

            mock_client.payment.refund.side_effect = [
                Timeout("Simulated Razorpay timeout"),
                self.dummy_razorpay_refund
            ]

            # 3. First attempt should fail but preserve the INITIATED refund.
            with self.assertRaises(UpdateError):
                OrderCreationService.refund_expired_order_payment(
                    razorpay_payment_id=self.payment.razorpay_payment_id
                )

            # 4. Verify the first attempt created one INITIATED refund record.
            self.assertEqual(Refund.objects.filter(payment=self.payment).count(), 1)

            refund = Refund.objects.get(payment=self.payment)

            self.assertEqual(
                refund.refund_status,
                Refund.Status.INITIATED
            )
            self.assertIsNone(refund.razorpay_refund_id)

            # Save the UUID used by the first attempt.
            original_refund_uid = refund.uid

            # 5. Retry the refund after the simulated timeout.
            OrderCreationService.refund_expired_order_payment(
                razorpay_payment_id=self.payment.razorpay_payment_id
            )

            # 6. Verify Razorpay was called exactly twice.
            self.assertEqual(mock_client.payment.refund.call_count, 2)

            # 7. Verify both attempts used identical arguments and headers.
            first_call = mock_client.payment.refund.call_args_list[0]
            second_call = mock_client.payment.refund.call_args_list[1]

            expected_call = (
                (
                    self.payment.razorpay_payment_id,
                    {}
                ),
                {
                    "headers": {
                        "X-Refund-Idempotency": str(original_refund_uid)
                    }
                }
            )

            self.assertEqual(first_call, expected_call)
            self.assertEqual(second_call, expected_call)

        # 8. Verify the retry updated the original refund record.
        refund.refresh_from_db()

        self.assertEqual(
            Refund.objects.filter(payment=self.payment).count(),
            1
        )
        self.assertEqual(refund.uid, original_refund_uid)
        self.assertEqual(
            refund.razorpay_refund_id,
            self.dummy_razorpay_refund["id"]
        )
        self.assertEqual(
            refund.refund_amount,
            self.dummy_razorpay_refund["amount"]
        )
        self.assertEqual(
            refund.refund_status,
            Refund.Status.PROCESSED
        )

        # 9. Verify the payment was marked as refunded.
        self.payment.refresh_from_db()

        self.assertEqual(
            self.payment.payment_status,
            Payment.Status.REFUNDED
        )

        logger.info("TEST PASSED SUCCESSFULLY!!!")

    def test_refund_expired_order_payment_reconciles_pending_refund(self):
        logger.info("\n----------PENDING REFUND RECONCILIATION TEST----------")

        # 1. Create the required database objects.
        self.user = User.objects.create(**user1_data)
        self.location = Location.objects.create(**location1_data)
        self.profile = Profile.objects.create(user=self.user, **profile1_data)
        self.profile.location.add(self.location)
        self.product = Product.objects.create(**product1_data)
        self.order = Orders.objects.create(consumer=self.profile, **order1_data)
        self.payment = Payment.objects.create(order=self.order, **payment1_data)

        # 2. Create a refund already marked as PENDING.
        refund = Refund.objects.create(
            payment=self.payment,
            razorpay_refund_id=self.dummy_razorpay_refund["id"],
            refund_amount=self.dummy_razorpay_refund["amount"],
            refund_status=Refund.Status.PENDING
        )

        # 3. Simulate Razorpay confirming that the refund is processed.
        with patch("app_orders.services.razorpay_client") as mock_client:
            mock_client.payment.fetch_refund_id.return_value = {
                **self.dummy_razorpay_refund,
                "status": "processed"
            }

            # 4. Execute reconciliation.
            OrderCreationService.refund_expired_order_payment(
                razorpay_payment_id=self.payment.razorpay_payment_id
            )

            # 5. Verify the existing refund was fetched, not recreated.
            mock_client.payment.fetch_refund_id.assert_called_once_with(
                self.payment.razorpay_payment_id,
                refund.razorpay_refund_id
            )
            mock_client.payment.refund.assert_not_called()

        # 6. Verify the existing refund record was updated.
        refund.refresh_from_db()

        self.assertEqual(
            Refund.objects.filter(payment=self.payment).count(),
            1
        )
        self.assertEqual(
            refund.refund_status,
            Refund.Status.PROCESSED
        )

        # 7. Verify the payment was marked as refunded.
        self.payment.refresh_from_db()

        self.assertEqual(
            self.payment.payment_status,
            Payment.Status.REFUNDED
        )

        logger.info("TEST PASSED SUCCESSFULLY!!!")


    def test_refund_expired_order_payment_remains_pending(self):
        logger.info("\n----------REFUND REMAINS PENDING TEST----------")

        # 1. Create the required database objects.
        self.user = User.objects.create(**user1_data)
        self.location = Location.objects.create(**location1_data)
        self.profile = Profile.objects.create(user=self.user, **profile1_data)
        self.profile.location.add(self.location)
        self.product = Product.objects.create(**product1_data)
        self.order = Orders.objects.create(consumer=self.profile, **order1_data)
        self.payment = Payment.objects.create(order=self.order, **payment1_data)

        # 2. Create an existing pending refund.
        refund = Refund.objects.create(
            payment=self.payment,
            razorpay_refund_id=self.dummy_razorpay_refund["id"],
            refund_amount=self.dummy_razorpay_refund["amount"],
            refund_status=Refund.Status.PENDING
        )

        # 3. Simulate Razorpay reporting that the refund is still pending.
        pending_response = {
            **self.dummy_razorpay_refund,
            "status": "pending"
        }

        with patch("app_orders.services.razorpay_client") as mock_client:
            mock_client.payment.fetch_refund_id.return_value = pending_response

            # 4. Execute refund reconciliation.
            OrderCreationService.refund_expired_order_payment(
                razorpay_payment_id=self.payment.razorpay_payment_id
            )

            # 5. Verify that Razorpay was queried, not asked to create a refund.
            mock_client.payment.fetch_refund_id.assert_called_once_with(
                self.payment.razorpay_payment_id,
                refund.razorpay_refund_id
            )
            mock_client.payment.refund.assert_not_called()

        # 6. Verify the same refund remains pending.
        refund.refresh_from_db()

        self.assertEqual(
            Refund.objects.filter(payment=self.payment).count(),
            1
        )
        self.assertEqual(
            refund.refund_status,
            Refund.Status.PENDING
        )

        # 7. Verify the payment was not incorrectly marked as refunded.
        self.payment.refresh_from_db()

        self.assertNotEqual(
            self.payment.payment_status,
            Payment.Status.REFUNDED
        )

        logger.info("TEST PASSED SUCCESSFULLY!!!")

    def test_refund_expired_order_payment_handles_failed_refund(self):
        logger.info("\n----------FAILED REFUND RESPONSE TEST----------")

        # 1. Create the required database objects.
        self.user = User.objects.create(**user1_data)
        self.location = Location.objects.create(**location1_data)
        self.profile = Profile.objects.create(user=self.user, **profile1_data)
        self.profile.location.add(self.location)
        self.product = Product.objects.create(**product1_data)
        self.order = Orders.objects.create(consumer=self.profile, **order1_data)
        self.payment = Payment.objects.create(order=self.order, **payment1_data)

        # 2. Simulate Razorpay returning a failed refund.
        failed_response = {
            **self.dummy_razorpay_refund,
            "status": "failed"
        }

        with patch("app_orders.services.razorpay_client") as mock_client:
            mock_client.payment.refund.return_value = failed_response

            # 3. Execute the refund service.
            OrderCreationService.refund_expired_order_payment(
                razorpay_payment_id=self.payment.razorpay_payment_id
            )

            # 4. Verify Razorpay was called exactly once.
            mock_client.payment.refund.assert_called_once()

        # 5. Verify the refund record was saved as FAILED.
        refund = Refund.objects.get(payment=self.payment)

        self.assertEqual(
            refund.refund_status,
            Refund.Status.FAILED
        )
        self.assertEqual(
            refund.razorpay_refund_id,
            self.dummy_razorpay_refund["id"]
        )

        # 6. Verify the payment was not marked as refunded.
        self.payment.refresh_from_db()

        self.assertNotEqual(
            self.payment.payment_status,
            Payment.Status.REFUNDED
        )

        # 7. Verify no duplicate refund records were created.
        self.assertEqual(
            Refund.objects.filter(payment=self.payment).count(),
            1
        )

        logger.info("TEST PASSED SUCCESSFULLY!!!")

    def test_refund_expired_order_payment_does_not_retry_failed_refund(self):
        logger.info("\n----------FAILED REFUND RETRY GUARD TEST----------")

        # 1. Create the required database objects.
        self.user = User.objects.create(**user1_data)
        self.location = Location.objects.create(**location1_data)
        self.profile = Profile.objects.create(user=self.user, **profile1_data)
        self.profile.location.add(self.location)
        self.product = Product.objects.create(**product1_data)
        self.order = Orders.objects.create(consumer=self.profile, **order1_data)
        self.payment = Payment.objects.create(order=self.order, **payment1_data)

        # 2. Create an existing failed refund.
        refund = Refund.objects.create(
            payment=self.payment,
            razorpay_refund_id=self.dummy_razorpay_refund["id"],
            refund_amount=self.dummy_razorpay_refund["amount"],
            refund_status=Refund.Status.FAILED
        )

        # 3. Execute the refund service again.
        with patch("app_orders.services.razorpay_client") as mock_client:
            OrderCreationService.refund_expired_order_payment(
                razorpay_payment_id=self.payment.razorpay_payment_id
            )

            # 4. Verify no new refund request was submitted.
            mock_client.payment.refund.assert_not_called()
            mock_client.payment.fetch_refund_id.assert_not_called()

        # 5. Verify the original failed refund remains unchanged.
        refund.refresh_from_db()

        self.assertEqual(
            Refund.objects.filter(payment=self.payment).count(),
            1
        )
        self.assertEqual(
            refund.refund_status,
            Refund.Status.FAILED
        )

        logger.info("TEST PASSED SUCCESSFULLY!!!")

    def test_refund_reconciles_pending_after_previous_failed_attempt(self):
        logger.info("\n----------PENDING AFTER FAILED REFUND TEST----------")

        # 1. Create the required database objects.
        self.user = User.objects.create(**user1_data)
        self.location = Location.objects.create(**location1_data)
        self.profile = Profile.objects.create(user=self.user, **profile1_data)
        self.profile.location.add(self.location)
        self.product = Product.objects.create(**product1_data)
        self.order = Orders.objects.create(consumer=self.profile, **order1_data)
        self.payment = Payment.objects.create(order=self.order, **payment1_data)

        # 2. Create an older failed refund attempt.
        failed_refund = Refund.objects.create(
            payment=self.payment,
            razorpay_refund_id="rf_failed_previous",
            refund_amount=self.dummy_razorpay_refund["amount"],
            refund_status=Refund.Status.FAILED
        )

        # 3. Create a newer pending refund attempt.
        pending_refund = Refund.objects.create(
            payment=self.payment,
            razorpay_refund_id=self.dummy_razorpay_refund["id"],
            refund_amount=self.dummy_razorpay_refund["amount"],
            refund_status=Refund.Status.PENDING
        )

        # 4. Simulate Razorpay confirming that the pending refund is processed.
        with patch("app_orders.services.razorpay_client") as mock_client:
            mock_client.payment.fetch_refund_id.return_value = {
                **self.dummy_razorpay_refund,
                "status": "processed"
            }

            # 5. Execute refund reconciliation.
            OrderCreationService.refund_expired_order_payment(
                razorpay_payment_id=self.payment.razorpay_payment_id
            )

            # 6. Verify the newer pending refund was fetched.
            mock_client.payment.fetch_refund_id.assert_called_once_with(
                self.payment.razorpay_payment_id,
                pending_refund.razorpay_refund_id
            )
            mock_client.payment.refund.assert_not_called()

        # 7. Verify the older failed attempt remains unchanged.
        failed_refund.refresh_from_db()
        self.assertEqual(
            failed_refund.refund_status,
            Refund.Status.FAILED
        )

        # 8. Verify the newer pending attempt becomes processed.
        pending_refund.refresh_from_db()
        self.assertEqual(
            pending_refund.refund_status,
            Refund.Status.PROCESSED
        )

        # 9. Verify no additional refund record was created.
        self.assertEqual(
            Refund.objects.filter(payment=self.payment).count(),
            2
        )

        # 10. Verify the payment was marked as refunded.
        self.payment.refresh_from_db()
        self.assertEqual(
            self.payment.payment_status,
            Payment.Status.REFUNDED
        )

        logger.info("TEST PASSED SUCCESSFULLY!!!")


    # run this func test with
    # $env:PYTHONUNBUFFERED=1; python .\manage.py test app_orders.tests.test_services.OrderServiceTest.test_process_order_payment --debug-mode
    def test_process_order_payment(self):
        logger.info("\n----------PROCESS ORDER PAYMENT SERVICE TEST----------")
        self.user = User.objects.create(**user1_data)
        self.location = Location.objects.create(**location1_data)
        self.profile = Profile.objects.create(user = self.user, **profile1_data)
        self.profile.location.add(self.location)
        self.product = Product.objects.create(**product1_data)
        self.order = Orders.objects.create(consumer = self.profile, **order4_data)
        self.payment = Payment.objects.create(order = self.order, **pop_update_dict_data(copy.deepcopy(payment1_data), remove_keys=['payment_status']))
        print(Payment.objects.all())
        OrderCreationService.process_order_payment(order= self.order, payment= self.payment, payment_status = 'captured')
        print(Payment.objects.all())

        print(Payment.objects.filter(razorpay_payment_id = 'payment_1', payment_status = 'created', order__order_status = 'paid'))
        self.assertFalse(Payment.objects.filter(razorpay_payment_id = 'payment_1', payment_status = 'created', order__order_status = 'paid').exists())

        print(' TEST PASSED SUCCESSFULLY!!')  
        
    # run this func test with
    # $env:PYTHONUNBUFFERED=1; python .\manage.py test app_orders.tests.test_services.OrderServiceTest.test_deduct_stock --debug-mode
    def test_deduct_stock(self):
        logger.info("\n----------DEDUCT STOCK ORDER SERVICE TEST----------")
        self.user = User.objects.create(**user1_data)
        self.location = Location.objects.create(**location1_data)
        self.profile = Profile.objects.create(user = self.user, **profile1_data)
        self.profile.location.add(self.location)
        self.product = Product.objects.create(**product1_data)
        self.cart = Cart.objects.create(profile = self.profile, product = self.product, **cart1_data)

        OrderCreationService.deduct_stock(cart= Cart.objects.filter(profile = self.profile))

        product = Product.objects.get(uid = self.product.uid)

        self.assertEqual(product.stock, 75) #deducted stock is 75 from 100
        print(' TEST PASSED SUCCESSFULLY!!')  

    # run this func test with
    # $env:PYTHONUNBUFFERED=1; python .\manage.py test app_orders.tests.test_services.OrderServiceTest.test_get_amount_from_cart --debug-mode
    def test_get_amount_from_cart(self):
        logger.info("\n----------GET AMOUNT FROM CART ORDER SERVICE TEST----------")
        self.user = User.objects.create(**user1_data)
        self.location = Location.objects.create(**location1_data)
        self.profile = Profile.objects.create(user = self.user, **profile1_data)
        self.profile.location.add(self.location)
        self.product = Product.objects.create(**product1_data)
        self.product2 = Product.objects.create(**product2_data)
        Cart.objects.create(profile = self.profile, product = self.product, **cart1_data)
        Cart.objects.create(profile = self.profile, product = self.product2, **cart2_data)
        
        total_price_of_cart_items, product_ids = OrderCreationService.get_amount_from_cart(Cart.objects.filter(profile = self.profile))
        self.assertEqual(total_price_of_cart_items, 1000)
        
        print(' TEST PASSED SUCCESSFULLY!!')  

    # run this func test with
    # $env:PYTHONUNBUFFERED=1; python .\manage.py test app_orders.tests.test_services.OrderServiceTest.test_is_cart_products_stock_available --debug-mode
    def test_is_cart_products_stock_available(self):
        logger.info("\n---------IS CART PRODUCTS IN STOCK ORDER SERVICE TEST----------")
        self.user = User.objects.create(**user1_data)
        self.location = Location.objects.create(**location1_data)
        self.profile = Profile.objects.create(user = self.user, **profile1_data)
        self.profile.location.add(self.location)
        self.product = Product.objects.create(**pop_update_dict_data(copy.deepcopy(product1_data), overrides={'stock': 10})) #making product out of stock
        self.product2 = Product.objects.create(**product2_data)
        Cart.objects.create(profile = self.profile, product = self.product, **cart1_data)
        Cart.objects.create(profile = self.profile, product = self.product2, **cart2_data)
        
        is_stock = OrderCreationService.is_cart_products_stock_available(Cart.objects.filter(profile = self.profile) )
        self.assertFalse(is_stock)
        
        print(' TEST PASSED SUCCESSFULLY!!')  

    # run this func test with
    # $env:PYTHONUNBUFFERED=1; python .\manage.py test app_orders.tests.test_services.OrderServiceTest.test_get_products_from_cart --debug-mode
    def test_get_products_from_cart(self):
        logger.info("\n---------GET PRODUCTS FROM CART ORDER SERVICE TEST----------")
        self.user = User.objects.create(**user1_data)
        self.location = Location.objects.create(**location1_data)
        self.profile = Profile.objects.create(user = self.user, **profile1_data)
        self.profile.location.add(self.location)
        self.product = Product.objects.create(**product1_data) #making product out of stock
        self.product2 = Product.objects.create(**product2_data) 
        Cart.objects.create(profile = self.profile, product = self.product, **cart1_data)
        Cart.objects.create(profile = self.profile, product = self.product2, **cart2_data)
        self.order = Orders.objects.create(consumer = self.profile, **order1_data)

        products_data = OrderCreationService.get_products_from_cart(Cart.objects.filter(profile = self.profile).order_by('-quantity'), order= self.order )
        print(products_data)
        self.assertEqual(products_data[0]['product_id'], self.product.uid)
        self.assertEqual(products_data[1]['product_id'], self.product2.uid)
        print(' TEST PASSED SUCCESSFULLY!!')  
            
    
    # run this func test with
    # $env:PYTHONUNBUFFERED=1; python .\manage.py test app_orders.tests.test_services.OrderServiceTest.test_get_products_from_ordereditem --debug-mode
    def test_get_products_from_ordereditem(self):
        logger.info("\n---------GET PRODUCTS FROM ORDEREDITEMS ORDER SERVICE TEST----------")
        self.user = User.objects.create(**user1_data)
        self.location = Location.objects.create(**location1_data)
        self.profile = Profile.objects.create(user = self.user, **profile1_data)
        self.profile.location.add(self.location)
        self.product = Product.objects.create(**product1_data) #making product out of stock
        self.product2 = Product.objects.create(**product2_data) 
        Cart.objects.create(profile = self.profile, product = self.product, **cart1_data)
        Cart.objects.create(profile = self.profile, product = self.product2, **cart2_data)
        self.order = Orders.objects.create(consumer = self.profile, **order1_data)
        OrderedItem.objects.create(order = self.order, ordered_item = self.product, **ordereditem1_data)
        OrderedItem.objects.create(order = self.order, ordered_item = self.product2, **ordereditem2_data)

        cart_data = OrderCreationService.get_products_from_ordereditem(OrderedItem.objects.filter(order = self.order).order_by('-quantity'))
        print(cart_data)
        self.assertEqual(cart_data[0]['profile_id'], self.profile.uid)
        self.assertEqual(cart_data[0]['product_id'], self.product.uid)
        self.assertEqual(cart_data[1]['product_id'], self.product2.uid)
        print(' TEST PASSED SUCCESSFULLY!!')  

    # run this func test with
    # $env:PYTHONUNBUFFERED=1; python .\manage.py test app_orders.tests.test_services.OrderServiceTest.test_reroll_stock --debug-mode
    def test_reroll_stock(self):
        logger.info("\n---------REROLL STOCK ORDER SERVICE TEST----------")
        self.user = User.objects.create(**user1_data)
        self.location = Location.objects.create(**location1_data)
        self.profile = Profile.objects.create(user = self.user, **profile1_data)
        self.profile.location.add(self.location)
        self.product = Product.objects.create(**pop_update_dict_data(copy.deepcopy(product1_data), overrides={'stock': 75})) #making product out of stock
        self.product2 = Product.objects.create(**product2_data) 
        Cart.objects.create(profile = self.profile, product = self.product, **cart1_data)
        Cart.objects.create(profile = self.profile, product = self.product2, **cart2_data)
        self.order = Orders.objects.create(consumer = self.profile, **order1_data)
        OrderedItem.objects.create(order = self.order, ordered_item = self.product, **ordereditem1_data)
        OrderedItem.objects.create(order = self.order, ordered_item = self.product2, **ordereditem2_data)

        
        products = Product.objects.filter(Q( uid = self.product.uid) | Q( uid = self.product2.uid))
        data_containing_quantity = {self.product.uid: cart1_data['quantity'], self.product2.uid: cart2_data['quantity']}

        OrderCreationService.reroll_stock(products= products, data_containing_quantity= data_containing_quantity)

        self.assertEqual(Product.objects.get(uid = self.product.uid).stock, 100)
        self.assertEqual(Product.objects.get(uid = self.product2.uid).stock, 220)
        print(' TEST PASSED SUCCESSFULLY!!')  

    # run this func test with
    # $env:PYTHONUNBUFFERED=1; python .\manage.py test app_orders.tests.test_services.OrderServiceTest.test_expire_stale_orders --debug-mode
    def test_expire_stale_orders(self):
        logger.info("\n---------- EXPIRE STALE ORDERS TEST ----------")

        with freeze_time("2026-07-16 1:00:00") as frozen_datetime:

            # 1. Create the required test objects.
            self.user = User.objects.create(**user1_data)
            self.location = Location.objects.create(**location1_data)
            self.profile = Profile.objects.create(
                user=self.user,
                **profile1_data
            )
            self.profile.location.add(self.location)

            self.product = Product.objects.create(**product1_data)
            self.product2 = Product.objects.create(**product2_data)

            # 2. Create an unpaid order.
            self.order = Orders.objects.create(
                consumer=self.profile,
                **pop_update_dict_data(
                    copy.deepcopy(order1_data),
                    overrides={
                        "amount": 1000,
                        "order_status": "not_paid",
                        "payment_mode": "online"
                    }
                )
            )

            # 3. Add pending ordered items.
            OrderedItem.objects.create(
                order=self.order,
                ordered_item=self.product,
                **pop_update_dict_data(
                    copy.deepcopy(ordereditem1_data),
                    overrides={"item_status": "pending"}
                )
            )

            OrderedItem.objects.create(
                order=self.order,
                ordered_item=self.product2,
                **ordereditem2_data
            )

            # Add another row for the same product to verify quantity aggregation.
            OrderedItem.objects.create(
                order=self.order,
                ordered_item=self.product,
                quantity=5,
                item_status="pending"
            )

            # 4. Move time forward beyond the 30-minute expiry threshold.
            frozen_datetime.tick(delta=timezone.timedelta(minutes=31))

            # 5. Execute stale order expiration.
            OrderCreationService.expire_stale_orders(
                order_id=str(self.order.razorpay_order_id)
            )

        # 6. Verify that the order expired.
        self.order.refresh_from_db()
        self.assertEqual(self.order.order_status, "expired")

        # 7. Refresh products to read their actual database stock.
        self.product.refresh_from_db()
        self.product2.refresh_from_db()

        # Product 1: initial 100 + 25 + 5 = 130.
        self.assertEqual(self.product.stock, 130)

        # Product 2: initial 200 + ordered quantity 20 = 220.
        self.assertEqual(self.product2.stock, 220)

        logger.info("TEST PASSED SUCCESSFULLY!!!")


    # $env:PYTHONUNBUFFERED=1; python .\manage.py test app_orders.tests.test_services.OrderServiceTest.test_expire_stale_orders_missing_product_rollback --debug-mode
    def test_expire_stale_orders_missing_product_rollback(self):
        logger.info("\n---------EXPIRE STALE ORDER MISSING PRODUCT ROLLBACK TEST----------")

        with freeze_time("2026-07-16 1:00:00") as frozen_datetime:

            # 1. Create test user, profile and products
            self.user = User.objects.create(**user1_data)
            self.location = Location.objects.create(**location1_data)
            self.profile = Profile.objects.create(user=self.user, **profile1_data)
            self.profile.location.add(self.location)

            self.product = Product.objects.create(
                **pop_update_dict_data(
                    copy.deepcopy(product1_data),
                    overrides={'stock': 75}
                )
            )

            self.product2 = Product.objects.create(
                **pop_update_dict_data(
                    copy.deepcopy(product2_data),
                    overrides={'stock': 80}
                )
            )

            # 2. Create order and pending ordered items
            self.order = Orders.objects.create(
                consumer=self.profile,
                **pop_update_dict_data(
                    copy.deepcopy(order1_data),
                    overrides={
                        'amount': 1000,
                        'order_status': 'not_paid',
                        'payment_mode': 'online'
                    }
                )
            )

            OrderedItem.objects.create(
                order=self.order,
                ordered_item=self.product,
                **pop_update_dict_data(
                    copy.deepcopy(ordereditem1_data),
                    overrides={'item_status': 'pending'}
                )
            )

            OrderedItem.objects.create(
                order=self.order,
                ordered_item=self.product2,
                **pop_update_dict_data(
                    copy.deepcopy(ordereditem2_data),
                    overrides={'item_status': 'pending'}
                )
            )

            # 3. Move time forward beyond the 30-minute expiry threshold
            frozen_datetime.tick(delta=timezone.timedelta(minutes=31))

            # 4. Simulate a missing product during the stock-locking operation
            with patch.object(Product.objects, "select_for_update") as mock_lock:

                mock_lock.return_value.filter.return_value.order_by.return_value = []

                # 5. Expiry must fail and raise the application exception
                with self.assertRaises(CreateError):
                    OrderCreationService.expire_stale_orders(
                        order_id=str(self.order.razorpay_order_id)
                    )

        # 6. Verify transaction rollback: order must remain unpaid
        self.order.refresh_from_db()
        self.assertEqual(self.order.order_status, 'not_paid')

        # 7. Verify ordered items remain pending
        ordered_items = OrderedItem.objects.filter(order=self.order)
        self.assertEqual(ordered_items.count(), 2)
        self.assertTrue(
            all(item.item_status == 'pending' for item in ordered_items)
        )

        # 8. Verify product stock remains unchanged
        self.product.refresh_from_db()
        self.product2.refresh_from_db()

        self.assertEqual(self.product.stock, 75)
        self.assertEqual(self.product2.stock, 80)

        logger.info("TEST PASSED SUCCESSFULLY!!!")


    # run this func test with
    # $env:PYTHONUNBUFFERED=1; python .\manage.py test app_orders.tests.test_services.OrderServiceTest.test_restore_failed_order --debug-mode
    def test_restore_failed_order(self):
        logger.info("\n---------- RESTORE FAILED ORDER TEST ----------")

        # 1. Create test user, profile and location.
        self.user = User.objects.create(**user1_data)
        self.location = Location.objects.create(**location1_data)
        self.profile = Profile.objects.create(
            user=self.user,
            **profile1_data
        )
        self.profile.location.add(self.location)

        # 2. Simulate stock after checkout: 100 - 25 = 75.
        self.product = Product.objects.create(
            **pop_update_dict_data(
                copy.deepcopy(product1_data),
                overrides={"stock": 75}
            )
        )

        # 3. Create an unpaid order.
        self.order = Orders.objects.create(
            consumer=self.profile,
            **order4_data
        )

        # 4. Create a pending order item for 25 tomatoes.
        OrderedItem.objects.create(
            order=self.order,
            ordered_item=self.product,
            **pop_update_dict_data(
                copy.deepcopy(ordereditem1_data),
                overrides={"item_status": "pending"}
            )
        )

        # 5. Create an unfinished payment record.
        self.payment = Payment.objects.create(
            order=self.order,
            **pop_update_dict_data(
                copy.deepcopy(payment1_data),
                overrides={
                    "payment_status": Payment.Status.CREATED
                }
            )
        )

        # 6. Execute inventory restoration.
        OrderCreationService.restore_failed_order(
            order=self.order,
            payment=self.payment
        )

        # 7. Execute restoration again to verify duplicate calls are safe.
        OrderCreationService.restore_failed_order(
            order=self.order,
            payment=self.payment
        )

        # 8. Refresh database objects before checking their values.
        self.product.refresh_from_db()
        self.payment.refresh_from_db()
        self.order.refresh_from_db()

        # 9. Verify inventory was restored exactly once.
        self.assertEqual(self.product.stock, 100)

        # 10. Verify cart quantity was restored exactly once.
        cart_item = Cart.objects.get(
            profile=self.profile,
            product=self.product
        )
        self.assertEqual(cart_item.quantity, 25)

        # 11. Verify payment and order statuses.
        self.assertEqual(
            self.payment.payment_status,
            Payment.Status.FAILED
        )
        self.assertEqual(self.order.order_status, "not_paid")

        # 12. Verify the pending ordered item was removed.
        self.assertFalse(
            OrderedItem.objects.filter(order=self.order).exists()
        )

        logger.info("TEST PASSED SUCCESSFULLY!!!")
