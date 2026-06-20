import logging
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.http import JsonResponse
from django.views.decorators.http import require_http_methods
from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.exceptions import ValidationError, NotFound
import json

from django.conf import settings

from .models import Order, Payment, AuditLog, PaymentStatus
from .serializers import (
    CreateOrderSerializer,
    OrderSerializer,
    PaymentSerializer,
    PayUWebhookSerializer,
    AuditLogSerializer,
)
from .services import OrderService, PayUService, publish_event

logger = logging.getLogger(__name__)


class OrderViewSet(viewsets.ModelViewSet):
    """ViewSet do zarządzania zamówieniami"""

    queryset = Order.objects.all()
    serializer_class = OrderSerializer

    def get_serializer_class(self):
        if self.action == 'create':
            return CreateOrderSerializer
        return OrderSerializer

    def create(self, request, *args, **kwargs):
        """POST /api/orders/ - Tworzenie nowego zamówienia"""
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
            customer_ip = forwarded_for.split(',')[0].strip() if forwarded_for else request.META.get('REMOTE_ADDR', '127.0.0.1')

            appointment_id = serializer.validated_data['appointment_id']
            order_service = OrderService()

            # Reuse existing pending order for the same appointment instead of creating a duplicate.
            existing_order = Order.objects.filter(
                appointment_id=appointment_id,
                status__in=['PENDING', 'RESERVED'],
            ).select_related('payment').first()

            if existing_order:
                payment = getattr(existing_order, 'payment', None)
                payu_resp = (payment.payu_response or {}) if payment else {}
                redirect_url = payu_resp.get('redirectUri')

                # If we have a valid redirect URL reuse it; otherwise re-initiate payment
                if redirect_url:
                    data = OrderSerializer(existing_order).data
                    data['redirect_url'] = redirect_url
                    return Response(data, status=status.HTTP_200_OK)

                # Re-initiate payment for existing order (previous attempt had no redirect)
                new_payment = order_service.initiate_payment(
                    existing_order, customer_ip=customer_ip,
                    buyer_email=serializer.validated_data.get('buyer_email', ''),
                    buyer_first_name=serializer.validated_data.get('buyer_first_name', ''),
                    buyer_last_name=serializer.validated_data.get('buyer_last_name', ''),
                )
                data = OrderSerializer(existing_order).data
                payu_resp = new_payment.payu_response or {}
                data['redirect_url'] = payu_resp.get('redirectUri')
                return Response(data, status=status.HTTP_200_OK)
            order = order_service.create_order(
                appointment_id=appointment_id,
                patient_id=serializer.validated_data['patient_id'],
                amount=serializer.validated_data['amount'],
                currency=serializer.validated_data.get('currency', 'PLN'),
                description=serializer.validated_data['description'],
            )

            payment = order_service.initiate_payment(
                order, customer_ip=customer_ip,
                buyer_email=serializer.validated_data.get('buyer_email', ''),
                buyer_first_name=serializer.validated_data.get('buyer_first_name', ''),
                buyer_last_name=serializer.validated_data.get('buyer_last_name', ''),
            )

            response_serializer = OrderSerializer(order)
            data = response_serializer.data
            payu_resp = payment.payu_response or {}
            data['redirect_url'] = payu_resp.get('redirectUri')
            return Response(data, status=status.HTTP_201_CREATED)

        except Exception as e:
            logger.error(f"Error creating order: {str(e)}")
            return Response(
                {'error': str(e)},
                status=status.HTTP_400_BAD_REQUEST
            )

    def retrieve(self, request, *args, **kwargs):
        """GET /api/orders/{id}/ - Pobieranie szczegółów zamówienia"""
        return super().retrieve(request, *args, **kwargs)

    def list(self, request, *args, **kwargs):
        """GET /api/orders/ - Lista zamówień"""
        patient_id = request.query_params.get('patient_id')

        queryset = self.get_queryset()
        if patient_id:
            queryset = queryset.filter(patient_id=patient_id)

        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)

    @action(detail=True, methods=['get'])
    def audit_logs(self, request, pk=None):
        """GET /api/orders/{id}/audit_logs/ - Historia zmian zamówienia"""
        try:
            order = self.get_object()
            audit_logs = order.audit_logs.all()
            serializer = AuditLogSerializer(audit_logs, many=True)
            return Response(serializer.data)
        except Order.DoesNotExist:
            return Response(
                {'error': 'Order not found'},
                status=status.HTTP_404_NOT_FOUND
            )


class PaymentViewSet(viewsets.ModelViewSet):
    """ViewSet do zarządzania płatościami"""

    queryset = Payment.objects.all()
    serializer_class = PaymentSerializer

    def retrieve(self, request, *args, **kwargs):
        """GET /api/payments/{id}/ - Pobieranie szczegółów płatności"""
        return super().retrieve(request, *args, **kwargs)

    def list(self, request, *args, **kwargs):
        """GET /api/payments/ - Lista płatności"""
        status_filter = request.query_params.get('status')

        queryset = self.get_queryset()
        if status_filter:
            queryset = queryset.filter(payu_status=status_filter)

        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)

    @action(detail=True, methods=['post'])
    def refund(self, request, pk=None):
        """POST /api/payments/payments/{id}/refund/ - Zwrot płatności"""
        payment = self.get_object()

        if payment.payu_status != 'COMPLETED':
            return Response(
                {'error': f'Nie można zwrócić płatności o statusie {payment.payu_status}'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            payu_service = PayUService()
            payu_service.refund_order(payment)

            old_status = payment.payu_status
            payment.payu_status = 'REFUNDED'
            payment.save()

            from .models import PaymentStatus, AuditLog
            PaymentStatus.objects.create(
                payment=payment,
                old_status=old_status,
                new_status='REFUNDED',
                reason='Zwrot zainicjowany przez system',
            )
            AuditLog.objects.create(
                action='PAYMENT_REFUND_INITIATED',
                actor_type='SYSTEM',
                payment=payment,
                order=payment.order,
                details={'initiated_by': str(request.user) if request.user.is_authenticated else 'api'},
            )

            return Response({'status': 'refund initiated'})

        except Exception as e:
            logger.error(f"Refund failed for payment {pk}: {e}")
            return Response({'error': str(e)}, status=status.HTTP_502_BAD_GATEWAY)

    @action(detail=True, methods=['get'])
    def audit_logs(self, request, pk=None):
        """GET /api/payments/{id}/audit_logs/ - Historia zmian płatności"""
        try:
            payment = self.get_object()
            audit_logs = payment.audit_logs.all()
            serializer = AuditLogSerializer(audit_logs, many=True)
            return Response(serializer.data)
        except Payment.DoesNotExist:
            return Response(
                {'error': 'Payment not found'},
                status=status.HTTP_404_NOT_FOUND
            )


@csrf_exempt
@require_http_methods(["POST"])
def payu_webhook(request):
    """POST /api/payments/webhook - Webhook z PayU do potwierdzenia płatności"""

    logger.info("PayU webhook received")

    try:
        # Parsowanie żądania
        request_body = request.body.decode('utf-8')
        webhook_data = json.loads(request_body)

        # Weryfikacja sygnatury — pomijana w trybie DEBUG (lokalny dev bez publicznego URL)
        signature = request.headers.get('OpenPayU-Signature', '')
        payu_service = PayUService()

        if not settings.DEBUG and not payu_service.verify_webhook_signature(request_body, signature):
            logger.warning("Invalid webhook signature")
            return JsonResponse({'status': 'ERROR'}, status=status.HTTP_401_UNAUTHORIZED)

        # Walidacja struktury
        serializer = PayUWebhookSerializer(data=webhook_data)
        serializer.is_valid(raise_exception=True)

        # Pobranie zamówienia z PayU
        payu_order = webhook_data.get('order', {})
        payu_order_id = payu_order.get('orderId')
        order_status = payu_order.get('orderStatus')

        logger.info(f"Processing webhook for PayU order: {payu_order_id}, status: {order_status}")

        # Znalezienie płatności w naszej bazie
        try:
            payment = Payment.objects.get(payu_order_id=payu_order_id)
        except Payment.DoesNotExist:
            logger.error(f"Payment not found for PayU order: {payu_order_id}")
            return JsonResponse({'status': 'ERROR'}, status=status.HTTP_404_NOT_FOUND)

        # Przetworzenie statusu
        order_service = OrderService()

        if order_status == 'COMPLETED':
            order_service.complete_payment(payment, webhook_data)
            return JsonResponse({'status': 'OK'})

        elif order_status in ['FAILED', 'CANCELED']:
            order_service.fail_payment(payment, webhook_data, reason=order_status)
            return JsonResponse({'status': 'OK'})

        else:
            logger.info(f"Unhandled order status: {order_status}")
            return JsonResponse({'status': 'OK'})

    except json.JSONDecodeError as e:
        logger.error(f"Invalid JSON in webhook: {str(e)}")
        return JsonResponse({'status': 'ERROR'}, status=status.HTTP_400_BAD_REQUEST)

    except Exception as e:
        logger.error(f"Webhook processing error: {str(e)}")
        return JsonResponse({'status': 'ERROR'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@csrf_exempt
@require_http_methods(["POST"])
def refund_appointment(request):
    """POST /api/payments/refund  {appointment_id}

    Internal endpoint used by schedule-service when a *paid* visit is cancelled.
    Finds the completed payment for the appointment's order and issues a PayU refund.
    Authenticated with the shared internal token.
    """
    if request.headers.get('X-Internal-Token') != settings.INTERNAL_SHARED_TOKEN:
        return JsonResponse({'error': 'forbidden'}, status=status.HTTP_403_FORBIDDEN)
    try:
        data = json.loads(request.body.decode('utf-8') or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'invalid json'}, status=status.HTTP_400_BAD_REQUEST)

    appointment_id = data.get('appointment_id')
    if not appointment_id:
        return JsonResponse({'error': 'appointment_id required'}, status=status.HTTP_400_BAD_REQUEST)

    payment = (
        Payment.objects.filter(order__appointment_id=appointment_id, payu_status='COMPLETED')
        .order_by('-created_at')
        .first()
    )
    if not payment:
        return JsonResponse({'status': 'no completed payment to refund'})

    try:
        PayUService().refund_order(payment)
        old_status = payment.payu_status
        payment.payu_status = 'REFUNDED'
        payment.save()
        PaymentStatus.objects.create(
            payment=payment, old_status=old_status, new_status='REFUNDED',
            reason='Zwrot po anulowaniu wizyty',
        )
        AuditLog.objects.create(
            action='PAYMENT_REFUND_INITIATED', actor_type='SYSTEM',
            payment=payment, order=payment.order,
            details={'appointment_id': str(appointment_id)},
        )
        publish_event('payment.refunded', {
            'appointment_id': str(appointment_id),
            'patient_id': str(payment.order.patient_id),
            'payment_id': str(payment.id),
            'order_id': str(payment.order.id),
        })
        return JsonResponse({'status': 'refund initiated'})
    except Exception as e:
        logger.error(f"Refund by appointment {appointment_id} failed: {e}")
        return JsonResponse({'error': str(e)}, status=status.HTTP_502_BAD_GATEWAY)


@csrf_exempt
@require_http_methods(["POST"])
def create_order_with_token(request):
    """POST /api/payments/orders/token/ - Create PayU order using Secure Form card token.

    Accepts card_token from PayU JS SDK tokenize() — no redirect needed, payment
    is processed inline and result returned immediately.
    """
    try:
        data = json.loads(request.body.decode('utf-8'))
    except json.JSONDecodeError:
        return JsonResponse({'error': 'invalid json'}, status=400)

    required = ['appointment_id', 'patient_id', 'amount', 'card_token']
    for field in required:
        if not data.get(field):
            return JsonResponse({'error': f'{field} is required'}, status=400)

    forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
    customer_ip = forwarded_for.split(',')[0].strip() if forwarded_for else request.META.get('REMOTE_ADDR', '127.0.0.1')

    try:
        order_service = OrderService()
        appointment_id = data['appointment_id']

        existing_order = Order.objects.filter(
            appointment_id=appointment_id,
            status__in=['PENDING', 'RESERVED'],
        ).select_related('payment').first()

        if existing_order:
            order = existing_order
        else:
            order = order_service.create_order(
                appointment_id=appointment_id,
                patient_id=data['patient_id'],
                amount=data['amount'],
                currency=data.get('currency', 'PLN'),
                description=data.get('description', 'Wizyta lekarska'),
            )

        payu_service = PayUService()
        payu_response = payu_service.create_order_with_token(
            order, data['card_token'], customer_ip,
            buyer_email=data.get('buyer_email', ''),
            buyer_first_name=data.get('buyer_first_name', ''),
            buyer_last_name=data.get('buyer_last_name', ''),
        )

        payu_order_id = payu_response.get('orderId')
        order_status = payu_response.get('status', {}).get('statusCode', '')

        payment, _ = Payment.objects.get_or_create(
            order=order,
            defaults={
                'payu_order_id': payu_order_id,
                'amount': order.amount,
                'currency': order.currency,
                'payu_status': 'PENDING',
                'payu_response': payu_response,
            }
        )

        if order_status == 'SUCCESS':
            order_service.complete_payment(payment, payu_response)
            return JsonResponse({'status': 'COMPLETED', 'order_id': str(order.id)})

        return JsonResponse({
            'status': order_status,
            'order_id': str(order.id),
            'payu_order_id': payu_order_id,
        })

    except Exception as e:
        logger.error(f"create_order_with_token error: {e}")
        return JsonResponse({'error': str(e)}, status=400)


@require_http_methods(["GET"])
def health_check(request):
    """GET /api/health - Health check endpoint"""
    return JsonResponse({'status': 'OK', 'service': 'payment-service'})

