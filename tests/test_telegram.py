"""Этап 5: Telegram-каналы — разбор постов, список каналов в config.yaml, чтение через шлюз, /channels."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiogram.types import CallbackQuery, User as TgUser
from sqlalchemy import func, select
from telethon.tl.types import (
    KeyboardButtonRow,
    Message as TlMessage,
    MessageEntityBold,
    MessageEntityTextUrl,
    MessageEntityUrl,
    PeerChannel,
    ReplyInlineMarkup,
)

from jobbot.bot import channels_cmd
from jobbot.config import TelegramRulesConfig, load_app_config
from jobbot.db.models import Channel, SourceState, Vacancy, VacancyLink, utcnow
from jobbot.delivery.batch import _source_title
from jobbot.pipeline.dedup import save_new
from jobbot.pipeline.normalize import normalize
from jobbot.sources.base import RawVacancy
from jobbot.telegram.channels import (
    ChannelRefError,
    parse_channel_ref,
    replace_channels_block,
    save_channels,
)
from jobbot.telegram.parse import (
    Post,
    VacancyRules,
    extract_salary,
    extract_title,
    parse_post,
)
from jobbot.telegram.reader import ChannelInfo, ChannelNotFound, FloodWait, TelegramReader
from jobbot.telegram.telethon_gateway import _button_url, message_to_post

from tests.test_wizard import UID, FakeChat

RULES = VacancyRules(TelegramRulesConfig())
DATE = datetime(2026, 11, 27, 9, 0, tzinfo=UTC)

QA_POST = """#вакансия #qa
Senior QA Engineer
Компания: Acme
Локация: удалённо, РФ
Зарплата: от 200 000 до 250 000 ₽
Требования: опыт от 3 лет, команда 150 человек.
Отклик: https://acme.example/jobs/42"""


def post(text=QA_POST, channel="remowork_ru", mid=101, bold=None, urls=None, date=DATE):
    return Post(channel=channel, message_id=mid, date=date, text=text,
                bold=bold or [], urls=urls or [])


# --- «это вакансия» ------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "#вакансия QA", "#Vacancy: QA", "Ищем тестировщика", "Требуется дизайнер",
    "Обязанности: тестировать", "Вилка 3-4k", "Responsibilities: test",
    "Открыты вакансии в команду",  # окончание слова не важно
    "ЗАРПЛАТЫ обсуждаются", "#вакансии_qa", "Наши требования",
])
def test_is_vacancy_markers(text):
    assert RULES.is_vacancy(text)


@pytest.mark.parametrize("text", ["", "Доброе утро, подписчики!", "Дайджест новостей рынка"])
def test_not_vacancy_without_markers(text):
    assert not RULES.is_vacancy(text)


def test_marker_needs_word_start():
    assert not RULES.is_vacancy("суперищем и прочее")  # «ищем» не с начала слова


@pytest.mark.parametrize("text", [
    "Ищем учеников на курс тестировщика — вакансия мечты после курсов!",  # TC-07
    "Требуется ... промокод JOB10",
    "#реклама Вакансия в банке",
    "Вакансия QA. erid: 2SDnjc1",
])
def test_tc07_ads_are_not_vacancies(text):
    assert not RULES.is_vacancy(text)


def test_rules_from_config_override():
    rules = VacancyRules(TelegramRulesConfig(vacancy_markers=["hiring"], ad_stopwords=[]))
    assert rules.is_vacancy("We are HIRING")
    assert not rules.is_vacancy("Вакансия QA")


# --- название, зарплата, поля ----------------------------------------------------

def test_title_first_meaningful_line_skips_hashtags():
    assert extract_title(post()) == "Senior QA Engineer"


def test_title_bold_inside_long_first_line():
    line = ("Мы растём и поэтому ищем Python-разработчика (Middle) в команду платформы, "
            "которая помогает тысячам магазинов продавать больше и быстрее")
    p = post(line + "\n#вакансия", bold=["Python-разработчика (Middle)"])
    assert extract_title(p) == "Python-разработчика (Middle)"


def test_title_bold_subheading_ignored():
    p = post("Тестировщик\nТребования\n— опыт", bold=["Требования"])
    assert extract_title(p) == "Тестировщик"


def test_split_company_guards():
    from jobbot.telegram.parse import split_company
    assert split_company("Видеопродюсер (удаленно, съемки в Москве)") == (
        "Видеопродюсер (удаленно, съемки в Москве)", None)
    assert split_company("Аналитик | VK") == ("Аналитик", "VK")
    assert split_company("Маркетолог в маркетинговое агентство") == (
        "Маркетолог в маркетинговое агентство", None)


def test_title_bold_field_label_ignored():
    p = post("Компания: Acme\nВакансия: Product Manager\nТребования: ...", bold=["Компания: Acme"])
    assert extract_title(p) == "Product Manager"


def test_title_prefix_and_emoji_stripped():
    p = post("💼 Вакансия: Data Analyst — Junior\nИщем аналитика")
    assert extract_title(p) == "Data Analyst — Junior"


def test_salary_rub_range():
    s = extract_salary(QA_POST)
    assert (s.salary_from, s.salary_to, s.currency) == (200000, 250000, "RUB")


def test_salary_usd_k():
    s = extract_salary("Ищем QA\nВилка: $3k–4k\nУдалённо")
    assert (s.salary_from, s.salary_to, s.currency) == (3000, 4000, "USD")


def test_numbers_without_salary_context_ignored():
    assert extract_salary("Ищем QA\nОпыт от 3 лет, команда 150 человек, офис на 2000 м²") is None


def test_salary_line_url_ignored():
    assert extract_salary("Зарплата по ссылке https://site.example/job/12345") is None


def test_parse_post_full():
    raw = parse_post(post(urls=["https://acme.example/jobs/42", "https://t.me/remowork_ru/5"]),
                     RULES)
    assert raw.source == "telegram"
    assert raw.url == "https://t.me/remowork_ru/101"
    assert raw.external_id == "remowork_ru/101"
    assert raw.company == "Acme"
    assert raw.location == "удалённо, РФ"
    assert (raw.salary_from, raw.salary_to, raw.currency, raw.salary_period) == (
        200000, 250000, "RUB", "month")
    assert raw.extra_urls == ["https://acme.example/jobs/42"]  # ссылки на свой канал — не нужны
    item = normalize(raw)
    assert item.grade == "senior" and item.work_format == "remote" and item.language == "ru"
    assert "Требования" in item.description


def test_parse_post_not_vacancy_or_no_title():
    assert parse_post(post("Доброе утро!"), RULES) is None
    assert parse_post(post("#вакансия #qa"), RULES) is None


def test_angle_brackets_survive_normalization():
    item = normalize(parse_post(post("Ищем QA\nОпыт <3 лет, зарплата > 1000 $"), RULES))
    assert "<3 лет" in item.description


def test_digest_is_one_record():
    text = "Подборка вакансий:\n1. QA — Acme\n2. Python — Beta\n3. PM — Gamma"
    raw = parse_post(post(text), RULES)
    assert raw is not None and raw.title == "Подборка вакансий"


# --- Telethon-сообщение → Post ---------------------------------------------------

def test_message_to_post_entities_and_buttons():
    text = "Ищем QA Lead\nПодробнее на сайте и acme.example/a"
    msg = TlMessage(
        id=7, peer_id=PeerChannel(1), date=DATE, message=text,
        entities=[
            MessageEntityBold(offset=5, length=7),
            MessageEntityTextUrl(offset=text.index("сайте"), length=5, url="https://acme.example/job"),
            MessageEntityUrl(offset=text.index("acme.example/a"), length=len("acme.example/a")),
        ],
        reply_markup=ReplyInlineMarkup(rows=[KeyboardButtonRow(buttons=[])]),
    )
    p = message_to_post(msg, "chan")
    assert p.bold == ["QA Lead"]
    assert p.urls == ["https://acme.example/job", "https://acme.example/a"]
    assert (p.channel, p.message_id, p.date) == ("chan", 7, DATE)


def test_button_url_duck_typed():
    assert _button_url(SimpleNamespace(url="https://a.example/x")) == "https://a.example/x"
    assert _button_url(SimpleNamespace(type=SimpleNamespace(url="https://b.example"))) == "https://b.example"
    assert _button_url(SimpleNamespace(data=b"cb")) is None


# --- список каналов --------------------------------------------------------------

@pytest.mark.parametrize("ref, name", [
    ("@Remowork_RU", "remowork_ru"), ("yojob", "yojob"), ("t.me/uiux_job", "uiux_job"),
    ("https://t.me/s/finexecutive", "finexecutive"), ("https://t.me/promopoisk/123", "promopoisk"),
    ("telegram.me/theypaywell?x=1", "theypaywell"),
])
def test_parse_channel_ref(ref, name):
    assert parse_channel_ref(ref) == name


@pytest.mark.parametrize("ref", ["https://t.me/+AbCdEf123", "t.me/joinchat/AbC", "@ab", "1chan",
                                 "https://example.com/x", ""])
def test_parse_channel_ref_errors(ref):
    with pytest.raises(ChannelRefError):
        parse_channel_ref(ref)


YAML = """# шапка
sources:
  telegram:
    enabled: true

# Telegram-каналы
channels:
  - old_one
  - old_two   # комментарий

# Разбор постов
telegram:
  join_pause_sec: 10
"""


def test_replace_channels_block_keeps_rest():
    out = replace_channels_block(YAML, ["a_chan", "b_chan"])
    assert "channels:\n  - a_chan\n  - b_chan\n\n# Разбор постов\ntelegram:" in out
    assert out.startswith("# шапка\nsources:\n  telegram:\n    enabled: true\n\n# Telegram-каналы\n")
    assert "old_one" not in out


def test_replace_channels_block_inline_empty_and_missing():
    assert replace_channels_block("a: 1\nchannels: [x, y]\nb: 2\n", []) == "a: 1\nchannels: []\nb: 2\n"
    assert replace_channels_block("a: 1", ["z_chan"]) == "a: 1\n\nchannels:\n  - z_chan\n"


def test_save_channels_roundtrip(tmp_path: Path):
    path = tmp_path / "config.yaml"
    path.write_text(YAML, encoding="utf-8")
    save_channels(path, ["new_chan"])
    cfg = load_app_config(path)
    assert cfg.channels == ["new_chan"] and cfg.telegram.join_pause_sec == 10


def test_example_config_channels_and_rules(app_config):
    assert "promopoisk" in app_config.channels and len(app_config.channels) == 6
    assert not {"remowork_ru", "uiux_job", "distantsiya", "yojob"} & set(app_config.channels)
    assert "#вакансия" in app_config.telegram.vacancy_markers
    assert "erid" in app_config.telegram.ad_stopwords


# --- чтение каналов (фейковый шлюз) -----------------------------------------------

class FakeGateway:
    def __init__(self, authorized=True, joined=(), missing=(), flood=0):
        self.authorized = authorized
        self.joined = set(joined)
        self.missing = set(missing)
        self.flood = flood
        self.posts: dict[str, list[Post]] = {}
        self.calls: list[tuple] = []
        self.callback = None

    async def connect(self):
        return self.authorized

    async def resolve(self, username):
        if username in self.missing:
            raise ChannelNotFound("канал не найден или закрыт")
        return ChannelInfo(peer_id=peer(username), title=username.title(),
                           joined=username in self.joined)

    async def join(self, username):
        self.calls.append(("join", username))
        if self.flood:
            seconds, self.flood = self.flood, 0
            raise FloodWait(seconds)
        self.joined.add(username)

    async def history(self, username, min_id, since, limit):
        self.calls.append(("history", username, min_id))
        return [p for p in self.posts.get(username, [])
                if p.message_id > min_id and p.date >= since]

    def on_new_post(self, callback):
        self.callback = callback

    async def disconnect(self):
        self.calls.append(("disconnect",))


class Sleeps(list):
    async def __call__(self, seconds):
        self.append(seconds)


def peer(name):
    return -100 - sum(map(ord, name))


@pytest.fixture
def cfg(app_config):
    app_config.channels = ["alpha_ch", "beta_chan"]
    return app_config


async def count(sm, model):
    async with sm() as s:
        return await s.scalar(select(func.count()).select_from(model))


async def test_reader_not_authorized(sessionmaker, cfg):
    reader = TelegramReader(FakeGateway(authorized=False), sessionmaker, cfg)
    await reader.start()
    assert not reader.connected and "tg_login" in reader.summary()
    async with sessionmaker() as s:
        state = await s.get(SourceState, "telegram")
    assert "tg_login" in state.last_error and state.consecutive_failures == 1


async def test_reader_joins_one_by_one_and_catches_up(sessionmaker, cfg):
    gw = FakeGateway(joined={"beta_chan"})
    now = utcnow().replace(tzinfo=UTC)
    gw.posts["alpha_ch"] = [
        post(channel="alpha_ch", mid=1, date=now - timedelta(hours=100)),  # глубже 72 ч
        post(channel="alpha_ch", mid=2, date=now - timedelta(hours=1)),
        post("Доброе утро!", channel="alpha_ch", mid=3, date=now),
    ]
    sleeps = Sleeps()
    reader = TelegramReader(gw, sessionmaker, cfg, sleep=sleeps)
    await reader.start()

    assert [c for c in gw.calls if c[0] == "join"] == [("join", "alpha_ch")]  # beta уже подписан
    assert sleeps == [cfg.telegram.join_pause_sec]
    assert reader.summary() == "подключено каналов 2 из 2"
    assert await count(sessionmaker, Vacancy) == 1
    async with sessionmaker() as s:
        rows = {c.username: c for c in (await s.execute(select(Channel))).scalars()}
        state = await s.get(SourceState, "telegram")
    assert rows["alpha_ch"].last_message_id == 3 and rows["alpha_ch"].title == "Alpha_Ch"
    assert rows["beta_chan"].last_message_id is None
    assert state.last_success_at is not None and state.last_error is None

    # после перезапуска догон начинается с last_message_id
    reader2 = TelegramReader(gw, sessionmaker, cfg, sleep=Sleeps())
    await reader2.start()
    assert ("history", "alpha_ch", 3) in gw.calls


async def test_reader_flood_wait_waits_and_retries(sessionmaker, cfg):
    gw = FakeGateway(flood=42)
    sleeps = Sleeps()
    reader = TelegramReader(gw, sessionmaker, cfg, sleep=sleeps)
    await reader.start()
    assert [c for c in gw.calls if c == ("join", "alpha_ch")] == [("join", "alpha_ch")] * 2
    assert sleeps[0] == 42 and reader.status["alpha_ch"].state == "ok"


async def test_reader_channel_not_found(sessionmaker, cfg):
    reader = TelegramReader(FakeGateway(missing={"beta_chan"}), sessionmaker, cfg, sleep=Sleeps())
    await reader.start()
    assert reader.status["beta_chan"].state == "error"
    assert "не найден" in reader.status["beta_chan"].error
    assert reader.summary() == "подключено каналов 1 из 2"


async def test_reader_live_post(sessionmaker, cfg):
    gw = FakeGateway(joined={"alpha_ch", "beta_chan"})
    reader = TelegramReader(gw, sessionmaker, cfg, sleep=Sleeps())
    await reader.start()
    await gw.callback(-999, post(channel="", mid=5))  # чужой чат
    assert await count(sessionmaker, Vacancy) == 0
    await gw.callback(peer("beta_chan"), post(channel="", mid=5))
    await gw.callback(peer("beta_chan"), post(channel="", mid=5))  # повтор — дубль
    assert await count(sessionmaker, Vacancy) == 1
    async with sessionmaker() as s:
        link = await s.scalar(select(VacancyLink))
        row = await s.scalar(select(Channel).where(Channel.username == "beta_chan"))
    assert link.url == "https://t.me/beta_chan/5" and row.last_message_id == 5


async def test_reader_add_and_remove(sessionmaker, cfg):
    gw = FakeGateway(joined={"alpha_ch", "beta_chan"})
    reader = TelegramReader(gw, sessionmaker, cfg, sleep=Sleeps())
    await reader.start()
    cfg.channels.append("gamma_ch")
    status = await reader.add_channel("gamma_ch")
    assert status.state == "ok" and ("join", "gamma_ch") in gw.calls
    cfg.channels.remove("alpha_ch")
    await reader.remove_channel("alpha_ch")
    await gw.callback(peer("alpha_ch"), post(channel="", mid=9))
    assert await count(sessionmaker, Vacancy) == 0
    async with sessionmaker() as s:
        enabled = {c.username: c.enabled for c in (await s.execute(select(Channel))).scalars()}
    assert enabled == {"alpha_ch": False, "beta_chan": True, "gamma_ch": True}


async def test_reader_add_when_not_connected(sessionmaker, cfg):
    reader = TelegramReader(FakeGateway(authorized=False), sessionmaker, cfg)
    await reader.start()
    status = await reader.add_channel("gamma_ch")
    assert status.state == "error" and "tg_login" in status.error


# --- TC-06: одна вакансия на сайте и в канале ------------------------------------------

def _site_item():
    return normalize(RawVacancy(source="remoteok", url="https://remoteok.com/remote-jobs/42",
                                external_id="42", title="Backend Developer", company="Zeta"))


def _tg_item(mid=7):
    return normalize(parse_post(post("Ищем Backend Developer\nПодробнее по ссылке", channel="chan",
                                     mid=mid, urls=["https://remoteok.com/remote-jobs/42"]), RULES))


async def test_tc06_post_links_to_existing_vacancy(sessionmaker):
    async with sessionmaker() as s:
        await save_new(s, [_site_item()])
        assert await save_new(s, [_tg_item()]) == []
        await s.commit()
        links = (await s.execute(select(VacancyLink).order_by(VacancyLink.id))).scalars().all()
    assert [(l.source, l.url) for l in links] == [
        ("remoteok", "https://remoteok.com/remote-jobs/42"), ("telegram", "https://t.me/chan/7")]
    assert len({l.vacancy_id for l in links}) == 1


async def test_tc06_site_after_post_takes_its_link(sessionmaker):
    async with sessionmaker() as s:
        await save_new(s, [_tg_item()])
        assert await save_new(s, [_site_item()]) == []
        await s.commit()
        links = (await s.execute(select(VacancyLink).order_by(VacancyLink.id))).scalars().all()
    assert sorted(l.source for l in links) == ["remoteok", "telegram"]
    assert await count(sessionmaker, Vacancy) == 1


def test_card_label_for_channel(app_config):
    assert _source_title(app_config, "telegram", "https://t.me/yojob/12") == "Telegram @yojob"
    assert _source_title(app_config, "remoteok", "https://remoteok.com/x") == "Remote OK"


# --- /channels ---------------------------------------------------------------------------

class ChannelsChat(FakeChat):
    def __init__(self, sm, app_config, config_path, reader=None):
        super().__init__(sm, app_config)
        self.config_path, self.reader = config_path, reader

    async def send(self, text: str):
        msg = self.message(text)
        if text == "/channels":
            return await self.run(lambda: channels_cmd.cmd_channels(
                msg, self.state, self.cfg, self.reader))
        return await self.run(lambda: channels_cmd.on_channel_text(
            msg, self.state, self.cfg, self.config_path, self.reader))

    async def press(self, label_part: str):
        matches = [d for t, d in self.buttons().items() if label_part in t]
        assert matches, f"нет кнопки «{label_part}» среди {list(self.buttons())}"
        query = CallbackQuery(id="1", from_user=TgUser(id=UID, is_bot=False, first_name="T"),
                              chat_instance="c", data=matches[0], message=self.message("x"))
        if matches[0] == "ch:add":
            return await self.run(lambda: channels_cmd.on_add(query, self.state))
        return await self.run(lambda: channels_cmd.on_delete(
            query, self.cfg, self.config_path, self.reader))


@pytest.fixture
def cfg_file(tmp_path, cfg):
    path = tmp_path / "config.yaml"
    path.write_text(YAML, encoding="utf-8")
    save_channels(path, cfg.channels)
    return path


async def test_channels_command_without_reader(sessionmaker, cfg, cfg_file):
    chat = ChannelsChat(sessionmaker, cfg, cfg_file)
    await chat.send("/channels")
    assert "TG_API_ID" in chat.last and "@alpha_ch" in chat.last
    await chat.press("Добавить")
    await chat.send("@Gamma_Ch, t.me/+secret alpha_ch")
    replies = chat.texts[-2]
    assert "@gamma_ch добавлен в config.yaml" in replies
    assert "приглашения не поддерживаются" in replies and "@alpha_ch уже в списке" in replies
    assert load_app_config(cfg_file).channels == ["alpha_ch", "beta_chan", "gamma_ch"]
    assert "telegram:\n  join_pause_sec: 10" in cfg_file.read_text(encoding="utf-8")

    await chat.press("✖ @beta_chan")
    assert load_app_config(cfg_file).channels == ["alpha_ch", "gamma_ch"]
    assert "@beta_chan" not in chat.last and "@gamma_ch" in chat.last


async def test_channels_bad_input_keeps_waiting(sessionmaker, cfg, cfg_file):
    chat = ChannelsChat(sessionmaker, cfg, cfg_file)
    await chat.send("/channels")
    await chat.press("Добавить")
    await chat.send("   ")
    assert "Не нашёл имени канала" in chat.last
    assert await chat.state.get_state() == channels_cmd.ChannelInput.waiting.state


async def test_channels_with_reader_statuses(sessionmaker, cfg, cfg_file):
    gw = FakeGateway(joined={"alpha_ch"}, missing={"beta_chan", "nope_chan"})
    reader = TelegramReader(gw, sessionmaker, cfg, sleep=Sleeps())
    await reader.start()
    chat = ChannelsChat(sessionmaker, cfg, cfg_file, reader)
    await chat.send("/channels")
    assert "✅ @alpha_ch — Alpha_Ch" in chat.last and "⚠️ @beta_chan" in chat.last
    await chat.press("Добавить")
    await chat.send("@nope_chan @gamma_ch")
    replies = chat.texts[-2]
    assert "✅ @gamma_ch подключён" in replies
    assert "⚠️ @nope_chan добавлен в список, но не читается: канал не найден" in replies


@pytest.mark.parametrize("text, expected", [
    ("ЗП: 150-200 тыс. руб", (150000, 200000, "RUB")),
    ("Вилка $3–4k", (3000, 4000, "USD")),
    ("Зарплаты до 3000 $", (None, 3000, "USD")),
    ("Оклад 1500 - 2k $", (1500, 2000, "USD")),
])
def test_salary_multiplier_shared_in_range(text, expected):
    s = extract_salary(text)
    assert (s.salary_from, s.salary_to, s.currency) == expected


# --- реальные посты (фикстура с веб-превью каналов) ---------------------------------------

def _fixture_posts():
    import json
    data = json.loads((Path(__file__).parent / "fixtures" / "telegram_posts.json")
                      .read_text(encoding="utf-8"))
    return {(p["channel"], p["message_id"]): Post(p["channel"], p["message_id"],
                                                   datetime.fromisoformat(p["date"]), p["text"],
                                                   p["bold"], p["urls"]) for p in data["posts"]}


REAL = _fixture_posts()


@pytest.mark.parametrize("key, title, company, salary", [
    (("theypaywell", 7190), "Тестировщик", None, (None, 150000, "RUB")),
    (("perezvonyu", 9402), "Продакт-менеджер", 'АО "ВАЛЕНТА ФАРМ"', None),
    (("finexecutive", 5312), "Директор по внутреннему аудиту", "УК «Росводоканал»", (530000, None, "RUB")),
    (("finexecutive", 5307), "МОСКОВСКАЯ БИРЖА | 5 ВАКАНСИЙ", None, None),
    (("promopoisk", 15226), "Менеджер по продажам B2B", "Chubox", (60000, 90000, "RUB")),
    (("well_paid_job", 393), "Две свежие вакансии на удаленке", None, (None, 70000, "RUB")),
    (("yojob", 11233), "Менеджер по развитию бизнес решений и ИТ сервисов", "Пивоварни Бочкарев", None),
    (("vdhl_good", 34057), "Love Republic ищет ВЕДУЩЕГО ДИЗАЙНЕРА аксессуаров", "Love Republic", None),
])
def test_real_vacancy_posts(key, title, company, salary):
    raw = parse_post(REAL[key], RULES)
    assert raw is not None
    item = normalize(raw)
    assert (item.title, item.company) == (title, company)
    got = (item.salary_from, item.salary_to, item.currency) if item.currency else None
    assert got == salary


def test_real_remote_and_format():
    item = normalize(parse_post(REAL[("theypaywell", 7190)], RULES))
    assert item.work_format == "remote" and item.url == "https://t.me/theypaywell/7190"


@pytest.mark.parametrize("key", [
    ("finexecutive", 5306),  # «Friday's fun»
    ("promopoisk", 15230),   # реклама обучения
    ("remowork_ru", 1710),   # книжная рекомендация
    ("vdhl_good", 34043),    # цитата дня
    ("yojob", 11240),        # короткий пост без маркеров — известное ограничение правил ТЗ
])
def test_real_non_vacancy_posts(key):
    assert parse_post(REAL[key], RULES) is None
