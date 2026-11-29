# Развёртывание

Готовый образ публикуется в GitHub Container Registry при каждом пуше в `main`:

```
ghcr.io/antalkon/telegram-tools:latest
```

Платформы: `linux/amd64` и `linux/arm64` (подходят Raspberry Pi 4/5, Apple Silicon, ARM-серверы).

## Docker Compose (рекомендуется)

```bash
git clone https://github.com/antalkon/telegram-tools.git
cd telegram-tools
cp .env.example .env
# впишите TGT_ADMIN_PASSWORD и TGT_SECRET_KEY
docker compose pull
docker compose up -d
```

Панель откроется на http://127.0.0.1:8000.

Собрать образ из исходников, а не скачивать готовый:

```bash
docker compose up -d --build
```

## Telegram через VLESS / Xray (необязательно)

Этот вариант запускает Xray рядом с панелью. Telethon использует SOCKS5 на `xray:10808`;
HTTP-клиенты, учитывающие переменные окружения (в том числе используемый здесь HTTPX),
используют HTTP-прокси на `xray:10809`. Прокси-порты наружу не публикуются.

1. Скопируйте шаблон и впишите настройки своего VLESS-сервера:

   ```bash
   cp xray/config.example.json xray/config.json
   ```

   Замените весь объект `outbounds[0]` на **VLESS outbound** из вашего работающего
   клиентского Xray-конфига. Сохраните параметры XHTTP/REALITY, в том числе путь, SNI,
   public key и short ID. Не копируйте маршруты, балансировщик и локальные пути к логам.
   `xray/config.json` содержит секреты и исключён из Git.

2. Запустите Compose с дополнительным файлом:

   ```bash
   docker compose -f docker-compose.yml -f docker-compose.proxy.yml config --quiet
   docker compose -f docker-compose.yml -f docker-compose.proxy.yml up -d --build
   ```

   `--build` нужен при первом запуске: образ панели должен содержать поддержку
   SOCKS для Telethon. Существующий том `tgt-data` и `TGT_SECRET_KEY` сохраняются;
   повторно входить в Telegram обычно не требуется.

3. Проверьте, что оба контейнера запущены и что приложение выходит через прокси:

   ```bash
   docker compose -f docker-compose.yml -f docker-compose.proxy.yml ps
   docker compose -f docker-compose.yml -f docker-compose.proxy.yml exec tg-toolkit \
     python -c "import httpx; print(httpx.get('https://api.ipify.org', timeout=15).text)"
   ```

   IP в последней команде должен быть IP вашего VLESS-сервера. Затем проверьте вход
   в аккаунт Telegram или запустите небольшой сбор. Если соединение не поднимается,
   посмотрите `docker compose -f docker-compose.yml -f docker-compose.proxy.yml logs xray tg-toolkit`.

Для возврата к обычному запуску используйте `docker compose up -d --build`.
Эта схема задаёт прокси для Telethon и HTTP-клиентов, но сама по себе не запрещает
другому коду выходить в интернет напрямую. `NO_PROXY` сохраняет локальный
healthcheck панели на `127.0.0.1:8000`.

## docker run

```bash
docker volume create tgt-data
docker run -d --name tg-toolkit --restart unless-stopped \
  -p 127.0.0.1:8000:8000 \
  -e TGT_ADMIN_PASSWORD='сложный-пароль' \
  -e TGT_SECRET_KEY="$(python3 -c 'import secrets;print(secrets.token_urlsafe(48))')" \
  -v tgt-data:/data \
  ghcr.io/antalkon/telegram-tools:latest
```

> Сохраните `TGT_SECRET_KEY`: без него сохранённые сессии Telegram не расшифровать.

## Теги образа

| Тег | Когда появляется |
|---|---|
| `latest` | Каждый пуш или мердж в `main` после зелёных тестов |
| `sha-<commit>` | Каждая сборка: зафиксировать конкретную версию |
| `1.2.3`, `1.2` | Пуш git-тега `v1.2.3` |

## HTTPS и reverse proxy

Контейнер слушает только `127.0.0.1`. Наружу выставляйте его через reverse proxy с HTTPS,
а в `.env` задайте `TGT_COOKIE_SECURE=true`.

Caddy:

```
tools.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

nginx (прогресс задач идёт через SSE, поэтому буферизацию надо отключить):

```nginx
location / {
    proxy_pass http://127.0.0.1:8000;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_buffering off;
    proxy_read_timeout 1h;
    client_max_body_size 2g;  # импорт архива данных через «Настройки»
}
```

## Данные, бэкап и обновление

Все данные (SQLite, аватарки и PDF из профилей) лежат в томе `tgt-data`, в контейнере это `/data`.

Проще всего переносить данные из панели: **Настройки → Перенос и очистка данных**.

- **Экспорт** — один ZIP со всем собранным, досье и PDF, метками, мониторингами и настройками. Аватарки
  по желанию. Сессии Telegram добавляются только по отдельной галочке; расшифровать их сможет лишь панель
  с тем же `TGT_SECRET_KEY`. API-токены не выгружаются. Через API: `GET /api/data/export?avatars=true`
  с токеном полного доступа.
- **Импорт** такого архива, на выбор:
  - *объединить, оставить своё* — добавить то, чего нет, существующие записи не трогать;
  - *объединить, заменить совпадения* — добавить новое, совпавшие записи взять из архива;
  - *полная замена* — удалить текущие данные и загрузить архив. Перед этим база копируется в `/data/backups`
    (хранятся три последние копии).

  Архив из другой панели объединяется корректно: сборы, файлы и мониторинги получают новые номера, а
  сообщения и участники переезжают вместе с ними.
- **Очистка** удаляет всё собранное. Аккаунты, настройки и API-токены можно оставить. Копия базы сохраняется
  в `/data/backups`.

Импорт и очистка доступны только после входа по паролю. Пока они идут, новые сборы не запускаются.

Бэкап всего тома целиком:

```bash
docker compose stop
docker run --rm -v telegram-tools_tgt-data:/data -v "$PWD":/backup alpine \
  tar czf /backup/tgt-backup-$(date +%F).tgz -C /data .
docker compose start
```

Обновление:

```bash
docker compose pull && docker compose up -d
```

Новые колонки в базе добавляются автоматически при старте. Перед обновлением всё равно сделайте бэкап.

Хотите хранить данные в папке, а не в томе? Замените в `docker-compose.yml` строку `tgt-data:/data`
на `./data:/data` и выдайте папку пользователю контейнера: `sudo chown -R 10001:10001 ./data`.

## Проверка состояния

`GET /api/health` возвращает `{"ok": true}`. Образ использует его в `HEALTHCHECK`, поэтому
`docker ps` показывает статус `healthy`.

## CI/CD

Workflow `.github/workflows/ci.yml` делает следующее:

1. Прогоняет тесты бэкенда (`pytest`), линт и сборку фронтенда.
2. Собирает мультиплатформенный образ.
3. Публикует образ в `ghcr.io/<owner>/<repo>`, если это пуш в `main`, тег `v*` или ручной запуск.
   В pull request образ только собирается, без публикации.

Отдельные секреты не нужны: используется встроенный `GITHUB_TOKEN` с правом `packages: write`.
Если образ должен скачиваться без `docker login`, после первой публикации откройте
**Packages → telegram-tools → Package settings → Change visibility → Public**.
