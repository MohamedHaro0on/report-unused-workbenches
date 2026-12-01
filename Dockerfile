FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py .

RUN useradd --create-home appuser
USER appuser

ENV PORT=8080 \
    PROJECT_ID="" \
    BUCKET_NAME="" \
    STALE_MONTHS="2"
CMD functions-framework --target=report_unused_workbenches --port=${PORT}
