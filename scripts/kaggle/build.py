"""Собрать приватный ноутбук Kaggle для прогона с моделью: python scripts/kaggle/build.py --user <аккаунт> --run 10

Проект (код, тесты, настройки, контрольные вопросы и регламенты из data/regulations) упаковывается внутрь сценария
ноутбука; ноутбук приватный, в конце прогона распакованные регламенты удаляются из его вывода. Запуск:
  kaggle kernels push -p var/kaggle      (токен — в переменной окружения KAGGLE_API_TOKEN, в файлы его не пишем)
Отчёты забрать: kaggle kernels output <аккаунт>/svod-llm-eval -p var/kaggle_out и переложить *.json в docs/eval.
"""

import argparse
import base64
import io
import json
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
PARTS = ("src", "tests", "config", "data/golden", "data/regulations", "data/directory.json", "scripts/get_model.sh")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--user", required=True)
    p.add_argument("--run", default="10")
    a = p.parse_args()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for part in PARTS:
            for f in sorted([ROOT / part] if (ROOT / part).is_file() else (ROOT / part).rglob("*")):
                if f.is_file() and "__pycache__" not in f.parts and f.suffix != ".pyc":
                    tar.add(f, arcname=str(Path("svod") / f.relative_to(ROOT)))
    code = (Path(__file__).parent / "template.py").read_text("utf-8")
    code = code.replace("@@PAYLOAD@@", base64.b64encode(buf.getvalue()).decode()).replace("@@RUN@@", a.run)
    out = ROOT / "var" / "kaggle"
    out.mkdir(parents=True, exist_ok=True)
    (out / "svod-llm-eval.py").write_text(code, "utf-8")
    meta = {
        "id": f"{a.user}/svod-llm-eval",
        "title": "svod-llm-eval",
        "code_file": "svod-llm-eval.py",
        "language": "python",
        "kernel_type": "script",
        "is_private": True,
        "enable_gpu": True,
        "enable_internet": True,
        "dataset_sources": [],
        "kernel_sources": [],
        "competition_sources": [],
        "model_sources": [],
        "machine_shape": "NvidiaTeslaT4",
    }
    (out / "kernel-metadata.json").write_text(json.dumps(meta, indent=1), "utf-8")
    print(f"var/kaggle: сценарий {len(code) // 1024} КБ, прогон {a.run}")


if __name__ == "__main__":
    main()
