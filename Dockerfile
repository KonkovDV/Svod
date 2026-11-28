FROM python:3.12-slim

# Ядру хватает стандартной библиотеки. Смысловой поиск и реранкер включаются сборкой с --build-arg DENSE=1:
# тогда ставятся onnxruntime, tokenizers и numpy, а модели эмбеддингов и реранкера скачиваются при сборке.
ARG DENSE=0
WORKDIR /app
COPY requirements-dense.txt ./
RUN if [ "$DENSE" = 1 ]; then pip install --no-cache-dir -r requirements-dense.txt; fi
COPY scripts/get_model.sh scripts/get_model.sh
COPY scripts/get_reranker.sh scripts/get_reranker.sh
RUN if [ "$DENSE" = 1 ]; then apt-get update -qq && apt-get install -y -qq curl >/dev/null \
      && bash scripts/get_model.sh && bash scripts/get_reranker.sh && rm -rf /var/lib/apt/lists/*; fi
COPY config config
COPY data data
COPY src src

ENV PYTHONPATH=/app/src PYTHONUNBUFFERED=1
RUN useradd --system --home-dir /app svod && mkdir -p var && chown -R svod /app/var
USER svod
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)"
# Индекс собирается при каждом запуске из того, что лежит в томе с регламентами.
CMD ["sh", "-c", "python -m svod ingest data/regulations && { [ ! -d models ] || python -m svod embed; } && python -m svod serve"]
