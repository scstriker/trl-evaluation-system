import os

from django.core.exceptions import ImproperlyConfigured

from .settings import *


def required(name):
    value = os.environ.get(name)
    if not value:
        raise ImproperlyConfigured(f"请设置 {name}")
    return value


DEBUG = False
SECRET_KEY = required("DJANGO_SECRET_KEY")
if len(SECRET_KEY) < 50:
    raise ImproperlyConfigured("DJANGO_SECRET_KEY 至少需要 50 个字符")

ALLOWED_HOSTS = [required("TRL_DOMAIN")]
PUBLIC_ORIGIN = f"https://{ALLOWED_HOSTS[0]}"
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SECURE_SSL_REDIRECT = True
SECURE_HSTS_SECONDS = 31536000
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SESSION_COOKIE_AGE = 43200
FILE_UPLOAD_MAX_MEMORY_SIZE = 2 * 1024 * 1024
MIDDLEWARE = [MIDDLEWARE[0], "whitenoise.middleware.WhiteNoiseMiddleware", *MIDDLEWARE[1:]]
STATIC_URL = "/static/"
STORAGES = SERVER_STORAGES
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "HOST": "db",
        "NAME": "trl",
        "USER": "trl",
        "PASSWORD": required("POSTGRES_PASSWORD"),
        "CONN_MAX_AGE": 60,
        "CONN_HEALTH_CHECKS": True,
    }
}
EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
EMAIL_HOST = required("SMTP_HOST")
EMAIL_PORT = int(os.getenv("SMTP_PORT", "465"))
EMAIL_HOST_USER = required("SMTP_USER")
EMAIL_HOST_PASSWORD = required("SMTP_PASSWORD")
EMAIL_USE_SSL = EMAIL_PORT == 465
EMAIL_USE_TLS = not EMAIL_USE_SSL
EMAIL_TIMEOUT = 10
DEFAULT_FROM_EMAIL = os.environ.get("SMTP_FROM") or EMAIL_HOST_USER
REQUIRE_ACCOUNT_EMAIL = True
DEADLINE_CHECK_ENABLED = False
ALLOW_SAMPLE_DATA = False
REPORT_PDF_CONVERTER = "libreoffice"
LIBREOFFICE_PYTHON = "/usr/bin/python3"
