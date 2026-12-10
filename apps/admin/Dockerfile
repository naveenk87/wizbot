# Python 3.14: onnxruntime (for fastembed, WIZ-62) has no Python 3.15 wheel yet. Every runtime
# dependency has a 3.14 wheel, so no compiler is needed.
FROM python:3.14-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# Bake tiktoken's encoding into the image so chunk sizes don't need a download at run time.
ENV TIKTOKEN_CACHE_DIR=/app/.tiktoken
RUN python -c "import tiktoken; tiktoken.get_encoding('cl100k_base')" \
    || echo "tiktoken encoding not cached; it downloads on first use"
# Bake the knowledge embedding model (WIZ-62, about 130 MB) into the image: embeddings run in
# this container, so there is no model server and no download at run time. Change the build arg
# together with MODEL_EMBEDDING_KNOWLEDGE; a model that isn't baked in downloads on first use.
ARG EMBEDDING_MODEL=nomic-ai/nomic-embed-text-v1.5-Q
ENV FASTEMBED_CACHE_PATH=/app/.fastembed
RUN python -c "import sys; from fastembed import TextEmbedding; TextEmbedding(sys.argv[1]); print('baked', sys.argv[1])" "$EMBEDDING_MODEL"
COPY wizbot_admin ./wizbot_admin
EXPOSE 3000
CMD ["uvicorn", "wizbot_admin.main:app", "--host", "0.0.0.0", "--port", "3000", "--proxy-headers"]
