# PATH: apps/domains/homework_results/urls.py

from django.urls import path, include
from rest_framework.routers import DefaultRouter

from apps.domains.homework_results.views.grade_scale import HomeworkGradeScaleView
from apps.domains.homework_results.views.homework_view import HomeworkViewSet
from apps.domains.homework_results.views.weekly_omr import StaffWeeklyOmr, StudentWeeklyOmrDays, StudentWeeklyOmrSubmit, WeeklyOmrReportView
from apps.domains.homework_results.views.homework_template_with_usage import HomeworkTemplateWithUsageListView
from apps.domains.homework_results.views.homework_save_as_template_view import HomeworkSaveAsTemplateView

router = DefaultRouter()
router.register("", HomeworkViewSet, basename="homeworks")

urlpatterns = [
    path("<int:homework_id>/grade-scale/", HomeworkGradeScaleView.as_view()),
    path("weekly-omr/mine/", StudentWeeklyOmrDays.as_view()),
    path("<int:homework_id>/weekly-omr/", StaffWeeklyOmr.as_view()),
    path("<int:homework_id>/weekly-omr/report/", WeeklyOmrReportView.as_view()),
    path("<int:homework_id>/weekly-omr/submit/", StudentWeeklyOmrSubmit.as_view()),
    path("templates/with-usage/", HomeworkTemplateWithUsageListView.as_view()),
    path("<int:homework_id>/save-as-template/", HomeworkSaveAsTemplateView.as_view()),
    path("", include(router.urls)),
]
