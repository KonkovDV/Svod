#!/usr/bin/env bash
# Скачать реранкер один раз (сеть нужна только здесь). Модель: cross-encoder/mmarco-mMiniLMv2-L12-H384-v1
# (Apache-2.0, многоязычная), ONNX с квантованием под AVX2, ~118 МБ. Нужны те же пакеты, что смысловому поиску.
set -euo pipefail
M="${1:-models/mmarco-mMiniLMv2-L12-H384-v1}"
mkdir -p "$M/onnx"
for f in config.json tokenizer.json onnx/model_quint8_avx2.onnx; do
  curl -fsSL -o "$M/$f" "https://huggingface.co/cross-encoder/mmarco-mMiniLMv2-L12-H384-v1/resolve/main/$f"
done
echo "готово: $M"
