"""Смысловой поиск (необязательный): ONNX-модель эмбеддингов на процессоре, без сети во время работы.

Модель скачивается один раз (scripts/get_model.sh), векторы пунктов считает `svod embed`.
Нет onnxruntime, tokenizers или модели — агент работает на одном BM25.
"""

from pathlib import Path


def load(model_dir, cfg=None):
    """cfg: dense_pooling (mean | cls | last), dense_query_prefix, dense_passage_prefix — под конкретную модель:
    e5 — mean и «query: » / «passage: » (по умолчанию); BGE-M3 — cls без приставок; Qwen3-Embedding — last и инструкция."""
    try:
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer
    except ImportError:
        return None
    d = Path(model_dir)
    onnx = next(
        (p for p in (d / "onnx" / "model_quantized.onnx", d / "onnx" / "model.onnx", d / "model.onnx") if p.exists()),
        None,
    )
    if onnx is None or not (d / "tokenizer.json").exists():
        return None
    m = Dense(np, ort, Tokenizer, d, onnx)
    cfg = cfg or {}
    m.pooling = cfg.get("dense_pooling", "mean")
    m.q_prefix, m.p_prefix = cfg.get("dense_query_prefix", "query: "), cfg.get("dense_passage_prefix", "passage: ")
    return m


class Dense:
    def __init__(self, np, ort, Tokenizer, d, onnx):
        self.np, self.name = np, d.name
        self.pooling, self.q_prefix, self.p_prefix = "mean", "query: ", "passage: "
        self.tok = Tokenizer.from_file(str(d / "tokenizer.json"))
        self.tok.enable_truncation(max_length=512)
        self.tok.enable_padding()
        self.sess = ort.InferenceSession(str(onnx), providers=["CPUExecutionProvider"])
        self.inputs = {i.name for i in self.sess.get_inputs()}

    def embed(self, texts, batch=16):
        """Нормированный вектор текста. Приставки («query: …», «passage: …») добавляет вызывающий код из q_prefix и p_prefix."""
        np, out = self.np, []
        for k in range(0, len(texts), batch):
            enc = self.tok.encode_batch(texts[k : k + batch])
            ids = np.array([e.ids for e in enc], dtype=np.int64)
            mask = np.array([e.attention_mask for e in enc], dtype=np.int64)
            feed = {"input_ids": ids, "attention_mask": mask}
            if "token_type_ids" in self.inputs:
                feed["token_type_ids"] = np.zeros_like(ids)
            h = self.sess.run(None, feed)[0]
            if self.pooling == "cls":
                v = h[:, 0]
            elif self.pooling == "last":  # последний настоящий токен (дополнение — справа)
                v = h[np.arange(len(h)), mask.sum(1) - 1]
            else:
                v = (h * mask[..., None]).sum(1) / mask.sum(1, keepdims=True)
            out.append(v / np.linalg.norm(v, axis=1, keepdims=True))
        return np.vstack(out).astype(np.float32)
