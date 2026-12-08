import json
from typing import cast, Dict, Any

from razorpay.errors import ( SignatureVerificationError, BadRequestError, ServerError, GatewayError)


import sentry_sdk
from rest_framework import permissions, generics, views, status
from rest_framework.response import Response
from rest_framework.exceptions import ParseError, ValidationError
from django.core.exceptions import ObjectDoesNotExist
from django.utils.decorators import method_decorator
from django.db import transaction

from base import helpers
from base.exceptions import *
from .models import  Orders, Profile, Payment, Cart, OrderedItem, Product, Refund
from .serializers import OrderedItemSerializer, OrderSerializer, PaymentSerializer, RazorpayPaymentIdSerializer, RazorOrderIdSerializer
from app_products.serializers import CartSerializer
from app_orders.services import OrderCreationService, RAZORPAY_TEST_API_KEY, razorpay_client
from app_orders.tasks import expire_stale_orders_task

from VeggieVault.settings import RAZORPAY_TEST_KEY_SECRET, RAZORPAY_WEBHOOK_SECRET
from app_orders.utils import *
import logging

logger = logging.getLogger('app_orders')  # will use your JSON config


class GetOrderItemView(generics.ListAPIView):
    queryset = OrderedItem.objects.all()
    serializer_class = OrderedItemSerializer
    permission_classes = [permissions.IsAuthenticated]
    

class CreateOrderView(generics.CreateAPIView):
    """
    View to handle create a new order.
    """
    queryset = Orders.objects.all()
    serializer_class = OrderSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_profile_obj(self) -> Profile:
        """Helper to get the current user's profile."""
        logger.info(f"Looking up profile for user ID: {self.request.user.pk}")
        profile_obj = Profile.objects.get(user=self.request.user)
        logger.info(f"Found profile: {profile_obj.uid}") #profile uid
        return profile_obj
    
    def get_cart(self):
        """Helper to get all active cart items for this profile."""
        profile = self.get_profile_obj()
        logger.info(f"Getting cart items for profile: {profile.uid}")
        return Cart.objects.select_related('profile__user', 'product').filter(profile=profile)

    @method_decorator(helpers.require_idempotency_key(timeout=5000))
    def create(self, request, *args, **kwargs) -> Response:
        """Main method that handles the whole checkout process."""
        logger.info(f"User {request.user.uid} clicked checkout button")
        
        try:
            # 1. Check and validate incoming request data
            
            order_serializer = cast(OrderSerializer, self.get_serializer(data=request.data))
            order_serializer_data = helpers.validated_dict(serializer= order_serializer)
            payment_mode = order_serializer_data.get('payment_mode')

            amount, products_id = OrderCreationService.get_amount_from_cart(cart= self.get_cart())
            logger.info(f"Validated order amount: INR {amount}")  
            order_id = None # for offline (will become order id for online)

            if payment_mode == 'online':
                #3. Call Razorpay API 
                logger.info("Calling Razorpay API to create an order...")
                razorpay_order = OrderCreationService.create_razorpay_order(amount=amount)
                order_id = razorpay_order.get('id')
                logger.info(f"Razorpay order created successfully. ID: {order_id}")

            with transaction.atomic():
                #lock products whose stock will be deduct
                locked_products = Product.objects.select_for_update().filter(uid__in = products_id)
                if len(locked_products) != len(products_id):
                    return Response({"msg": "Some products are no longer available"}, status=status.HTTP_400_BAD_REQUEST)

                #2. check if stock of product is available
                is_stock = OrderCreationService.is_cart_products_stock_available(cart = self.get_cart())

                if is_stock:
                    # 4. Save everything to the database safely
                    logger.info("Starting database transaction...")
                    profile = self.get_profile_obj()
                    
                    # Create the main Order record
                    logger.info("Saving main Order record to database...")
                    order = cast(Orders, order_serializer.save(consumer=profile, razorpay_order_id=order_id, amount = amount))
                    logger.debug(f"Saved Order ID: {order.uid}")

                    # Move items from Cart format into OrderedItem format
                    logger.info("Converting cart items into ordered items data...")
                    product_data = OrderCreationService.get_products_from_cart(cart= self.get_cart(), order=order)
                    
                    logger.info(f"Saving {len(product_data)} items to OrderedItem table...")
                    orderitem_serializer = OrderedItemSerializer(data=product_data, many=True)
                    orderitem_serializer.is_valid(raise_exception=True)
                    orderitem_serializer.save()
                    logger.info("All ordered items saved successfully")
                    
                    logger.info("Deducting stock from inventory..")
                    OrderCreationService.deduct_stock(cart= self.get_cart())
                    logger.info("Stock Deducted Successfully!!")

                    if payment_mode == 'offline':
                        # Delete the user's cart since checkout is done
                        logger.info("Deleting items from user's cart...")
                        self.get_cart().delete()
                        logger.info("User cart cleared successfully")

                        return Response(
                            {
                                "message": "order created successfully"
                            },
                            status=status.HTTP_201_CREATED
                        )

                    # 5. If everything worked, send success response to frontend
                    merchant_key = RAZORPAY_TEST_API_KEY
                    logger.info(f"Checkout finished successfully for order: {order_id}")                    
                    helpers.schedule_task(function = expire_stale_orders_task, minutes= 30, order_id = order_id)
                    
                    return Response(
                        {
                            "message": "order created successfully",
                            "data": {"order": razorpay_order, 
                            "order_id": order_id, 
                            "merchant_key": merchant_key}
                        },
                        status=status.HTTP_201_CREATED
                    )
                # return response if stock unavailable
                return Response(
                        {
                            "message": "stock unavailable "
                        },
                        status=status.HTTP_400_BAD_REQUEST
                    )
        
        # Catch normal validation or missing data errors (Bad Requests)
        except (NotFound, ValueError, CreateError, ObjectDoesNotExist) as e:
            logger.exception(str(e))
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        
        # Catch errors specifically sent by the Razorpay SDK
        except (SignatureVerificationError, BadRequestError, ServerError, GatewayError) as e: 
            logger.error(f"Razorpay API error occurred: {e}")
            logger.exception(f"error: {e}")
            return Response({"error": "razorpay error occurred"}, status=status.HTTP_400_BAD_REQUEST)
        
        # Catch unexpected crashes (Server Errors)
        except Exception as e: 
            logger.critical("The checkout crashed due to an unhandled system error")
            sentry_sdk.capture_exception(e)
            logger.exception(e)
            return Response(
                {"error": "server error occured"}, 
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )        
    
class VerifyPaymentView(generics.CreateAPIView):
    """
    View to confirm Razorpay payment signatures and update order records.
    """
    serializer_class = PaymentSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_profile_obj(self) -> Profile:
        """Helper to get the current user's profile."""
        logger.info(f"Looking up profile for user Primary Key: {self.request.user.pk}")
        profile_obj = Profile.objects.get(user=self.request.user)
        logger.debug(f"Found profile: {profile_obj.uid}")
        return profile_obj

    def get_order_obj(self):
        """Helper to fetch all orders belonging to this user."""
        profile_obj = self.get_profile_obj()
        orders = Orders.objects.filter(consumer=profile_obj)
        logger.info(f"Found {orders.count()} order records for profile: {profile_obj.uid}")
        return orders
    
    @method_decorator(helpers.require_idempotency_key(timeout=10))
    def post(self, request) -> Response:
        """Handles incoming checkout payment verification confirmation."""
        logger.info(f"User {request.user.pk} submitted payment signature verification")
        
        try:
            # 1. validate the Razorpay Order ID from the request
            razor_order_id_serializer = RazorOrderIdSerializer(data={"razorpay_order_id": request.data.get("razorpay_order_id")})
            logger.info("Received payment verification request for Razorpay order ID: %s", request.data.get("razorpay_order_id"))
            razor_order_id_serializer.is_valid(raise_exception=True)
            razor_order_id_serializer_data = helpers.validated_dict(razor_order_id_serializer)
            order_id = razor_order_id_serializer_data.get("razorpay_order_id")
            order_obj = self.get_order_obj().filter(razorpay_order_id=order_id).first()

            if order_obj is None:
                return Response({"error": "Order not found"}, status=status.HTTP_400_BAD_REQUEST)

            server_razorpay_orderid = order_obj.razorpay_order_id

            
            # 2. get and validate signature payload items from request
            payment_serializer = cast(PaymentSerializer, self.get_serializer(data=request.data))    
            payment_serializer.is_valid(raise_exception=True)
            payment_serializer_data = helpers.validated_dict(payment_serializer)
            payment_id = payment_serializer_data.get("razorpay_payment_id")
            signature = payment_serializer_data.get("razorpay_signature")
            
            # 3. Security Check: Call Razorpay SDK utility to authenticate the digital signature
            logger.info("Verifying payload signature using Razorpay Client...")
            razorpay_client.utility.verify_payment_signature({
                "razorpay_order_id": server_razorpay_orderid,
                "razorpay_payment_id": payment_id,
                "razorpay_signature": signature
            })
            logger.info("Signature verification passed.")


            # Look up if this payment item transaction row was created earlier
            with transaction.atomic():
                # Lock this order so concurrent requests cannot process it simultaneously.
                order_obj = self.get_order_obj().select_for_update().get(razorpay_order_id=order_id)

                # Look for an existing record for this Razorpay payment.
                payment_obj = Payment.objects.select_for_update().filter(razorpay_payment_id=payment_id).first()

                if payment_obj:
                    # A payment ID must never be reused for a different order.
                    if payment_obj.order_id != order_obj.pk:
                        return Response({"error": "Payment does not belong to this order"}, status=status.HTTP_400_BAD_REQUEST)

                    # Only terminal payment states should be treated as already processed.
                    if payment_obj.payment_status in (Payment.Status.CAPTURED, Payment.Status.FAILED, Payment.Status.REFUNDED):
                        return Response({"message": "Payment already processed"}, status=status.HTTP_202_ACCEPTED)

                    # Reuse the existing CREATED payment record.
                    payment = payment_obj

                else:
                    # Create a payment record only when one doesn't already exist.
                    payment = payment_serializer.save(order=order_obj, razorpay_payment_id=payment_id, payment_status=Payment.Status.CREATED)
                
            # 4. Request the direct transaction state status explicitly from Razorpay servers
            logger.info(f"Fetching current payment status from remote server for: {payment_id}")
            payment_status = razorpay_client.payment.fetch(payment_id)
            current_status = payment_status.get("status")
            logger.info(f"Remote server returned current transaction state status: {current_status}")

            # 5. Handle Action: Success Workflow
            if current_status == "captured":

                #if order is expired
                if order_obj.order_status == "expired":
                    OrderCreationService.refund_expired_order_payment(razorpay_payment_id=payment_id)

                    return Response({"message": "Order expired. Refund processing initiated."}, status=status.HTTP_202_ACCEPTED)

                #if order is not expired
                elif order_obj.order_status == 'not_paid':
                    logger.info(f"Payment capture confirmed. Updating tracking rows to PAID for Order: {order_obj.uid}")
                    OrderCreationService.process_order_payment(order=order_obj, payment=payment, payment_status="captured")
                    return Response({"message": "order payment is done successfully"}, status=status.HTTP_202_ACCEPTED)
            
                #if order expired
            
            # 6. Handle Action: Failure Reversion Workflow
            elif current_status == "failed":
                logger.warning(
                    f"Payment failed for payment ID: {payment_id}. Restoring inventory and cart.")

                OrderCreationService.restore_failed_order(order=order_obj, payment=payment)

                return Response({"message": "Payment failed. Items restored to cart."}, status=status.HTTP_400_BAD_REQUEST)
            
            # Edge case if status returns something unexpected like 'authorized' or 'refunded'
            else:
                logger.error(f"Unexpected payment status state flagged by remote gateway server: {current_status}")
                return Response({"error": f"Unhandled transaction state: {current_status}"}, status=status.HTTP_400_BAD_REQUEST)
            
        # Catch lookup failures (e.g., user tries verifying an order they don't own)
        except (NotFound, Orders.DoesNotExist) as e:
            logger.warning(f"Order or resource access failure flagged during verification processing: {str(e)}")
            logger.exception(e)
            return Response({"error": "payment failed"}, status=status.HTTP_400_BAD_REQUEST)
            
        # Catch network/signature payload errors raised directly by Razorpay SDK
        except (SignatureVerificationError, BadRequestError, ServerError, GatewayError) as e: 
            logger.error(f"Razorpay integration exception hit during confirmation checking: {e}")
            logger.exception(f"error: {e}")
            return Response({"error": "razorpay error occurred"}, status=status.HTTP_400_BAD_REQUEST)
            
        # Catch unexpected code crashes
        except Exception as e:
            logger.critical("Critical backend code failure hit during verification processing lifecycle")
            logger.exception(e)
            return Response({"error": "payment failed. some server error occured"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

class RazorpayWebhookAPIView(views.APIView):
    """
    Webhook view that listens to background events sent directly by Razorpay servers.
    """
    # Webhooks must be AllowAny because Razorpay servers don't have user tokens
    permission_classes = [permissions.AllowAny]

    def get_order_obj(self, rz_order_id: str) -> Orders:
        """Helper to find an order using its Razorpay order ID string."""
        logger.info(f"Webhook searching for order matching: {rz_order_id}")
        order_obj = Orders.objects.get(razorpay_order_id=rz_order_id)
        logger.debug(f"Found order instance: {order_obj.uid}")
        return order_obj

    def post(self, request, *args, **kwargs) -> Response:
        """Processes incoming event payloads sent by Razorpay."""

        # 1. Read the raw request body and webhook signature.
        body = request.body
        signature = request.headers.get("X-Razorpay-Signature")

        if not signature:
            logger.warning("Razorpay webhook received without a signature.")
            return Response({"error": "Missing webhook signature"}, status=status.HTTP_400_BAD_REQUEST)

        # 2. Decode the request body safely.
        try:
            body_str = body.decode("utf-8")
        except UnicodeDecodeError:
            return Response({"error": "Invalid webhook payload encoding"}, status=status.HTTP_400_BAD_REQUEST)

        # 3. Verify the signature before trusting the payload.
        try:
            razorpay_client.utility.verify_webhook_signature(body_str, signature, RAZORPAY_WEBHOOK_SECRET)
        except SignatureVerificationError:
            logger.warning("Razorpay webhook signature verification failed.")
            return Response({"error": "Invalid webhook signature"}, status=status.HTTP_400_BAD_REQUEST)

        # 4. Parse and validate the JSON payload.
        try:
            data = json.loads(body_str)
        except (json.JSONDecodeError, TypeError):
            return Response({"error": "Invalid JSON payload"}, status=status.HTTP_400_BAD_REQUEST)

        if not isinstance(data, dict):
            return Response({"error": "Invalid webhook payload structure"}, status=status.HTTP_400_BAD_REQUEST)

        event = data.get("event")
        logger.info("Received Razorpay webhook event: %s", event)

        payload = data.get("payload")

        if not isinstance(event, str) or not isinstance(payload, dict):
            return Response({"error": "Invalid webhook payload structure"}, status=status.HTTP_400_BAD_REQUEST)

        # 5. Acknowledge events this endpoint does not process.
        if event not in ("order.paid", "payment.failed"):
            logger.info("Acknowledging unhandled Razorpay event: %s", event)
            return Response({"message": "Webhook event acknowledged"}, status=status.HTTP_200_OK)

        # 6. Safely extract the order and payment entities.
        order_data = payload.get("order")
        payment_data = payload.get("payment")

        if not isinstance(payment_data, dict):
            return Response({"error": "Invalid payment payload structure"}, status=status.HTTP_400_BAD_REQUEST)

        payment_entity = payment_data.get("entity")

        if not isinstance(payment_entity, dict):
            return Response({"error": "Invalid payment entity structure"}, status=status.HTTP_400_BAD_REQUEST)

        order_id = None

        if isinstance(order_data, dict):
            order_entity = order_data.get("entity")

            if isinstance(order_entity, dict):
                order_id = order_entity.get("id")

        # payment.failed events can provide the order ID through the payment entity.
        if not order_id:
            order_id = payment_entity.get("order_id")

        payment_id = payment_entity.get("id")

        if not order_id:
            return Response({"error": "Missing Razorpay order ID"}, status=status.HTTP_400_BAD_REQUEST)

        if not payment_id:
            return Response({"error": "Missing Razorpay payment ID"}, status=status.HTTP_400_BAD_REQUEST)

        # 7. Validate the Razorpay order ID before querying the database.
        order_id_serializer = RazorOrderIdSerializer(data={"razorpay_order_id": order_id})
        order_id_serializer.is_valid(raise_exception=True)
        order_id = helpers.validated_dict(order_id_serializer).get("razorpay_order_id")

        # 8. Validate the payment ID without triggering PaymentSerializer's uniqueness check.
        payment_id_serializer = RazorpayPaymentIdSerializer(data={"razorpay_payment_id": payment_id})
        payment_id_serializer.is_valid(raise_exception=True)
        payment_id = helpers.validated_dict(payment_id_serializer).get("razorpay_payment_id")

        # 9. Lock the order and check for an existing payment.
        with transaction.atomic():
            order = Orders.objects.select_for_update().get(razorpay_order_id=str(order_id))

            payment_obj = Payment.objects.select_for_update().filter(razorpay_payment_id=payment_id).first()

            if payment_obj:
                # A payment ID must not be reused for another order.
                if payment_obj.order_id != order.pk:
                    return Response({"error": "Payment does not belong to this order"}, status=status.HTTP_400_BAD_REQUEST)

                # Do not process an already completed payment again.
                if payment_obj.payment_status in (Payment.Status.CAPTURED, Payment.Status.FAILED, Payment.Status.REFUNDED):
                    logger.info("Payment %s already processed. Ignoring duplicate webhook.", payment_id)
                    return Response({"message": "Payment already processed"}, status=status.HTTP_200_OK)

                # Reuse an existing CREATED payment record.
                payment = payment_obj

            else:
                # Create a payment record only when this payment ID does not exist.
                payment_serializer = PaymentSerializer(data={"razorpay_payment_id": payment_id})
                payment_serializer.is_valid(raise_exception=True)
                payment = cast(Payment, payment_serializer.save(order=order, payment_status=Payment.Status.CREATED))

        # 10. Process a successful payment event.
        if event == "order.paid":
            logger.info("Processing successful payment for order %s.", order.uid)

            if order.order_status == "expired":
                logger.warning("Payment received for expired order %s. Initiating refund.", order.uid)
                OrderCreationService.refund_expired_order_payment(razorpay_payment_id=payment_id)
                return Response({"message": "Got payment for expired order, refund is initiated"}, status=status.HTTP_202_ACCEPTED)

            if order.order_status == "not_paid":
                OrderCreationService.process_order_payment(order=order, payment=payment, payment_status="captured")
                return Response({"message": "order payment is done successfully"}, status=status.HTTP_202_ACCEPTED)

            logger.error("Unexpected order status for order %s: %s", order.uid, order.order_status)
            return Response({"error": "Unexpected order state"}, status=status.HTTP_400_BAD_REQUEST)

        # 11. Restore inventory and cart after a failed payment.
        if event == "payment.failed":
            logger.warning("Payment %s failed. Restoring order %s.", payment_id, order.uid)

            OrderCreationService.restore_failed_order(order=order, payment=payment)

            logger.info("Failed order %s restoration completed.", order.uid)
            return Response({"message": "Payment failure processed"}, status=status.HTTP_200_OK)

        return Response({"message": "Webhook event acknowledged"}, status=status.HTTP_200_OK)
