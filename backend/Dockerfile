FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements.txt .
RUN pip install \
    --no-cache-dir \
    --default-timeout=120 \
    --retries=5 \
    -r requirements.txt
COPY app ./app
COPY assets/initial_profile ./assets/initial_profile
COPY alembic.ini .
COPY alembic ./alembic
EXPOSE 8000
CMD ["python", "-m", "app.startup"]
