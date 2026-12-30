"""BelkaBoxV2: DBOS, бот и панель в одном процессе и одном event loop."""

import asyncio
import logging
import os

from aiogram import Bot
from dbos import DBOS

import actions
import adapters.calendar  # noqa: F401 — инструменты в Gateway
import adapters.mail  # noqa: F401
import adapters.pachca  # noqa: F401
import adapters.paperless  # noqa: F401
import adapters.telegram  # noqa: F401
import notes
import agents
import browser
import gateway
import live
import flows
import schedules
import threads
import tg
import web

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


async def main() -> None:
    os.umask(0o002)  # файлы воркспейсов правит и человек, через группу
    DBOS(config={
        "name": "belkaboxv2",
        "system_database_url": os.environ["DATABASE_URL"],
        # Постоянная версия: по умолчанию DBOS берёт хэш кода и после любой правки не
        # восстанавливает ждущие workflow прежней версии.
        "application_version": "1",
    })
    tg.bot = (t := os.environ.get("TG_BOT_TOKEN")) and Bot(t) or None  # до launch: восстановленные прогоны пишут в темы
    stuck = await actions.init()  # таблицы — тоже до launch
    await threads.init()
    await schedules.init()
    await live.interrupted()
    await agents.cleanup()  # до launch: DBOS повторит прерванные прогоны в новых контейнерах
    # launch внутри запущенного loop: workflow идут в нём же, рядом с ботом и панелью.
    DBOS.launch()
    await flows.init()
    await gateway.start()  # до reload: он уже запускает прогоны
    await flows.reload()
    flows.WATCHERS.append(asyncio.create_task(flows.rescan()))  # ссылка — чтобы сборщик мусора не снял
    flows.WATCHERS.append(asyncio.create_task(flows.bases()))
    flows.WATCHERS.append(asyncio.create_task(browser.sweeper()))
    flows.WATCHERS.append(asyncio.create_task(notes.puller()))
    flows.WATCHERS.append(asyncio.create_task(actions.sweeper()))
    if port := os.environ.get("WEB_PORT"):
        await web.start(int(port))
    await live.warm_all()
    for row in stuck:
        await tg.post(row["agent"], row["thread_id"], f"Действие #{row['id']} прервано рестартом посреди "
                      "исполнения. Повтора не будет — проверь, выполнилось ли оно.")
    if tg.bot:
        await tg.dp.start_polling(tg.bot)
    else:  # только панель
        await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
