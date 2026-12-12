FROM python:3.13-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 LANG=C.UTF-8
RUN apt-get update && apt-get install -y --no-install-recommends \
    libreoffice-writer fonts-noto-cjk fonts-liberation && \
    rm -rf /var/lib/apt/lists/* && \
    useradd --create-home --uid 10001 trl && install -d -o trl -g trl /srv/media

WORKDIR /srv/app
COPY pyproject.toml ./
RUN pip install --no-cache-dir '.[server]'
RUN apt-get update && apt-get install -y --no-install-recommends python3-uno && \
    rm -rf /var/lib/apt/lists/*
COPY . .
RUN TRL_BUILD_STATIC=1 python manage.py collectstatic --noinput --verbosity 0
ENV DJANGO_SETTINGS_MODULE=config.production TRL_MEDIA_ROOT=/srv/media
USER trl
CMD ["gunicorn", "config.wsgi:application", "--bind=0.0.0.0:8000", "--workers=2", "--threads=3", "--timeout=240"]
