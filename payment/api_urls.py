from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .views import OrderViewSet, PaymentViewSet, payu_webhook, refund_appointment, health_check, create_order_with_token

router = DefaultRouter()
router.register(r'orders', OrderViewSet, basename='order')
router.register(r'payments', PaymentViewSet, basename='payment')

urlpatterns = [
    # Custom endpoints before router.urls so DRF router doesn't treat 'token' as a pk
    path('orders/token/', create_order_with_token, name='create-order-with-token'),
    path('', include(router.urls)),
    path('webhook', payu_webhook, name='payu-webhook'),
    path('refund', refund_appointment, name='refund-appointment'),
    path('health', health_check, name='health-check'),
]

