FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir kleinanzeigen-api==0.4.0
COPY archive.py dsgvo.py mail_scan.py history_merge.py mail_preview.py imap_test.py imap_sync.py ads_archive.py ads_web.py ads_actions.py ads_public.py /app/
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
ARG BUILD_REVISION=unknown
ENV BUILD_REVISION=${BUILD_REVISION}
LABEL org.opencontainers.image.revision=${BUILD_REVISION}
USER 99:100
