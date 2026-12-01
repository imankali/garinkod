# GarinKood backend — production image for Koyeb (or any Docker host).
# Build context is the repository root; the Django app lives in garinkood/.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY garinkood/requirements.txt /app/requirements.txt
RUN pip install --upgrade pip && pip install -r /app/requirements.txt

COPY garinkood/ /app/
RUN chmod +x /app/entrypoint.sh

# Non-root: the app only ever writes to /app/media (uploads) and
# /app/staticfiles (collectstatic output).
RUN useradd --create-home --uid 1000 app && chown -R app:app /app
USER app

EXPOSE 8888
ENTRYPOINT ["/app/entrypoint.sh"]
