export PYTHONPATH := src
PY ?= python3

.PHONY: ingest dense serve chat test eval redteam lint stats digest page deck evidence bench demo check kaggle clean
ingest: ; $(PY) -m svod ingest data/regulations
dense:  ; scripts/get_model.sh && bash scripts/get_reranker.sh && $(PY) -m pip install -r requirements-dense.txt && $(PY) -m svod embed
serve:  ; $(PY) -m svod serve
chat:   ; $(PY) -m svod chat
test:   ; $(PY) -m unittest discover -s tests -v
eval:   ; $(PY) -m svod eval data/golden/golden.jsonl
# Диалоги red team, написанные после настройки правил: docs/eval/redteam_*.json
redteam: ; $(PY) scripts/redteam.py && $(PY) scripts/redteam.py --hybrid
lint:   ; $(PY) -m svod lint
stats:  ; $(PY) -m svod stats
digest: ; $(PY) -m svod digest
# Страница проекта docs/index.html из настоящих ответов агента (для GitHub Pages)
page:   ; $(PY) scripts/build_page.py
# Презентация docs/deck/index.html и её PDF (печать — через Playwright)
deck:   ; $(PY) scripts/build_deck.py --pdf
# Единый файл цифр docs/evidence.json из прогонов; замеры скорости и масштаба
evidence: ; $(PY) scripts/evidence.py
bench:  ; $(PY) scripts/bench.py && $(PY) scripts/distractors.py
# Демонстрационная история вопросов для страницы аналитики (убрать: python -m svod demo --clear)
demo:   ; $(PY) -m svod demo
# Формат, линтер, сверка чисел в документах с evidence.json
check:  ; $(PY) -m ruff format --check src tests scripts && $(PY) -m ruff check src tests scripts && $(PY) scripts/evidence.py --check && $(PY) scripts/check_numbers.py
# Прогон с моделью на видеокарте Kaggle (приватный ноутбук): make kaggle KAGGLE_USER=<аккаунт>
kaggle: ; $(PY) scripts/kaggle/build.py --user $(KAGGLE_USER) && kaggle kernels push -p var/kaggle --accelerator NvidiaTeslaT4
clean:  ; rm -rf var/svod.db var/outbox var/inbox
