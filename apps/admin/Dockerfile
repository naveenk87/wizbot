FROM python:3.13-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY wizbot_admin ./wizbot_admin
EXPOSE 3000
CMD ["uvicorn", "wizbot_admin.main:app", "--host", "0.0.0.0", "--port", "3000", "--proxy-headers"]
