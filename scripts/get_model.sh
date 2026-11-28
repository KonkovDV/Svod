#!/usr/bin/env bash
# Скачать модель эмбеддингов один раз (сеть нужна только здесь). Модель: intfloat/multilingual-e5-small (MIT),
# ONNX-экспорт Xenova/multilingual-e5-small, квантованная версия ~118 МБ.
set -euo pipefail
M="${1:-models/multilingual-e5-small}"
mkdir -p "$M/onnx"
for f in config.json tokenizer.json tokenizer_config.json special_tokens_map.json onnx/model_quantized.onnx; do
  curl -fsSL -o "$M/$f" "https://huggingface.co/Xenova/multilingual-e5-small/resolve/main/$f"
done
echo "готово: $M"
