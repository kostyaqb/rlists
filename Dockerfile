FROM python:3.11-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1

# Установка зависимостей
RUN apt-get update && apt-get install -y --no-install-recommends \
    tesseract-ocr \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# config.json монтируется при запуске и не должен попадать в образ.
COPY main.py .

CMD ["python", "main.py"]
