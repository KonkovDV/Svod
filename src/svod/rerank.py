"""Реранкер (необязательный): cross-encoder на процессоре упорядочивает пункты, которые политика уже допустила.

Контракт. На входе вопрос и кандидаты одного подразделения, прошедшие покрытие вопроса и тип ответа; на выходе —
оценки близости пары «вопрос — пункт». Реранкер не решает, отвечать ли, не добавляет и не убирает кандидатов: он
только меняет порядок первых из них. Нет модели, onnxruntime или tokenizers — порядок остаётся прежним.

Модель по умолчанию — cross-encoder/mmarco-mMiniLMv2-L12-H384-v1 (Apache-2.0, многоязычная, ONNX), scripts/get_reranker.sh.
"""

from pathlib import Path

_LOADED = {}  # одна модель на процесс: копии агента (контрольный прогон, «было и стало») не грузят её заново


def load(model_dir):
    key = str(Path(model_dir).resolve())
    if key not in _LOADED:
        _LOADED[key] = _load(model_dir)
    return _LOADED[key]


def _load(model_dir):
    try:
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer
    except ImportError:
        return None
    d = Path(model_dir)
    onnx = next(
        (
            p
            for p in (
                d / "onnx" / "model_quint8_avx2.onnx",
                d / "onnx" / "model_quantized.onnx",
                d / "onnx" / "model.onnx",
            )
            if p.exists()
        ),
        None,
    )
    if onnx is None or not (d / "tokenizer.json").exists():
        return None
    return Rerank(np, ort, Tokenizer, d, onnx)


class Rerank:
    def __init__(self, np, ort, Tokenizer, d, onnx):
        self.np, self.name = np, d.name
        self.tok = Tokenizer.from_file(str(d / "tokenizer.json"))
        self.tok.enable_truncation(max_length=320)
        self.tok.enable_padding()
        self.sess = ort.InferenceSession(str(onnx), providers=["CPUExecutionProvider"])
        self.inputs = {i.name for i in self.sess.get_inputs()}
        self._cache = {}

    def score(self, query, texts):
        """Оценка каждой пары (вопрос, текст): чем больше, тем ближе. Повторный вопрос по тем же пунктам — из кеша."""
        np, out, todo = self.np, {}, []
        for t in texts:
            key = (query, t)
            if key in self._cache:
                out[t] = self._cache[key]
            else:
                todo.append(t)
        if todo:
            enc = self.tok.encode_batch([(query, t) for t in todo])
            feed = {
                "input_ids": np.array([e.ids for e in enc], dtype=np.int64),
                "attention_mask": np.array([e.attention_mask for e in enc], dtype=np.int64),
            }
            if "token_type_ids" in self.inputs:
                feed["token_type_ids"] = np.array([e.type_ids for e in enc], dtype=np.int64)
            logits = self.sess.run(None, feed)[0].reshape(len(todo), -1)[:, 0]
            if len(self._cache) > 5000:
                self._cache.clear()
            for t, s in zip(todo, logits, strict=True):
                out[t] = self._cache[(query, t)] = float(s)
        return [out[t] for t in texts]
