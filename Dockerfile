FROM python:3.14-slim-bookworm
COPY --from=ghcr.io/astral-sh/uv:0.5.27 /uv /bin/uv
ENV LANG=C.UTF-8 PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
# git и ssh — заметки; acl — права папок нового воркспейса, agents.create(). Клон заметок принадлежит не root — safe.directory.
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl git openssh-client acl \
 && rm -rf /var/lib/apt/lists/* && git config --system safe.directory '*'
RUN uv pip install --system --no-cache "aiogram==3.30.0" "dbos==3.8.0" "psycopg[binary]==3.3.11" pyyaml "icalendar==7.3.3" "recurring-ical-events==3.10.3"
# окно браузера агента (src/web.py): подключаться сразу, вписывать экран, качество — под плавность
RUN mkdir /opt/novnc && curl -fsSL https://github.com/novnc/noVNC/archive/refs/tags/v1.7.0.tar.gz | tar xz -C /opt/novnc --strip-components=1 \
 && echo '{"autoconnect":true,"reconnect":true,"resize":"scale","quality":5}' > /opt/novnc/defaults.json
COPY src /app
# скиллы коробки: главным в LXC, agents.plan()
COPY skills /opt/box/.claude/skills
CMD ["python", "/app/main.py"]
