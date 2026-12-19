FROM python:3.11-slim

WORKDIR /app

# Do not write .pyc files; flush logs immediately.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
# Mount points for the SQLite databases, Google credentials and the policy PDF.
RUN mkdir -p /app/db_data /app/credentials /app/data

CMD ["python", "-m", "uvicorn", "app.api:app", "--host", "0.0.0.0", "--port", "8000"]

