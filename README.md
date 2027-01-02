# BelkaBoxV2

Коробка с агентами Claude: у каждого проекта — воркспейс со своим главным агентом, фоновыми агентами,
файлами и расписаниями. Разговор — в веб-панели и, по желанию, в Telegram. Всё работает в Docker,
агенты — в своих контейнерах Incus внутри него.

## Запуск

Нужны Linux на Intel или AMD (проверено на Ubuntu 24.04), Docker с compose, 40 ГБ места и ключ Claude:
API или подписка. Из репозитория нужны два файла, образы скачаются сами.

```bash
mkdir belkabox && cd belkabox
curl -fsSLO https://raw.githubusercontent.com/mas-aleksey/BelkaBoxV2/main/docker-compose.yml
curl -fsSL https://raw.githubusercontent.com/mas-aleksey/BelkaBoxV2/main/.env.example -o .env
nano .env                 # вписать ANTHROPIC_API_KEY или CLAUDE_CODE_OAUTH_TOKEN
docker compose up -d      # панель — http://localhost:9320
```

Первый запуск — несколько минут: скачиваются образы, и собирается образ агента.
В панели нажать «+» — появится воркспейс, его главный агент ответит в чате.

- Контейнеру `incus` нужны полные права на машину (`privileged`), иначе он не создаст контейнеры агентов.
  Агенты этих прав не получают: им видны папки своего воркспейса, интернет и ваша локальная сеть.
  Закрыть её — дело вашего файрвола.
- Пароля у панели нет, поэтому она слушает только `127.0.0.1`. С другой машины —
  `ssh -L 9320:127.0.0.1:9320 <хост>` или Traefik со своим входом: контейнер `traefik` в сети коробки.
- Обновление: `docker compose pull && docker compose up -d`, образ агента — `docker compose exec incus ./base/build.sh`.
- Все данные — в `HOST_DATA_ROOT`. Удалить коробку: `docker compose down`, затем эту папку.

## По желанию

- Telegram, голосовые, Paperless — переменные в `.env.example`.
- Почта и ключи сервисов — у каждого воркспейса свои: `workspaces/<воркспейс>/keys.env` в `HOST_DATA_ROOT`, рядом с
  `workspace.yaml`. Агентам файл не виден, правка подхватывается за минуту. Пароль почты — пароль приложения.
  Хосты — `imap.<домен>` и `smtp.<домен>`, другие — `MAIL_<ЯЩИК>_IMAP` и `MAIL_<ЯЩИК>_SMTP`:

  ```
  MAIL_GMAIL_USER=me@gmail.com
  MAIL_GMAIL_PASS=…
  PAPERLESS_<АГЕНТ>_KEY=…
  ```

- Память о разговорах: у главного агента каждого воркспейса в 8:00 — разбор дня. Он перечитывает разговоры,
  записывает важное в память и заметки и чинит битые ссылки в документах. Другое время — `trigger: {cron: …}` в `main`
  файла `workspace.yaml`, выключить — `cron: ""`.
- Браузер агентам: `docker compose exec incus ./browser/build.sh`, затем `permissions.browser` в настройках агента.
- Ассистенту — доступ к самой машине: свой образ `FROM` этой коробки с `claude` и нужными программами, а в `my.yml` —
  `docker.sock` и папки сервису `orchestrator`. Тогда главный воркспейса с `admin: true` работает в контейнере панели.
- VPN воркспейса — `vpn/build.sh`, порядок в начале файла.
- Вторая коробка на той же машине — папка рядом со своим `.env` и `docker-compose.yml`. Из неё —
  `docker compose up -d`:

```yaml
name: ${INSTANCE_NAME}
include:
  - path: ../belkaboxv2/docker-compose.yml
    project_directory: .
```

Своё коробка добавляет вторым файлом: `path: [../belkaboxv2/docker-compose.yml, my.yml]`. Образ она берёт
готовый, `build` в `my.yml` — `../belkaboxv2`.

## Устройство

- `src/` — оркестратор на DBOS и Postgres, панель и бот; `tests/` — `tests/run.sh`.
- `skills/box-workspace` — как главному агенту вести свой воркспейс, claude находит его по `--add-dir /opt/box`.
- `incus/` — Incus в контейнере и его первая настройка; `base/`, `browser/`, `vpn/` — образы контейнеров агентов.
- Свои правки в коде — `docker compose up -d --build`. Метка версии (`v1.0`) собирает и выкладывает образы:
  `.github/workflows/images.yml`.

Лицензия — [MIT](LICENSE).
