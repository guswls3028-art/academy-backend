# PATH: apps/core/auth_urls.py

from django.urls import path

from apps.core.views.owner_recovery import OwnerRecoveryConfirmView, OwnerRecoveryView
from apps.core.views.account_recovery import AccountRecoveryDispatchView


urlpatterns = [
    path("owner-recovery/", OwnerRecoveryView.as_view(), name="auth-owner-recovery"),
    path("owner-recovery/confirm/", OwnerRecoveryConfirmView.as_view(), name="auth-owner-recovery-confirm"),
    path(
        "account-recovery/dispatch/",
        AccountRecoveryDispatchView.as_view(),
        name="auth-account-recovery-dispatch",
    ),
]
