# Образ бота поиска вакансий. Сборка и запуск — см. README, раздел «Docker».
FROM python:3.12-slim

ENV PYTHONUTF8=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY alembic.ini config.example.yaml ./
COPY jobbot ./jobbot

# Не root: uid 1000 совпадает с обычным пользователем Linux — смонтированные data/, logs/
# и config.yaml остаются доступны и с хоста.
RUN useradd --uid 1000 --create-home bot \
    && mkdir -p /app/data /app/logs \
    && chown -R bot:bot /app
USER bot

# База SQLite, сессия Telethon и логи — снаружи контейнера
VOLUME ["/app/data", "/app/logs"]

CMD ["python", "-m", "jobbot.main"]
