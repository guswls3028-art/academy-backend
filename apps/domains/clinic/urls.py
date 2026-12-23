# PATH: apps/domains/clinic/urls.py

from django.urls import path
from rest_framework.routers import DefaultRouter
from .views.booking_prompt import BookingPromptView
from .views.schedule_commands import ScheduleCommandConfirmView, ScheduleCommandPreviewView
from .views import (
    SessionViewSet,
    ParticipantViewSet,
    TestViewSet,
    SubmissionViewSet,
    ClinicSettingsView,
    StudentClinicIdcardView,
)

router = DefaultRouter()
router.register("sessions", SessionViewSet, basename="clinic-session")
router.register("participants", ParticipantViewSet, basename="clinic-participant")
router.register("tests", TestViewSet, basename="clinic-test")
router.register("submissions", SubmissionViewSet, basename="clinic-submission")

urlpatterns = [
    path("schedule-commands/preview/", ScheduleCommandPreviewView.as_view(), name="clinic-schedule-preview"),
    path("schedule-commands/confirm/", ScheduleCommandConfirmView.as_view(), name="clinic-schedule-confirm"),
    path("sessions/<int:session_id>/booking-prompt/", BookingPromptView.as_view(), name="clinic-booking-prompt"),
    path("idcard/", StudentClinicIdcardView.as_view(), name="clinic-idcard"),
    path("settings/", ClinicSettingsView.as_view(), name="clinic-settings"),
] + router.urls
