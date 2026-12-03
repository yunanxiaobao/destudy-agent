# Stage 1: Build React + TypeScript + Tailwind SPA
FROM node:22-alpine AS frontend-builder
WORKDIR /frontend
COPY frontend/package*.json ./
RUN npm install
COPY frontend/ ./
RUN npm run build

# Stage 2: Slim Python FastAPI + LangGraph + MCP Server (no 2.6GB PyTorch bloat!)
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=8000

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
COPY --from=frontend-builder /frontend/dist ./frontend/dist

# Ensure SQLite DB and seed knowledge chunks are ready inside container
RUN python -m data_pipeline.programs_db && \
    if [ ! -s data/chunks.jsonl ]; then python -m data_pipeline.seed_knowledge; fi && \
    useradd -m -u 1000 user && \
    chown -R user:user /app

USER user

EXPOSE 8000 8765

CMD ["python", "-m", "backend.app"]
