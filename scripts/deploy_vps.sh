#!/usr/bin/env bash
# Стенд «Свода» на сервере Ubuntu 22.04+ или Debian 12: Python, смысловой поиск на процессоре, служба systemd,
# nginx с HTTPS (Let's Encrypt), запрет индексации. Запуск от root из распакованной папки проекта:
#   bash scripts/deploy_vps.sh [домен]
# Повторный запуск обновляет код и индекс; база стенда (var/svod.db) и токен администратора сохраняются.
# Модель пересказа: ключ OpenRouter при запуске — `SVOD_LLM_KEY=sk-or-... bash scripts/deploy_vps.sh домен`
# (модель по умолчанию — SVOD_LLM_MODEL ниже; любой другой OpenAI-совместимый адрес — SVOD_LLM_URL).
# Позже настройки правятся в /etc/svod.env и применяются `systemctl restart svod`. Без модели агент отвечает
# словами пункта.
set -euo pipefail
SRC=$(cd "$(dirname "$0")/.." && pwd)
APP=/opt/svod
DOMAIN=${1:-$(hostname -f)}
log() { printf '\n== %s\n' "$*"; }
LLM_KEY=${SVOD_LLM_KEY:-}
LLM_URL=${SVOD_LLM_URL:-}
if [ -z "$LLM_URL" ] && [ -n "$LLM_KEY" ]; then LLM_URL=https://openrouter.ai/api/v1; fi  # без ключа — без модели
LLM_MODEL=${SVOD_LLM_MODEL:-mistralai/mistral-small-3.2-24b-instruct}
# OpenRouter: только провайдеры с JSON-схемой и без хранения запросов; цена каждого вызова — в ответе
LLM_EXTRA='{"provider":{"require_parameters":true,"data_collection":"deny"},"usage":{"include":true}}'

log "Пакеты"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip curl nginx certbot python3-certbot-nginx openssl >/dev/null
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else "нужен Python 3.10+: Ubuntu 22.04+ или Debian 12")'

log "Код в $APP"
id svod >/dev/null 2>&1 || useradd --system --home-dir "$APP" --shell /usr/sbin/nologin svod
mkdir -p "$APP"
if [ "$SRC" != "$APP" ]; then
  cp -a "$SRC"/src "$SRC"/config "$SRC"/scripts "$SRC"/requirements-dense.txt "$APP"/
  [ -f "$SRC"/BUILD ] && cp "$SRC"/BUILD "$APP"/BUILD  # коммит, из которого собран стенд: виден в /health
  mkdir -p "$APP"/data && cp -a "$SRC"/data/. "$APP"/data/
fi
ls "$APP"/data/regulations/*.docx >/dev/null 2>&1 || { echo "нет регламентов в $APP/data/regulations"; exit 1; }

log "Окружение Python и смысловой поиск"
python3 -m venv "$APP"/.venv
"$APP"/.venv/bin/pip install -q --upgrade pip
DENSE=1
MEM=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
if [ "$MEM" -lt 900 ]; then DENSE=0; echo "памяти ${MEM} МБ — смысловой поиск выключен, работает BM25"; fi
if [ "$DENSE" = 1 ]; then
  "$APP"/.venv/bin/pip install -q -r "$APP"/requirements-dense.txt
  [ -f "$APP"/models/multilingual-e5-small/onnx/model_quantized.onnx ] || (cd "$APP" && bash scripts/get_model.sh)
  [ -f "$APP"/models/mmarco-mMiniLMv2-L12-H384-v1/onnx/model_quint8_avx2.onnx ] || (cd "$APP" && bash scripts/get_reranker.sh)
fi

log "Индекс регламентов и демонстрационная история"
cd "$APP"
export PYTHONPATH=src
.venv/bin/python -m svod ingest data/regulations
[ "$DENSE" = 1 ] && .venv/bin/python -m svod embed
if [ ! -f var/svod.db ]; then .venv/bin/python -m svod demo; fi

log "Настройки службы"
if [ ! -f /etc/svod.env ]; then
  cat > /etc/svod.env <<ENV
# Токен закрывает служебные действия стенда: ответ «за службу качества», проверку ответов, сводку.
# Страница почты с правом ответа: https://$DOMAIN/mail?token=<токен>
SVOD_ADMIN_TOKEN=$(openssl rand -hex 12)
# общий стенд: лимит писем в службу качества считается по сессии браузера, а не по демо-сотруднику
SVOD_STAND=1
# срок ответа службы качества на стенде — неделя: демо-обращения не станут просроченными во время оценки
SVOD_QUALITY_SLA_HOURS=168
ENV
  [ "$DENSE" = 0 ] && echo "SVOD_NO_DENSE=1" >> /etc/svod.env
fi
if [ -n "$LLM_URL" ]; then  # модель пересказа: строки SVOD_LLM_* заменяются целиком
  sed -i '/^SVOD_LLM_/d' /etc/svod.env
  {
    echo "SVOD_LLM_URL=$LLM_URL"
    echo "SVOD_LLM_MODEL=$LLM_MODEL"
    [ -n "$LLM_KEY" ] && echo "SVOD_LLM_KEY=$LLM_KEY"
    # одинарные кавычки: systemd не тронет кавычки внутри JSON
    case "$LLM_URL" in *openrouter.ai*) echo "SVOD_LLM_EXTRA='$LLM_EXTRA'" ;; esac
  } >> /etc/svod.env
fi
chmod 600 /etc/svod.env
chown -R svod:svod "$APP"
cat > /etc/systemd/system/svod.service <<UNIT
[Unit]
Description=Svod: ответы по регламентам
After=network-online.target

[Service]
User=svod
WorkingDirectory=$APP
Environment=PYTHONPATH=src
EnvironmentFile=/etc/svod.env
ExecStart=$APP/.venv/bin/python -m svod serve --host 127.0.0.1 --port 8000
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable -q svod
systemctl restart svod

log "nginx и HTTPS для $DOMAIN"
cat > /etc/nginx/sites-available/svod <<NGINX
server {
    listen 80;
    server_name $DOMAIN;
    client_max_body_size 1m;
    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host \$host;
        proxy_read_timeout 120s;
    }
}
NGINX
ln -sf /etc/nginx/sites-available/svod /etc/nginx/sites-enabled/svod
rm -f /etc/nginx/sites-enabled/default
nginx -t -q && systemctl reload nginx
if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then ufw allow OpenSSH >/dev/null; ufw allow 'Nginx Full' >/dev/null; fi
if certbot --nginx -d "$DOMAIN" --non-interactive --agree-tos --register-unsafely-without-email --redirect -q; then
  URL="https://$DOMAIN"
else
  URL="http://$DOMAIN"; echo "сертификат не выпущен — стенд работает по HTTP"
fi

log "Проверка"
sleep 3
for i in 1 2 3 4 5 6 7 8 9 10; do curl -fsS http://127.0.0.1:8000/health && break; sleep 2; done; echo
echo
echo "Стенд:  $URL"
if [ -t 1 ]; then  # токен показываем только в терминале: журнал выкладки из CI может быть открытым
  TOKEN=$(grep ^SVOD_ADMIN_TOKEN= /etc/svod.env | cut -d= -f2)
  echo "Почта службы качества с правом ответа:  $URL/mail?token=$TOKEN"
else
  echo "Почта службы качества с правом ответа:  $URL/mail?token=<SVOD_ADMIN_TOKEN из /etc/svod.env>"
fi
echo "Журнал службы:  journalctl -u svod -f"
