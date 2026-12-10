FROM python:3.15-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements.txt .
# zstandard (via langchain-core -> langsmith) has no wheel for this Python yet, so pip builds
# it from source. Install a compiler for the build and remove it in the same layer.
RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc libc6-dev \
    && pip install --no-cache-dir -r requirements.txt \
    && apt-get purge -y --auto-remove gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*
# Bake tiktoken's encoding into the image so chunk sizes don't need a download at run time.
ENV TIKTOKEN_CACHE_DIR=/app/.tiktoken
RUN python -c "import tiktoken; tiktoken.get_encoding('cl100k_base')" \
    || echo "tiktoken encoding not cached; it downloads on first use"
COPY wizbot_admin ./wizbot_admin
EXPOSE 3000
CMD ["uvicorn", "wizbot_admin.main:app", "--host", "0.0.0.0", "--port", "3000", "--proxy-headers"]
