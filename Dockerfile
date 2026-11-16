# Experientia API — AWS Lambda container image (ap-south-1).
# The same image also runs as a plain container: the Lambda Web Adapter extension
# is inert outside Lambda.
FROM python:3.12-slim

# Runs uvicorn unchanged inside Lambda and translates Function URL requests to HTTP.
COPY --from=public.ecr.aws/awsguru/aws-lambda-adapter:0.8.4 /lambda-adapter /opt/extensions/lambda-adapter

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8000 \
    AWS_LWA_PORT=8000 \
    AWS_LWA_READINESS_CHECK_PATH=/api/health \
    AWS_LWA_PASS_THROUGH_PATH=/events \
    AWS_LWA_ASYNC_INIT=true

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends libpq5 curl tesseract-ocr tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY app ./app

RUN mkdir -p /app/uploads/pdf-exports \
    && useradd --create-home --uid 1001 appuser \
    && chown -R appuser:appuser /app

USER appuser

EXPOSE 8000

# One worker per Lambda instance (each instance serves one request at a time).
# Background jobs run as separate invocations; see app/services/lambda_jobs.py.
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1 --proxy-headers --timeout-keep-alive 65"]
