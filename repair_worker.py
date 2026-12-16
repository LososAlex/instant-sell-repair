"""Воркер починки ботов mm2-swap с тикет-системой (repair_queue).

Каждый цикл: GET /bots/broken ->
  сначала INVENTORY и пустые TRADE с незакрытым тикетом moderated -> DEAD (kill_moderated, ключ CV),
  потом TRADE/INVENTORY с капчей и 0 предметов -> DEAD (kill_captcha_empty, ключ CV + БД бэка),
  их дальше не чиним; по остальным ботам (как в прод-ФС):
  - есть активный тикет (queued/in_progress) -> пропуск, его чинят;
  - последний тикет fixed (воркер починки обновил accounts_p2p) -> до-применяем repair:
        куки  -> repair с cookies[0] (свежие из accounts_p2p)
        капча -> repair без данных (только bot_id)
    статус тикета НЕ меняем (как в ФС); бот после repair уходит из брокенов;
  - тикета нет/failed -> обычный путь по state:
        BROKEN, cookies >= 2 -> repair с cookies[1], при успехе удаляем cookies[0];
                                если repair != 200 -> retry на следующих циклах,
                                после MAX_REPAIR_ATTEMPTS -> тикет refresh_invalid;
        BROKEN, cookies < 2  -> тикет refresh_invalid;
        CAPTCHA              -> тикет captcha.
  NO_ACCESS_TO_PRVT_SERVER -> repair с VIP-ссылкой и кодом приватки из записи свопа
  (mm2_swap / adopt_swap); у MM2 только при живом VIP (vip_server_until): истёк — алерт,
  не куплен — покупаем через Worker3 (buy_vip_for_prod) и чиним новой ссылкой.
  TRADE_NO_LICENSE у Adopt -> снова в прогрев, потом прежний статус и repair (rewarm).

Куки берём из accounts_p2p. Прод-uuid для /repair берём из /broken (поле bot_id).
enable после repair НЕ делаем — это сторона бэка. Логи -> logs/repair.log (ротация).
Настройки — config.py, тикеты — repair_queue.py.

Гейт not-approved (nap_gate.py, с 2026-11-13): перед КАЖДЫМ repair (бот возвращается в прод)
бот проверяется ручкой usermoderation v2/not-approved через свой прокси (alive). clean — чиним;
блокировка/бан — в прод не возвращаем: exit_reason locked/moderated + тикет moderated, дальше
обычный путь kill_moderated; прочее — не чиним в этот проход. Не clean -> событие в Grafana.
"""
import copy
import logging
import os
import sys
import time
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler

import psycopg2
import pymongo
import requests

import command_bot as cmd
import config
import monitoring as mon
import nap_gate
import notifications as tg
import repair_queue as rq

HEADERS = {'x-bots-admin-key': config.ADMIN_KEY}
_PROXIES = {}

# bot _id -> число подряд неудачных авто-починок (repair != 200). В памяти процесса.
_repair_attempts = {}


def setup_logging():
    log_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'logs')
    os.makedirs(log_dir, exist_ok=True)
    file_handler = RotatingFileHandler(
        os.path.join(log_dir, 'repair.log'), maxBytes=5_000_000, backupCount=5, encoding='utf-8')
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s [%(levelname)s] %(message)s',
        handlers=[file_handler, logging.StreamHandler()])


def cookies_col(client):
    return client[config.MONGO_DB][config.MONGO_COLLECTION]


def repair(items):
    r = requests.patch(config.API_URL + '/repair', json={'items': items},
                       headers=HEADERS, timeout=config.REQUEST_TIMEOUT_SEC)
    logging.info('repair: %s %s', r.status_code, r.text[:300])
    return r.status_code == 200


def game_of(b):
    """/broken отдаёт ботов ВСЕХ игр свопа (game — число enum Games). Метка — в телеграм,
    stage — в Grafana, тот же, что у ротатора этой игры. Незнакомая игра видна как game=N."""
    return config.GAMES.get(b.get('game')) or {'label': f'game={b.get("game")}',
                                                'stage': config.STAGE}


def ev(b, **payload):
    """payload события: stage игры бота перекрывает общий STAGE в monitoring.send_event."""
    g = game_of(b)
    return {'stage': g['stage'], 'game': g['label'], **payload}


def tag(b):
    return f'[{game_of(b)["label"]}]'


def proxies_col():
    if 'c' not in _PROXIES:
        _PROXIES['c'] = pymongo.MongoClient(config.PROXY_MONGO_URI)[config.PROXY_DB][config.PROXY_COLLECTION]
    return _PROXIES['c']


def alive(client, b, _id, name, action, cookie=None):
    """Гейт not-approved перед возвратом бота в прод (любой repair). -> результат nap_gate.gate:
    outcome 'clean' — чинить, в repair слать res['cookie'] (при ротации — новая). cookie — та, что
    уходит в repair; repair без куки (капча, приватка) пробуем свежей cookies[0]
    из accounts_p2p: блокировка — на весь аккаунт.
    restricted -> в прод не возвращаем (Алексей, 13.11: «в проде починку не делаем, бот уходит в
    обычный путь удаления»): exit_reason locked/moderated + тикет moderated -> следующим циклом
    kill_moderated (INVENTORY и пустой TRADE -> DEAD; TRADE со стоком — DeadModeratedByList руками).
    Прочее (сеть, прокси, нет лица, 401, пауза) — не чиним в этот проход, гейт кэширует исход на час."""
    if not config.PROXY_MONGO_URI:
        return {'outcome': 'no_proxy_config', 'cookie': None, 'cached': True}   # fail-closed, алерт — в tick
    if cookie is None:
        cookie = ((cookies_col(client).find_one({'_id': _id}, {'cookies': 1}) or {}).get('cookies') or [None])[0]
    g = game_of(b)
    also = (client[config.MONGO_DB][g['collection']],) if g.get('collection') else ()
    res = nap_gate.gate(cookies_col(client), proxies_col(), _id, cookie, action,
                        g.get('target') or f'{g["label"]} prod',
                        lambda n, t, p: mon.send_event(n, t, ev(b, **p)), also=also)
    if res['outcome'] == 'clean':
        return res
    logging.warning('nap gate: %s %s -> %s, не чиним', name, action, res['reason'])
    if res['write_off']:
        cookies_col(client).update_one({'_id': _id, 'exit_reason': {'$exists': False}},
                                       {'$set': nap_gate.exit_fields(res)})
        rq.create_ticket(client, _id, name, rq.REASON_MODERATED, g.get('service'))
        _alert_once('nap_restricted', b.get('bot_id'), 'general',
                    f'{tag(b)} <b>{name}</b> {res["reason"]} — в прод не возвращаем, тикет moderated '
                    f'(INVENTORY и пустой TRADE уйдут в DEAD следующим циклом)')
    elif res['outcome'] in nap_gate.PAUSE and not res['cached']:
        tg.send_message(f'⚠️ Гейт not-approved: {res["outcome"]} на {tag(b)} <b>{name}</b> — все проверки '
                        f'на паузе {nap_gate.PAUSE[res["outcome"]] // 60} мин, ботов в прод не возвращаем',
                        'general')
    return res


def apply_fixed(client, b, doc, ticket, name):
    """Тикет fixed: воркер починки обновил accounts_p2p -> до-применяем repair.
    После успеха тикет -> resolved (и капча, и куки), чтобы повторный слом
    трактовался как свежий инцидент, а не зацикливал применение старого тикета."""
    if ticket.get('reason') == rq.REASON_CAPTCHA:
        if alive(client, b, doc['_id'], name, 'repair_captcha')['outcome'] != 'clean':
            return
        if repair([{'bot_id': b['bot_id']}]):  # капча: без данных
            rq.resolve_ticket(client, ticket['_id'])
            mon.send_event(name, 'bot_captcha_repaired', ev(b, mode='ticket_fixed'))
            tg.send_message(f'{tag(b)} <b>{name}</b> капча-тикет решён, бот восстановлен', 'captcha_in_roblox')
        return
    cookies = doc.get('cookies') or []
    if not cookies:
        logging.warning('тикет fixed, но cookies пусты: %s', name)
        return
    res = alive(client, b, doc['_id'], name, 'repair_cookie', cookies[0])
    if res['outcome'] != 'clean':
        return
    if repair([{'bot_id': b['bot_id'], 'roblox_auth': res['cookie']}]):  # свежая cookies[0]
        rq.resolve_ticket(client, ticket['_id'])  # закрываем -> повторный слом = свежий инцидент
        mon.send_event(name, 'bot_cookie_updated', ev(b, mode='ticket_fixed'))
        tg.send_message(f'{tag(b)} <b>{name}</b> тикет решён, кука обновлена в проде', 'refresh_updated')


def auto_repair_cookie(client, b, _id, name, cookies):
    """BROKEN, cookies>=2: гейтом проверяем запасные cookies[1:] по порядку до первой живой (Алексей, 17.11).
    Свежий 401 -> куку сразу убираем из списка (повтор её не пробует). Живая -> repair ею, cookies =
    [она, *непроверенные после неё]. Все мёртвые -> в списке одна cookies[0] -> тикет refresh_invalid, как при
    cookies<2. Кэш гейта — на бота, не на куку: перед следующей кукой сбрасываем nap_check, а 401 из кэша
    (неизвестно, на какой куке) куку не удаляет — ждём свежей пробы.
    repair != 200 -> retry на следующих циклах; после MAX_REPAIR_ATTEMPTS подряд -> алерт в general и
    продолжаем. Прочие отказы гейта (блокировка, сеть, прокси, пауза) — стоп, попыткой не считаем."""
    res = None
    for i, c in enumerate(cookies[1:], 1):
        if res:
            cookies_col(client).update_one({'_id': _id}, {'$unset': {'nap_check': 1}})
        res = alive(client, b, _id, name, 'repair_cookie', c)
        if res['outcome'] != 'unauthorized' or res['cached']:
            break
        cookies_col(client).update_one({'_id': _id}, {'$pull': {'cookies': c}})
    if res['outcome'] == 'unauthorized' and not res['cached']:
        _repair_attempts.pop(_id, None)
        if rq.create_ticket(client, _id, name, rq.REASON_REFRESH_INVALID):
            mon.send_event(name, 'bot_broken_refresh', ev(b, reason='all refresh cookies 401'))
            tg.send_message(f'{tag(b)} <b>{name}</b> все запасные куки мёртвые (401), тикет на обновление', 'broken_refresh')
        return
    if res['outcome'] == 'clean' and repair([{'bot_id': b['bot_id'], 'roblox_auth': res['cookie']}]):
        # res['cookie'] — живая cookies[i] или её ротация (гейт уже записал её в accounts_p2p)
        cookies_col(client).update_one({'_id': _id}, {'$set': {'cookies': [res['cookie'], *cookies[i + 1:]]}})
        _repair_attempts.pop(_id, None)
        mon.send_event(name, 'bot_cookie_updated', ev(b, mode='auto_refresh'))
        tg.send_message(f'{tag(b)} <b>{name}</b> обновлена кука (авто, cookies[{i}])', 'refresh_updated')
        return
    if res['outcome'] != 'clean':
        return
    n = _repair_attempts.get(_id, 0) + 1
    logging.warning('auto-repair !=200 для %s, попытка %d/%d', name, n, config.MAX_REPAIR_ATTEMPTS)
    if n >= config.MAX_REPAIR_ATTEMPTS:
        _repair_attempts.pop(_id, None)  # сброс — пробуем снова на следующих циклах
        tg.send_message(f'{tag(b)} <b>{name}</b> авто-починка кук не удалась {config.MAX_REPAIR_ATTEMPTS} раза подряд, пробуем дальше', 'general')
    else:
        _repair_attempts[_id] = n


_alerted_reasons = set()  # новые reason, о которых уже сообщили в general (без спама)
_alerted_bots = set()     # (reason, bot_id), по которым уже дали алерт — чтобы не спамить каждый цикл


def _alert_once(reason, bot_id, chat_key, text):
    """TG-алерт один раз за жизнь процесса по (reason, bot_id).
    ponytail: in-memory, сбрасывается на рестарте — тогда алертнёт заново, это ок."""
    key = (reason, bot_id)
    if key in _alerted_bots:
        return
    _alerted_bots.add(key)
    tg.send_message(text, chat_key)


def open_captcha_ticket(client, b, _id, name):
    if rq.create_ticket(client, _id, name, rq.REASON_CAPTCHA, game_of(b).get('service')):
        mon.send_event(name, 'bot_in_roblox_captcha', ev(b))
        tg.send_message(f'{tag(b)} <b>{name}</b> словил капчу, тикет на ручную починку', 'captcha_in_roblox')


_prvt_repaired = {}  # bot_id -> когда переотправили приватку (time.time()). В памяти процесса
_vip_tried = {}      # bot_id -> когда пробовали купить VIP. В памяти процесса

VIP_NOT_BOUGHT = 'VIP не куплен'
PRVT_FIELDS = {'roblox_link': 1, 'access_code': 1, 'vip_server_until': 1, 'username': 1,
               'status': 1, 'robux_balance': 1, 'mm2_trade_access': 1}


def prvt_problem(doc, vip_required, now):
    """Почему приватку не чиним; None — чиним. doc — запись свопа (roblox_link, access_code,
    vip_server_until). VIP_NOT_BOUGHT — не приговор: repair_private попробует купить."""
    if not doc:
        return 'нет записи в коллекции свопа'
    if vip_required:
        until = doc.get('vip_server_until')
        if not until:
            return VIP_NOT_BOUGHT
        if until <= now:
            return f'VIP истёк {until:%d.%m} — нужна докупка'
    if not (doc.get('roblox_link') and doc.get('access_code')):
        return 'нет VIP-ссылки или кода приватки'
    return None


def vip_gate_problem(doc, min_balance):
    """Почему Worker3 не купит VIP этому боту (гейт: прогрет, баланс); None — можно звать."""
    if not doc.get('mm2_trade_access'):
        return 'бот не прогрет (mm2_trade_access)'
    if (doc.get('robux_balance') or 0) < min_balance:
        return f'баланс {doc.get("robux_balance") or 0} R$ < {min_balance}'
    return None


def buy_vip_for_prod(coll, doc):
    """Купить VIP боту в проде через Worker3. -> None (куплен) или текст, почему нет.

    Гейт Worker3 пускает только status=unready и после покупки ставит ready, поэтому на время
    вызова переводим бота prod -> unready и в finally возвращаем prod (решение Алексея 14.10).
    Окно ~5-15 с: ротатор в нём может принять бота за запас и залить — его POST /bots вернёт
    BOT_ALREADY_EXISTS, и ротатор сам поставит prod. Тикеты бота гейт тоже смотрит -> skipped."""
    if not config.VIP_API_KEY:
        return 'VIP_API_KEY не задан'
    gate = vip_gate_problem(doc, config.VIP_MIN_BALANCE)
    if gate:
        return f'Worker3 не купит: {gate}'
    if not coll.update_one({'_id': doc['_id'], 'status': 'prod'},
                           {'$set': {'status': 'unready'}}).modified_count:
        return f'статус бота {doc.get("status")}, не prod — не трогаю'
    try:
        r = requests.post(config.VIP_HUB_URL, json={'usernames': [doc['username']]},
                          headers={'API-KEY': config.VIP_API_KEY}, timeout=config.VIP_TIMEOUT_SEC)
        data = r.json() if r.ok else {}
        logging.info('buy-vip %s: %s %s', doc['username'], r.status_code, r.text[:300])
    except Exception as e:
        return f'Worker3: {e!r}'[:200]
    finally:
        coll.update_one({'_id': doc['_id'], 'status': {'$in': ['unready', 'ready']}},
                        {'$set': {'status': 'prod'}})
    if any(x.get('ok') for x in data.get('results') or []):
        return None
    return f'Worker3 не купил: {(data.get("skipped") or data.get("results") or r.text[:200])}'


def repair_private(client, b, name):
    """NO_ACCESS_TO_PRVT_SERVER -> заново шлём в прод VIP-ссылку и код приватки из записи свопа
    (repair с private_server_link + access_code, кука не трогается). MM2 — только при живом VIP
    (vip_server_until в будущем): истёк — алерт; не куплен — покупаем (buy_vip_for_prod) и
    чиним новой ссылкой. Adopt — как есть."""
    g = game_of(b)
    rid = b['roblox_account_id']
    doc, coll, bought = None, None, False
    if g.get('collection'):
        coll = client[config.MONGO_DB][g['collection']]
        doc = coll.find_one({'roblox_id': {'$in': [int(rid), str(rid)]}}, PRVT_FIELDS)
    why = prvt_problem(doc, g.get('vip_required'), datetime.utcnow())
    gated = False
    if why == VIP_NOT_BOUGHT:
        if time.time() - _vip_tried.get(b['bot_id'], 0) < config.PRVT_REPAIR_COOLDOWN_SEC:
            return  # покупать пробовали меньше часа назад, алерт уже был
        # гейт ДО покупки: VIP боту в блокировке — минус R$ впустую
        if alive(client, b, doc['_id'], name, 'repair_private')['outcome'] != 'clean':
            return
        gated = True
        _vip_tried[b['bot_id']] = time.time()
        fail = buy_vip_for_prod(coll, doc)
        if fail:
            why = f'{VIP_NOT_BOUGHT}, купить не вышло: {fail}'
        else:
            bought = True
            mon.send_event(name, 'bot_vip_bought', ev(b))
            doc = coll.find_one({'_id': doc['_id']}, PRVT_FIELDS)
            why = prvt_problem(doc, g.get('vip_required'), datetime.utcnow())
    if why:
        mon.send_event(name, 'bot_bad_private', ev(b, reason=why))
        _alert_once(config.REASON_NO_PRVT, b.get('bot_id'), 'general',
                    f'{tag(b)} <b>{name}</b> нет доступа к приватному серверу, не чиню: {why}')
        return
    last = _prvt_repaired.get(b['bot_id'])
    if last and time.time() - last < config.PRVT_REPAIR_COOLDOWN_SEC:
        _alert_once('prvt_again', b.get('bot_id'), 'general',
                    f'{tag(b)} <b>{name}</b> приватку переотправили меньше часа назад, а доступа снова '
                    f'нет — проверить VIP-ссылку вручную')
        return
    if not gated and alive(client, b, doc['_id'], name, 'repair_private')['outcome'] != 'clean':
        return
    if repair([{'bot_id': b['bot_id'], 'private_server_link': doc['roblox_link'],
                'access_code': doc['access_code']}]):
        _prvt_repaired[b['bot_id']] = time.time()
        until = doc.get('vip_server_until')
        mon.send_event(name, 'bot_private_repaired', ev(b, vip_bought=bought))
        tg.send_message(f'{tag(b)} <b>{name}</b> нет доступа к приватке — '
                        + ('купили VIP и отправили' if bought else 'переотправили')
                        + ' VIP-ссылку и код' + (f' (VIP до {until:%d.%m})' if until else ''), 'general')


# ─── удержание после разлока (unlock_hold, с 11.12) ──────────────────────────
# Волна — боты в mongo unlock_hold (заполняет instant-sell/unlock_hold.py). Разлоченного бота волны держим в BROKEN,
# пока Макс не разлочит всю волну, но не дольше UNLOCK_HOLD_MAX_H от первого разлока в ней; потом волна уходит в
# прод разом, и ротатор пакует её одной разгрузкой — приёмников меньше. Банят через 10–24 ч ОТ РАЗЛОКА, поэтому
# держим часы, не дни. Бот не в волне или волна выпущена — как раньше.
UNLOCK_FAILED = ('perm_banned', 'not_lock:ban', 'banned_after_unlock')


def unlock_state(t):
    """Последний тикет бота -> ready (разлочен, кука готова) / out (уже в проде или не разлочится) / wait."""
    t = t or {}
    res = str(t.get('unlock_result') or '')
    if res.startswith('unlocked'):
        return {'fixed': 'ready', 'resolved': 'out'}.get(t.get('status'), 'wait')
    return 'out' if res in UNLOCK_FAILED or t.get('status') == 'failed' else 'wait'


def wave_release(tickets, now, max_h):
    """Последние тикеты ботов волны -> 'all' (ждать некого) / 'timeout' (первый разлок старше max_h ч) / None."""
    if 'wait' not in [unlock_state(t) for t in tickets]:
        return 'all'
    first = min((t.get('unlock_claimed_at') or t.get('claimed_at') for t in tickets
                 if str((t or {}).get('unlock_result') or '').startswith('unlocked')), default=None)
    return 'timeout' if first and now - first >= timedelta(hours=max_h) else None


def last_unlock(client, bot_id):
    """Последний тикет бота с полями разлока (last_ticket их не отдаёт)."""
    return rq._coll(client).find_one({'bot_id': bot_id}, sort=[('created_at', -1)], projection={
        'status': 1, 'unlock_result': 1, 'unlock_claimed_at': 1, 'claimed_at': 1}) or {}


def held(client, _id, name):
    """True — бот разлочен, но его волна ещё ждёт: в прод не возвращаем. Выпуск — всей волне разом."""
    if unlock_state(last_unlock(client, _id)) != 'ready':
        return False
    hc = client[config.MONGO_DB]['unlock_hold']
    h = hc.find_one({'_id': _id, 'status': 'held'})
    if not h:
        return False
    ids = [d['_id'] for d in hc.find({'wave': h['wave']}, {'_id': 1})]
    why = wave_release([last_unlock(client, i) for i in ids], datetime.utcnow(), config.UNLOCK_HOLD_MAX_H)
    if not why:
        logging.info('удержание: %s ждёт волну %s', name, h['wave'])
        return True
    if hc.update_many({'wave': h['wave'], 'status': 'held'}, {'$set': {
            'status': 'released', 'released_at': datetime.utcnow(), 'release_reason': why}}).modified_count:
        tg.send_message(f'Волна разлока <b>{h["wave"]}</b> ({len(ids)} ботов) выпущена в прод: '
                        + ('все разлочены' if why == 'all' else
                           f'с первого разлока прошло {config.UNLOCK_HOLD_MAX_H} ч'), 'general')
    return False


def hold_selfcheck():
    now = datetime(2026, 12, 11, 12)
    rdy = {'status': 'fixed', 'unlock_result': 'unlocked:success', 'unlock_claimed_at': now - timedelta(hours=1)}
    old = {**rdy, 'unlock_claimed_at': now - timedelta(hours=5)}
    wait = {'status': 'queued', 'reason': 'moderated'}
    assert unlock_state(rdy) == 'ready' and unlock_state(wait) == 'wait' and unlock_state(None) == 'wait'
    assert unlock_state({'status': 'resolved', 'unlock_result': 'unlocked:manual'}) == 'out', 'уже в проде'
    assert unlock_state({'status': 'queued', 'unlock_result': 'perm_banned'}) == 'out', 'бан — не ждём'
    assert unlock_state({'status': 'queued', 'unlock_result': 'colon_password'}) == 'wait', 'двоеточие Макс доделает'
    assert unlock_state({'status': 'queued', 'unlock_result': 'unlocked:success'}) == 'wait', 'кука ещё не готова'
    assert wave_release([rdy, rdy], now, 3) == 'all'
    assert wave_release([rdy, wait], now, 3) is None, 'волна не разлочена, 1 ч — держим'
    assert wave_release([old, wait], now, 3) == 'timeout', 'первый разлок 5 ч назад — выпускаем'
    assert wave_release([wait, wait], now, 3) is None, 'разлоченных нет — держать некого'


def handle_broken(client, b):
    """Один бот из /broken. Диспатч по reason (см. config)."""
    name = b.get('roblox_nickname')
    reason = b.get('reason')
    if reason not in config.KNOWN_REASONS:
        # бэк добавил новый reason -> алерт разово, бота не трогаем
        if reason not in _alerted_reasons:
            _alerted_reasons.add(reason)
            logging.warning('новый reason в /broken: %s (бот %s)', reason, name)
            tg.send_message(f'⚠️ Новый reason в /broken: <b>{reason}</b> (бот {tag(b)} {name}) — воркер не обрабатывает', 'general')
        return
    if reason in config.SKIP_REASONS:
        logging.info('скип по reason=%s: %s', reason, name)
        return

    # reason'ы без mongo/тикетов
    if reason == config.REASON_BANNED:
        logging.info('бан, скип: %s', name)
        mon.send_event(name, 'bot_banned', ev(b))
        _alert_once(reason, b.get('bot_id'), 'general',
                    f'{tag(b)} <b>{name}</b> забанен (LNKD_RBX_ACCOUNT_IS_BANNED) — не восстанавливаем')
        return
    if reason == config.REASON_NO_PRVT:
        logging.info('нет доступа к приват-серверу: %s', name)
        repair_private(client, b, name)
        return
    if reason == config.REASON_NO_LICENSE and b.get('game') in config.REWARM_GAMES:
        rewarm(client, b, name)
        return
    if reason in config.REPAIR_ONLY_REASONS:
        # не кука: бот не запустился, нет нужных предметов или лицензии (MM2) — repair без кук и без гейта
        # not-approved: аккаунт тот же, что и был в проде (Алексей, 14.11)
        repair([{'bot_id': b['bot_id']}])  # просто дёргаем ручку без кук
        return

    # дальше — нужна запись accounts_p2p: гейту (лицо, прокси, кука) и починке по кукам / капчей
    rid = b['roblox_account_id']
    # roblox_id в mongo хранится числом; /broken отдаёт строку -> матчим оба типа
    doc = cookies_col(client).find_one({'roblox_id': {'$in': [int(rid), str(rid)]}})
    if not doc:
        logging.warning('нет в accounts_p2p: %s', b.get('roblox_account_id'))
        mon.send_event(name, 'bot_not_found_mongo', ev(b, roblox_id=str(b.get('roblox_account_id'))))
        tg.send_message(f'{tag(b)} <b>{name}</b> не найден в accounts_p2p (roblox_id {b.get("roblox_account_id")})', 'broken_cookie')
        return
    name = doc.get('username') or name
    _id = doc['_id']

    last = rq.last_ticket(client, _id)
    if last and last['status'] in rq.ACTIVE_STATUSES:
        return  # уже чинят
    if last and last['status'] == 'fixed':
        if held(client, _id, name):
            return  # разлочен, ждёт свою волну
        apply_fixed(client, b, doc, last, name)
        return

    if reason in config.CAPTCHA_REASONS:
        open_captcha_ticket(client, b, _id, name)
        return

    # COOKIE_REASONS (None, TRADE_INVALID_BOT_COOKIE): диспатч по state, как раньше
    state = b.get('state')
    if state == 'BROKEN':
        cookies = doc.get('cookies') or []
        if len(cookies) < 2:
            if rq.create_ticket(client, _id, name, rq.REASON_REFRESH_INVALID):
                mon.send_event(name, 'bot_broken_refresh', ev(b, reason='cookies<2'))
                tg.send_message(f'{tag(b)} <b>{name}</b> сломаны рефреш-куки (cookies&lt;2), тикет на обновление', 'broken_refresh')
            return
        auto_repair_cookie(client, b, _id, name, cookies)
    elif state == 'CAPTCHA':
        open_captcha_ticket(client, b, _id, name)
    else:
        logging.info('пропуск, неизвестный state: %s %s', state, b.get('bot_id'))


def pick_moderated(bots, moderated, empty, cap):
    """Кого списать: бот из /broken, чей ник в moderated (незакрытый тикет): INVENTORY — всегда,
    TRADE — только пустой (roblox_account_id в empty, Алексей 19.10): с предметами на нём сток.
    -> (до cap ботов, сколько кандидатов всего)."""
    hits = [b for b in bots if b.get('roblox_nickname') in moderated
            and (b.get('type') == 'INVENTORY'
                 or b.get('type') == 'TRADE' and str(b.get('roblox_account_id')) in empty)]
    return hits[:cap], len(hits)


def mark_dead(b):
    r = requests.patch(f'{config.API_URL}/{b["roblox_account_id"]}/dead',
                       headers={'x-cv-key': config.CV_KEY}, timeout=config.REQUEST_TIMEOUT_SEC)
    logging.info('dead %s: %s %s', b.get('roblox_nickname'), r.status_code, r.text[:300])
    return r.status_code == 200


def exit_code(reason, b):
    """exit_reason для accounts_p2p: замодерен -> moderated; капча -> captcha_empty, если у бота
    не было ни одной успешной сделки (пустой с рождения), иначе captcha."""
    if reason != rq.REASON_CAPTCHA:
        return reason
    conn = psycopg2.connect(config.SWAPS_PG_DSN)
    try:
        cur = conn.cursor()
        cur.execute("select 1 from trades where bot_id = %s and status = 'SUCCESS' limit 1", (b['bot_id'],))
        return 'captcha' if cur.fetchone() else 'captcha_empty'
    finally:
        conn.close()


def set_exit(client, b, exit_reason):
    """Причина конца жизни — раз за жизнь бота, как service; по ней считают потери на выходе в прод.
    Только запись выданного бота (есть service): у roblox_id бывают дубли в пуле."""
    rid = b['roblox_account_id']
    cookies_col(client).update_many(
        {'roblox_id': {'$in': [int(rid), str(rid)]}, 'service': {'$exists': True},
         'exit_reason': {'$exists': False}},
        {'$set': {'exit_reason': exit_reason, 'exit_at': datetime.utcnow()}})


def dead_batch(client, hits, total, reason, title):
    """hits -> DEAD, их незакрытые тикеты reason закрываем (resolved). total — кандидатов
    всего: сверх предохранителя пишем в general. Откат DEAD — PATCH /bots/repair.
    Возвращает bot_id списанных — их дальше не чиним."""
    if total > len(hits):
        tg.send_message(f'⚠️ {title}: на списание {total} — больше предохранителя '
                        f'{config.MAX_DEAD_PER_TICK}, за цикл беру {len(hits)}', 'general')
    dead = []
    for b in hits:
        name = b.get('roblox_nickname')
        try:
            exit_reason = exit_code(reason, b)  # до DEAD: упадёт БД — бот не спишется в этот цикл
            ok = mark_dead(b)
        except Exception as e:
            logging.error('dead %s: %r', name, e)
            ok = False
        if not ok:
            _alert_once('dead_failed', b.get('bot_id'), 'general',
                        f'{tag(b)} <b>{name}</b> на списание ({title}), но DEAD не поставился — '
                        f'см. logs/repair.log')
            continue
        dead.append(b)
        set_exit(client, b, exit_reason)
        rq.resolve_open(client, reason, name, f'bot DEAD in swap prod ({reason}) by swap repair-worker')
        mon.send_event(name, 'bot_dead', ev(b, reason=reason, type=b.get('type'), exit_reason=exit_reason))
    if dead:
        tg.send_message(f'{title} → DEAD ({len(dead)}):\n'
                        + ''.join(f'{tag(b)} <b>{b.get("roblox_nickname")}</b>\n' for b in dead),
                        'general')
    return {b.get('bot_id') for b in dead}


def kill_moderated(client, bots):
    """Замодеренный аккаунт не чинится ничем, а BROKEN держит место в лимите парка —
    ротатор не может залить замену. Поэтому DEAD. Стока у INVENTORY нет (01.10: 0 штук
    на 180 живых); TRADE — только пустой, проверка по БД бэка (без SWAPS_PG_DSN — только
    INVENTORY). Возвращает bot_id списанных."""
    if not config.CV_KEY:
        return set()
    moderated = rq.open_tickets(client, rq.REASON_MODERATED, {b.get('roblox_nickname') for b in bots})
    rids = {str(b.get('roblox_account_id')) for b in bots
            if b.get('type') == 'TRADE' and b.get('roblox_nickname') in moderated}
    empty = empty_bots(rids) if rids and config.SWAPS_PG_DSN else set()
    hits, total = pick_moderated(bots, moderated, empty, config.MAX_DEAD_PER_TICK)
    return dead_batch(client, hits, total, rq.REASON_MODERATED, 'Замодеренные (INVENTORY и пустые TRADE)')


def empty_bots(rids):
    """roblox_account_id из rids, у которых в БД бэка нет ни одного предмета (inventory_items;
    на 14.10 bots.items_count с ним совпадал у всех капча-ботов)."""
    conn = psycopg2.connect(config.SWAPS_PG_DSN)
    try:
        cur = conn.cursor()
        cur.execute('select b.roblox_account_id::text from bots b '
                    'where b.roblox_account_id::text = any(%s) and not exists ('
                    'select 1 from inventory_items i where i.roblox_account_id = b.roblox_account_id)',
                    (list(rids),))
        return {r[0] for r in cur.fetchall()}
    finally:
        conn.close()


def pick_captcha_empty(bots, ticketed, empty, cap):
    """Кого списать: капча (reason из /broken или незакрытый тикет captcha по нику) и 0 предметов
    (roblox_account_id в empty), только CAPTCHA_EMPTY_TYPES. -> (до cap ботов, кандидатов всего)."""
    hits = [b for b in bots
            if b.get('type') in config.CAPTCHA_EMPTY_TYPES
            and (b.get('reason') in config.CAPTCHA_REASONS or b.get('state') == 'CAPTCHA'
                 or b.get('roblox_nickname') in ticketed)
            and str(b.get('roblox_account_id')) in empty]
    return hits[:cap], len(hits)


def kill_captcha_empty(client, bots):
    """Капча + 0 предметов -> DEAD (Алексей, 14.10): чинить капчу руками ради пустого бота
    незачем, а BROKEN держит место в лимите парка. Стока нет — терять нечего, ротатор
    переведёт запись в done и зальёт замену. Возвращает bot_id списанных."""
    if not (config.WRITE_OFF_CAPTCHA and config.CV_KEY and config.SWAPS_PG_DSN):
        return set()
    ticketed = rq.open_tickets(client, rq.REASON_CAPTCHA, {b.get('roblox_nickname') for b in bots})
    empty = empty_bots({str(b.get('roblox_account_id')) for b in bots})
    hits, total = pick_captcha_empty(bots, ticketed, empty, config.MAX_DEAD_PER_TICK)
    return dead_batch(client, hits, total, rq.REASON_CAPTCHA, 'Капча, 0 предметов')


def rewarm_step(doc):
    """Adopt без лицензии: что делать с ботом по записи accounts_p2p. start — в прогрев; wait — греется;
    restore — прогрет, вернуть статус и в прод; repair — статус вернули, а repair ещё не прошёл; alien — статус
    не прод и не мы его отправили греться: не трогаем."""
    rw = doc.get('rewarm')
    if not rw:
        return 'start' if str(doc.get('status')).endswith('_prod') else 'alien'
    if not rw.get('warmed_at'):
        return 'restore' if doc.get('status') == 'ready' else 'wait'
    return 'repair'


def rewarm(client, b, name):
    """Adopt без лицензии на трейд (Алексей, 17.12): не списываем, бот остаётся BROKEN.
    accounts_p2p.status -> pending_warmup; прогрелся (ready) -> прежний статус и сразу repair свежей кукой.
    Прежний статус и iteration лежат в accounts_p2p.rewarm, пока бот не вернулся в прод. iteration прячем:
    по нему ротаторы и заливки берут ботов из ready, прод-бота увели бы в другой сервис. adopt_ready и отметку
    об Adopt снимаем: с ними прогрев считает Adopt пройденным."""
    acc, rid, now = cookies_col(client), b['roblox_account_id'], datetime.utcnow()
    doc = acc.find_one({'roblox_id': {'$in': [int(rid), str(rid)]}})
    if not doc:
        _alert_once('rewarm', b['bot_id'], 'general', f'{tag(b)} <b>{name}</b> без лицензии, в accounts_p2p не найден')
        return
    name, rw, step = doc.get('username') or name, doc.get('rewarm') or {}, rewarm_step(doc)
    if rw and now - rw['at'] > timedelta(hours=config.REWARM_ALERT_H):
        _alert_once('rewarm', b['bot_id'], 'general', f'⚠️ {tag(b)} <b>{name}</b> без лицензии: за {config.REWARM_ALERT_H} ч '
                    f'не вернулся из прогрева (статус {doc.get("status")}), держит место в парке')
    if step == 'alien':
        _alert_once('rewarm', b['bot_id'], 'general', f'{tag(b)} <b>{name}</b> без лицензии, но статус '
                    f'{doc.get("status")}, не прод: в прогрев не отправляю')
    elif step == 'start':
        keep = {k: doc[k] for k in ('status', 'iteration') if k in doc}
        if acc.update_one({'_id': doc['_id'], 'status': doc['status']}, {
                '$set': {'status': 'pending_warmup', 'rewarm': {**keep, 'at': now}},
                '$unset': {'adopt_ready': '', f'games.{config.ADOPT_PLACE}': '', 'iteration': ''},
                '$inc': {'no_license_returns': 1}}).modified_count:
            n = (doc.get('no_license_returns') or 0) + 1
            mon.send_event(name, 'bot_rewarm_started', ev(b, n=n))
            tg.send_message(f'{tag(b)} <b>{name}</b> без лицензии → в прогрев' + (f' ({n}-й раз)' if n > 1 else ''), 'general')
    elif step == 'restore':
        acc.update_one({'_id': doc['_id'], 'status': 'ready'}, {'$set': {
            'rewarm.warmed_at': now, **{k: rw[k] for k in ('status', 'iteration') if k in rw}}})
        logging.info('rewarm: %s прогрет, статус снова %s', name, rw['status'])
    if step in ('restore', 'repair'):
        res = alive(client, b, doc['_id'], name, 'repair_no_license', (doc.get('cookies') or [None])[0])
        if res['outcome'] == 'clean' and repair([{'bot_id': b['bot_id'], 'roblox_auth': res['cookie']}]):
            acc.update_one({'_id': doc['_id']}, {'$unset': {'rewarm': ''}})
            mon.send_event(name, 'bot_rewarm_done', ev(b))
            tg.send_message(f'{tag(b)} <b>{name}</b> перепрогрет, вернул в прод', 'general')


_prev_broken = set()


def notify_new(bots):
    """Алерт о ботах, появившихся в брокенах с прошлого цикла."""
    global _prev_broken
    current = {b.get('roblox_nickname'): b for b in bots}
    new = sorted((n for n in current if n not in _prev_broken), key=lambda n: tag(current[n]))
    _prev_broken = set(current)
    if not new:
        return
    # заголовок у каждого сервиса свой (своп / Instant Sell). getattr — чтобы старый серверный
    # config.py без этого ключа не ронял тик: деплой свопа — копированием файлов руками
    txt = f'{getattr(config, "BROKEN_TITLE", "Новые брокен-боты в свопе")} ({len(new)}):\n'
    txt += ''.join(f'{tag(current[n])} <b>{n}</b>\n' for n in new[:50])
    if len(new) > 50:
        txt += f'... и ещё {len(new) - 50}\n'
    tg.send_message(txt, 'new_brokens_in_prod')


_no_proxy_cfg = {'at': 0.0}


def tick(client):
    if not config.PROXY_MONGO_URI and time.time() - _no_proxy_cfg['at'] >= 3600:
        _no_proxy_cfg['at'] = time.time()
        tg.send_message('⚠️ PROXY_MONGO_URI не задан — гейт не пускает ботов в прод: repair не делаем', 'general')
    r = requests.get(config.API_URL + '/broken', headers=HEADERS, timeout=config.REQUEST_TIMEOUT_SEC)
    if r.status_code != 200:
        logging.error('broken: HTTP %s %s', r.status_code, r.text[:300])
        return
    bots = r.json().get('data') or []
    notify_new(bots)
    if not bots:
        logging.info('брокенов нет')
        return
    dead = set()
    for kill in (kill_moderated, kill_captcha_empty):
        try:
            dead |= kill(client, [b for b in bots if b.get('bot_id') not in dead])
        except Exception as e:  # списание не должно ломать починку остальных
            logging.error('%s error: %r', kill.__name__, e)
    for b in bots:
        if b.get('bot_id') in dead:
            continue
        try:
            handle_broken(client, b)
        except Exception as e:
            logging.error('handle_broken error: %r', e)


def selfcheck():
    assert exit_code(rq.REASON_MODERATED, {}) == 'moderated', 'модерация — без запроса к БД'
    bots = [{'roblox_nickname': 'a', 'type': 'INVENTORY'}, {'roblox_nickname': 'b', 'type': 'TRADE'},
            {'roblox_nickname': 'c', 'type': 'INVENTORY'}]
    bots = [{**b, 'roblox_account_id': str(i)} for i, b in enumerate(bots)]
    assert pick_moderated(bots, {'a', 'b'}, set(), 20) == ([bots[0]], 1), 'TRADE с предметами не списываем'
    assert pick_moderated(bots, {'a', 'b'}, {'1'}, 20) == (bots[:2], 2), 'пустой TRADE списываем'
    assert pick_moderated(bots, {'a'}, {'1'}, 20) == ([bots[0]], 1), 'без тикета не трогаем'
    assert pick_moderated(bots, {'a', 'c'}, set(), 1) == ([bots[0]], 2), 'предохранитель'
    assert pick_moderated(bots, set(), {'0', '1', '2'}, 20) == ([], 0)
    # капча + 0 предметов: reason или тикет по нику; VETERAN и боты с предметами не трогаем
    cb = [{'roblox_account_id': '1', 'type': 'TRADE', 'reason': 'TRADE_CAPTCHA_ERROR'},
          {'roblox_account_id': '2', 'type': 'TRADE', 'reason': 'TRADE_CAPTCHA_ERROR'},
          {'roblox_account_id': '3', 'type': 'VETERAN', 'reason': 'TRADE_CAPTCHA_ERROR'},
          {'roblox_account_id': '4', 'type': 'INVENTORY', 'reason': None, 'roblox_nickname': 'd'},
          {'roblox_account_id': '5', 'type': 'INVENTORY', 'reason': None, 'roblox_nickname': 'e'}]
    empty = {'1', '3', '4', '5'}
    assert pick_captcha_empty(cb, {'d'}, empty, 20) == ([cb[0], cb[3]], 2)
    assert pick_captcha_empty(cb, {'d'}, empty, 1) == ([cb[0]], 2), 'предохранитель'
    assert pick_captcha_empty(cb, set(), set(), 20) == ([], 0)
    # приватка: MM2 чиним только с живым VIP, Adopt — с тем, что есть
    now, link = datetime(2026, 10, 14), {'roblox_link': 'l', 'access_code': 'c'}
    assert prvt_problem({**link, 'vip_server_until': datetime(2026, 12, 1)}, True, now) is None
    assert 'истёк' in prvt_problem({**link, 'vip_server_until': datetime(2026, 10, 3)}, True, now)
    assert prvt_problem(link, True, now) == 'VIP не куплен'
    assert prvt_problem(link, None, now) is None, 'Adopt: срока нет — чиним'
    assert prvt_problem({'roblox_link': 'l'}, None, now) and prvt_problem(None, None, now)
    assert prvt_problem({'username': 'u'}, True, now) == VIP_NOT_BOUGHT, 'не куплен — покупаем и без ссылки'
    assert vip_gate_problem({'mm2_trade_access': True, 'robux_balance': 30}, 30) is None
    assert 'баланс 12' in vip_gate_problem({'mm2_trade_access': True, 'robux_balance': 12}, 30)
    assert 'прогрет' in vip_gate_problem({'robux_balance': 99}, 30)
    # игра бота: метка в телеграм, stage в Grafana; незнакомая — общий STAGE
    mm2, adopt = config.GAMES[4], config.GAMES[0]   # метки из конфига: у копии IS свои
    assert ev({'game': 4}, mode='x') == {'stage': mm2['stage'], 'game': mm2['label'], 'mode': 'x'}
    assert tag({'game': 0}) == f'[{adopt["label"]}]' and tag({'game': 7}) == '[game=7]'
    assert ev({'game': 7})['stage'] == config.STAGE
    assert game_of({'game': 4}).get('service') == mm2.get('service') and 'service' not in game_of({'game': 7})
    gate_selfcheck()
    hold_selfcheck()
    rewarm_selfcheck()
    print('selfcheck ok')


def rewarm_selfcheck():
    """Adopt без лицензии: весь круг на заглушке mongo — прогрев, возврат статуса, repair."""
    class Col:
        def __init__(self, d):
            self.d = d

        def find_one(self, q):
            return copy.deepcopy(self.d)

        def update_one(self, q, u):
            hit = q.get('status') in (None, self.d.get('status'))
            for k, v in [*u.get('$set', {}).items(), *u.get('$unset', {}).items()] if hit else []:
                *path, last = k.split('.')
                d = self.d
                for p in path:
                    d = d[p]
                d.pop(last, None) if v == '' else d.update({last: v})
            return type('R', (), {'modified_count': int(hit)})()

    g, sent, ok = globals(), [], [False, True]
    saved = g['alive'], g['repair'], tg.send_message, mon.send_event
    g['alive'] = lambda c, b, _id, name, action, cookie: {'outcome': 'clean', 'cookie': cookie}
    g['repair'] = lambda items: sent.append(items) or ok.pop(0)
    tg.send_message = mon.send_event = lambda *a, **k: None
    try:
        d = {'_id': 1, 'username': 'bot', 'status': 'adopt_swap_prod', 'iteration': '0.7', 'adopt_ready': True,
             'games': {config.ADOPT_PLACE: {}, 'x': {}}, 'cookies': ['c']}
        cl = {config.MONGO_DB: {config.MONGO_COLLECTION: Col(d)}}
        b = {'bot_id': 'u1', 'roblox_account_id': '1', 'game': 0}
        rewarm(cl, b, 'bot')
        assert d['status'] == 'pending_warmup' and d['games'] == {'x': {}} and not {'adopt_ready', 'iteration'} & set(d)
        d['status'] = 'starting_warmup'
        rewarm(cl, b, 'bot')
        assert d['status'] == 'starting_warmup' and not sent, 'греется — ждём'
        d['status'] = 'ready'
        rewarm(cl, b, 'bot')
        assert d['status'] == 'adopt_swap_prod' and d['iteration'] == '0.7' and len(sent) == 1, 'прежний статус и repair'
        assert d['rewarm'], 'repair не прошёл — метка остаётся, второй раз не греем'
        rewarm(cl, b, 'bot')
        assert sent[1] == [{'bot_id': 'u1', 'roblox_auth': 'c'}] and 'rewarm' not in d
        assert rewarm_step({'status': 'done'}) == 'alien' and rewarm_step(d) == 'start'
    finally:
        g['alive'], g['repair'], tg.send_message, mon.send_event = saved


def gate_selfcheck():
    """Гейт в починке без сети: блокировка -> не чиним, exit locked + тикет moderated; ротация куки ->
    в repair и в cookies уходит новая; 401 -> куку из списка, чиним следующей живой, все мёртвые -> тикет
    refresh_invalid; 401 из кэша ничего не удаляет; пустой PROXY_MONGO_URI -> стоп."""
    class Col:
        def __init__(self):
            self.ups, self.ins = [], []

        def find_one(self, *a, **k):
            return None

        def update_one(self, q, u):
            self.ups.append((q, u))

        def insert_one(self, d):
            self.ins.append(d)

    cols = {}
    client = {config.MONGO_DB: type('Db', (), {'__getitem__': lambda s, k: cols.setdefault(k, Col())})()}
    sent, calls = [], []
    lock = {'source': 5, 'startTime': '2026-11-09T19:05:14.782Z', 'endTime': None}
    out = {'outcome': 'restricted', 'restriction': lock}
    saved = (nap_gate.gate, globals()['repair'], globals()['proxies_col'], tg.send_message,
             mon.send_event, config.PROXY_MONGO_URI)

    def fake_gate(acc, px, _id, cookie, action, target, send, stage=None, also=()):
        calls.append((cookie, action, target, len(also)))
        o = out.get('by', {}).get(cookie, out['outcome'])   # исход по куке, по умолчанию — общий
        return {'cookie': out.get('cookie', cookie), 'action': action, 'target': target,
                'cached': out.get('cached', False), 'outcome': o, 'restriction': out.get('restriction'),
                'write_off': o == 'restricted', 'reason': nap_gate.reason_text(o, out.get('restriction'))}
    nap_gate.gate, globals()['proxies_col'] = fake_gate, lambda: None
    globals()['repair'] = lambda items: sent.append(items) or True
    tg.send_message = mon.send_event = lambda *a, **k: None
    config.PROXY_MONGO_URI = 'x'
    try:
        b = {'bot_id': 'u1', 'game': 4, 'roblox_nickname': 'bot'}
        auto_repair_cookie(client, b, 'id1', 'bot', ['c0', 'c1', 'c2'])
        acc = cols[config.MONGO_COLLECTION]
        assert not sent and calls[-1] == ('c1', 'repair_cookie', config.GAMES[4]['target'], 1)
        assert acc.ups[-1][1]['$set']['exit_reason'] == 'locked', 'блокировка -> exit locked'
        assert cols['repair_queue'].ins[-1]['reason'] == rq.REASON_MODERATED, 'и тикет moderated'
        assert 'id1' not in _repair_attempts, 'отказ гейта — не попытка починки'
        out.update(outcome='clean', restriction=None, cookie='c1new')
        auto_repair_cookie(client, b, 'id1', 'bot', ['c0', 'c1', 'c2'])
        assert sent[-1] == [{'bot_id': 'u1', 'roblox_auth': 'c1new'}]
        assert acc.ups[-1][1] == {'$set': {'cookies': ['c1new', 'c2']}}, 'ротация не теряется'
        out.pop('cookie')
        out.update(outcome='clean', by={'c1': 'unauthorized'})
        auto_repair_cookie(client, b, 'id3', 'bot', ['c0', 'c1', 'c2', 'c3'])
        assert sent[-1] == [{'bot_id': 'u1', 'roblox_auth': 'c2'}], 'c1 мёртвая -> чиним живой c2'
        assert [u for _, u in acc.ups[-3:]] == [{'$pull': {'cookies': 'c1'}}, {'$unset': {'nap_check': 1}},
                                               {'$set': {'cookies': ['c2', 'c3']}}], 'мёртвую убрали, c3 не пробовали'
        out.update(outcome='unauthorized', by={}, cached=True)
        n_q, n_ups = len(cols['repair_queue'].ins), len(acc.ups)
        auto_repair_cookie(client, b, 'id2', 'bot', ['c0', 'c1'])
        assert len(cols['repair_queue'].ins) == n_q and len(acc.ups) == n_ups, '401 из кэша: ни тикета, ни удаления'
        out.update(cached=False)
        auto_repair_cookie(client, b, 'id2', 'bot', ['c0', 'c1', 'c2'])
        assert 'id2' not in _repair_attempts, '401 — не ретраим'
        assert cols['repair_queue'].ins[-1]['reason'] == rq.REASON_REFRESH_INVALID, 'все мёртвые -> тикет'
        config.PROXY_MONGO_URI, n = '', len(calls)
        assert alive(client, b, 'id1', 'bot', 'x')['outcome'] == 'no_proxy_config' and len(calls) == n
    finally:
        (nap_gate.gate, globals()['repair'], globals()['proxies_col'], tg.send_message,
         mon.send_event, config.PROXY_MONGO_URI) = saved
        _alerted_bots.clear()


def main():
    if '--selfcheck' in sys.argv:
        selfcheck()
        return
    setup_logging()
    client = pymongo.MongoClient(config.MONGO_URI)
    cmd.start(client)  # слушатель команд /status в телеге (отдельный поток)
    logging.info('repair-worker (tickets) запущен, интервал %d с', config.POLL_INTERVAL_SEC)
    while True:
        try:
            tick(client)
        except Exception as e:  # воркер не должен падать на одной итерации
            logging.error('tick error: %r', e)
        cmd.mark_tick()  # отметка времени завершённого цикла для /status
        time.sleep(config.POLL_INTERVAL_SEC)


if __name__ == '__main__':
    main()
