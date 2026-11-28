"""Первый вход в Telegram для чтения каналов: python -m jobbot.tg_login

Запускается вручную один раз: Telethon спросит номер телефона, код из Telegram
и пароль двухэтапной проверки (если включён). Сессия сохраняется в data/telegram.session —
это ключ к аккаунту, файл не передавайте и не коммитьте.
Рекомендуется отдельный аккаунт только для чтения каналов.
"""

from __future__ import annotations

import asyncio
import sys

from jobbot.config import get_settings
from jobbot.telegram.telethon_gateway import SESSION_PATH, create_client


async def login() -> int:
    settings = get_settings()
    if not settings.tg_api_id or not settings.tg_api_hash:
        print("Не заданы TG_API_ID и TG_API_HASH в .env.\n"
              "Получите их на https://my.telegram.org → API development tools.")
        return 1
    client = create_client(settings.tg_api_id, settings.tg_api_hash.get_secret_value())
    await client.start()  # интерактивно: телефон, код, пароль 2FA
    me = await client.get_me()
    name = " ".join(x for x in (me.first_name, me.last_name) if x)
    print(f"Вход выполнен: {name} (@{me.username or '—'}). Сессия: {SESSION_PATH}.session")
    await client.disconnect()
    return 0


def main() -> int:
    return asyncio.run(login())


if __name__ == "__main__":
    sys.exit(main())
