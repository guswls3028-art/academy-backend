# apps/domains/attendance/urls.py

from rest_framework.routers import DefaultRouter
from django.urls import path
from .class_alert_views import ClassAlertView, ClassAlertActionView
from .views import AttendanceViewSet
from .qr_views import AttendanceQrPointViewSet

router = DefaultRouter()
router.register(r"attendance-qr", AttendanceQrPointViewSet, basename="attendance-qr")
router.register(
    r"attendance",
    AttendanceViewSet,
    basename="lecture-attendance",
)

urlpatterns = [
    path("weekly-guide/<int:session_id>/attendance/", ClassAlertView.as_view()),
    path("weekly-guide/<int:session_id>/attendance/preview/", ClassAlertActionView.as_view()),
    path("weekly-guide/<int:session_id>/attendance/confirm/", ClassAlertActionView.as_view(confirm=True)),
] + router.urls
