# donationalerts_obs.py
# Поместите этот файл в Tools->Scripts (Load script) в OBS.
# Требования: вставьте сюда Access token (получен по OAuth) в поле настроек скрипта.
# Если хотите — можете указать refresh_token + client_id + client_secret для автоматического обновления токена во время работы (НЕ сохраняется навсегда автоматически).

import obspython as obs
import urllib.request
import urllib.parse
import json
import time
import threading
import ssl

# ------------ Настройки по умолчанию ------------
ACCESS_TOKEN = ""
REFRESH_TOKEN = ""
CLIENT_ID = ""              # (опционально) client_id для refresh
CLIENT_SECRET = ""          # (опционально) client_secret для refresh
POLL_INTERVAL_MS = 3000     # как часто опрашивать DonationAlerts (мс)
MIN_AMOUNT = 385.0         # сумма триггера (в рублях)
TARGET_SOURCE_NAME = "DonationVideo"     # имя медиа-источника (точно так же, как в OBS)
AUTO_HIDE_MS = 5000         # через сколько мс скрыть источник (0 = не скрывать)
TRIGGER_HISTORICAL_ON_LOAD = False  # если True — при старте обработает последние донаты (обычно False)

# ------------ внутренние переменные ------------
_last_seen_id = None
_pending_hides = []  # list of tuples (scene_item, hide_at_timestamp)
_token_lock = threading.Lock()
_access_token = ACCESS_TOKEN

# DonationAlerts endpoints
API_BASE = "https://www.donationalerts.com/api/v1"
DONATIONS_ENDPOINT = API_BASE + "/alerts/donations"
OAUTH_TOKEN_ENDPOINT = "https://www.donationalerts.com/oauth/token"

# helper: logging
def log(msg):
    print("[DA-OBS] " + str(msg))

# ---------------- OBS utility functions ----------------
def find_sceneitems_by_source_name(name):
    """Ищет все scene_items по имени источника в текущей коллекции сцен.
       Возвращает список (scene_item, source) (scene_item — obspython sceneitem).
    """
    found = []
    scenes = obs.obs_frontend_get_scenes()
    if scenes is None:
        return found
    try:
        for s in scenes:
            scene_source = obs.obs_scene_from_source(s)
            if scene_source is None:
                continue
            items = obs.obs_scene_enum_items(scene_source)
            if items:
                try:
                    for item in items:
                        src = obs.obs_sceneitem_get_source(item)
                        if src is None:
                            continue
                        sname = obs.obs_source_get_name(src)
                        if sname == name:
                            found.append((item, src))
                        obs.obs_source_release(src)
                finally:
                    obs.sceneitem_list_release(items)
            obs.obs_scene_release(scene_source)
    finally:
        obs.source_list_release(scenes)
    return found

def show_sceneitem(scene_item):
    obs.obs_sceneitem_set_visible(scene_item, True)

def hide_sceneitem(scene_item):
    obs.obs_sceneitem_set_visible(scene_item, False)

def play_media_source_if_possible(source):
    # существует неофициальная API-функция play/pause; попробуем вызвать её если есть
    try:
        # "False" обычно означает unpause/play
        obs.obs_source_media_play_pause(source, False)
    except Exception:
        # если не реализовано — молчим (наверное, источник перезапустится при show, если опция включена)
        pass

# ---------------- DonationAlerts HTTP ----------------
def da_api_get(url, token):
    req = urllib.request.Request(url)
    req.add_header("Authorization", "Bearer " + token)
    req.add_header("User-Agent", "OBS-DonationAlerts-Script/1.0")
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=10, context=ctx) as resp:
        data = resp.read().decode("utf-8")
        return json.loads(data)

def refresh_access_token(refresh_token, client_id, client_secret):
    """Попытка обновить access_token через grant_type=refresh_token.
       Возвращает dict с ответом или None.
    """
    data = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
        "client_secret": client_secret
    }
    encoded = urllib.parse.urlencode(data).encode("utf-8")
    req = urllib.request.Request(OAUTH_TOKEN_ENDPOINT, data=encoded, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    req.add_header("User-Agent", "OBS-DonationAlerts-Script/1.0")
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=10, context=ctx) as resp:
            text = resp.read().decode("utf-8")
            return json.loads(text)
    except Exception as e:
        log("refresh token error: {}".format(e))
        return None

# ---------------- Polling + trigger logic ----------------
def poll_once():
    global _last_seen_id, _access_token
    token = _access_token
    if not token:
        return

    try:
        resp = da_api_get(DONATIONS_ENDPOINT, token)
    except urllib.error.HTTPError as e:
        log("HTTPError polling donations: {} {}".format(e.code, e.reason))
        if e.code == 401:
            # попробовать обновить токен, если у нас есть refresh token и client creds
            if REFRESH_TOKEN and CLIENT_ID and CLIENT_SECRET:
                log("401 — пытаюсь обновить токен с помощью refresh_token...")
                new = refresh_access_token(REFRESH_TOKEN, CLIENT_ID, CLIENT_SECRET)
                if new and "access_token" in new:
                    with _token_lock:
                        _access_token = new["access_token"]
                    log("Access token обновлён (runtime). Продолжаю.")
                    # не выполняем сохранение в свойствах скрипта — OBS scripting API не даёт простой safe write здесь
                    # повторим попытку один раз
                    try:
                        resp = da_api_get(DONATIONS_ENDPOINT, _access_token)
                    except Exception as e2:
                        log("Повторная попытка после refresh упала: {}".format(e2))
                        return
                else:
                    log("Не удалось обновить токен.")
                    return
            else:
                log("401 — нет refresh_token или client creds для автообновления.")
                return
        else:
            log("HTTPError: {} {}".format(e.code, e.reason))
            return
    except Exception as e:
        log("Ошибка запроса donations: {}".format(e))
        return

    # ожидаем структуру { "data": [ ... ] }
    data = resp.get("data") if isinstance(resp, dict) else None
    if not data or not isinstance(data, list):
        return

    # donations идут от самых свежих. обработаем в обратном порядке (старые -> новые)
    try:
        items = list(reversed(data))
    except Exception:
        items = data

    new_last = _last_seen_id
    for it in items:
        # Ожидаемые поля: id, amount, currency
        did = it.get("id") or it.get("donation_id")
        try:
            did_int = int(did)
        except Exception:
            did_int = None

        amount = None
        # разные версии API могут отдавать поле amount
        for k in ("amount", "sum", "price"):
            if k in it:
                try:
                    amount = float(it.get(k))
                    break
                except Exception:
                    pass
        currency = it.get("currency", "RUB")

        # установим last id если ещё не установлен (и не хотим обрабатывать старые)
        if _last_seen_id is None:
            if TRIGGER_HISTORICAL_ON_LOAD:
                # обработаем всё
                pass
            else:
                # запомним текущую и не триггерим прошлые
                if did_int is not None:
                    new_last = did_int if new_last is None or did_int > new_last else new_last
                continue

            if did_int is None:
                        continue

        # если это новая пожертвование (id > last_seen_id)
        if _last_seen_id is None or did_int > _last_seen_id:
            # проверяем сумму и валюту
            if amount is not None and currency == "RUB" and amount >= MIN_AMOUNT:
                log("Найден донат id={} amount={} {}".format(did_int, amount, currency))
                trigger_media_play()
            # обновим new_last
            if new_last is None or did_int > new_last:
                new_last = did_int

    if new_last is not None:
        _last_seen_id = new_last

    def trigger_media_play():
        """Находит источник по имени и показывает / (попробует) начать воспроизведение"""
    if not TARGET_SOURCE_NAME:
        log("TARGET_SOURCE_NAME пуст — укажите имя медиа-источника в настройках скрипта.")
        return

    found = find_sceneitems_by_source_name(TARGET_SOURCE_NAME)
    if not found:
        log("Источник '{}' не найден в сценах.".format(TARGET_SOURCE_NAME))
        return

    for (scene_item, src) in found:
        try:
            # показать элемент
            show_sceneitem(scene_item)
            # попытка напрямую начать воспроизведение (если доступно)
            play_media_source_if_possible(src)

            # если надо — поставить задачу на скрытие через AUTO_HIDE_MS
            if AUTO_HIDE_MS and AUTO_HIDE_MS > 0:
                hide_at = time.time() + (AUTO_HIDE_MS / 1000.0)
                _pending_hides.append((scene_item, hide_at))
                # ensure hide-check timer running
                ensure_hide_timer()
        except Exception as e:
            log("Ошибка при показе источника: {}".format(e))
        finally:
            # release source reference (we got src from obs_sceneitem_get_source above and already released in find function)
            pass

# ---------------- Hide timer (проверяет _pending_hides) ----------------
_hide_timer_registered = False

def ensure_hide_timer():
    global _hide_timer_registered
    if not _hide_timer_registered:
        obs.timer_add(_hide_check, 100)  # check every 100ms
        _hide_timer_registered = True

def _hide_check():
    global _pending_hides, _hide_timer_registered
    now = time.time()
    remaining = []
    for (scene_item, hide_at) in _pending_hides:
        if now >= hide_at:
            try:
                hide_sceneitem(scene_item)
            except Exception as e:
                log("Ошибка скрытия: {}".format(e))
        else:
            remaining.append((scene_item, hide_at))
    _pending_hides = remaining
    if not _pending_hides:
        obs.timer_remove(_hide_check)
        _hide_timer_registered = False

# ---------------- OBS script hooks ----------------
def script_description():
    return ("DonationAlerts -> OBS Media trigger\n\n"
            "Опрашивает DonationAlerts и включает указанный медиа-источник при донате >= MIN_AMOUNT (RUB).\n"
            "Сначала получите access_token через OAuth и вставьте его в поле 'Access token'.\n"
            "Убедитесь, что у Media Source включена опция 'Restart playback when source becomes active'.")

def script_properties():
    props = obs.obs_properties_create()

    obs.obs_properties_add_text(props, "access_token", "Access token (OAuth)", obs.OBS_TEXT_PASSWORD)
    obs.obs_properties_add_text(props, "refresh_token", "Refresh token (optional)", obs.OBS_TEXT_PASSWORD)
    obs.obs_properties_add_text(props, "client_id", "Client ID (optional, for refresh)", obs.OBS_TEXT_DEFAULT)
    obs.obs_properties_add_text(props, "client_secret", "Client Secret (optional, for refresh)", obs.OBS_TEXT_PASSWORD)

    obs.obs_properties_add_int(props, "poll_interval_ms", "Poll interval (ms)", 500, 60000, 100)
    obs.obs_properties_add_float(props, "min_amount", "Trigger amount (RUB)", 0.0, 10000000.0, 1.0)
    obs.obs_properties_add_text(props, "target_source_name", "Target media source name (exact)", obs.OBS_TEXT_DEFAULT)
    obs.obs_properties_add_int(props, "auto_hide_ms", "Auto-hide after (ms, 0 = disabled)", 0, 600000, 1000)

    # ТУТ было: obs.obs_properties_add_bool(props, ..., ..., False)  <- Неверно
    obs.obs_properties_add_bool(props, "trigger_historical_on_load", "Trigger historical donations on script load")

    # Утилиты для теста / отладки
    obs.obs_properties_add_button(props, "test_button", "Test trigger (show media now)", "on_test_button")
    obs.obs_properties_add_bool(props, "force_initial_trigger", "Force immediate trigger for first donation (debug)")

    return props

def script_update(settings):
    global POLL_INTERVAL_MS, MIN_AMOUNT, TARGET_SOURCE_NAME, AUTO_HIDE_MS, _last_seen_id, _access_token, REFRESH_TOKEN, CLIENT_ID, CLIENT_SECRET, TRIGGER_HISTORICAL_ON_LOAD, _force_initial_trigger

    # Токены и креды
    _access_token = obs.obs_data_get_string(settings, "access_token") or ""
    REFRESH_TOKEN = obs.obs_data_get_string(settings, "refresh_token") or ""
    CLIENT_ID = obs.obs_data_get_string(settings, "client_id") or ""
    CLIENT_SECRET = obs.obs_data_get_string(settings, "client_secret") or ""

    # Poll interval — валидируем и задаём безопасный дефолт
    try:
        POLL_INTERVAL_MS = int(obs.obs_data_get_int(settings, "poll_interval_ms"))
    except Exception:
        POLL_INTERVAL_MS = 3000

    # Если пользователь по ошибке ввёл 0 или слишком маленькое значение — ставим безопасный минимум
    if not POLL_INTERVAL_MS or POLL_INTERVAL_MS < 500:
        POLL_INTERVAL_MS = 5000  # безопасный минимум (2 секунды)

    # Trigger amount
    try:
        MIN_AMOUNT = float(obs.obs_data_get_double(settings, "min_amount"))
    except Exception:
        MIN_AMOUNT = 3500.0

    TARGET_SOURCE_NAME = obs.obs_data_get_string(settings, "target_source_name") or ""
    AUTO_HIDE_MS = obs.obs_data_get_int(settings, "auto_hide_ms") or 0

    TRIGGER_HISTORICAL_ON_LOAD = bool(obs.obs_data_get_bool(settings, "trigger_historical_on_load"))
    _force_initial_trigger = bool(obs.obs_data_get_bool(settings, "force_initial_trigger"))

    # Сбрасываем last_seen_id если явно попросили (или при смене токена)
    _last_seen_id = None

    # безопасно перезапускаем таймер
    try:
        obs.timer_remove(_timer_poll)
    except Exception:
        pass

    try:
        # обёртка чтобы не дать OBS crash, ловим любые исключения
        obs.timer_add(_timer_poll, POLL_INTERVAL_MS)
        log("Настройки обновлены: poll={}ms min_amount={} target='{}'".format(POLL_INTERVAL_MS, MIN_AMOUNT, TARGET_SOURCE_NAME))
    except Exception as e:
        # не даём OBS упасть; логируем и ставим запасной таймер
        log("Не удалось добавить timer с интервалом {} ms: {}. Ставлю запасной 2000ms.".format(POLL_INTERVAL_MS, e))
        try:
            obs.timer_add(_timer_poll, 2000)
        except Exception as e2:
            log("CRITICAL: не удалось установить запасной timer: {}".format(e2))

def _timer_poll():
    # вызывается в main thread OBS
    poll_once()

def script_unload():
    # снять таймеры
    try:
        obs.timer_remove(_timer_poll)
    except Exception:
        pass
    try:
        obs.timer_remove(_hide_check)
    except Exception:
        pass