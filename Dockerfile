FROM python:3.13-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

# Dependencies first, so code changes don't invalidate this cached layer.
COPY pyproject.toml uv.lock ./
# uv's download cache lives in a build cache mount: reused across builds, never stored in the image.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

# Bake the embedding model into the image: containers start without downloading it.
ARG EMBEDDING_MODEL=sentence-transformers/all-MiniLM-L6-v2
ENV EMBEDDING_MODEL=${EMBEDDING_MODEL} \
    HF_HOME=/opt/huggingface
RUN python -c "import os; from sentence_transformers import SentenceTransformer; SentenceTransformer(os.environ['EMBEDDING_MODEL'])"
# The assistant's local model (~1 GB). BAKE_LLM=false skips it, e.g. in CI, which never calls the assistant.
ARG BAKE_LLM=true
ARG LLM_LOCAL_MODEL=Qwen/Qwen2.5-0.5B-Instruct
ENV LLM_LOCAL_MODEL=${LLM_LOCAL_MODEL}
RUN if [ "$BAKE_LLM" = "true" ]; then \
      python -c "import os; from huggingface_hub import snapshot_download; snapshot_download(os.environ['LLM_LOCAL_MODEL'], allow_patterns=['*.json', '*.safetensors', '*.txt'])"; \
    fi
ENV HF_HUB_OFFLINE=1

COPY app ./app
COPY data ./data
COPY sql ./sql

RUN useradd --create-home appuser \
    && mkdir -p /app/data/wands && chown appuser /app/data/wands
USER appuser

EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
