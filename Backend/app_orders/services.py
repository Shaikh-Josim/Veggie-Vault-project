import logging
import time
from datetime import timedelta
from uuid import UUID
from decimal import Decimal
from typing import cast, Dict, Any, Iterable

import razorpay
from razorpay.errors import ServerError, GatewayError, BadRequestError, SignatureVerificationError

from django.db import transaction
from django.db.models import F
from django.utils import timezone
from django.core.exceptions import ObjectDoesNotExist

from base.exceptions import NotFound, CreateError, UpdateError
from VeggieVault.settings import RAZORPAY_TEST_API_KEY, RAZORPAY_TEST_KEY_SECRET
from app_orders.models import Orders, Payment, Cart, OrderedItem, Product, Refund


logger = logging.getLogger('app_orders')

# Set up the Razorpay client configuration globally
razorpay_client: Any = razorpay.Client(auth=(RAZORPAY_TEST_API_KEY, RAZORPAY_TEST_KEY_SECRET))

class OrderCreationService:
    """
    Service layer class containing core business actions for order processing,
    payment tracking, and error recovery workflow rollbacks.
    """

    @staticmethod
    def create_razorpay_order(amount: float) -> Dict[str, Any]:
        """
        Talks to Razorpay to initialize a unique payment transaction instance.
        """
        try:
            logger.info("Entering razorpay order creation service")
            if not amount:
                raise NotFound("Amount is required to create razorpay order")

            # Razorpay expects amounts in paise (multiply by 100)
            razorpay_order = razorpay_client.order.create({
                "amount": int(amount * 100),
                "currency": "INR",
                "payment_capture": '1',
            })

            logger.info(f"Razorpay order created successfully with ID: {razorpay_order['id']}")
            logger.info("Leaving razorpay order service")
            return razorpay_order
        except Exception as e:
            logger.exception(str(e))
            raise CreateError("Razorpay order creation failed")


    @staticmethod
    def refund_expired_order_payment(razorpay_payment_id: Any):
        """
        Initiates or safely retries a full refund for a Razorpay payment.

        - Reuses the same refund UUID as the idempotency key after an
        uncertain API outcome.
        - Reconciles an existing PENDING refund instead of creating
        another refund request.
        - Does not automatically retry a definitively FAILED refund.
        - Updates payment status when Razorpay confirms processing.
        """
        try:
            logger.info("Entering refund service...")

            if not razorpay_payment_id:
                raise NotFound("Payment ID is required to initiate refund")

            # STEP 1: Find and lock the payment and its existing refunds.
            with transaction.atomic():
                payment_obj = Payment.objects.select_for_update().get(
                    razorpay_payment_id=razorpay_payment_id
                )

                existing_refunds = list(
                    Refund.objects.select_for_update()
                    .filter(payment=payment_obj)
                    .order_by("-created_at")
                )

                # A processed refund must never be submitted again.
                if any(
                    refund.refund_status == Refund.Status.PROCESSED
                    for refund in existing_refunds
                ):
                    logger.info("Refund has already been processed.")
                    return

                # STEP 2: Check for an existing pending refund first.
                pending_refund = next(
                    (
                        refund for refund in existing_refunds
                        if refund.refund_status == Refund.Status.PENDING
                    ),
                    None
                )

                if pending_refund:
                    refund_obj = pending_refund
                    reconcile_pending_refund = True

                else:
                    reconcile_pending_refund = False

                    # Reuse an initiated refund after an uncertain API outcome.
                    refund_obj = next(
                        (
                            refund for refund in existing_refunds
                            if refund.refund_status == Refund.Status.INITIATED
                        ),
                        None
                    )

                    # Create a new attempt only when no active attempt exists.
                    if refund_obj is None:

                        # A failed refund requires explicit review.
                        if any(
                            refund.refund_status == Refund.Status.FAILED
                            for refund in existing_refunds
                        ):
                            logger.warning(
                                "Previous refund failed. "
                                "Manual review is required before retrying."
                            )
                            return

                        refund_obj = Refund.objects.create(
                            payment=payment_obj,
                            razorpay_refund_id=None,
                            refund_amount=0,
                            refund_status=Refund.Status.INITIATED
                        )

            # STEP 3: Reconcile a pending refund or submit/retry an initiated one.
            if reconcile_pending_refund:

                if not refund_obj.razorpay_refund_id:
                    raise UpdateError(
                        "Pending refund is missing its Razorpay refund ID"
                    )

                # Fetch the existing refund instead of creating another one.
                refund_response = razorpay_client.payment.fetch_refund_id(
                    razorpay_payment_id,
                    refund_obj.razorpay_refund_id
                )

            else:
                # Reuse the same UUID for every retry of this attempt.
                idempotency_key = str(refund_obj.uid)

                # An empty body requests a full refund.
                # Keep the body identical across retries.
                refund_response = razorpay_client.payment.refund(
                    razorpay_payment_id,
                    {},
                    headers={
                        "X-Refund-Idempotency": idempotency_key
                    }
                )

            # STEP 4: Validate Razorpay's response.
            if not isinstance(refund_response, dict):
                raise UpdateError("Invalid response received from Razorpay")

            razorpay_refund_id = refund_response.get("id")
            refund_amount = refund_response.get("amount")
            response_status = refund_response.get("status")

            status_mapping = {
                "processed": Refund.Status.PROCESSED,
                "pending": Refund.Status.PENDING,
                "failed": Refund.Status.FAILED
            }

            if not razorpay_refund_id or refund_amount is None:
                raise UpdateError(
                    "Incomplete refund response received from Razorpay"
                )

            if response_status not in status_mapping:
                raise UpdateError(
                    f"Unknown refund status received: {response_status}"
                )

            # STEP 5: Save the Razorpay response atomically.
            with transaction.atomic():
                locked_payment = Payment.objects.select_for_update().get(
                    uid=payment_obj.uid
                )

                locked_refund = Refund.objects.select_for_update().get(
                    uid=refund_obj.uid
                )

                # Never downgrade an already processed refund.
                if locked_refund.refund_status == Refund.Status.PROCESSED:
                    if locked_payment.payment_status != Payment.Status.REFUNDED:
                        locked_payment.payment_status = Payment.Status.REFUNDED
                        locked_payment.save()

                    return

                locked_refund.razorpay_refund_id = razorpay_refund_id
                locked_refund.refund_amount = refund_amount
                locked_refund.refund_status = status_mapping[response_status]
                locked_refund.save()

                # Update payment only after Razorpay confirms processing.
                if locked_refund.refund_status == Refund.Status.PROCESSED:
                    locked_payment.payment_status = Payment.Status.REFUNDED
                    locked_payment.save()

            logger.info("Leaving refund service successfully.")

        except (NotFound, ValueError, UpdateError):
            raise

        except (
            ServerError,
            GatewayError,
            BadRequestError,
            SignatureVerificationError
        ) as e:
            logger.exception("Razorpay refund operation failed: %s", e)
            raise

        except Exception as e:
            logger.exception("Refund service failed: %s", e)
            raise UpdateError("Failed to refund") from e

    @staticmethod
    def process_order_payment(order: Orders, payment: Payment, payment_status: str):
        """
        Update order and payment statuses safely under database locks.
        """
        try:
            logger.info("Entering order payment status sync service")

            if not order:
                raise NotFound("order not found")

            if not payment:
                raise NotFound("payment not found")

            if payment_status not in ("captured", "failed"):
                logger.warning("Unsupported payment status: %s", payment_status)
                return

            with transaction.atomic():
                # Step 1: Lock the order and payment records.
                locked_order = Orders.objects.select_for_update().get(
                    pk=order.pk
                )

                locked_payment = Payment.objects.select_for_update().get(
                    pk=payment.pk
                )

                # Step 2: Ensure the payment belongs to this order.
                if locked_payment.order_id != locked_order.pk:
                    raise ValueError("Payment does not belong to this order")

                # Step 3: Process successful payment.
                if payment_status == "captured":

                    # Expired orders must go through the refund flow.
                    if locked_order.order_status == "expired":
                        logger.warning(
                            "Cannot mark expired order %s as paid",
                            locked_order.uid
                        )
                        return

                    # Never downgrade a refunded payment.
                    if locked_payment.payment_status == Payment.Status.REFUNDED:
                        logger.info("Payment is already refunded")
                        return

                    locked_payment.payment_status = Payment.Status.CAPTURED
                    locked_payment.save(update_fields=["payment_status"])

                    if locked_order.order_status != "paid":
                        locked_order.order_status = "paid"
                        locked_order.save(update_fields=["order_status"])

                    logger.info(
                        "Order and payment marked as captured successfully"
                    )

                # Step 4: Process failed payment.
                elif payment_status == "failed":

                    # Never downgrade a captured or refunded payment.
                    if locked_payment.payment_status in (
                        Payment.Status.CAPTURED,
                        Payment.Status.REFUNDED,
                    ):
                        logger.info(
                            "Skipping failure update for terminal payment %s",
                            locked_payment.uid
                        )
                        return

                    locked_payment.payment_status = Payment.Status.FAILED
                    locked_payment.save(update_fields=["payment_status"])

                    # Never downgrade paid or expired orders.
                    if locked_order.order_status not in ("paid", "expired"):
                        locked_order.order_status = "not_paid"
                        locked_order.save(update_fields=["order_status"])

                    logger.info(
                        "Payment failure recorded successfully"
                    )

            logger.info("Leaving order payment status sync service")

        except (NotFound, ValueError):
            raise

        except Exception as e:
            logger.exception(
                "Payment status update failed: %s",
                e
            )
            raise CreateError("Payment status update failed") from e

    @staticmethod
    def restore_failed_order(order: Orders, payment: Payment) -> None:
        """
        Record a failed payment and restore stock/cart quantities exactly once.
        Paid and expired orders must never be restocked here.
        """
        try:
            with transaction.atomic():

                # Step 1: Lock the order and payment records.
                locked_order = Orders.objects.select_for_update().get(
                    pk=order.pk
                )

                locked_payment = Payment.objects.select_for_update().get(
                    pk=payment.pk
                )

                # Step 2: Verify payment ownership.
                if locked_payment.order_id != locked_order.pk:
                    raise ValueError("Payment does not belong to this order")

                # Step 3: Never downgrade captured or refunded payments.
                if locked_payment.payment_status in (
                    Payment.Status.CAPTURED,
                    Payment.Status.REFUNDED,
                ):
                    logger.info(
                        "Skipping failed-payment processing for terminal payment %s",
                        locked_payment.uid
                    )
                    return

                # Step 4: Record the failed payment first.
                locked_payment.payment_status = Payment.Status.FAILED
                locked_payment.save(update_fields=["payment_status"])

                # Step 5: Expired/paid orders must not restore inventory again.
                if locked_order.order_status != "not_paid":
                    logger.info(
                        "Skipping inventory restoration for order %s with status %s",
                        locked_order.uid,
                        locked_order.order_status
                    )
                    return

                # Step 6: Lock all pending ordered items.
                # We only need ordered_item_id, so avoid select_related here.
                ordered_items = list(
                    OrderedItem.objects.select_for_update()
                    .filter(
                        order=locked_order,
                        item_status="pending"
                    )
                    .order_by("ordered_item_id")
                )

                if not ordered_items:
                    logger.info(
                        "No pending ordered items to restore for order %s",
                        locked_order.uid
                    )
                    return

                # Step 7: Aggregate quantities for duplicate product rows.
                quantities = {}

                for item in ordered_items:
                    product_id = item.ordered_item_id

                    quantities[product_id] = (
                        quantities.get(product_id, 0) + item.quantity
                    )

                # Step 8: Lock products in a consistent order.
                locked_products = list(
                    Product.objects.select_for_update()
                    .filter(uid__in=quantities.keys())
                    .order_by("uid")
                )

                if len(locked_products) != len(quantities):
                    raise NotFound(
                        "One or more products could not be found for restoration"
                    )

                # Step 9: Restore stock and cart quantities.
                for product in locked_products:
                    quantity = quantities[product.uid]

                    Product.objects.filter(uid=product.uid).update(
                        stock=F("stock") + quantity
                    )

                    cart_item, created = Cart.objects.get_or_create(
                        profile=locked_order.consumer,
                        product=product,
                        defaults={"quantity": quantity},
                    )

                    if not created:
                        Cart.objects.filter(pk=cart_item.pk).update(
                            quantity=F("quantity") + quantity
                        )

                # Step 10: Delete ordered items only after restoration succeeds.
                # Any exception rolls back the entire transaction.
                OrderedItem.objects.filter(
                    pk__in=[item.pk for item in ordered_items]
                ).delete()

                logger.info(
                    "Stock and cart restored successfully for order %s",
                    locked_order.uid
                )

        except (NotFound, ValueError):
            raise

        except Exception as e:
            logger.exception(
                "Failed to restore stock and cart for order %s: %s",
                order.uid,
                e
            )
            raise UpdateError("Failed to restore failed order") from e


    @staticmethod
    def deduct_stock(cart: Iterable[Cart]):
        """
        deduct cart product's quantity from inventory stock.
        """
        try:
            logger.info("Entering deduct stock service")
            logger.info("Arguments validated successfully") if cart else logger.info("Data missing in arguments")

            if not cart:
                raise NotFound("cart not found")

            for item in cart:
                item = cast(Cart, item)
                logger.info(f"product stock before deducting :  {item.product.stock}")
                product = item.product
                product.stock = F('stock') - item.quantity
                #product.stock = product.stock - item.quantity
                product.save()
                #product.refresh_from_db()
                logger.info(f"product stock after deducting :  {product.stock}")

            logger.info("leaving deduct stock service...")
        except ValueError as e:
            raise e
        except Exception as e:
            logger.exception(str(e))
            raise UpdateError("Failed to update stock")

    @staticmethod
    def get_amount_from_cart(cart: Iterable[Cart]) -> tuple[ Decimal, list[UUID]]:
        """
        Takes active cart items and calculates the total price.
        """
        try:
            logger.info("Entering calculate total price of cart's products utility")

            # Check if any required data is missing from the arguments
            logger.info("Arguments validated successfully") if cart else logger.info("Required data missing in arguments")

            if not cart:
                raise NotFound("cart needed to calculate total amount for order")

            #extracting products id from cart
            logger.info(f"Extracting products id...")
            products_id = [item.product.uid for item  in cart]
            logger.info(f"product id extracted \n products_ids: {products_id}")

            amount = Decimal(0)
            # calculating total price
            logger.warning(f"cart {cart}")
            for items in cart:
                items = cast(Cart, items)
                amount += items.total_price

            logger.info(f"Source cart instances: {cart}")
            logger.info(f"Generated products amount-> amount: {amount}")
            logger.info("Leaving cart's products total price utility")

            return amount, products_id

        except ValueError as e:
            raise e
        except Exception as e:
            logger.exception(f"failed to calculate total price of products in cart {e}")
            raise CreateError("failed to calculate total price of products in cart")

    @staticmethod
    def is_cart_products_stock_available(cart: Iterable[Cart]) -> bool:
        """
        Takes active cart items and check if stock available for purchase.
        """
        try:
            logger.info("Entering checking cart's products stock availability..")

            # Check if any required data is missing from the arguments
            logger.info("Arguments validated successfully") if cart else logger.info("Required data missing in arguments")

            if not cart:
                raise NotFound("cart needed to check products stock availability for order")

            # checking stock of products
            logger.info(f"Source cart instances: {cart}")


            for items in cart:
                items = cast(Cart, items)

                stock_available = items.is_stock
                logger.info(f" requested stock quantity: {items.quantity}, product stock: {items.product.stock}")
                logger.info(f"item: {items.product.name}, stock-available: {stock_available}")

                if not stock_available:
                    logger.info("Leaving cart's products total price utility")
                    return stock_available

            return stock_available

        except ValueError as e:
            raise e
        except Exception as e:
            logger.exception(f"failed to check stock availability of products in cart \n{e}")
            raise CreateError("failed to check stock availability of products in cart")

    @staticmethod
    def get_products_from_cart(cart: Iterable[Cart], order: Orders) -> list[Dict[str, Any]]:
        """
        Takes active cart items and converts them into a clean list of
        dictionaries formatted for the OrderedItemSerializer.
        """
        try:
            logger.info("Entering cart data conversion utility")

            # Check if any required data is missing from the arguments
            logger.info("Arguments validated successfully") if order and cart else logger.info("Required data missing in arguments")

            if not cart:
                raise NotFound("cart needed to add products in order")

            if not order:
                raise NotFound("order not found to add products")

            products_data = []
            for items in cart:
                items = cast(Cart, items)
                # Format the data into fields matching the OrderedItem model schema
                products_data.append({
                    'order': order.uid,
                    'product_id': items.product.uid,
                    'quantity': items.quantity,
                    'total_price': items.total_price,
                    'item_status': "pending"
                })

            logger.info(f"Source cart instances: {cart}")
            logger.info(f"Generated product payload -> products: {products_data}")
            logger.info("Leaving cart conversion utility")

            return products_data

        except ValueError as e:
            raise e
        except Exception as e:
            logger.exception(f"Cart conversion failed due to a system error: {e}")
            raise CreateError("Cart conversion failed")

    @staticmethod
    def get_products_from_ordereditem(ordered_items: Iterable[OrderedItem]) -> list[Dict[str, Any]]:
        """
        Takes saved ordered items and converts them back into a clean list
        of dictionaries formatted for the CartSerializer (used during payment rollbacks).
        """
        try:
            logger.info("Entering ordered items data conversion utility")

            # Check if any required data is missing from the arguments
            logger.info("Ordered items found in arguments") if ordered_items else logger.info("Ordered items data missing in arguments")

            if not ordered_items:
                raise NotFound("ordered items not found to add products back to cart")

            products_data = []
            for items in ordered_items:
                items = cast(OrderedItem, items)
                # Format the data into fields matching the Cart model schema
                products_data.append({
                    "profile_id": items.order.consumer.uid,
                    "product_id": items.ordered_item.uid,
                    "quantity": items.quantity
                })

            logger.info(f"Source ordered item instances: {ordered_items}")
            logger.info(f"Generated cart dictionary payload: {products_data}")
            logger.info("Leaving ordered items conversion utility")

            return products_data

        except ValueError as e:
            raise e
        except Exception as e:
            logger.exception(f"failed to prepare products data \n {e}")
            raise CreateError("failed to prepare products data")


    @staticmethod
    def reroll_stock(products: Iterable[Product], data_containing_quantity: Dict[UUID, int]):
        """
        Restore product quantities to inventory stock.
        """
        try:
            logger.info("Entering reroll stock service")

            products = list(products)

            if not products:
                raise NotFound("Products needed to reroll the stock")

            if not data_containing_quantity:
                raise NotFound(
                    "Product quantities are required to restore stock"
                )

            with transaction.atomic():
                # Step 1: Validate every quantity before changing inventory.
                validated_quantities = {}

                for product in products:
                    quantity = data_containing_quantity.get(product.uid)

                    if quantity is None or quantity <= 0:
                        raise ValueError(f"Invalid restoration quantity for product {product.uid}")

                    validated_quantities[product.uid] = quantity

                # Step 2: Update inventory only after validation succeeds.
                for product in products:
                    Product.objects.filter(uid=product.uid).update(stock=F("stock") + validated_quantities[product.uid])

            logger.info("Stock restoration completed successfully")

        except (NotFound, ValueError):
            raise
        except Exception as e:
            logger.exception("Failed to restore product stock: %s", e)
            raise UpdateError("Failed to update stock")

    @staticmethod
    def expire_stale_orders(order_id: str):
        """
        Set Orders status as Expired in Database to handle ghost orders.
        """
        try:

            logger.info("Entering expire stale orders service")

            current_time = timezone.now()
            with transaction.atomic():

                # 1. filter objs which are 30 min olders ("representing orders were left and wasnt paid") and make order status as expired
                order_obj = cast(Orders, Orders.objects.select_for_update().filter(razorpay_order_id = order_id, order_status = 'not_paid', payment_mode = 'online', created_at__lt = current_time - timedelta(minutes= 30)).first())
                if not order_obj:
                    logger.info("No eligible unpaid order found for expiration: %s", order_id)
                    return

                logger.info("Found stale order for expiration: %s", order_obj.uid)
                order_obj.order_status = 'expired'
                order_obj.save()

                # 2. fetch items which were ordered 10 min ago and make them expired
                ordered_items_objs = list(OrderedItem.objects.select_for_update().filter(order_id=order_obj.uid, item_status="pending"))
                if not ordered_items_objs:
                    logger.info("No pending ordered items found for stale order %s", order_obj.uid)
                    return

                for item in ordered_items_objs:
                    item.item_status = 'expired'

                OrderedItem.objects.bulk_update( ordered_items_objs, fields=['item_status'], batch_size=500 )

                # 3. restock products for expired order,
                #   -> get products details using ordered items,
                #   -> lock and update stock value of products
                extracted_products_data = OrderCreationService.get_products_from_ordereditem(ordered_items= ordered_items_objs)
                products_data: Dict[UUID, int] = {}

                for product in extracted_products_data:
                    product_id = product.get("product_id")
                    quantity = product.get("quantity", 0)

                    products_data[product_id] = (products_data.get(product_id, 0) + quantity)
                products_id = list(products_data.keys())

                locked_products = list(Product.objects.select_for_update().filter(uid__in=products_id).order_by("uid"))

                if len(locked_products) != len(products_id):
                    raise NotFound("One or more products could not be found for stock restoration")

                logger.info("All required products are locked for stock restoration")

                OrderCreationService.reroll_stock(locked_products, products_data)

            logger.info("leaving expire stale orders service")

        except ValueError as e:
            raise e
        except Exception as e:
            logger.exception(f"failed to prepare products data \n {e}")
            raise CreateError("failed to prepare products data")

