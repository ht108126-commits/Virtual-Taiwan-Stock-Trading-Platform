FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    FLASK_DEBUG=False \
    ENABLE_DEMO_LOGIN=False \
    PORT=8080

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py firebase_db.py stock_api.py twse_matching.py ./
COPY templates/ ./templates/

RUN addgroup --system --gid 10001 appgroup \
    && adduser --system --uid 10001 --gid 10001 --no-create-home appuser \
    && chown -R appuser:appgroup /app

USER appuser

EXPOSE 8080

CMD exec gunicorn --bind :$PORT --workers 1 --threads 8 --timeout 60 --limit-request-line 4094 --limit-request-fields 50 --limit-request-field_size 8190 app:app
