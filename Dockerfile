ARG MIRROR_PROJECT_ID
ARG BASE_IMAGE
FROM europe-west1-docker.pkg.dev/${MIRROR_PROJECT_ID}/${BASE_IMAGE}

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
