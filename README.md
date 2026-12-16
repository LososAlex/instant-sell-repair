# repair-worker (mm2-swap)

Воркер автопочинки ботов mm2-swap с тикет-системой. Крутится на сервере, опрашивает прод, сам чинит что может, остальное — через очередь тикетов `repair_queue` (как в прод-ФС).

Статус: **набросок** (часть допущений помечена ниже).

## Что делает

Бесконечный цикл (`POLL_INTERVAL_SEC`, по умолчанию 600 с = 10 мин): `GET /api/v1/bots/broken`, по каждому боту — как в прод-ФС.

Бот матчится с mongo `accounts_p2p` по `roblox_id` (оттуда берём куки — туда воркеры пишут свежее). Дальше смотрим **последний тикет** бота:

1. **Активный тикет** (`queued`/`in_progress`) → пропуск, его чинят.
2. **Тикет `fixed`** (фиксер обновил `accounts_p2p`) → до-применяем `repair`, статус тикета **не меняем** (как в ФС); бот после repair уходит из брокенов:
   - `reason = captcha` → `repair` только с `bot_id` (без данных);
   - `reason = refresh_invalid` (куки) → `repair` с `roblox_auth = cookies[0]` (свежие).
3. **Тикета нет / `failed`** → обычный путь по `state`:

| `state` | Условие | Действие |
|---|---|---|
| `BROKEN` | `cookies ≥ 2` | Автопочинка: гейтом проверяем запасные `cookies[1:]` по порядку до первой живой; мёртвую (`401`) сразу убираем из списка. Живая → `repair` ею, `cookies = [она, *непроверенные после неё]` (`cookies[0]` и мёртвые уходят). Все мёртвые → тикет `refresh_invalid`. `repair != 200` → retry на следующих циклах; после `MAX_REPAIR_ATTEMPTS` (3) подряд → алерт в тред `general` и **продолжаем пробовать** (тикет не заводим) |
| `BROKEN` | `cookies < 2` | Тикет `refresh_invalid` (нужна регенерация кук) |
| `CAPTCHA` | — | Тикет `captcha` (ручная починка) |
| иной | — | Пропуск с логом |

Счётчик неудачных авто-починок (`repair != 200`) — в памяти процесса, по попытке за цикл. Каждые 3 неудачи подряд → одно сообщение в `general`, затем счётчик сбрасывается и ретраи продолжаются. При перезапуске воркера сбрасывается.

При `fixed`-тикете после успешного `repair` тикет → `status = resolved` (**и капча, и куки**). Это нужно, чтобы **повторный слом** бота трактовался как свежий инцидент: последний тикет будет `resolved` (не `fixed`), и воркер пойдёт обычным путём — заведёт новый тикет / авто-починит новой кукой, — а не зациклит применение старой куки из старого тикета.

Прод-uuid для `/repair` берём прямо из `/broken` (поле `bot_id`). Postgres бэка нужен только списанию
пустых ботов (капча, замодеренные TRADE): число предметов `/broken` не отдаёт.

### Списание замодеренных INVENTORY и пустых TRADE → `DEAD` (с 02.10, TRADE — с 19.10)

До починки, каждый цикл: бот из `/broken` с `type = INVENTORY` или `TRADE` с **0 предметов** в
`inventory_items` БД бэка, у которого по нику есть **незакрытый** тикет `moderated` (`queued` /
`in_progress`), уходит в `DEAD` через
`PATCH /api/v1/bots/{roblox_account_id}/dead` с заголовком `x-cv-key` (`CV_KEY` в `.env`). Ручка
ветеранского флоу из `swaps-back` (`modules/bots/cv-dead`): ставит только `state = DEAD`, повтор —
no-op. Дальше такого бота не чиним. Событие `bot_dead` уходит в Grafana, список — в `general`.

- Зачем: аккаунт замодерен Roblox и не чинится ничем, а `BROKEN` держит место в лимите парка, и ротатор
  не может залить замену. После `DEAD` ротатор сам переведёт запись в `done` в mongo.
- Почему безопасно: у `INVENTORY` нет стока (на 01.10 у 180 живых — 0 предметов), у пустого `TRADE` —
  тоже. `TRADE` с предметами не трогаем (их — руками, `DeadModeratedByList.py`). Без `SWAPS_PG_DSN`
  пустоту не проверить — списываем только `INVENTORY`.
  Откат — `PATCH /bots/repair` (переводит в `OFFLINE`, на состояние не смотрит).
- После `DEAD` незакрытые тикеты `moderated` бота закрываем: `status = resolved`, `resolved_at`,
  в `notes` — что бот списан. Если `DEAD` не прошёл, тикет остаётся открытым, попытка повторится на
  следующем цикле.
- Предохранитель `MAX_DEAD_PER_TICK` (20): больше за цикл не списываем, о лишних пишем в `general`.
- Пустой `CV_KEY` — шаг выключен.

### Списание пустых капча-ботов → `DEAD` (с 14.10)

Сразу после замодеренных: бот из `/broken` с `type` `TRADE` или `INVENTORY`, у которого капча
(`reason = TRADE_CAPTCHA_ERROR` или по нику есть незакрытый тикет `captcha`) и **0 предметов** в
`inventory_items` БД бэка, уходит в `DEAD` той же ручкой и с тем же ключом, что замодеренные.

- Зачем: чинить капчу руками ради пустого бота незачем (решение Алексея 14.10), а `BROKEN` держит место
  в лимите парка. Стока нет — терять нечего, ротатор переведёт запись в `done` и зальёт замену.
  На 14.10 в прод-свопе таких было 66 (TRADE 44, INVENTORY 22).
- `VETERAN` не трогаем — у него свой флоу CV (`CAPTCHA_EMPTY_TYPES` в `config.py`).
- Предметы берём из Postgres бэка, куда смотрит `API_URL` (`SWAPS_PG_DSN` в `.env`, только чтение):
  `/broken` их не отдаёт. Пустой `SWAPS_PG_DSN` или `CV_KEY` — шаг выключен.
- После `DEAD` незакрытые тикеты `captcha` бота закрываем (`resolved`). Предохранитель тот же —
  `MAX_DEAD_PER_TICK` за цикл, о лишних пишем в `general`.
- С 2026-12-13 шаг временно выключено (Алексей, 13.12: смотрим, ловят ли капчу в проде; вернуть — `True`): `WRITE_OFF_CAPTCHA = False` в `config.py`, капча-бот остаётся `BROKEN`
  с тикетом на ручную починку.

### Adopt без трейд-лицензии → снова в прогрев (с 2026-12-17, Алексей)

Бот **Adopt** (`REWARM_GAMES`) из `/broken` с `reason = TRADE_NO_LICENSE` не списывается. Всё это время он `BROKEN` в бэке
и держит место в парке. Что делает `rewarm`:

1. `accounts_p2p.status` → `pending_warmup`, снимает `adopt_ready` и `games.920587237` (иначе прогрев считает Adopt
   пройденным). Прежние `status` и `iteration` кладёт в `accounts_p2p.rewarm`.
2. Прогрев довёл бота до `ready` → возвращает прежний статус (`adopt_instant_sell_prod` / `adopt_swap_prod`) и `iteration`.
3. Тем же циклом, без паузы после прогрева → гейт not-approved и `repair` свежей кукой, `rewarm` удаляется.

- `iteration` прячем, потому что по нему ротаторы и заливки берут ботов из `ready`: иначе прод-бота увели бы.
- Запись `adopt_swap` не трогаем, она остаётся `prod`.
- Не вернулся за `REWARM_ALERT_H` (24 ч) или статус был не прод — алерт в `general`. Счётчик — `no_license_returns`.
- С предметами и пустые — одинаково. MM2 без лицензии — как раньше, `repair` с `bot_id`.
- До 17.12 пустых списывали в `DEAD` (`exit_reason = no_license`).

### Нет доступа к приватному серверу → переотправка VIP (с 14.10)

`reason = NO_ACCESS_TO_PRVT_SERVER`: берём запись свопа игры бота (`collection` в `GAMES`: MM2 — `mm2_swap`,
Adopt — `adopt_swap`; по `roblox_id`) и шлём `PATCH /bots/repair` с `private_server_link = roblox_link` и
`access_code`. Кука не трогается, бота поднимает бэк.

- **MM2** (`vip_required`): чиним, только если VIP куплен и не истёк (`vip_server_until` в будущем). Сервер
  покупает Worker3 и пишет ссылку, код и срок именно в `mm2_swap` (с `accounts_p2p` они не совпадают).
  VIP истёк → не чиним, алерт в `general` «нужна докупка».
- **MM2, VIP не куплен** → покупаем через Worker3 (`POST /mm2/buy-vip` по нику, `VIP_API_KEY` в `.env`) и чиним
  новой ссылкой. Гейт Worker3 пускает только `status = unready` и после покупки ставит `ready`, поэтому на время
  вызова бот в `mm2_swap` переводится `prod → unready` (атомарно, только если был `prod`), а в `finally` при любом
  исходе — обратно в `prod` (решение Алексея 14.10). Окно ~5–15 с: ротатор в нём может принять бота за запас и
  залить — его `POST /bots` вернёт `BOT_ALREADY_EXISTS`, и ротатор сам поставит `prod`. До переключения проверяем
  гейт сами (`mm2_trade_access`, `robux_balance >= 30`), не проходит — статус не трогаем, алерт. Покупку одному
  боту пробуем не чаще раза в `PRVT_REPAIR_COOLDOWN_SEC`. Пустой `VIP_API_KEY` — не покупаем, алерт.
  На 14.10 у всех 531 MM2-бота в проде VIP куплен — ветка на будущее.
- **Adopt**: VIP из реги, срока нет — чиним той же ссылкой и кодом.
- Нет записи, ссылки или кода → алерт, не чиним. У IS Adopt коллекции нет — только алерт.
- Против петли: если бот снова без доступа раньше `PRVT_REPAIR_COOLDOWN_SEC` (час) после переотправки — не
  чиним, алерт «проверить VIP-ссылку вручную». Память процесса.
- На 14.10 из 18 таких ботов свопа: чинится 14 (MM2 11, Adopt 3), у 4 MM2 VIP истёк.

### Гейт not-approved перед каждым repair (с 13.11)

`repair` возвращает бота в прод, поэтому перед **каждым** вызовом (автопочинка кукой, `fixed`-тикет куки и
капчи, приватка) бот проверяется ручкой `GET usermoderation.roblox.com/v2/not-approved`
(`nap_gate.py`, функция `alive`). `REPAIR_ONLY_REASONS` (`STARTUP_FAILED`, `TRADE_NO_NEEDED_ITEMS_ON_BOT`,
`TRADE_NO_LICENSE` у MM2) — без гейта (Алексей, 14.11): кука не ломалась, бот просто не запустился. Спека и итог A/B-теста — [ручка not-approved v2](https://claude.ai/artifact/DGsDyFdMfE8zykPNpu1VQA).

- Запрос защищённый, как в тесте: лицо профиля реги (`accounts_p2p.reg_info.data.fingerprint`), `curl_cffi`
  impersonate chrome, свой прокси бота (`accounts_p2p.proxy` → `dedicated-servers.group_proxies`, ключ
  `PROXY_MONGO_URI`; свой снят (`valid: false`) — живой прокси той же группы, с 16.11; с 08.12 на `proxy_error` — следующий живой прокси группы, до 3). Кука — та, что уходит в `repair`; у `repair` без куки — свежая `cookies[0]` из `accounts_p2p`.
- Результат кэшируется на бота на час (`accounts_p2p.nap_check`): чаще раза в час бота не пробуем.
- `clean` → `repair` как раньше. Пришла новая кука (ротация) — гейт пишет её в `accounts_p2p` и запись свопа,
  в `repair` уходит она.
- Блокировка или бан (`restricted`) → в прод не возвращаем (решение Алексея 13.11): `exit_reason` `locked`
  (source 5) или `moderated` (source 1), `exit_at`, `exit_note` с началом ограничения + тикет `moderated`. Дальше
  обычный путь замодеренных: следующим циклом `INVENTORY` и пустой `TRADE` → `DEAD`, `TRADE` со стоком — руками
  (`DeadModeratedByList.py`). Алерт в `general`.
- Прочее (сбой сети или прокси, нет лица или прокси, `401`, пауза) → в этот цикл не чиним, бот остаётся в
  `/broken`. `401` при автопочинке — запасная кука мёртвая: убираем её из `cookies` и тут же пробуем следующую;
  все мёртвые — тикет `refresh_invalid`, как при `cookies < 2` (с 17.11; раньше `401` на `cookies[1]` считался
  неудачной попыткой, и бот крутился в бесконечных ретраях с алертом «не удалась 3 раза подряд» в `general`
  каждые ~15 мин). Кэш гейта — на бота, не на куку: перед следующей кукой `nap_check` сбрасываем, а `401` из
  кэша куку не удаляет (неизвестно, на какой куке он получен) — ждём свежей пробы.
- `challenge` / `429` → все проверки процесса на паузе (6 ч / 30 мин), алерт в `general`.
- Пустой `PROXY_MONGO_URI` → fail-closed: `repair` не делаем никому, алерт в `general` раз в час.
- Не `clean` → событие `bot_gate_blocked` в Grafana: исход, причина, `source`, `start_time`, `end_time`,
  `moderation_status`, весь `restriction` JSON, что делали (`action`) и куда (`target`).

### Удержание после разлока по волнам (с 11.12)

Отсчёт до бана (10–24 ч) идёт от разлока Макса, а в прод бота возвращаем мы. Поэтому разлоченного бота из волны
(mongo `mm-inventory.unlock_hold`, заводит [`instant-sell/unlock_hold.py`](../../instant-sell/unlock_hold.py)) воркер
не чинит, пока не разлочена вся волна: `fixed`-тикет с `unlock_result = unlocked:*` и запись волны `held` →
пропуск. Волна выходит в прод разом (`status = released`, алерт в `general`), когда ждать некого (у каждого бота
волны тикет разлочен с готовой кукой, уже в проде или бан: `perm_banned`, `not_lock:ban`, `banned_after_unlock`)
или когда с первого разлока в ней (`unlock_claimed_at`) прошло `UNLOCK_HOLD_MAX_H` (1 ч, до 13.12 — 3 ч). Дальше обычный repair, и
ротатор пакует волну одной разгрузкой — приёмников меньше, чем когда боты приходят по одному. `colon_password` —
ждём (Макс доделывает). Бот не в волне или волна выпущена — как раньше. Выпустить руками —
`unlock_hold.py --release <волна>`. Проверка — `hold_selfcheck` в `--selfcheck`.

### Игра бота (с 02.10)

`/broken` отдаёт ботов **всех** игр свопа (MM2 и Adopt). По полю `game` (число enum `Games`:
4 — MM2, 0 — Adopt) берём из `GAMES` в `config.py`:

- метку — в начало каждого сообщения в телеграм (`[MM2] <b>ник</b> …`), в список новых брокенов и
  колонкой «игра» в `/status`, где в заголовке ещё и разбивка брокенов по играм;
- `stage` — в каждое событие Grafana, тот же, что шлёт ротатор этой игры (`mm2-swap-production`,
  `adopt-swap-production`). Плюс поле `game` с меткой.

Игры нет в `GAMES` — метка `game=N`, `stage` — общий `STAGE`.

## Тикеты (`repair_queue`)

Та же коллекция `mm-inventory.repair_queue`, что у ФС, та же схема и тот же лайфцикл. Отличие свопа: **`priority` всегда 1**.

- `bot_id` тикета = **mongo `_id` записи бота** (общий для `accounts_p2p` и `mm2_swap`) — ключ дедупа и поиска бота фиксером.
- Лайфцикл: `queued` → `in_progress` → `fixed` (ставит внешний Fixer). Воркер свой статус не выставляет — как в ФС, просто до-применяет `repair`, пока бот в брокенах.
- Дедуп: не создаём второй тикет, пока есть активный (`queued`/`in_progress`).
- Дискриминатор не нужен: свопный `/broken` отдаёт только свопных ботов, ФС-тикеты воркер не трогает.

## Файлы

| Файл | Назначение |
|---|---|
| `repair_worker.py` | Цикл, разбор `/broken`, применение `fixed`-тикетов |
| `repair_queue.py` | Работа с тикетами (`create_ticket`, `last_ticket`, `resolve_ticket`, `open_tickets`, `resolve_open`) |
| `nap_gate.py` | Гейт not-approved перед `repair`. Копия канона `roblox-research/nap_gate.py` пространства: правится там, сюда копируется как есть. Самопроверка: `python nap_gate.py` |
| `monitoring.py` | События в Grafana (`send_event` → сервис `bot_events`) |
| `notifications.py` | Телеграм-алерты (`send_message` → топики группы) |
| `config.py` | Конфиг (ключи, mongo, мониторинг, телеграм, интервал) |
| `requirements.txt` | `requests`, `pymongo`, `psycopg2-binary`, `curl_cffi==0.16.3` (гейт) |
| `run.bat` | Создаёт venv + ставит зависимости (1-й запуск), запускает воркер, рестартит через 10 с при падении |

## Конфиг (`config.py`)

| Параметр | Значение |
|---|---|
| `API_URL` | База ручек ботов (`.../api/v1/bots`) |
| `ADMIN_KEY` | Ключ для заголовка `x-bots-admin-key` (BotsAdminGuard) |
| `MONGO_URI` | Подключение к MongoDB |
| `MONGO_DB` / `MONGO_COLLECTION` | `mm-inventory` / `accounts_p2p` (источник свежих кук) |
| `POLL_INTERVAL_SEC` | Пауза между опросами, сек (600 = 10 мин) |
| `REQUEST_TIMEOUT_SEC` | Таймаут HTTP-запросов, сек |
| `MAX_REPAIR_ATTEMPTS` | Подряд неудачных авто-починок (`!=200`) до эскалации в тикет (3) |
| `VIP_HUB_URL` / `VIP_API_KEY` / `VIP_TIMEOUT_SEC` / `VIP_MIN_BALANCE` | Worker3 для покупки VIP боту в проде без VIP; пустой ключ — не покупаем |
| `GAMES[*].collection` / `vip_required`, `PRVT_REPAIR_COOLDOWN_SEC` | Откуда брать VIP-ссылку и код для `NO_ACCESS_TO_PRVT_SERVER`, нужен ли живой VIP; пауза против петли (3600 с) |
| `SWAPS_PG_DSN` / `CAPTCHA_EMPTY_TYPES` | Postgres бэка (число предметов) / типы, которые списываем при капче и 0 предметов. Пустой DSN = шаг выключен |
| `REWARM_GAMES` | Игры, где бот с `TRADE_NO_LICENSE` уходит в прогрев (`(0,)` — Adopt) |
| `REWARM_ALERT_H` | Бот без лицензии не вернулся за столько часов (24) — алерт |
| `PROXY_MONGO_URI` / `PROXY_DB` / `PROXY_COLLECTION`, `GAMES[*].target` | Прокси ботов для гейта not-approved (`.env`; пусто = `repair` не делаем) / куда возвращаем бота — в лог Grafana |

| `MONITORING_URL` / `MONITORING_KEY` | Сервис событий → Grafana (`bot_events`). Пусто = телеметрия off |
| `STAGE` | Тег событий (`production`, как в ФС) |

> ⚠️ `API_URL` сейчас на **test**-контур (`neural-test-swaps...`). Для прода подменить на `neural-product-swaps-...herokuapp.com/api/v1/bots`.

## Логирование в Grafana

Тот же механизм, что в прод-ФС: воркер шлёт события `POST {MONITORING_URL}/event` (заголовок `x-api-key`), сервис пишет в Grafana-БД `bot_events`. `stage = production` (как в ФС) — свопных ботов Максим выделит в группу на стороне Grafana. Если `MONITORING_URL` пуст — `send_event` no-op (воркер работает без телеметрии).

| Событие (`event_type`) | Когда |
|---|---|
| `bot_cookie_updated` (`mode=auto_refresh`) | Автопочинка кукой `cookies[1]` удалась |
| `bot_cookie_updated` (`mode=ticket_fixed`) | Применили `cookies[0]` по решённому тикету |
| `bot_captcha_repaired` (`mode=ticket_fixed`) | Применили repair по решённому капча-тикету |
| `bot_broken_refresh` (`reason=cookies<2`) | Завели тикет на регенерацию кук |
| `bot_in_roblox_captcha` | Завели тикет на капчу |
| `bot_not_found_mongo` | Бот из `/broken` не найден в `accounts_p2p` |
| `bot_private_repaired` (`vip_bought`) | Переотправили VIP-ссылку и код приватки (`NO_ACCESS_TO_PRVT_SERVER`); `vip_bought=true` — перед этим купили VIP |
| `bot_vip_bought` | Купили VIP боту MM2 в проде через Worker3 |
| `bot_bad_private` (`reason=…`) | Нет доступа к приватке, не чиним: VIP истёк / не куплен / нет ссылки |
| `bot_gate_blocked` | Гейт not-approved не пустил бота в прод: `outcome`, `reason`, `source`, `start_time`, `end_time`, `moderation_status`, `restriction`, `action`, `target`, `write_off` |
| `bot_cookie_rotated` | На пробе гейта Roblox выдал новую куку, записали её |

Имена `event_type` совпадают с ФС, чтобы переиспользовать готовые панели/запросы.

## Логи

`logging` пишет одновременно в консоль и в `logs/repair.log` (ротация: 5 МБ × 5 файлов). Все модули (`repair_worker`, `repair_queue`, `monitoring`, `notifications`) логируют сюда же.

## Телеграм-алерты

`notifications.py` шлёт сообщения в `TELEGRAM_CHAT_ID`, в топик по `THREAD_IDS` (форум-группа). Свой Bot API-сервер — `TELEGRAM_API_BASE`. На голом `requests` (без aiogram). Пустой токен — `send_message` no-op.

| Событие | Топик (`thread_key`) |
|---|---|
| Авто-починка кукой `cookies[1]` | `refresh_updated` |
| Применён `fixed`-тикет (куки) | `refresh_updated` |
| Применён `fixed`-тикет (капча) | `captcha_in_roblox` |
| Заведён тикет на куки (`cookies<2`) | `broken_refresh` |
| Заведён тикет на капчу | `captcha_in_roblox` |
| Бот из `/broken` не найден в `accounts_p2p` | `broken_cookie` |
| Нет доступа к приватке: переотправили VIP / не чиним (почему) | `general` |
| Новые брокены за цикл (батч) | `new_brokens_in_prod` |
| Авто-починка кук не удалась 3 раза подряд | `general` |
| Гейт: блокировка/бан — в прод не возвращаем, тикет `moderated`; пауза проверок (`challenge` / `429`); пустой `PROXY_MONGO_URI` (раз в час) | `general` |

## Запуск

```bat
run.bat
```

Первый запуск сам создаёт `venv` и ставит зависимости из `requirements.txt`, затем гоняет `repair_worker.py` в цикле с авторестартом. Нужен только установленный Python в `PATH`.

## Решения и допущения

- **enable после repair — НЕ здесь.** Поднятие бота в игру после починки делает бэк. Воркер `enable` не дёргает (решено 2026-06-30).
- **`fixed` ставят воркеры починки.** Куки регенерят отдельные воркеры и переводят тикет `queued → fixed`; наш воркер только до-применяет `repair`.
- **`resolved` после применения — симметрично для капчи и кук.** `fixed`-тикет после успешного `repair` переводим в `resolved`. Так повторный слом бота видит прошлый тикет завершённым и идёт свежим путём (новый тикет / авто-починка новой кукой), а не зацикливает применение старой куки. Заменяет механизм ФС с анализом трейдов, которого у нас нет (решено 2026-06-30).
- **Приватный сервер / новые states.** ФС разбирает state `4` (битая кука приватки) и `9` (плохой приватный сервер). У свопа states только `BROKEN`/`CAPTCHA`; плохую приватку бэк отдаёт как `reason = NO_ACCESS_TO_PRVT_SERVER` — её чиним с 14.10 (см. выше).
- **attempts в памяти.** Счётчик неудачных авто-починок не персистится — при рестарте воркера обнуляется. Для эскалации в тикет этого достаточно (3 неудачи за ~30 мин).

## Связь с доками

- Дизайн и ручки системы: `LososMind/Контекст/Системы/mm2-swap/mm2-swap.md`.
- Логика кук повторяет `mm2-swap/InsertSwapBots.py`; тикеты — порт `FS/monitor-bots-fs/` (priority=1, без удаления ботов — у свопа вечный пул).
