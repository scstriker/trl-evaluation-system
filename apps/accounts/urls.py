from django.contrib.auth import views as auth_views
from django.urls import path, reverse_lazy

from apps.accounts import views
from apps.accounts.forms import RecoveryPasswordForm

app_name = "accounts"

urlpatterns = [
    path("", views.home, name="home"),
    path("login/", views.SystemLoginView.as_view(), name="login"),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("password/reset/", auth_views.PasswordResetView.as_view(
        template_name="accounts/recovery.html",
        email_template_name="accounts/recovery_mail.txt",
        subject_template_name="accounts/recovery_subject.txt",
        success_url=reverse_lazy("accounts:password_reset_done"),
    ), name="password_reset"),
    path("password/sent/", auth_views.PasswordResetDoneView.as_view(
        template_name="accounts/recovery.html", extra_context={"sent": True},
    ), name="password_reset_done"),
    path("password/reset/<uidb64>/<token>/", auth_views.PasswordResetConfirmView.as_view(
        template_name="accounts/recovery.html",
        form_class=RecoveryPasswordForm,
        success_url=reverse_lazy("accounts:password_reset_complete"),
    ), name="password_reset_confirm"),
    path("password/complete/", auth_views.PasswordResetCompleteView.as_view(
        template_name="accounts/recovery.html", extra_context={"complete": True},
    ), name="password_reset_complete"),
    path("register/", views.register, name="register"),
    path("register/done/", views.register_done, name="register_done"),
    path("captcha.svg", views.captcha_image, name="captcha"),
    path("account/", views.account, name="account"),
    path("users/", views.user_list, name="user_list"),
    path("users/<int:profile_id>/<slug:action>/", views.user_action, name="user_action"),
    path("settings/", views.system_settings, name="settings"),
    path("settings/seal.png", views.seal_image, name="seal_image"),
]
