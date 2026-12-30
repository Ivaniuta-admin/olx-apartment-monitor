FROM mcr.microsoft.com/playwright/python:v1.49.0-jammy
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && playwright install --with-deps chromium
COPY . .
ENV PYTHONUNBUFFERED=1
CMD ["python", "-u", "send_advertisement.py", "--loop"]
