"""
Views для обработки стандартного протокола CommerceML 2 обмена с 1С.
Протокол разработан компаниями «1С» и «1С-Битрикс».
"""
import os
import json
import logging
import re
import time
import random
import xml.etree.ElementTree as ET
from io import BytesIO
from datetime import datetime
from django.http import HttpResponse, HttpResponseBadRequest
from django.views.decorators.http import require_http_methods
from django.views.decorators.csrf import csrf_exempt
from django.db import transaction, OperationalError, close_old_connections, ProgrammingError, connections
from django.db.transaction import TransactionManagementError
from django.db.models import Q
from django.conf import settings
from django.utils import timezone
from django.core.files.storage import default_storage
from django.core.files.base import ContentFile

from .models import Product, ProductCharacteristic, Category, SyncLog
from .serializers import validate_product, SerializerValidationError

logger = logging.getLogger(__name__)

def _get_full_external_id_from_product_data(product_data: dict) -> str:
    """
    Возвращает ПОЛНЫЙ external_id товара (включая часть после '#', если она есть).

    Иногда в данных/логике может встретиться ситуация, когда `external_id` уже
    "нормализован" до base UUID (до '#'), но `sku`/`original_external_id` всё ещё
    содержит полный составной Ид. Чтобы не схлопывать разные варианты в один товар,
    везде предпочитаем полный Ид.
    """
    if not isinstance(product_data, dict):
        return ''
    for key in ('original_external_id', 'sku', 'external_id'):
        v = product_data.get(key)
        if v is None:
            continue
        s = str(v).strip()
        if s:
            return s
    return ''


def _clean_offer_product_name(name: str) -> str:
    """Нормализует наименование товара из offers.xml."""
    if not name:
        return ''
    s = str(name).strip()
    if not s:
        return ''
    try:
        s = re.sub(r'\s+', ' ', s)
        # По задаче убираем обе скобки из наименования.
        s = s.replace('(', ' ').replace(')', ' ')
        s = re.sub(r'\s+', ' ', s)
        # Удаляем лишние запятые и пустые элементы после разбиения.
        s = re.sub(r',+', ',', s)
        parts = [part.strip() for part in s.split(',')]
        parts = [part for part in parts if part]
        s = ', '.join(parts).strip(' ,')
    except Exception:
        pass
    return s


def save_with_retry(instance, update_fields=None, max_retries=5, delay=0.2):
    """
    Надёжное сохранение объекта с повтором при 'database is locked' (SQLite).
    Используется во всех местах обмена с 1С, чтобы единичные блокировки БД
    не ломали весь процесс импорта.

    ВАЖНО: внутри transaction.atomic() нельзя закрывать/переоткрывать соединение —
    это ломает SQLite и даёт «Cannot operate on a closed database».
    """
    from django.db import connection

    in_atomic_block = connection.in_atomic_block

    for attempt in range(max_retries):
        try:
            # Вне atomic можно безопасно обновить соединение (CONN_MAX_AGE=0 для SQLite).
            if not in_atomic_block:
                try:
                    db_alias = getattr(getattr(instance, '_state', None), 'db', None) or 'default'
                    conn = connections[db_alias]
                    conn.close_if_unusable_or_obsolete()
                    conn.ensure_connection()
                except Exception:
                    pass

            if update_fields is not None:
                instance.save(update_fields=update_fields)
            else:
                instance.save()
            return
        except (OperationalError, TransactionManagementError, ProgrammingError) as e:
            msg = str(e).lower()
            is_locked = 'database is locked' in msg or 'database table is locked' in msg
            is_closed = 'closed database' in msg or 'cannot operate on a closed database' in msg

            # Внутри atomic переподключение невозможно — сразу пробрасываем ошибку.
            if in_atomic_block:
                raise

            if is_locked and attempt < max_retries - 1:
                close_old_connections()
                backoff = delay * (2 ** attempt)
                jitter = random.uniform(0, delay)
                time.sleep(backoff + jitter)
                continue
            if is_closed and attempt < max_retries - 1:
                close_old_connections()
                backoff = delay * (2 ** attempt)
                jitter = random.uniform(0, delay)
                time.sleep(backoff + jitter)
                continue
            raise

# Настройки
EXCHANGE_DIR = getattr(settings, 'ONE_C_EXCHANGE_DIR', os.path.join(settings.MEDIA_ROOT, '1c_exchange'))
FILE_LIMIT = getattr(settings, 'ONE_C_FILE_LIMIT', 104857600)  # 100 MB по умолчанию
SUPPORT_ZIP = getattr(settings, 'ONE_C_SUPPORT_ZIP', True)

# Создаем директорию для обмена, если её нет
os.makedirs(EXCHANGE_DIR, exist_ok=True)

# SQLite: лимит переменных в одном SQL (historically 999). Чаним IN/UPDATE по PK.
_SQLITE_IN_CHUNK = 400
# Накопленные external_id/pk из offers за сессию обмена (файлы приходят разными HTTP-запросами).
_OFFERS_EXCHANGE_STATE_FILE = os.path.join(EXCHANGE_DIR, '_offers_exchange_state.json')


def _reset_offers_exchange_state():
    """Сброс накопления offers в начале нового сеанса 1С (checkauth/init)."""
    try:
        if os.path.exists(_OFFERS_EXCHANGE_STATE_FILE):
            os.remove(_OFFERS_EXCHANGE_STATE_FILE)
            logger.info('Сброшен _offers_exchange_state.json (новый сеанс обмена)')
    except OSError as e:
        logger.warning(f'Не удалось сбросить offers exchange state: {e}')


def _merge_offers_exchange_state(stats) -> dict:
    """Дописывает id/pk/articles текущего offers-файла в state на диске."""
    import json

    state = {
        'retail': {'ids': [], 'pks': [], 'articles': []},
        'wholesale': {'ids': [], 'pks': [], 'articles': []},
    }
    if os.path.exists(_OFFERS_EXCHANGE_STATE_FILE):
        try:
            with open(_OFFERS_EXCHANGE_STATE_FILE, 'r', encoding='utf-8') as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                state.update(loaded)
        except Exception as e:
            logger.warning(f'Не прочитали offers exchange state: {e}')

    for ct in ('retail', 'wholesale'):
        bucket = state.setdefault(ct, {'ids': [], 'pks': [], 'articles': []})
        ids = set(bucket.get('ids') or ()) | set(stats[ct].get('processed_external_ids') or ())
        pks = set(bucket.get('pks') or ()) | set(stats[ct].get('processed_pks') or ())
        arts = set(bucket.get('articles') or ()) | set(stats[ct].get('processed_articles') or ())
        bucket['ids'] = list(ids)
        bucket['pks'] = list(pks)
        bucket['articles'] = list(arts)

    try:
        with open(_OFFERS_EXCHANGE_STATE_FILE, 'w', encoding='utf-8') as fh:
            json.dump(state, fh)
    except Exception as e:
        logger.warning(f'Не записали offers exchange state: {e}')
    return state


def _chunked_pk_update(pks, **update_fields) -> int:
    """UPDATE Product по pk чанками — без 'too many SQL variables' на SQLite."""
    pks = list(pks)
    if not pks:
        return 0
    total = 0
    for i in range(0, len(pks), _SQLITE_IN_CHUNK):
        chunk = pks[i:i + _SQLITE_IN_CHUNK]
        total += Product.objects.filter(pk__in=chunk).update(**update_fields)
    return total


def _exchange_id_matches(external_id: str, ids_in_exchange: set, id_suffixes: set) -> bool:
    """Сопоставление external_id сайта с Ид из offers (полный / суффикс после #)."""
    ext = (external_id or '').strip()
    if not ext:
        return False
    if ext in ids_in_exchange:
        return True
    if ext in id_suffixes:
        return True
    if '#' in ext:
        _base, suffix = ext.split('#', 1)
        if suffix and suffix in id_suffixes:
            return True
        if suffix and suffix in ids_in_exchange:
            return True
    return False


def _zero_stale_stock_not_in_exchange(
    catalog_type: str,
    *,
    ids_in_exchange=None,
    updated_pks=None,
    min_exchange_ids: int = 50,
    min_ratio_of_stock: float = 0.25,
    source: str = 'offers',
) -> int:
    """
    Обнуляет quantity у 1С-товаров с остатком, которых нет в текущем offers.

    Сравнение в Python + UPDATE чанками по PK — иначе SQLite падает на огромном
    exclude(external_id__in=...), и «пропавшие» SKU остаются с старым остатком.

    Safety: если набор id слишком мал относительно текущего in-stock — не трогаем
    (неполный offers / обрыв выгрузки).
    """
    ids_in_exchange = set(ids_in_exchange or ())
    updated_pks = set(updated_pks or ())

    if len(ids_in_exchange) < min_exchange_ids and len(updated_pks) < min_exchange_ids:
        logger.warning(
            f"⚠ {source}: мало данных для {catalog_type} "
            f"(ids={len(ids_in_exchange)}, pks={len(updated_pks)} < {min_exchange_ids}) "
            f"— пропускаем обнуление отсутствующих"
        )
        return 0

    in_stock_count = Product.objects.filter(
        catalog_type=catalog_type,
        quantity__gt=0,
        external_id__isnull=False,
    ).exclude(external_id='').count()

    exchange_size = max(len(ids_in_exchange), len(updated_pks))
    if in_stock_count > 0 and exchange_size < max(
        min_exchange_ids, int(in_stock_count * min_ratio_of_stock)
    ):
        logger.warning(
            f"⚠ {source}: набор для {catalog_type} похож на неполный "
            f"(exchange={exchange_size}, in_stock={in_stock_count}, "
            f"ratio_floor={min_ratio_of_stock}) — пропускаем обнуление"
        )
        return 0

    id_suffixes = {
        eid.split('#', 1)[1]
        for eid in ids_in_exchange
        if isinstance(eid, str) and '#' in eid and eid.split('#', 1)[1]
    }

    to_zero = []
    qs = (
        Product.objects.filter(
            catalog_type=catalog_type,
            quantity__gt=0,
            external_id__isnull=False,
        )
        .exclude(external_id='')
        .only('pk', 'external_id')
    )
    for product in qs.iterator(chunk_size=500):
        if product.pk in updated_pks:
            continue
        if _exchange_id_matches(product.external_id, ids_in_exchange, id_suffixes):
            continue
        to_zero.append(product.pk)

    if not to_zero:
        return 0

    updated = _chunked_pk_update(
        to_zero,
        quantity=0,
        is_active=True,
        availability='out_of_stock',
    )
    logger.info(
        f"✓ {source}: обнулён остаток у {updated} товаров {catalog_type} "
        f"(нет в текущем exchange; candidates={len(to_zero)})"
    )
    return updated


def _clear_1c_products_inline(*, catalog_type: str = 'all') -> dict:
    """
    Локальная (in-process) очистка 1С-товаров без вызова call_command.
    Это избегает побочных эффектов management-команд (закрытие коннекшенов и т.п.).
    """
    from .models import Product, ProductImage

    filters = {'external_id__isnull': False, 'external_id__gt': ''}
    if catalog_type != 'all':
        filters['catalog_type'] = catalog_type

    products_qs = Product.objects.filter(**filters)
    total = products_qs.count()
    if total == 0:
        return {'deleted_products': 0, 'deleted_images': 0}

    batch_size = 200
    deleted_products_total = 0
    deleted_images_total = 0

    while True:
        batch_ids = list(products_qs.order_by('id').values_list('id', flat=True)[:batch_size])
        if not batch_ids:
            break
        # Одна короткая транзакция на батч
        try:
            with transaction.atomic():
                images_qs = ProductImage.objects.filter(product_id__in=batch_ids)
                deleted_images_total += images_qs.count()
                images_qs.delete()

                deleted_products_total += Product.objects.filter(id__in=batch_ids).count()
                Product.objects.filter(id__in=batch_ids).delete()
        except Exception as e:
            logger.error(f"Ошибка при удалении батча товаров из 1С: {e}", exc_info=True)
            # Продолжаем, чтобы не оставлять базу в полусостоянии из-за одного батча
            continue

    return {'deleted_products': deleted_products_total, 'deleted_images': deleted_images_total}


def get_client_ip(request):
    """Получить IP адрес клиента."""
    x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
    if x_forwarded_for:
        ip = x_forwarded_for.split(',')[0]
    else:
        ip = request.META.get('REMOTE_ADDR')
    return ip


def invalidate_category_cache(category, force=False):
    """
    Инвалидирует кеш подсчета товаров для категории и всех её родителей.
    
    Args:
        category: Категория для инвалидации кеша
        force: Если True, очищает кеш принудительно. 
               Если False, очищает только при создании/удалении товаров (не при обновлении)
    """
    if not category:
        return
    
    # ВАЖНО: Очищаем кеш только при создании/удалении товаров (force=True)
    # При обновлении товаров из offers.xml кеш НЕ очищаем для стабильности
    if not force:
        return
    
    from django.core.cache import cache
    # Инвалидируем кеш для текущей категории и всех родительских
    current = category
    while current:
        cache_key = f'category_product_count_{current.id}'
        cache.delete(cache_key)
        current = current.parent


def check_basic_auth(request):
    """Проверка базовой HTTP авторизации (логин/пароль из админки Django)."""
    if 'HTTP_AUTHORIZATION' in request.META:
        auth = request.META['HTTP_AUTHORIZATION'].split()
        if len(auth) == 2 and auth[0].lower() == 'basic':
            import base64
            try:
                username, password = base64.b64decode(auth[1]).decode('utf-8').split(':', 1)
                from django.contrib.auth import authenticate
                user = authenticate(request, username=username, password=password)
                if user and user.is_active and user.is_staff:
                    return True
            except Exception as e:
                logger.error(f"Ошибка проверки авторизации: {e}")
    return False


@csrf_exempt
@require_http_methods(["GET", "POST"])
def commerceml_exchange(request):
    """
    Обработчик стандартного протокола CommerceML 2 обмена с 1С.
    
    Параметры запроса:
    - type: catalog (тип обмена)
    - mode: checkauth, init, file, import (режим обмена)
    - filename: имя файла (для режимов file и import)
    """
    # Явное логирование ВСЕХ запросов
    exchange_type = request.GET.get('type', '')
    mode = request.GET.get('mode', '')
    filename = request.GET.get('filename', '')
    client_ip = get_client_ip(request)
    
    # КРИТИЧЕСКОЕ ЛОГИРОВАНИЕ - записываем в файл напрямую для гарантии
    import os
    from django.conf import settings
    
    # Определяем путь к файлу логов
    log_file_path = os.path.join(settings.BASE_DIR, 'logs', 'commerceml_requests.log')
    logs_dir = os.path.dirname(log_file_path)
    
    # Логируем информацию о путях в logger (это точно сработает)
    logger.info(f"CommerceML LOG: BASE_DIR={settings.BASE_DIR}")
    logger.info(f"CommerceML LOG: logs_dir={logs_dir}")
    logger.info(f"CommerceML LOG: log_file_path={log_file_path}")
    logger.info(f"CommerceML LOG: logs_dir exists={os.path.exists(logs_dir)}")
    logger.info(f"CommerceML LOG: logs_dir is writable={os.access(logs_dir, os.W_OK) if os.path.exists(logs_dir) else 'N/A'}")
    
    # Создаем директорию logs/ если её нет
    try:
        os.makedirs(logs_dir, exist_ok=True)
        logger.info(f"CommerceML LOG: Директория logs/ создана или уже существует")
    except Exception as e:
        error_msg = f"Ошибка создания директории logs/: {e}, BASE_DIR={settings.BASE_DIR}, logs_dir={logs_dir}"
        logger.error(error_msg)
        print(f"ERROR: {error_msg}")
    
    # Логируем в файл
    try:
        # Проверяем, можем ли мы записать в файл
        if os.path.exists(logs_dir):
            test_file = os.path.join(logs_dir, 'test_write.tmp')
            try:
                with open(test_file, 'w') as f:
                    f.write('test')
                os.remove(test_file)
                logger.info(f"CommerceML LOG: Проверка записи в logs/ прошла успешно")
            except Exception as test_e:
                logger.error(f"CommerceML LOG: НЕ МОЖЕМ записать в logs/: {test_e}")
        
        # Пытаемся записать в файл логов
        with open(log_file_path, 'a', encoding='utf-8') as f:
            f.write(f"\n{'='*80}\n")
            f.write(f"{timezone.now().strftime('%Y-%m-%d %H:%M:%S')} - CommerceML запрос получен!\n")
            f.write(f"  URL: {request.path}\n")
            f.write(f"  Full URL: {request.build_absolute_uri()}\n")
            f.write(f"  Method: {request.method}\n")
            f.write(f"  GET params: {dict(request.GET)}\n")
            f.write(f"  Type: {exchange_type}\n")
            f.write(f"  Mode: {mode}\n")
            f.write(f"  Filename: {filename}\n")
            f.write(f"  IP: {client_ip}\n")
            f.write(f"  User-Agent: {request.META.get('HTTP_USER_AGENT', 'None')}\n")
            f.write(f"  Authorization header: {bool(request.META.get('HTTP_AUTHORIZATION'))}\n")
            f.write(f"  Log file path: {log_file_path}\n")
            f.write(f"  BASE_DIR: {settings.BASE_DIR}\n")
            f.write(f"{'='*80}\n")
            f.flush()  # Принудительно записываем в файл
            os.fsync(f.fileno())  # Синхронизируем с диском
        logger.info(f"CommerceML LOG: Файл успешно записан: {log_file_path}")
        logger.info(f"CommerceML LOG: Файл существует: {os.path.exists(log_file_path)}")
        logger.info(f"CommerceML LOG: Размер файла: {os.path.getsize(log_file_path) if os.path.exists(log_file_path) else 'N/A'}")
    except Exception as e:
        # Логируем ошибку и в logger, и в print для гарантии
        error_msg = f"Ошибка записи в файл логов: {e}, путь: {log_file_path}, BASE_DIR: {settings.BASE_DIR}, logs_dir: {logs_dir}"
        logger.error(error_msg, exc_info=True)
        print(f"ERROR: {error_msg}")
    
    # Логируем ВСЕ запросы, даже если они не к CommerceML
    # Используем print для гарантированного вывода (временное решение)
    print("=" * 80)
    print(f"CommerceML запрос получен!")
    print(f"  URL: {request.path}")
    print(f"  Method: {request.method}")
    print(f"  GET params: {dict(request.GET)}")
    print(f"  Type: {exchange_type}")
    print(f"  Mode: {mode}")
    print(f"  Filename: {filename}")
    print(f"  IP: {client_ip}")
    print("=" * 80)
    
    # Также логируем через logger
    logger.info("=" * 80)
    logger.info(f"CommerceML запрос получен!")
    logger.info(f"  URL: {request.path}")
    logger.info(f"  Method: {request.method}")
    logger.info(f"  GET params: {dict(request.GET)}")
    logger.info(f"  Type: {exchange_type}")
    logger.info(f"  Mode: {mode}")
    logger.info(f"  Filename: {filename}")
    logger.info(f"  IP: {client_ip}")
    
    # Логируем ВСЕ заголовки, связанные с авторизацией и cookie
    logger.info(f"  Headers:")
    logger.info(f"    Authorization: {request.META.get('HTTP_AUTHORIZATION', 'None')}")
    logger.info(f"    Cookie header: {request.META.get('HTTP_COOKIE', 'None')}")
    logger.info(f"    All cookies: {dict(request.COOKIES)}")
    
    # Проверяем все заголовки, которые могут содержать cookie
    cookie_headers = {k: v for k, v in request.META.items() if 'COOKIE' in k.upper() or 'SESSION' in k.upper()}
    if cookie_headers:
        logger.info(f"    Cookie-related headers: {cookie_headers}")
    
    logger.info("=" * 80)
    
    # Проверяем тип обмена
    if exchange_type != 'catalog':
        logger.warning(f"Неподдерживаемый тип обмена: {exchange_type}")
        return HttpResponse('failure\nНеподдерживаемый тип обмена', status=400)
    
    # Обрабатываем режимы
    if mode == 'checkauth':
        logger.info("Обработка режима: checkauth")
        return handle_checkauth(request)
    elif mode == 'init':
        logger.info("Обработка режима: init")
        return handle_init(request)
    elif mode == 'file':
        logger.info(f"Обработка режима: file, filename={filename}")
        return handle_file(request, filename)
    elif mode == 'import':
        logger.info(f"Обработка режима: import, filename={filename}")
        return handle_import(request, filename)
    else:
        logger.warning(f"Неизвестный режим обмена: {mode}")
        return HttpResponse('failure\nНеизвестный режим обмена', status=400)


def handle_checkauth(request):
    """
    Режим A: Начало сеанса
    Проверка авторизации и установка Cookie.
    
    Возвращает три строки:
    - success
    - имя Cookie
    - значение Cookie
    """
    logger.info("handle_checkauth вызван")
    
    # Проверяем базовую HTTP авторизацию
    if not check_basic_auth(request):
        logger.warning("Ошибка авторизации в checkauth")
        return HttpResponse('failure\nОшибка авторизации', status=401)
    
    logger.info("Авторизация успешна, создаем сессию")

    # Новый сеанс 1С — сбрасываем накопленные offers id, иначе «хвосты» с прошлого обмена.
    _reset_offers_exchange_state()
    
    # Генерируем Cookie для сессии
    import secrets
    cookie_name = '1c_exchange_session'
    cookie_value = secrets.token_urlsafe(32)
    
    logger.info(f"Создана сессия: {cookie_value[:20]}...")
    
    # Сохраняем сессию (можно использовать кеш или БД)
    from django.core.cache import cache
    cache.set(f'1c_session_{cookie_value}', True, timeout=3600)  # 1 час
    
    logger.info("Сессия сохранена в кеш, отправляем ответ")
    
    # Формируем ответ согласно протоколу CommerceML 2
    # Должно быть три строки:
    # 1. success
    # 2. имя Cookie
    # 3. значение Cookie
    response_text = f'success\n{cookie_name}\n{cookie_value}'
    logger.info(f"Отправляем ответ checkauth: {response_text[:100]}...")
    
    response = HttpResponse(response_text, content_type='text/plain; charset=utf-8')
    response.set_cookie(cookie_name, cookie_value, max_age=3600, path='/')
    logger.info("Ответ checkauth отправлен")
    return response


def check_session_cookie(request):
    """Проверка Cookie сессии."""
    cookie_name = '1c_exchange_session'
    cookie_value = request.COOKIES.get(cookie_name)
    
    logger.info(f"Проверка cookie: есть={bool(cookie_value)}, значение={cookie_value[:20] if cookie_value else 'None'}...")
    
    if not cookie_value:
        logger.warning("Cookie не передана в запросе")
        return False
    
    from django.core.cache import cache
    session_exists = cache.get(f'1c_session_{cookie_value}') is not None
    logger.info(f"Сессия в кеше: {session_exists}")
    
    # ВРЕМЕННО ДЛЯ ОТЛАДКИ: разрешаем доступ даже если сессия не найдена
    # Это поможет понять, доходят ли запросы до Django
    if not session_exists:
        logger.warning("⚠️ ВРЕМЕННО: Сессия не найдена в кеше, но разрешаем доступ для отладки")
        logger.warning("⚠️ Это временное решение для диагностики проблемы!")
        return True  # ВРЕМЕННО разрешаем доступ
    
    return session_exists


def handle_init(request):
    """
    Режим B: Запрос параметров от сайта
    
    Возвращает две строки:
    - zip=yes или zip=no
    - file_limit=<число>
    """
    logger.info("=" * 80)
    logger.info("handle_init вызван")
    logger.info(f"  Cookies: {dict(request.COOKIES)}")
    logger.info(f"  HTTP_COOKIE: {request.META.get('HTTP_COOKIE', 'None')}")
    
    # ВРЕМЕННО: пропускаем проверку cookie для отладки
    logger.warning("⚠️ ВРЕМЕННО: пропускаем проверку cookie в init")
    # if not check_session_cookie(request):
    #     logger.warning("Сессия недействительна в init")
    #     return HttpResponse('failure\nСессия недействительна', status=401)
    
    logger.info("Отправляем параметры обмена")
    # На всякий случай сбрасываем и на init (некоторые конфигурации 1С ходят без checkauth).
    _reset_offers_exchange_state()
    zip_support = 'yes' if SUPPORT_ZIP else 'no'
    response_text = f'zip={zip_support}\nfile_limit={FILE_LIMIT}'
    logger.info(f"Ответ init: {response_text}")
    logger.info("=" * 80)
    return HttpResponse(response_text, content_type='text/plain; charset=utf-8')


def handle_file(request, filename):
    """
    Режим C: Выгрузка на сайт файлов обмена
    
    Принимает файл через POST и сохраняет его.
    Возвращает 'success' при успешной записи.
    """
    logger.info("=" * 80)
    logger.info(f"handle_file вызван: filename={filename}, method={request.method}")
    logger.info(f"  Cookies: {dict(request.COOKIES)}")
    logger.info(f"  Content-Length: {request.META.get('CONTENT_LENGTH', 'unknown')}")
    
    # ВРЕМЕННО: пропускаем проверку cookie для отладки
    logger.warning("⚠️ ВРЕМЕННО: пропускаем проверку cookie в handle_file")
    # if not check_session_cookie(request):
    #     logger.warning("Сессия недействительна в handle_file")
    #     return HttpResponse('failure\nСессия недействительна', status=401)
    
    if request.method != 'POST':
        logger.warning(f"Неправильный метод в handle_file: {request.method}")
        return HttpResponse('failure\nТребуется POST запрос', status=405)
    
    if not filename:
        logger.warning("Не указано имя файла в handle_file")
        return HttpResponse('failure\nНе указано имя файла', status=400)
    
    try:
        # Получаем содержимое файла
        file_content = request.body
        logger.info(f"Получен файл {filename}, размер: {len(file_content)} байт")
        
        if len(file_content) > FILE_LIMIT:
            logger.error(f"Файл {filename} превышает лимит: {len(file_content)} > {FILE_LIMIT}")
            return HttpResponse('failure\nФайл превышает лимит размера', status=413)
        
        # Проверяем, что директория существует
        os.makedirs(EXCHANGE_DIR, exist_ok=True)
        logger.info(f"Директория обмена: {EXCHANGE_DIR}")
        
        # Сохраняем файл
        file_path = os.path.join(EXCHANGE_DIR, filename)
        logger.info(f"Сохраняем файл в: {file_path}")
        
        with open(file_path, 'wb') as f:
            f.write(file_content)
        
        # Проверяем, что файл действительно сохранен
        if os.path.exists(file_path):
            actual_size = os.path.getsize(file_path)
            logger.info(f"Файл успешно сохранен: {filename}, размер: {actual_size} байт")
            
            # Если это ZIP, распаковываем сразу
            if filename.lower().endswith('.zip'):
                logger.info("Обнаружен ZIP архив, распаковываем...")
                import zipfile
                try:
                    with zipfile.ZipFile(file_path, 'r') as zip_ref:
                        zip_ref.extractall(EXCHANGE_DIR)
                        extracted_files = zip_ref.namelist()
                        logger.info(f"Распаковано файлов: {len(extracted_files)}")
                        for ext_file in extracted_files[:5]:  # Логируем первые 5
                            logger.info(f"  - {ext_file}")
                        
                        # Обрабатываем распакованные XML файлы автоматически
                        for ext_file in extracted_files:
                            if ext_file.lower().endswith('.xml'):
                                ext_file_path = os.path.join(EXCHANGE_DIR, ext_file)
                                if os.path.exists(ext_file_path):
                                    logger.info(f"Автоматическая обработка распакованного файла: {ext_file}")
                                    try:
                                        result = process_commerceml_file(ext_file_path, ext_file, request)
                                        logger.info(f"Результат обработки {ext_file}: {result.get('status')}")
                                    except Exception as e:
                                        logger.error(f"Ошибка автоматической обработки {ext_file}: {e}", exc_info=True)
                except zipfile.BadZipFile:
                    logger.warning("Файл не является ZIP архивом, оставляем как есть")
                except Exception as e:
                    logger.error(f"Ошибка распаковки ZIP: {e}", exc_info=True)
                    # Не возвращаем ошибку, файл сохранен, можно попробовать обработать
            
            # Если это XML файл, обрабатываем автоматически
            elif filename.lower().endswith('.xml'):
                logger.info("=" * 80)
                logger.info(f"🚀 ОБНАРУЖЕН XML ФАЙЛ: {filename}")
                logger.info(f"🚀 ЗАПУСКАЕМ АВТОМАТИЧЕСКУЮ ОБРАБОТКУ (СИНХРОННО)...")
                logger.info(f"🚀 Путь к файлу: {file_path}")
                logger.info(f"🚀 Файл существует: {os.path.exists(file_path)}")
                logger.info("=" * 80)
                try:
                    # Раньше здесь запускалась фоновая обработка в отдельном потоке.
                    # На реальном хостинге потоки могут «обрубаться» веб‑сервером,
                    # из‑за чего файл обрабатывался не полностью (или вообще не обрабатывался),
                    # и товары подтягивались только после ручного запуска management‑команды.
                    #
                    # Теперь обрабатываем файл СИНХРОННО в рамках HTTP‑запроса от 1С.
                    # 1С спокойно ждёт ответ, а мы гарантированно завершаем обработку import/offers.
                    result = process_commerceml_file(file_path, filename, request)
                    logger.info("=" * 80)
                    logger.info(f"✅ СИНХРОННАЯ ОБРАБОТКА XML ФАЙЛА {filename} ЗАВЕРШЕНА")
                    logger.info(f"✅ Статус: {result.get('status')}")
                    logger.info(f"✅ Обработано товаров: {result.get('processed', 0)}")
                    logger.info(f"✅ Обновлено товаров: {result.get('updated', 0)}")
                    logger.info("=" * 80)
                except Exception as e:
                    logger.error("=" * 80)
                    logger.error(f"❌ ОШИБКА АВТОМАТИЧЕСКОЙ ОБРАБОТКИ XML ФАЙЛА {filename}: {e}")
                    logger.error("=" * 80, exc_info=True)
                    # Не возвращаем ошибку, файл сохранен, 1С сможет повторить запрос или дообработать через import
        else:
            logger.error(f"Файл не найден после сохранения: {file_path}")
            return HttpResponse('failure\nОшибка сохранения файла', status=500, content_type='text/plain; charset=utf-8')
        
        logger.info("=" * 80)
        return HttpResponse('success', content_type='text/plain; charset=utf-8')
        
    except Exception as e:
        logger.error(f"Ошибка сохранения файла {filename}: {e}", exc_info=True)
        return HttpResponse(f'failure\nОшибка сохранения файла: {str(e)}', status=500)


def handle_import(request, filename):
    """
    Режим D: Пошаговая загрузка данных
    
    Обрабатывает файл CommerceML 2 и импортирует товары.
    
    Возвращает:
    - progress - если обработка еще не завершена
    - success - при успешном завершении
    - failure - при ошибке
    """
    logger.info("=" * 80)
    logger.info(f"handle_import вызван: filename={filename}")
    logger.info(f"  Cookies: {dict(request.COOKIES)}")
    
    # ВРЕМЕННО: пропускаем проверку cookie для отладки
    logger.warning("⚠️ ВРЕМЕННО: пропускаем проверку cookie в handle_import")
    # if not check_session_cookie(request):
    #     logger.warning("Сессия недействительна в handle_import")
    #     return HttpResponse('failure\nСессия недействительна', status=401)
    
    if not filename:
        logger.warning("Не указано имя файла в handle_import")
        return HttpResponse('failure\nНе указано имя файла', status=400)
    
    file_path = os.path.join(EXCHANGE_DIR, filename)
    logger.info(f"Ищем файл: {file_path}")
    logger.info(f"Директория существует: {os.path.exists(EXCHANGE_DIR)}")
    logger.info(f"Файл существует: {os.path.exists(file_path)}")
    
    if not os.path.exists(file_path):
        # Проверим, какие файлы есть в директории
        if os.path.exists(EXCHANGE_DIR):
            existing_files = os.listdir(EXCHANGE_DIR)
            logger.error(f"Файл не найден: {file_path}")
            logger.error(f"Существующие файлы в директории: {existing_files}")
        else:
            logger.error(f"Директория обмена не существует: {EXCHANGE_DIR}")
        return HttpResponse('failure\nФайл не найден', status=404)
    
    logger.info("=" * 80)
    logger.info(f"🚀 РЕЖИМ IMPORT: Начало обработки файла: {filename}")
    logger.info(f"🚀 Размер файла: {os.path.getsize(file_path)} байт")
    logger.info("=" * 80)
    
    try:
        # Парсим и обрабатываем файл CommerceML 2
        result = process_commerceml_file(file_path, filename, request)
        
        logger.info("=" * 80)
        logger.info(f"✅ РЕЖИМ IMPORT: Результат обработки файла {filename}")
        logger.info(f"✅ Статус: {result.get('status')}")
        logger.info(f"✅ Обработано товаров: {result.get('processed', 0)}")
        logger.info(f"✅ Обновлено товаров: {result.get('updated', 0)}")
        logger.info("=" * 80)
        
        if result['status'] == 'success':
            return HttpResponse('success')
        elif result['status'] == 'progress':
            progress_info = result.get('progress', '')
            return HttpResponse(f'progress\n{progress_info}')
        else:
            error_msg = result.get('error', 'Неизвестная ошибка')
            logger.error(f"Ошибка обработки файла {filename}: {error_msg}")
            return HttpResponse(f'failure\n{error_msg}', status=500)
            
    except Exception as e:
        logger.error(f"Исключение при обработке файла {filename}: {e}", exc_info=True)
        return HttpResponse(f'failure\nОшибка обработки: {str(e)}', status=500)


def process_commerceml_file(file_path, filename, request=None):
    """
    Обработка файла CommerceML 2.
    
    Парсит XML в формате CommerceML 2 и импортирует товары в базу данных.
    Поддерживает ZIP архивы (распаковывает автоматически).
    """
    start_time = timezone.now()
    
    logger.info("=" * 80)
    logger.info(f"НАЧАЛО ОБРАБОТКИ ФАЙЛА COMMERCEML: {filename}")
    logger.info(f"Путь к файлу: {file_path}")
    logger.info(f"Файл существует: {os.path.exists(file_path)}")
    
    try:
        # Перед обработкой обмена синхронизируем подкатегории из keywords категорий.
        # Это нужно, чтобы изменения ключевых слов в админке начинали работать автоматически "после обмена".
        try:
            from catalog.services import sync_all_subcategories_from_keywords
            # Во время обмена не деактивируем подкатегории агрессивно:
            # это может скрыть существующие рабочие ветки при неполных keywords.
            sync_all_subcategories_from_keywords(root_only=True, deactivate_removed=False)
        except Exception:
            pass

        # Проверяем размер файла
        file_size = os.path.getsize(file_path)
        logger.info(f"Размер файла: {file_size} байт")
        logger.info(f"Имя файла (lowercase): {filename.lower()}")
        logger.info(f"Содержит 'import': {'import' in filename.lower()}")
        logger.info(f"Содержит 'offers': {'offers' in filename.lower()}")
        logger.info("=" * 80)

        # ВАЖНО:
        # Не удаляем товары и изображения перед обработкой (иначе фото теряются,
        # т.к. `ProductImage` связан с `Product` через FK и удаляется каскадно).
        # Логика "пропавших из обмена товаров" реализована ниже через `products_to_hide.update(is_active=False, ...)`.
        
        # Проверяем, не ZIP ли это
        xml_file_path = file_path
        if filename.lower().endswith('.zip'):
            logger.info("Обнаружен ZIP архив, распаковываем...")
            import zipfile
            try:
                with zipfile.ZipFile(file_path, 'r') as zip_ref:
                    # Распаковываем в ту же директорию
                    zip_ref.extractall(EXCHANGE_DIR)
                    # Ищем XML файлы в архиве
                    xml_files = [f for f in zip_ref.namelist() if f.lower().endswith('.xml')]
                    if xml_files:
                        xml_file_path = os.path.join(EXCHANGE_DIR, xml_files[0])
                        logger.info(f"Распакован XML файл: {xml_files[0]}")
                    else:
                        logger.error("В ZIP архиве не найдено XML файлов")
                        return {'status': 'failure', 'error': 'В ZIP архиве не найдено XML файлов'}
            except zipfile.BadZipFile:
                logger.warning("Файл не является ZIP архивом, обрабатываем как XML")
            except Exception as e:
                logger.error(f"Ошибка распаковки ZIP: {e}", exc_info=True)
                return {'status': 'failure', 'error': f'Ошибка распаковки ZIP: {str(e)}'}
        
        # Парсим XML
        tree = ET.parse(xml_file_path)
        root = tree.getroot()
        
        logger.info(f"Корневой элемент XML: {root.tag}")
        
        # Автоматически определяем namespace из корневого элемента
        root_tag = root.tag
        if root_tag.startswith('{'):
            # Извлекаем namespace из тега
            namespace = root_tag[1:root_tag.index('}')]
            root_tag_name = root_tag[root_tag.index('}')+1:]
        else:
            namespace = None
            root_tag_name = root_tag
        
        # Определяем namespace CommerceML (поддерживаем разные варианты)
        namespaces = {}
        if namespace:
            # Используем найденный namespace
            namespaces['cml'] = namespace
            namespaces[''] = namespace
        else:
            # Стандартные namespace CommerceML
            namespaces['cml'] = 'http://v8.1c.ru/8.3/commerceml'
            namespaces[''] = 'http://v8.1c.ru/8.3/commerceml'
        
        # Также добавляем альтернативный namespace (urn:1C.ru:commerceml_2)
        namespaces['cml2'] = 'urn:1C.ru:commerceml_2'
        
        logger.info(f"Определен namespace: {namespace or 'стандартный'}")
        
        # Определяем тип каталога (retail или wholesale)
        # Сначала проверяем по имени файла
        catalog_type = 'retail'  # По умолчанию розница
        filename_lower = (filename or '').lower()
        
        # Проверяем различные варианты имен файлов (включая файлы с цифрами)
        # Файлы могут называться: Import0_1.xml, Import1.xml, offers0_1.xml, offers1.xml и т.д.
        if any(keyword in filename_lower for keyword in ['wholesale', 'опт', 'opt', 'wholesale_', '_wholesale', 'партнер', 'partner']):
            catalog_type = 'wholesale'
            logger.info(f"Определен тип каталога: ОПТОВЫЙ (wholesale) по имени файла: {filename}")
        else:
            logger.info(f"Предварительно определен тип каталога: РОЗНИЦА (retail) по имени файла: {filename}")
        
        # Дополнительная проверка: если файл содержит "0_1" или цифры, это может быть оптовый каталог
        # Но по умолчанию оставляем retail, если нет явных указаний
        
        # Ищем каталог товаров или предложения
        # В CommerceML может быть два типа файлов:
        # 1. import.xml, Import0_1.xml, Import1.xml и т.д. - каталог товаров (названия, описания)
        # 2. offers.xml, offers0_1.xml, offers1.xml и т.д. - предложения (цены, остатки)
        
        # Сначала проверяем, не файл ли это предложений
        # Ищем ПакетПредложений или Предложения в корне
        package = None
        if namespace:
            package = root.find(f'.//{{{namespace}}}ПакетПредложений')
        if package is None:
            package = root.find('.//ПакетПредложений')
        if package is None:
            # Пробуем найти Предложения напрямую
            if namespace:
                package = root.find(f'.//{{{namespace}}}Предложения')
            if package is None:
                package = root.find('.//Предложения')
        # Пробуем найти с альтернативными namespace (без префикса catalog)
        if package is None:
            for ns_key in ['cml', 'cml2', '']:
                if ns_key in namespaces:
                    try:
                        ns_value = namespaces[ns_key]
                        if ns_value:
                            package = root.find(f'.//{{{ns_value}}}ПакетПредложений')
                            if package is None:
                                package = root.find(f'.//{{{ns_value}}}Предложения')
                            if package is not None:
                                break
                    except (KeyError, ValueError):
                        pass
        
        logger.info(f"Проверка типа файла: package={package is not None}, filename={filename}")
        logger.info(f"Корневой элемент: {root.tag}, namespace: {namespace or 'нет'}")
        logger.info(f"Дочерние элементы корня: {[child.tag for child in root[:10]]}")
        
        if package is not None:
            # Для файла предложений дополнительно проверяем типы цен (retail/wholesale),
            # но сами предложения обрабатываем для ДВУХ каталогов: retail и wholesale.
            if catalog_type == 'retail':
                # Ищем типы цен в ПакетПредложений
                price_types_elem = None
                if namespace:
                    price_types_elem = package.find(f'.//{{{namespace}}}ТипыЦен')
                if price_types_elem is None:
                    price_types_elem = package.find('.//ТипыЦен')
                # Пробуем найти с разными вариантами namespace
                if price_types_elem is None:
                    # Пробуем с альтернативными namespace
                    for ns_key in ['cml', 'cml2', '']:
                        if ns_key in namespaces:
                            try:
                                ns_value = namespaces[ns_key]
                                if ns_value:
                                    price_types_elem = package.find(f'.//{{{ns_value}}}ТипыЦен')
                                    if price_types_elem is not None:
                                        break
                            except (KeyError, ValueError):
                                pass
                
                if price_types_elem is not None:
                    # Собираем все элементы ТипЦены
                    price_type_elems = []
                    if namespace:
                        price_type_elems.extend(price_types_elem.findall(f'.//{{{namespace}}}ТипЦены'))
                    price_type_elems.extend(price_types_elem.findall('.//ТипЦены'))
                    # Пробуем с альтернативными namespace
                    for ns_key in ['cml', 'cml2', '']:
                        if ns_key in namespaces:
                            try:
                                ns_value = namespaces[ns_key]
                                if ns_value:
                                    price_type_elems.extend(price_types_elem.findall(f'.//{{{ns_value}}}ТипЦены'))
                            except (KeyError, ValueError, SyntaxError):
                                pass
                    
                    for price_type_elem in price_type_elems:
                        name_elem = None
                        if namespace:
                            name_elem = price_type_elem.find(f'.//{{{namespace}}}Наименование')
                        if name_elem is None:
                            name_elem = price_type_elem.find('.//Наименование')
                        # Пробуем с альтернативными namespace
                        if name_elem is None:
                            for ns_key in ['cml', 'cml2', '']:
                                if ns_key in namespaces:
                                    try:
                                        ns_value = namespaces[ns_key]
                                        if ns_value:
                                            name_elem = price_type_elem.find(f'.//{{{ns_value}}}Наименование')
                                            if name_elem is not None:
                                                break
                                    except (KeyError, ValueError, SyntaxError):
                                        pass
                        if name_elem is not None and name_elem.text:
                            price_type_name = name_elem.text.lower()
                            if any(keyword in price_type_name for keyword in ['опт', 'opt', 'wholesale', 'оптовая', 'оптовый', 'партнер', 'partner']):
                                catalog_type = 'wholesale'
                                logger.info(f"Определен тип каталога: ОПТОВЫЙ (wholesale) по типу цены: {name_elem.text}")
                                break
            
            # ВАЖНО: Файл offers.xml содержит оба типа цен (розничную и оптовую)
            # Обрабатываем его для обоих каталогов, чтобы установить цены и остатки отдельно.
            logger.info("Обнаружен файл предложений (offers.xml) - однопроходная обработка для retail+wholesale")
            return process_offers_file_single_pass(root, namespaces, filename, request)
        
        # Ищем каталог товаров
        catalog = None
        if namespace:
            catalog = root.find(f'.//{{{namespace}}}Каталог') or root.find(f'.//{{{namespace}}}catalog')
        if catalog is None:
            catalog = (
                root.find('.//catalog', namespaces) or 
                root.find('.//Каталог', namespaces) or
                root.find('.//catalog') or 
                root.find('.//Каталог')
            )
        
        if catalog is None:
            logger.error(f"Каталог не найден в файле. Корневой элемент: {root.tag}, namespace: {namespace or 'нет'}")
            # Выведем все дочерние элементы для отладки
            logger.error(f"Дочерние элементы корня: {[child.tag for child in root[:5]]}")
            return {'status': 'failure', 'error': 'Каталог не найден в файле'}
        
        logger.info(f"Каталог найден: {catalog.tag}")
        
        # Дополнительная проверка: если тип еще не определен как опт, проверяем название каталога
        if catalog_type == 'retail':
            catalog_name_elem = None
            if namespace:
                catalog_name_elem = catalog.find(f'.//{{{namespace}}}Наименование')
            if catalog_name_elem is None:
                catalog_name_elem = catalog.find('.//Наименование')
            if catalog_name_elem is None and 'catalog' in namespaces:
                try:
                    catalog_name_elem = catalog.find('.//catalog:Наименование', namespaces)
                except (KeyError, ValueError):
                    pass
            
            if catalog_name_elem is not None and catalog_name_elem.text:
                catalog_name = catalog_name_elem.text.lower()
                if any(keyword in catalog_name for keyword in ['опт', 'opt', 'wholesale', 'оптовый', 'оптовая', 'партнер', 'partner']):
                    catalog_type = 'wholesale'
                    logger.info(f"Определен тип каталога: ОПТОВЫЙ (wholesale) по названию каталога: {catalog_name_elem.text}")
                else:
                    logger.info(f"Тип каталога подтвержден как РОЗНИЦА (retail) по названию каталога: {catalog_name_elem.text}")
        
        # Извлекаем товары
        products_data = []
        
        # Ищем товары в разных возможных местах
        products_elements = []
        if namespace:
            products_elements = (
                catalog.findall(f'.//{{{namespace}}}Товары/{{{namespace}}}Товар') or
                catalog.findall(f'.//{{{namespace}}}Товар')
            )
        if not products_elements:
            products_elements = (
                catalog.findall('.//catalog:Товары/catalog:Товар', namespaces) or
                catalog.findall('.//Товары/Товар') or
                catalog.findall('.//catalog:Товар', namespaces) or
                catalog.findall('.//Товар')
            )
        
        logger.info(f"Найдено элементов товаров: {len(products_elements)}")
        
        # Если товары не найдены, выводим структуру XML для отладки
        if not products_elements:
            logger.error("Товары не найдены в XML! Выводим структуру для отладки:")
            logger.error(f"Корневой элемент: {root.tag}")
            logger.error(f"Атрибуты корня: {root.attrib}")
            for child in root:
                logger.error(f"  Дочерний элемент: {child.tag}, атрибуты: {child.attrib}")
                for grandchild in child:
                    logger.error(f"    Внук: {grandchild.tag}, атрибуты: {grandchild.attrib}")
        
        # Оптимизация: создаем кэш групп один раз перед обработкой товаров
        # Это значительно ускоряет обработку больших XML файлов
        groups_cache = {}
        logger.info("Создание кэша групп для оптимизации поиска категорий...")
        try:
            # Ищем Классификатор/Группы
            classifier = None
            if namespace:
                classifier = root.find(f'.//{{{namespace}}}Классификатор')
            if classifier is None:
                classifier = root.find('.//Классификатор')
            if classifier is None and 'catalog' in namespaces:
                try:
                    classifier = root.find('.//catalog:Классификатор', namespaces)
                except (KeyError, ValueError):
                    pass
            
            if classifier is not None:
                # Ищем все группы
                groups = []
                if namespace:
                    groups = classifier.findall(f'.//{{{namespace}}}Группа')
                if not groups:
                    groups = classifier.findall('.//Группа')
                if not groups and 'catalog' in namespaces:
                    try:
                        groups = classifier.findall('.//catalog:Группа', namespaces)
                    except (KeyError, ValueError):
                        pass
                
                # Кэшируем группы по Ид
                for group in groups:
                    group_id = None
                    group_name = None
                    
                    # Ищем Ид группы
                    id_elem = None
                    if namespace:
                        id_elem = group.find(f'{{{namespace}}}Ид')
                    if id_elem is None:
                        id_elem = group.find('Ид')
                    if id_elem is None and 'catalog' in namespaces:
                        try:
                            id_elem = group.find('catalog:Ид', namespaces)
                        except (KeyError, ValueError):
                            pass
                    if id_elem is not None and id_elem.text:
                        group_id = id_elem.text.strip()
                    
                    # Ищем Наименование группы
                    name_elem = None
                    if namespace:
                        name_elem = group.find(f'{{{namespace}}}Наименование')
                    if name_elem is None:
                        name_elem = group.find('Наименование')
                    if name_elem is None and 'catalog' in namespaces:
                        try:
                            name_elem = group.find('catalog:Наименование', namespaces)
                        except (KeyError, ValueError):
                            pass
                    if name_elem is not None and name_elem.text:
                        group_name = name_elem.text.strip()
                    
                    if group_id and group_name:
                        groups_cache[group_id] = group_name
                
                logger.info(f"Кэш групп создан: {len(groups_cache)} групп")
            else:
                logger.warning("Классификатор не найден, кэш групп не создан")
        except Exception as e:
            logger.warning(f"Ошибка при создании кэша групп: {e}, продолжаем без кэша")
        
        # ВАЖНО: Группируем товары по ПОЛНОМУ external_id (не по base_id!)
        # Это гарантирует, что каждый товар с уникальным external_id обрабатывается отдельно.
        # Если в XML приходит несколько записей с одинаковым external_id - используем последнюю (обновлённые данные из 1С).
        products_by_external_id = {}  # Словарь: external_id -> последние данные товара
        
        for idx, product_elem in enumerate(products_elements):
            product_data = parse_commerceml_product(product_elem, namespaces, root, groups_cache=groups_cache)
            if product_data:
                # ВАЖНО: ключ группировки = ПОЛНЫЙ Ид (uuid#характеристика), если он есть.
                external_id = _get_full_external_id_from_product_data(product_data)
                if external_id:
                    # ВАЖНО: Используем ПОЛНЫЙ external_id как ключ (не обрезаем до base_id!)
                    # Это гарантирует, что товары с разными характеристиками обрабатываются отдельно.
                    if external_id in products_by_external_id:
                        # Если товар с таким external_id уже встречался, заменяем на последний вариант
                        old_name = products_by_external_id[external_id].get('name', '')[:50]
                        new_name = product_data.get('name', '')[:50]
                        logger.info(f"Товар #{idx+1}: найден дубликат external_id {external_id}")
                        logger.info(f"  Старое название: {old_name}")
                        logger.info(f"  Новое название: {new_name}")
                        logger.info(f"  → Используем данные из последнего варианта (измененные из 1С)")
                    products_by_external_id[external_id] = product_data
                else:
                    # Если по какой-то причине Ид отсутствует, добавляем товар как есть
                    products_data.append(product_data)
                    logger.warning(f"Товар #{idx+1}: отсутствует Ид, добавлен как есть")
                
                if idx < 3:  # Логируем первые 3 товара для отладки
                    logger.info(f"Товар #{idx+1}: sku={product_data.get('sku')}, name={product_data.get('name')[:50] if product_data.get('name') else 'N/A'}")
            else:
                logger.warning(f"Товар #{idx+1}: не удалось распарсить (нет обязательных полей)")
                # Выводим структуру элемента для отладки
                if idx < 3:
                    logger.warning(f"  Структура элемента: tag={product_elem.tag}, атрибуты={product_elem.attrib}")
                    for child in product_elem:
                        logger.warning(f"    Дочерний: {child.tag} = {child.text[:50] if child.text else 'None'}")
        
        # Добавляем все уникальные товары (последние варианты для каждого external_id)
        products_data.extend(products_by_external_id.values())
        
        logger.info(
            f"Всего распарсено товаров: {len(products_data)} "
            f"(уникальных по external_id: {len(products_by_external_id)})"
        )
        
        if not products_data:
            logger.warning("Товары не найдены в файле после парсинга")
            # Сохраняем информацию о файле для отладки
            logger.warning(f"Размер файла: {file_size} байт")
            logger.warning(f"Корневой элемент XML: {root.tag}")
            # Если это файл каталога (import.xml), но товары не найдены - это ошибка
            # Создаем SyncLog с предупреждением
            request_ip = get_client_ip(request) if request else None
            SyncLog.objects.create(
                operation_type='file_upload',
                status='partial',
                message=f'Файл {filename} обработан, но товары не найдены в XML',
                processed_count=0,
                created_count=0,
                updated_count=0,
                errors_count=1,
                errors=[{'error': 'Товары не найдены в XML файле. Проверьте структуру файла.'}],
                request_ip=request_ip,
                request_format='CommerceML 2',
                filename=filename,
                processing_time=0
            )
            return {'status': 'partial', 'message': 'Товары не найдены в файле', 'processed': 0, 'created': 0, 'updated': 0}
        
        total_processed = 0
        total_created = 0
        total_updated = 0
        all_errors = []
        results = {}

        # import.xml: быстро создаём отсутствующие карточки только для ОПТА (нет в наличии).
        # Розница — только из offers.xml (товары с остатком > 0).
        logger.info(
            f"Обработка import.xml: {len(products_data)} товаров "
            f"(быстрый режим: создание отсутствующих карточек опта «нет в наличии»)"
        )
        for current_catalog_type in ['wholesale']:
            logger.info("=" * 80)
            logger.info(f"ОБРАБОТКА ДЛЯ КАТАЛОГА: {current_catalog_type.upper()}")
            logger.info("=" * 80)

            bulk_result = bulk_ensure_missing_import_products(
                products_data, catalog_type=current_catalog_type
            )

            created_count = bulk_result['created']
            updated_count = bulk_result['updated']
            skipped_existing = bulk_result['skipped_existing']
            processed_count = created_count + skipped_existing
            errors = bulk_result['errors']
            processed_external_ids = bulk_result['processed_external_ids']

            logger.info(
                f"Обработка для {current_catalog_type} завершена: "
                f"создано={created_count}, уже в базе={skipped_existing}, "
                f"ошибок={len(errors)}"
            )
            logger.info(
                f"Товаров в файле с external_id для {current_catalog_type}: "
                f"{len(processed_external_ids)}"
            )

            results[current_catalog_type] = {
                'processed': processed_count,
                'created': created_count,
                'updated': updated_count,
                'deleted': 0,
                'errors': errors.copy(),
                'processed_external_ids': processed_external_ids.copy(),
            }

            total_processed += processed_count
            total_created += created_count
            total_updated += updated_count
            all_errors.extend(errors)
        
        # ВАЖНО: Скрываем товары ТОЛЬКО ПОСЛЕ обработки каталога
        # Это предотвращает ситуацию, когда товары скрываются/показываются во время обработки
        # ВАЖНО: Скрываем товары ТОЛЬКО при обработке через веб-интерфейс (когда 1С загружает файлы напрямую)
        # При обработке через скрипт (request=None) НЕ скрываем товары - это может быть повторная обработка
        should_hide_products = False

        # Глобальный флаг: если выключен — никогда не скрываем товары, которых нет в exchange.
        # Это возвращает поведение "только обновлять/добавлять", без массовых скрытий.
        if not getattr(settings, 'ONE_C_HIDE_MISSING_PRODUCTS', False):
            should_hide_products = False
            logger.info("ONE_C_HIDE_MISSING_PRODUCTS=False — товары, отсутствующие в обмене, НЕ скрываем")
        
        if getattr(settings, 'ONE_C_HIDE_MISSING_PRODUCTS', False):
            # Проверяем, нужно ли скрывать товары для файлов обмена.
            # ВАЖНО: в проекте фактическое создание/обновление идёт из offers.xml,
            # поэтому скрытие должно срабатывать и на offers-файлах.
            filename_lower = filename.lower() if filename else ''
            is_exchange_data_file = ('import' in filename_lower) or ('offers' in filename_lower)
            
            if is_exchange_data_file and file_path and os.path.exists(file_path):
                # Скрытие выполняем на КАЖДОЙ успешной обработке exchange-файла.
                # Сравнение mtime с *.processed приводило к зависаниям "старых" карточек,
                # когда файл приходил с тем же временем или маркер обновлялся раньше/иначе.
                should_hide_products = True
                logger.info(
                    f"Файл {filename} распознан как exchange-data (import/offers) - "
                    f"включаем скрытие отсутствующих товаров по external_id"
                )
            else:
                # Для неизвестных файлов или если не можем определить путь - НЕ скрываем товары
                should_hide_products = False
                if not is_exchange_data_file:
                    logger.info(f"Файл {filename} не import/offers - НЕ скрываем товары")
                else:
                    logger.warning(f"⚠ Не удалось определить путь к файлу или файл не существует - НЕ скрываем товары")
        
        # Находим товары, которые были импортированы из 1С (имеют external_id),
        # но не пришли в текущем обмене
        # ВАЖНО: Скрываем только товары из того же типа каталога (retail или wholesale)
        # И ТОЛЬКО ЕСЛИ ФАЙЛ НОВЫЙ/ИЗМЕНЕННЫЙ
        # ВАЖНО: Скрываем товары ТОЛЬКО после обработки всех каталогов
        total_deleted = 0
        if should_hide_products:
            for current_catalog_type in ['retail', 'wholesale']:
                catalog_results = results.get(current_catalog_type, {})
                processed_external_ids = catalog_results.get('processed_external_ids', set())
                processed_count = catalog_results.get('processed', 0)
                errors_count = len(catalog_results.get('errors', []))
                
                # Остатки: источник истины — offers. Import содержит и нулевые позиции,
                # поэтому union(import∪offers) оставлял «призраков» с старым qty.
                # Если offers в этом же request уже обработан — обнуляем только по offers.
                import_ids_count = len(processed_external_ids)
                offers_ids = set()
                offers_pks = set()
                if request and hasattr(request, '_offers_processed_external_ids'):
                    offers_ids = set(
                        request._offers_processed_external_ids.get(current_catalog_type, set()) or ()
                    )
                    if offers_ids:
                        logger.info(
                            f"✓ import: для остатков {current_catalog_type} берём "
                            f"{len(offers_ids)} id из offers (import ids={import_ids_count} не защищают qty)"
                        )
                    else:
                        logger.info(
                            f"⚠ Нет external_id из offers для {current_catalog_type} "
                            f"(offers ещё не в этом request) — обнуление по import ids"
                        )
                else:
                    logger.info(
                        "⚠ Нет сохранённых offers id (request=None) — обнуление по import ids"
                    )
                if request and hasattr(request, '_offers_processed_pks'):
                    offers_pks = set(
                        request._offers_processed_pks.get(current_catalog_type, set()) or ()
                    )

                ids_for_stock = offers_ids if offers_ids else set(processed_external_ids)
                pks_for_stock = offers_pks if offers_pks else set()

                total_attempts = processed_count + errors_count
                error_rate = errors_count / total_attempts if total_attempts > 0 else 0

                if ids_for_stock and error_rate < 0.5:
                    deleted_count = _zero_stale_stock_not_in_exchange(
                        current_catalog_type,
                        ids_in_exchange=ids_for_stock,
                        updated_pks=pks_for_stock,
                        min_exchange_ids=getattr(settings, 'ONE_C_HIDE_MIN_EXCHANGE_IDS', 50),
                        min_ratio_of_stock=getattr(settings, 'ONE_C_HIDE_MIN_RATIO_OF_STOCK', 0.25),
                        source='import/offers',
                    )
                    if deleted_count:
                        total_deleted += deleted_count
                        results[current_catalog_type]['deleted'] = deleted_count

                    # Реактивация позиций из текущего набора (чанками).
                    reactivated = 0
                    if pks_for_stock:
                        reactivated = _chunked_pk_update(pks_for_stock, is_active=True)
                    else:
                        id_list = list(ids_for_stock)
                        for i in range(0, len(id_list), _SQLITE_IN_CHUNK):
                            chunk = id_list[i:i + _SQLITE_IN_CHUNK]
                            reactivated += Product.objects.filter(
                                catalog_type=current_catalog_type,
                                external_id__in=chunk,
                                is_active=False,
                            ).update(is_active=True)
                    if reactivated:
                        logger.info(
                            f"✓ Повторно активировано {reactivated} товаров в каталоге "
                            f"{current_catalog_type} (есть в exchange и qty>0)"
                        )
                    if deleted_count == 0:
                        logger.info(
                            f"Все товары с остатком присутствуют в текущем обмене для каталога "
                            f"{current_catalog_type} - обнулять нечего"
                        )
                elif error_rate >= 0.5:
                    logger.warning(
                        f"⚠ Слишком много ошибок для каталога {current_catalog_type} "
                        f"(ошибок: {errors_count}, обработано: {processed_count}, "
                        f"{error_rate*100:.1f}%) — НЕ обнуляем отсутствующие"
                    )
                else:
                    logger.warning(
                        f"⚠ Нет external_id для обнуления в каталоге {current_catalog_type} "
                        f"(processed_count={processed_count})"
                    )
        elif not should_hide_products:
            logger.info(f"Файл не изменился или обработка через скрипт - НЕ скрываем товары")
        
        # Создаем лог синхронизации
        processing_time = (timezone.now() - start_time).total_seconds()
        
        request_ip = get_client_ip(request) if request else None
        
        # ВАЖНО: Статус 'success' только если товары действительно обработаны
        # Если processed_count = 0, это ошибка, а не успех
        if total_processed == 0:
            status = 'failure'
            message = f'Файл {filename} обработан, но товары не были созданы или обновлены'
        elif all_errors:
            status = 'partial'
            message = f'Обработано товаров из файла {filename} для обоих каталогов (с ошибками)'
        else:
            status = 'success'
            message = f'Обработано товаров из файла {filename} для обоих каталогов'
        
        # ВАЖНО: Создаем маркер обработанного файла, чтобы скрипт не обрабатывал его повторно
        # Это нужно как для прямого обмена, так и для обработки через скрипт
        # Создаем маркер только если товары действительно обработаны
        # ВАЖНО: Создаем маркер для оригинального файла (file_path), а не для распакованного (xml_file_path)
        if total_processed > 0:
            # Определяем, для какого файла создавать маркер
            # Если это ZIP, создаем маркер для ZIP файла
            # Если это XML, создаем маркер для XML файла
            marker_file_path = file_path  # По умолчанию для оригинального файла
            
            if file_path and os.path.exists(file_path):
                # ВАЖНО: Маркер создается как {file_path}.processed
                # Если файл называется "offers0_1" (без .xml), маркер будет "offers0_1.processed"
                # Если файл называется "offers0_1.xml", маркер будет "offers0_1.xml.processed"
                processed_marker = f"{marker_file_path}.processed"
                
                # ВАЖНО: Если файл без расширения .xml, но есть вариант с .xml, создаем маркер и для него
                # Это нужно для совместимости со старыми маркерами
                marker_file_path_with_xml = None
                processed_marker_with_xml = None
                if not marker_file_path.endswith('.xml'):
                    marker_file_path_with_xml = f"{marker_file_path}.xml"
                    if os.path.exists(marker_file_path_with_xml):
                        # Если существует файл с .xml, создаем маркер и для него
                        processed_marker_with_xml = f"{marker_file_path_with_xml}.processed"
                
                try:
                    file_mtime = os.path.getmtime(marker_file_path)
                    file_mtime_iso = datetime.fromtimestamp(file_mtime).isoformat()
                    
                    # Создаем основной маркер
                    with open(processed_marker, 'w') as f:
                        f.write(f'processed\n')
                        f.write(f'file_mtime: {file_mtime_iso}\n')  # Время изменения файла
                        f.write(f'marker_time: {timezone.now().isoformat()}\n')  # Время создания маркера
                        f.write(f'processed_count: {total_processed}\n')
                        f.write(f'created: {total_created}\n')
                        f.write(f'updated: {total_updated}\n')
                        f.write(f'processed_by: {"web_interface" if request else "script"}\n')  # Кто обработал
                    logger.info(f"✓ Создан/обновлен маркер обработанного файла: {processed_marker}")
                    logger.info(f"  Файл: {marker_file_path}, размер маркера: {os.path.getsize(processed_marker)} байт")
                    logger.info(f"  Время файла: {file_mtime_iso}, обработано товаров: {total_processed}")
                    
                    
                    if processed_marker_with_xml:
                        with open(processed_marker_with_xml, 'w') as f:
                            f.write(f'processed\n')
                            f.write(f'file_mtime: {file_mtime_iso}\n')
                            f.write(f'marker_time: {timezone.now().isoformat()}\n')
                            f.write(f'processed_count: {total_processed}\n')
                            f.write(f'created: {total_created}\n')
                            f.write(f'updated: {total_updated}\n')
                            f.write(f'processed_by: {"web_interface" if request else "script"}\n')
                        logger.info(f"✓ Создан/обновлен маркер для варианта с .xml: {processed_marker_with_xml}")
                except Exception as marker_error:
                    logger.error(f"✗ Не удалось создать маркер обработанного файла: {marker_error}", exc_info=True)
            else:
                logger.warning(f"⚠ Не могу создать маркер: file_path={file_path}, существует={os.path.exists(file_path) if file_path else False}")
        else:
            logger.warning(f"⚠ Маркер не создан: total_processed={total_processed} (товары не обработаны)")
        
            # ВАЖНО: Проверяем существование таблицы SyncLog перед использованием
            from django.db import connection
            table_exists = False
            try:
                with connection.cursor() as cursor:
                    if 'sqlite' in connection.vendor:
                        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='catalog_synclog'")
                    else:
                        cursor.execute("SELECT table_name FROM information_schema.tables WHERE table_name='catalog_synclog'")
                    table_exists = cursor.fetchone() is not None
            except Exception:
                pass
            
            if table_exists:
                sync_log = SyncLog.objects.create(
                    operation_type='file_upload',
                    status=status,
                    message=message,
                    processed_count=total_processed,
                    created_count=total_created,
                    updated_count=total_updated,
                    errors_count=len(all_errors),
                    errors=all_errors,
                    request_ip=request_ip,
                    request_format='CommerceML 2',
                    filename=filename,
                    processing_time=processing_time
                )
        
        logger.info(f"Импорт завершен: обработано {total_processed}, создано {total_created}, обновлено {total_updated}, скрыто {total_deleted}, ошибок {len(all_errors)}")
        # ВАЖНО: results может не содержать ключи 'retail'/'wholesale' при частичных сценариях — не падаем на логировании
        retail_stats = results.get('retail') if isinstance(results, dict) else None
        wholesale_stats = results.get('wholesale') if isinstance(results, dict) else None
        if isinstance(retail_stats, dict):
            logger.info(
                f"  Розничный каталог: обработано={retail_stats.get('processed', 0)}, "
                f"создано={retail_stats.get('created', 0)}, обновлено={retail_stats.get('updated', 0)}"
            )
        else:
            logger.info("  Розничный каталог: нет данных статистики")
        if isinstance(wholesale_stats, dict):
            logger.info(
                f"  Оптовый каталог: обработано={wholesale_stats.get('processed', 0)}, "
                f"создано={wholesale_stats.get('created', 0)}, обновлено={wholesale_stats.get('updated', 0)}"
            )
        else:
            logger.info("  Оптовый каталог: нет данных статистики")
        
        # ВАЖНО: Логируем информацию о создании маркера для отладки
        logger.info(f"Проверка создания маркера: total_processed={total_processed}, file_path={file_path}, exists={os.path.exists(file_path) if file_path else False}")
        
        return {
            'status': 'success',
            'processed': total_processed,
            'created': total_created,
            'updated': total_updated,
            'deleted': total_deleted,
            'errors': len(all_errors),
            # Безопасно возвращаем статистику по каталогам (может отсутствовать в редких сценариях)
            'retail': results.get('retail', {}) if isinstance(results, dict) else {},
            'wholesale': results.get('wholesale', {}) if isinstance(results, dict) else {},
        }
        
    except ET.ParseError as e:
        return {'status': 'failure', 'error': f'Ошибка парсинга XML: {str(e)}'}
    except Exception as e:
        logger.error(f"Ошибка обработки файла CommerceML: {e}", exc_info=True)
        return {'status': 'failure', 'error': str(e)}


def parse_commerceml_product(product_elem, namespaces, root_elem=None, groups_cache=None):
    """
    Парсит элемент товара из CommerceML 2 XML.
    
    Возвращает словарь с данными товара в формате, совместимом с validate_product.
    
    Args:
        product_elem: Элемент товара из XML
        namespaces: Словарь с namespace
        root_elem: Корневой элемент XML (опционально, для поиска групп)
        groups_cache: Кэш групп {group_id: group_name} для оптимизации поиска
    """
    import re  # Импортируем re в начале функции
    
    product_data = {}
    
    # Получаем namespace из словаря (если есть)
    namespace = namespaces.get('', namespaces.get('cml', None))
    
    # Функция для поиска элемента с разными вариантами
    def find_elem(tag_name):
        """Ищет элемент с разными вариантами namespace."""
        # Вариант 1: С namespace напрямую (приоритет, если namespace есть)
        if namespace:
            elem = product_elem.find(f'{{{namespace}}}{tag_name}')
            if elem is not None:
                return elem
        
        # Вариант 2: Без namespace (если элементы без namespace)
        elem = product_elem.find(tag_name)
        if elem is not None:
            return elem
        
        # Вариант 3: С префиксом catalog: (только если префикс определен в namespaces)
        # Проверяем, что префикс 'catalog' действительно есть в словаре
        if 'catalog' in namespaces:
            try:
                elem = product_elem.find(f'catalog:{tag_name}', namespaces)
                if elem is not None:
                    return elem
            except (KeyError, ValueError):
                # Если префикс не найден, просто пропускаем
                pass
        
        return None
    
    # Идентификатор товара (Ид)
    id_elem = find_elem('Ид')
    if id_elem is not None and id_elem.text:
        full_id = id_elem.text.strip()
        # ВАЖНО: В CommerceML 2.0 товар с вариантами характеристик имеет составной Ид вида "uuid#characteristic_id"
        # Например: "14393176-aa13-4ac2-8095-1a5459b743c7#51374053-fd66-11ea-80ce-00155d01d802"
        # ВАЖНО: Используем ПОЛНЫЙ Ид (включая часть после #) как external_id.
        # Это гарантирует, что каждый товар с уникальным полным Ид создаст отдельную карточку.
        if '#' in full_id:
            base_id = full_id.split('#', 1)[0].strip()  # base_id только для диагностики/логирования
            # ВАЖНО: external_id = ПОЛНЫЙ Ид (включая часть после #)
            # Каждая комбинация uuid#характеристика = отдельный товар.
            product_data['base_id'] = base_id  # Только для диагностики
            product_data['original_external_id'] = full_id
            product_data['external_id'] = full_id  # ВАЖНО: Полный Ид!
            product_data['sku'] = full_id
            # Логируем для диагностики (только первые 3 товара)
            if not hasattr(parse_commerceml_product, '_log_count'):
                parse_commerceml_product._log_count = 0
            parse_commerceml_product._log_count += 1
            if parse_commerceml_product._log_count <= 3:
                logger.info(f"Найден составной Ид товара в XML: ПОЛНЫЙ Ид={full_id}, base_id={base_id} (только для диагностики)")
        else:
            product_data['sku'] = full_id
            product_data['external_id'] = full_id
            # Логируем для диагностики (только первые 3 товара)
            if not hasattr(parse_commerceml_product, '_log_count'):
                parse_commerceml_product._log_count = 0
            parse_commerceml_product._log_count += 1
            if parse_commerceml_product._log_count <= 3:
                logger.info(f"Найден Ид товара в XML: {product_data['external_id']}")
    else:
        # Пробуем найти Ид в атрибутах
        if 'Ид' in product_elem.attrib:
            full_id = product_elem.attrib['Ид'].strip()
            # ВАЖНО: В CommerceML 2.0 товар с вариантами характеристик имеет составной Ид вида "uuid#characteristic_id"
            # Здесь тоже: external_id = полный Ид, base_id — только вспомогательно.
            if '#' in full_id:
                base_id = full_id.split('#', 1)[0].strip()
                product_data['base_id'] = base_id
                product_data['original_external_id'] = full_id
                product_data['external_id'] = full_id
                product_data['sku'] = full_id
                # Логируем для диагностики
                if not hasattr(parse_commerceml_product, '_log_count'):
                    parse_commerceml_product._log_count = 0
                parse_commerceml_product._log_count += 1
                if parse_commerceml_product._log_count <= 3:
                    logger.info(f"Найден составной Ид товара в атрибутах XML: {full_id} -> используем base_id: {base_id}")
            else:
                product_data['sku'] = full_id
                product_data['external_id'] = full_id
                # Логируем для диагностики
                if not hasattr(parse_commerceml_product, '_log_count'):
                    parse_commerceml_product._log_count = 0
                parse_commerceml_product._log_count += 1
                if parse_commerceml_product._log_count <= 3:
                    logger.info(f"Найден Ид товара в атрибутах XML: {product_data['external_id']}")
        else:
            # Логируем, если Ид не найден (только первые 3 товара)
            if not hasattr(parse_commerceml_product, '_log_count'):
                parse_commerceml_product._log_count = 0
            parse_commerceml_product._log_count += 1
            if parse_commerceml_product._log_count <= 3:
                logger.warning(f"⚠ Ид товара не найден в XML! Тег товара: {product_elem.tag}, атрибуты: {product_elem.attrib}")
    
    # Артикул
    article_elem = find_elem('Артикул')
    if article_elem is not None and article_elem.text:
        product_data['article'] = article_elem.text.strip()
        if 'sku' not in product_data:
            product_data['sku'] = article_elem.text.strip()
    
    # Наименование
    name_elem = find_elem('Наименование')
    if name_elem is not None and name_elem.text:
        product_data['name'] = name_elem.text.strip()
    
    # Описание
    description_elem = find_elem('Описание')
    if description_elem is not None and description_elem.text:
        product_data['description'] = description_elem.text.strip()
    
    # Цены (ищем в предложениях)
    # В CommerceML цены обычно в отдельном файле предложений, но могут быть и здесь
    # Ищем цену в разных возможных местах структуры XML
    price_elem = None
    if namespace:
        # Вариант 1: ЦенаЗаЕдиницу напрямую
        price_elem = product_elem.find(f'.//{{{namespace}}}ЦенаЗаЕдиницу')
        # Вариант 2: Цены/Цена/ЦенаЗаЕдиницу (полная структура)
        if price_elem is None:
            price_elem = product_elem.find(f'.//{{{namespace}}}Цены/{{{namespace}}}Цена/{{{namespace}}}ЦенаЗаЕдиницу')
        # Вариант 3: Предложения/Предложение/Цены/Цена/ЦенаЗаЕдиницу
        if price_elem is None:
            price_elem = product_elem.find(f'.//{{{namespace}}}Предложения/{{{namespace}}}Предложение/{{{namespace}}}Цены/{{{namespace}}}Цена/{{{namespace}}}ЦенаЗаЕдиницу')
    if price_elem is None:
        # Без namespace
        price_elem = product_elem.find('.//ЦенаЗаЕдиницу')
        if price_elem is None:
            price_elem = product_elem.find('.//Цены/Цена/ЦенаЗаЕдиницу')
        if price_elem is None:
            price_elem = product_elem.find('.//Предложения/Предложение/Цены/Цена/ЦенаЗаЕдиницу')
    # Пробуем с префиксом catalog: только если он определен
    if price_elem is None and 'catalog' in namespaces:
        try:
            price_elem = product_elem.find('.//catalog:ЦенаЗаЕдиницу', namespaces)
            if price_elem is None:
                price_elem = product_elem.find('.//catalog:Цены/catalog:Цена/catalog:ЦенаЗаЕдиницу', namespaces)
        except (KeyError, ValueError):
            pass
    
    if price_elem is not None and price_elem.text:
        try:
            price_str = price_elem.text.strip().replace(',', '.').replace(' ', '').replace('\xa0', '')
            if price_str:
                product_data['price'] = float(price_str)
        except (ValueError, AttributeError, TypeError):
            pass
    
    # Остатки (ищем в предложениях)
    quantity_elem = None
    if namespace:
        quantity_elem = product_elem.find(f'.//{{{namespace}}}Количество')
    if quantity_elem is None:
        quantity_elem = product_elem.find('.//Количество')
    # Пробуем с префиксом catalog: только если он определен
    if quantity_elem is None and 'catalog' in namespaces:
        try:
            quantity_elem = product_elem.find('.//catalog:Количество', namespaces)
        except (KeyError, ValueError):
            pass
    if quantity_elem is not None and quantity_elem.text:
        try:
            product_data['stock'] = int(float(quantity_elem.text.strip().replace(',', '.')))
        except (ValueError, AttributeError):
            pass
    
    # Категория (группа) - ищем название группы
    group_elem = None
    if namespace:
        group_elem = product_elem.find(f'{{{namespace}}}Группы/{{{namespace}}}Ид')
    if group_elem is None:
        group_elem = product_elem.find('Группы/Ид')
    # Пробуем с префиксом catalog: только если он определен
    if group_elem is None and 'catalog' in namespaces:
        try:
            group_elem = product_elem.find('catalog:Группы/catalog:Ид', namespaces)
        except (KeyError, ValueError):
            pass
    if group_elem is not None and group_elem.text:
        product_data['category_id'] = group_elem.text.strip()
        # Пробуем найти название группы в корне документа
        # Используем переданный root_elem
        root = root_elem
        if root is None:
            # Если root не передан, пробуем найти его через итерацию
            # Ищем элемент с namespace КоммерческаяИнформация
            try:
                # Ищем корневой элемент через iter() - он должен быть предком product_elem
                # В ElementTree можно использовать iter() для поиска всех элементов
                # Но проще всего - передавать root из вызывающего кода
                pass  # Если root не передан, просто пропускаем поиск группы
            except:
                pass
        
        # Используем кэш групп для быстрого поиска (оптимизация производительности)
        if groups_cache and product_data['category_id'] in groups_cache:
            product_data['category_name'] = groups_cache[product_data['category_id']]
            # Логируем для первых 3 товаров
            if not hasattr(parse_commerceml_product, '_log_count'):
                parse_commerceml_product._log_count = 0
            parse_commerceml_product._log_count += 1
            if parse_commerceml_product._log_count <= 3:
                logger.info(f"Категория из кэша для Ид {product_data['category_id']}: '{product_data['category_name']}'")
        elif root is not None:
            # Fallback: поиск в XML (медленнее, но работает если кэш не создан)
            group_name_elem = None
            if namespace:
                group_name_elem = root.find(f".//{{{namespace}}}Группа[@Ид='{product_data['category_id']}']/{{{namespace}}}Наименование")
            if group_name_elem is None:
                group_name_elem = root.find(f".//Группа[@Ид='{product_data['category_id']}']/Наименование")
            # Пробуем с префиксом catalog: только если он определен
            if group_name_elem is None and 'catalog' in namespaces:
                try:
                    group_name_elem = root.find(f".//catalog:Группа[@Ид='{product_data['category_id']}']/catalog:Наименование", namespaces)
                except (KeyError, ValueError):
                    pass
            if group_name_elem is not None and group_name_elem.text:
                product_data['category_name'] = group_name_elem.text.strip()
    
    # Характеристики товара (ХарактеристикиТовара) - используется в некоторых версиях CommerceML
    characteristics = []
    
    # Вариант 1: ХарактеристикиТовара (как в вашем XML)
    char_elem = None
    if namespace:
        char_elem = product_elem.find(f'{{{namespace}}}ХарактеристикиТовара')
    if char_elem is None:
        char_elem = product_elem.find('ХарактеристикиТовара')
    # Пробуем с префиксом catalog: только если он определен
    if char_elem is None and 'catalog' in namespaces:
        try:
            char_elem = product_elem.find('catalog:ХарактеристикиТовара', namespaces)
        except (KeyError, ValueError):
            pass
    
    if char_elem is not None:
        # Ищем все ХарактеристикаТовара
        char_items = []
        if namespace:
            char_items = char_elem.findall(f'{{{namespace}}}ХарактеристикаТовара')
        if not char_items:
            char_items = char_elem.findall('ХарактеристикаТовара')
        # Пробуем с префиксом catalog: только если он определен
        if not char_items and 'catalog' in namespaces:
            try:
                char_items = char_elem.findall('catalog:ХарактеристикаТовара', namespaces)
            except (KeyError, ValueError):
                pass
        
        for char_item in char_items:
            # Ищем Наименование
            char_name_elem = None
            if namespace:
                char_name_elem = char_item.find(f'{{{namespace}}}Наименование')
            if char_name_elem is None:
                char_name_elem = char_item.find('Наименование')
            # Пробуем с префиксом catalog: только если он определен
            if char_name_elem is None and 'catalog' in namespaces:
                try:
                    char_name_elem = char_item.find('catalog:Наименование', namespaces)
                except (KeyError, ValueError):
                    pass
            
            # Ищем Значение
            char_value_elem = None
            if namespace:
                char_value_elem = char_item.find(f'{{{namespace}}}Значение')
            if char_value_elem is None:
                char_value_elem = char_item.find('Значение')
            # Пробуем с префиксом catalog: только если он определен
            if char_value_elem is None and 'catalog' in namespaces:
                try:
                    char_value_elem = char_item.find('catalog:Значение', namespaces)
                except (KeyError, ValueError):
                    pass
            
            if char_name_elem is not None and char_value_elem is not None:
                # Извлекаем полное имя характеристики
                char_name = char_name_elem.text.strip() if char_name_elem.text else ''
                # Извлекаем полное значение характеристики, включая весь текст из элемента и дочерних элементов
                # Это важно для "Размера", который может содержать сложные значения типа "12V/140А/ПЛ.РЕМ.6Д/ОВ.Ф/ЗКОНТ"
                # Используем itertext() для сбора всего текста, включая дочерние элементы
                # ВАЖНО: Не используем strip() для каждой части, чтобы сохранить пробелы внутри значения
                char_value_parts = []
                for text in char_value_elem.itertext():
                    if text:
                        # Сохраняем текст как есть, только убираем лишние пробелы в начале/конце строк
                        char_value_parts.append(text)
                # Объединяем все части без добавления пробелов (они уже есть в тексте)
                char_value = ''.join(char_value_parts).strip() if char_value_parts else ''
                
                # Логируем извлечение "Размера" для отладки (только первые 3)
                if char_name and ('размер' in char_name.lower() or 'size' in char_name.lower()):
                    if not hasattr(parse_commerceml_product, '_log_size_extract_count'):
                        parse_commerceml_product._log_size_extract_count = 0
                    parse_commerceml_product._log_size_extract_count += 1
                    if parse_commerceml_product._log_size_extract_count <= 3:
                        logger.info(f"[XML] Извлечение 'Размер': name='{char_name}', value='{char_value}' (длина={len(char_value)})")
                
                if char_name and char_value:
                    char_name_lower = char_name.lower()
                    
                    # Обрабатываем служебные характеристики - они не должны попадать в characteristics
                    # Артикул1 → article + supplier_article (колонка «Артикул» в опте)
                    if char_name_lower in ['артикул1', 'артикул 1', 'article1', 'article 1']:
                        if not product_data.get('article'):
                            product_data['article'] = char_value
                        if not product_data.get('supplier_article'):
                            product_data['supplier_article'] = char_value
                        # Добавляем в кросс-номера, если article уже был заполнен
                        elif product_data.get('article') != char_value:
                            if 'cross_numbers' not in product_data:
                                product_data['cross_numbers'] = []
                            product_data['cross_numbers'].append(char_value)
                    
                    # Артикул2 → cross_numbers (OEM номер)
                    elif char_name_lower in ['артикул2', 'артикул 2', 'article2', 'article 2', 'oem', 'oem номер']:
                        if 'cross_numbers' not in product_data:
                            product_data['cross_numbers'] = []
                        product_data['cross_numbers'].append(char_value)
                    
                    # Марка → brand (бренд)
                    elif char_name_lower in ['марка', 'brand', 'бренд']:
                        product_data['brand'] = char_value
                    
                    # Двигатель → engine (для раздела "Применимость")
                    # ВАЖНО: Не добавляем в applicability здесь, чтобы избежать дублирования
                    # applicability будет заполнено из engine при сохранении товара
                    elif char_name_lower in ['двигатель', 'engine', 'мотор']:
                        if 'engine' not in product_data:
                            product_data['engine'] = []
                        if char_value not in product_data['engine']:
                            product_data['engine'].append(char_value)
                    
                    # Кузов → body (для раздела "Применимость"/описание)
                    # ВАЖНО: Не добавляем в applicability здесь, чтобы избежать дублирования
                    # applicability будет заполнено из body при сохранении товара
                    elif char_name_lower in ['кузов', 'body', 'тип кузова']:
                        if 'body' not in product_data:
                            product_data['body'] = []
                        if char_value not in product_data['body']:
                            product_data['body'].append(char_value)
                    
                    # Размер → всегда в характеристики (без фильтрации)
                    elif 'размер' in char_name_lower or 'size' in char_name_lower:
                        characteristics.append({
                            'name': char_name,
                            'value': char_value
                        })
                    
                    # Проверяем, является ли значение размером (например, 128*410 мм, 20*450, 260*170*10*29)
                    # ВАЖНО: Размеры могут быть в любых характеристиках, не только в поле "Размер"
                    elif re.search(r'\d+(?:\*|x)\d+(?:(?:\*|x)\d+)*(?:\s*(?:мм|см|м|mm|cm|m))?', char_value, re.IGNORECASE):
                        # Это размер - добавляем в характеристики как "Размер"
                        # Ищем существующий Размер в characteristics и заменяем его
                        size_found = False
                        for i, char in enumerate(characteristics):
                            if isinstance(char, dict) and ('размер' in char.get('name', '').lower() or 'size' in char.get('name', '').lower()):
                                # Объединяем значения, если размер уже есть
                                existing_value = char.get('value', '')
                                if char_value not in existing_value:
                                    characteristics[i] = {
                                        'name': 'Размер',
                                        'value': f"{existing_value}, {char_value}" if existing_value else char_value
                                    }
                                size_found = True
                                break
                        # Если не нашли, добавляем новый
                        if not size_found:
                            characteristics.append({
                                'name': 'Размер',
                            'value': char_value
                        })
                    
                    # Все остальные характеристики добавляем в список
                    # ВАЖНО: Фильтруем неправильные значения (коды моделей, материалы и т.д.)
                    else:
                        # Исключаем материалы
                        excluded_materials = ['прокладка', 'gasket', 'паронит', 'paronit', 'материал', 'material']
                        char_name_lower = char_name.lower()
                        char_value_upper = char_value.upper()
                        
                        # Пропускаем материалы
                        if any(material in char_name_lower for material in excluded_materials):
                            continue
                        
                        from catalog.services import _looks_like_model_code_not_characteristic
                        if _looks_like_model_code_not_characteristic(char_value):
                            continue

                        characteristics.append({
                            'name': char_name,
                            'value': char_value
                        })
    
    # Вариант 2: ЗначенияСвойств (старый формат)
    # ВАЖНО: Обрабатываем ЗначенияСвойств всегда, даже если есть ХарактеристикиТовара,
    # так как в XML могут быть оба варианта одновременно
    props_elem = None
    prop_items = []  # ВАЖНО: всегда инициализируем, чтобы не было UnboundLocalError
    if namespace:
        props_elem = product_elem.find(f'{{{namespace}}}ЗначенияСвойств')
    if props_elem is None:
        props_elem = product_elem.find('ЗначенияСвойств')
    # Пробуем с префиксом catalog: только если он определен
    if props_elem is None and 'catalog' in namespaces:
        try:
            props_elem = product_elem.find('catalog:ЗначенияСвойств', namespaces)
        except (KeyError, ValueError):
            pass
    
    if props_elem is not None:
        if namespace:
            prop_items = props_elem.findall(f'{{{namespace}}}ЗначенияСвойства')
        if not prop_items:
            prop_items = props_elem.findall('ЗначенияСвойства')
        # Пробуем с префиксом catalog: только если он определен
        if not prop_items and 'catalog' in namespaces:
            try:
                prop_items = props_elem.findall('catalog:ЗначенияСвойства', namespaces)
            except (KeyError, ValueError):
                pass
        
    if prop_items:
            # ВАЖНО: Обрабатываем ЗначенияСвойств всегда для специальных полей (Артикул1, Артикул2, Двигатель, Кузов, Размер)
            # Эти поля должны браться из ЗначенияСвойств, а не из ХарактеристикиТовара
            # Для остальных характеристик добавляем только если characteristics пуст, чтобы избежать дублирования
            for prop_elem in prop_items:
                # Ищем Наименование свойства (приоритет)
                prop_name_elem = None
                if namespace:
                    prop_name_elem = prop_elem.find(f'{{{namespace}}}Наименование')
                if prop_name_elem is None:
                    prop_name_elem = prop_elem.find('Наименование')
                # Пробуем с префиксом catalog: только если он определен
                if prop_name_elem is None and 'catalog' in namespaces:
                    try:
                        prop_name_elem = prop_elem.find('catalog:Наименование', namespaces)
                    except (KeyError, ValueError):
                        pass
                
                # Если Наименование не найдено, используем Ид как fallback (для совместимости)
                if prop_name_elem is None:
                    prop_id_elem = None
                    if namespace:
                        prop_id_elem = prop_elem.find(f'{{{namespace}}}Ид')
                    if prop_id_elem is None:
                        prop_id_elem = prop_elem.find('Ид')
                    if prop_id_elem is None and 'catalog' in namespaces:
                        try:
                            prop_id_elem = prop_elem.find('catalog:Ид', namespaces)
                        except (KeyError, ValueError):
                            pass
                    if prop_id_elem is not None:
                        prop_name_elem = prop_id_elem  # Используем Ид как fallback
                
                # Ищем Значение свойства
                prop_value_elem = None
                if namespace:
                    prop_value_elem = prop_elem.find(f'{{{namespace}}}Значение')
                if prop_value_elem is None:
                    prop_value_elem = prop_elem.find('Значение')
                # Пробуем с префиксом catalog: только если он определен
                if prop_value_elem is None and 'catalog' in namespaces:
                    try:
                        prop_value_elem = prop_elem.find('catalog:Значение', namespaces)
                    except (KeyError, ValueError):
                        pass
                
                if prop_name_elem is not None and prop_value_elem is not None:
                    # Извлекаем полное имя свойства
                    prop_name = prop_name_elem.text.strip() if prop_name_elem.text else ''
                    # Извлекаем полное значение свойства, включая весь текст из элемента и дочерних элементов
                    prop_value_parts = []
                    for text in prop_value_elem.itertext():
                        if text:
                            prop_value_parts.append(text)
                    prop_val = ''.join(prop_value_parts).strip() if prop_value_parts else ''
                    
                    if prop_name:
                        prop_name_lower = prop_name.lower()
                        
                        # ВАЖНО: "Размер" обрабатываем ПЕРВЫМ и ВСЕГДА, даже если значение пустое!
                        # Это гарантирует, что значение "Размер" всегда попадет в характеристики
                        if 'размер' in prop_name_lower or 'size' in prop_name_lower:
                            # Ищем существующий Размер в characteristics и заменяем его
                            size_found = False
                            for i, char in enumerate(characteristics):
                                if isinstance(char, dict) and ('размер' in char.get('name', '').lower() or 'size' in char.get('name', '').lower()):
                                    characteristics[i] = {
                                        'name': prop_name,
                                        'value': prop_val  # Добавляем значение, даже если оно пустое
                                    }
                                    size_found = True
                                    break
                            # Если не нашли, добавляем новый
                            if not size_found:
                                characteristics.append({
                                    'name': prop_name,
                                    'value': prop_val  # Добавляем значение, даже если оно пустое
                                })
                            # Продолжаем обработку только если значение не пустое (для остальных полей)
                            if not prop_val:
                                continue
                        
                        # Обрабатываем служебные свойства - они не должны попадать в characteristics
                        # Артикул1 → article + supplier_article (колонка «Артикул» в опте)
                        if prop_name_lower in ['артикул1', 'артикул 1', 'article1', 'article 1']:
                            if not product_data.get('article'):
                                product_data['article'] = prop_val
                            if not product_data.get('supplier_article'):
                                product_data['supplier_article'] = prop_val
                            # Добавляем в кросс-номера, если article уже был заполнен
                            elif product_data.get('article') != prop_val:
                                if 'cross_numbers' not in product_data:
                                    product_data['cross_numbers'] = []
                                if prop_val not in product_data['cross_numbers']:
                                    product_data['cross_numbers'].append(prop_val)
                        
                        # Артикул2 → cross_numbers (OEM номер)
                        elif prop_name_lower in ['артикул2', 'артикул 2', 'article2', 'article 2', 'oem', 'oem номер']:
                            if 'cross_numbers' not in product_data:
                                product_data['cross_numbers'] = []
                            if prop_val not in product_data['cross_numbers']:
                                product_data['cross_numbers'].append(prop_val)
                        
                        # Марка → brand (бренд)
                        elif prop_name_lower in ['марка', 'brand', 'бренд']:
                            product_data['brand'] = prop_val
                        
                        # Двигатель → engine (для раздела "Применимость")
                        # ВАЖНО: Не добавляем в applicability здесь, чтобы избежать дублирования
                        # applicability будет заполнено из engine при сохранении товара
                        elif prop_name_lower in ['двигатель', 'engine', 'мотор']:
                            if 'engine' not in product_data:
                                product_data['engine'] = []
                            if prop_val not in product_data['engine']:
                                product_data['engine'].append(prop_val)
                        
                        # Кузов → body (для раздела "Применимость"/описание)
                        # ВАЖНО: Не добавляем в applicability здесь, чтобы избежать дублирования
                        # applicability будет заполнено из body при сохранении товара
                        elif prop_name_lower in ['кузов', 'body', 'тип кузова']:
                            if 'body' not in product_data:
                                product_data['body'] = []
                            if prop_val not in product_data['body']:
                                product_data['body'].append(prop_val)
                        
                        # Проверяем, является ли значение размером (например, 128*410 мм, 20*450, 260*170*10*29)
                        # ВАЖНО: Размеры могут быть в любых характеристиках, не только в поле "Размер"
                        # Но только если поле НЕ называется "Размер" (так как "Размер" уже обработан выше)
                        elif prop_val and 'размер' not in prop_name_lower and 'size' not in prop_name_lower and re.search(r'\d+(?:\*|x)\d+(?:(?:\*|x)\d+)*(?:\s*(?:мм|см|м|mm|cm|m))?', prop_val, re.IGNORECASE):
                            # Это размер - добавляем в характеристики как "Размер"
                            # Ищем существующий Размер в characteristics и заменяем его
                            size_found = False
                            for i, char in enumerate(characteristics):
                                if isinstance(char, dict) and ('размер' in char.get('name', '').lower() or 'size' in char.get('name', '').lower()):
                                    # Объединяем значения, если размер уже есть
                                    existing_value = char.get('value', '')
                                    if prop_val not in existing_value:
                                        characteristics[i] = {
                                            'name': 'Размер',
                                            'value': f"{existing_value}, {prop_val}" if existing_value else prop_val
                                        }
                                    size_found = True
                                    break
                            # Если не нашли, добавляем новый
                            if not size_found:
                                characteristics.append({
                                    'name': 'Размер',
                                    'value': prop_val
                                })
                        
                        # Свойства карточки из 1С (ЗначенияСвойств) — всегда сохраняем
                        elif prop_name_lower in (
                            'номер', 'number', 'oem', 'артикул', 'article',
                            'характеристика', 'характеристики',
                            'применимо для моделей', 'применимо для двигателей',
                            'кросс-номера', 'кросс-номер', 'кросс номер',
                        ) or prop_name_lower.startswith('применимо для'):
                            characteristics.append({
                                'name': prop_name,
                                'value': prop_val,
                            })

                        # Остальные свойства — с фильтрацией кодов моделей
                        else:
                            from catalog.services import _looks_like_model_code_not_characteristic
                            excluded_materials = ['прокладка', 'gasket', 'паронит', 'paronit', 'материал', 'material']
                            if any(material in prop_name_lower for material in excluded_materials):
                                continue
                            if _looks_like_model_code_not_characteristic(prop_val):
                                continue
                            characteristics.append({
                                'name': prop_name,
                                'value': prop_val,
                            })
    
    if characteristics:
        product_data['characteristics'] = characteristics
    
    # Активность - по умолчанию товар активен (будет обновлено при обработке остатков)
    product_data['is_active'] = True
    
    return product_data if product_data.get('sku') and product_data.get('name') else None


def process_offers_file_single_pass(root, namespaces, filename, request=None):
    """Обрабатывает offers.xml одним проходом сразу для retail и wholesale."""
    from .models import Category
    from .services import get_category_for_product

    namespace = namespaces.get('', namespaces.get('cml', namespaces.get('cml2', None)))
    offers = []
    if namespace:
        offers = root.findall(f'.//{{{namespace}}}Предложение')
        if not offers:
            package = root.find(f'.//{{{namespace}}}ПакетПредложений')
            if package is not None:
                offers = package.findall(f'.//{{{namespace}}}Предложение')
    if not offers:
        offers = root.findall('.//Предложение')
        if not offers:
            package = root.find('.//ПакетПредложений')
            if package is not None:
                offers = package.findall('.//Предложение')

    if not offers:
        return {'status': 'success', 'processed': 0, 'updated': 0, 'errors': [], 'processed_external_ids': set()}

    stats = {
        'retail': {
            'processed': 0,
            'created': 0,
            'updated': 0,
            'errors': [],
            'processed_external_ids': set(),
            'processed_pks': set(),
            'processed_articles': set(),
            'articles_with_stock': set(),
        },
        'wholesale': {
            'processed': 0,
            'created': 0,
            'updated': 0,
            'errors': [],
            'processed_external_ids': set(),
            'processed_pks': set(),
            'processed_articles': set(),
            'articles_with_stock': set(),
        },
    }

    def _find(elem, tag):
        if namespace:
            x = elem.find(f'.//{{{namespace}}}{tag}')
            if x is not None:
                return x
        return elem.find(f'.//{tag}')

    def _parse_prices(offer_elem):
        from .offers_parse import _parse_prices as parse_offer_prices
        return parse_offer_prices(offer_elem, namespace)

    def _parse_quantity(offer_elem):
        from .offers_parse import _parse_quantity as parse_offer_quantity
        return parse_offer_quantity(offer_elem, namespace)

    def _find_offer_product(catalog_type, product_id, article, supplier_article):
        """Сначала полный Ид, затем артикул — как раньше. Артикул поставщика только если оба промаха."""
        qs = Product.objects.filter(catalog_type=catalog_type)
        found = qs.filter(external_id=product_id).first()
        if found:
            return found
        article_key = (article or '').strip()
        if article_key:
            found = qs.filter(article=article_key).first()
            if found:
                return found
        supplier_key = (supplier_article or '').strip()
        if supplier_key and supplier_key != article_key:
            matches = list(qs.filter(supplier_article=supplier_key)[:2])
            if len(matches) == 1:
                return matches[0]
        return None

    def _inherit_base_price(product, catalog_type, product_id):
        """Цена с базовой номенклатуры, если у характеристики в offers цены нет."""
        if '#' not in (product_id or ''):
            return
        base_id = product_id.split('#', 1)[0].strip()
        if not base_id:
            return
        if catalog_type == 'retail' and (not product.price or product.price <= 0):
            base_price = (
                Product.objects.filter(catalog_type='retail', external_id=base_id, price__gt=0)
                .values_list('price', flat=True)
                .first()
            )
            if base_price:
                product.price = base_price
        if catalog_type == 'wholesale' and (not product.wholesale_price or product.wholesale_price <= 0):
            base_price = (
                Product.objects.filter(
                    catalog_type='wholesale', external_id=base_id, wholesale_price__gt=0
                )
                .values_list('wholesale_price', flat=True)
                .first()
            )
            if base_price:
                product.wholesale_price = base_price

    def _extract_supplier_article(offer_elem):
        # 1) Пытаемся найти Артикул1/Артикул в ХарактеристикиТовара
        characteristics_elem = _find(offer_elem, 'ХарактеристикиТовара')
        if characteristics_elem is not None:
            for char_elem in characteristics_elem.findall('.//*'):
                name_elem = _find(char_elem, 'Наименование')
                value_elem = _find(char_elem, 'Значение')
                if name_elem is None or value_elem is None or not name_elem.text or not value_elem.text:
                    continue
                char_name = name_elem.text.strip().lower()
                char_value = value_elem.text.strip()
                if char_name in ['артикул1', 'артикул 1', 'article1', 'article 1', 'артикул', 'article'] and char_value:
                    return char_value

        # 2) Пытаемся найти Артикул1/Артикул в ЗначенияСвойств
        props_elem = _find(offer_elem, 'ЗначенияСвойств')
        if props_elem is not None:
            if namespace:
                prop_items = props_elem.findall(f'{{{namespace}}}ЗначенияСвойства')
            else:
                prop_items = []
            if not prop_items:
                prop_items = props_elem.findall('ЗначенияСвойства')

            for item in prop_items:
                name_elem = _find(item, 'Наименование')
                value_elem = _find(item, 'Значение')
                if name_elem is None or value_elem is None or not name_elem.text or not value_elem.text:
                    continue
                prop_name = name_elem.text.strip().lower()
                prop_value = value_elem.text.strip()
                if prop_name in ['артикул1', 'артикул 1', 'article1', 'article 1', 'артикул', 'article'] and prop_value:
                    return prop_value

        # 3) Если не нашли, пробуем взять из имени по шаблону: "Название (БРЕНД, АРТИКУЛ, ...)"
        name_elem = _find(offer_elem, 'Наименование')
        raw_name = name_elem.text.strip() if (name_elem is not None and name_elem.text) else ''
        if raw_name and '(' in raw_name and ')' in raw_name:
            inside = raw_name[raw_name.find('(') + 1: raw_name.rfind(')')]
            parts = [p.strip() for p in inside.split(',') if p.strip()]
            if len(parts) >= 2:
                return parts[1]
        return ''

    def _extract_number(offer_elem):
        # Ищем поле "Номер" из характеристик/свойств — это отображаемый номер в карточке.
        for root_name in ('ХарактеристикиТовара', 'ЗначенияСвойств'):
            root_elem = _find(offer_elem, root_name)
            if root_elem is None:
                continue
            for item in root_elem.findall('.//*'):
                name_elem = _find(item, 'Наименование')
                value_elem = _find(item, 'Значение')
                if name_elem is None or value_elem is None or not name_elem.text or not value_elem.text:
                    continue
                n = name_elem.text.strip().lower()
                v = value_elem.text.strip()
                if not v:
                    continue
                if n in ('номер', 'number', 'номер детали', 'part number', 'partnumber'):
                    return v
        return ''

    def _extract_cross_numbers(offer_elem):
        """OEM / Артикул1 / Артикул2 → cross_numbers для поиска на сайте."""
        parts = []
        seen = set()
        cross_names = (
            'артикул2', 'артикул 2', 'article2', 'article 2',
            'oem', 'oem номер',
            'артикул1', 'артикул 1', 'article1', 'article 1',
        )

        def _add(value):
            v = (value or '').strip()
            if not v:
                return
            key = v.upper()
            if key not in seen:
                seen.add(key)
                parts.append(v)

        for root_name in ('ХарактеристикиТовара', 'ЗначенияСвойств'):
            root_elem = _find(offer_elem, root_name)
            if root_elem is None:
                continue
            if root_name == 'ЗначенияСвойств':
                if namespace:
                    items = root_elem.findall(f'{{{namespace}}}ЗначенияСвойства')
                else:
                    items = []
                if not items:
                    items = root_elem.findall('ЗначенияСвойства')
            else:
                items = root_elem.findall('.//*')
            for item in items:
                name_elem = _find(item, 'Наименование')
                value_elem = _find(item, 'Значение')
                if name_elem is None or value_elem is None or not name_elem.text or not value_elem.text:
                    continue
                n = name_elem.text.strip().lower()
                v = value_elem.text.strip()
                if n in cross_names:
                    _add(v)
        return ', '.join(parts)

    def _extract_brand(offer_elem):
        # 1) Пытаемся взять бренд из наименования: "Название (БРЕНД, АРТИКУЛ, ...)"
        name_elem = _find(offer_elem, 'Наименование')
        raw_name = name_elem.text.strip() if (name_elem is not None and name_elem.text) else ''
        if raw_name and '(' in raw_name and ')' in raw_name:
            inside = raw_name[raw_name.find('(') + 1: raw_name.rfind(')')]
            parts = [p.strip() for p in inside.split(',') if p.strip()]
            if parts:
                brand_candidate = parts[0]
                # Не используем UUID-подобные значения как бренд
                if not re.match(r'^[0-9a-fA-F-]{20,}$', brand_candidate):
                    return brand_candidate

        # 2) Фоллбэк: ищем "Марка"/"Бренд" в ХарактеристикиТовара
        characteristics_elem = _find(offer_elem, 'ХарактеристикиТовара')
        if characteristics_elem is not None:
            for char_elem in characteristics_elem.findall('.//*'):
                name_node = _find(char_elem, 'Наименование')
                value_node = _find(char_elem, 'Значение')
                if name_node is None or value_node is None or not name_node.text or not value_node.text:
                    continue
                n = name_node.text.strip().lower()
                v = value_node.text.strip()
                if n in ('марка', 'бренд', 'производитель', 'brand') and v:
                    if not re.match(r'^[0-9a-fA-F-]{20,}$', v):
                        return v
        return ''

    def _extract_characteristics_and_applicability(offer_elem):
        characteristics_parts = []
        applicability_parts = []
        seen_chars = set()
        seen_app = set()

        def _add_char(name, value):
            if not name or not value:
                return
            line = f"{name}: {value}"
            if line not in seen_chars:
                seen_chars.add(line)
                characteristics_parts.append(line)

        def _add_app(value):
            if not value:
                return
            v = str(value).strip()
            if not v:
                return
            key = v.lower()
            if key not in seen_app:
                seen_app.add(key)
                applicability_parts.append(v)

        def _is_applicability_key(name):
            n = str(name).strip().lower()
            return any(token in n for token in (
                'примен', 'модель', 'двигател', 'кузов', 'марка', 'авто', 'engine', 'body'
            ))

        # 1) ХарактеристикиТовара
        characteristics_elem = _find(offer_elem, 'ХарактеристикиТовара')
        if characteristics_elem is not None:
            for char_elem in characteristics_elem.findall('.//*'):
                name_elem = _find(char_elem, 'Наименование')
                value_elem = _find(char_elem, 'Значение')
                if name_elem is None or value_elem is None or not name_elem.text or not value_elem.text:
                    continue
                char_name = name_elem.text.strip()
                char_value = value_elem.text.strip()
                if not char_name or not char_value:
                    continue
                # Служебные поля не показываем в характеристиках карточки.
                if char_name.strip().lower() in ('марка', 'бренд', 'brand'):
                    continue
                if char_name.lower() in ('артикул', 'артикул1', 'article', 'article1'):
                    continue
                _add_char(char_name, char_value)
                if _is_applicability_key(char_name):
                    _add_app(char_value)

        # 2) ЗначенияСвойства
        props_elem = _find(offer_elem, 'ЗначенияСвойств')
        if props_elem is not None:
            if namespace:
                prop_items = props_elem.findall(f'{{{namespace}}}ЗначенияСвойства')
            else:
                prop_items = []
            if not prop_items:
                prop_items = props_elem.findall('ЗначенияСвойства')

            for item in prop_items:
                name_elem = _find(item, 'Наименование')
                value_elem = _find(item, 'Значение')
                if name_elem is None or value_elem is None or not name_elem.text or not value_elem.text:
                    continue
                prop_name = name_elem.text.strip()
                prop_value = value_elem.text.strip()
                if not prop_name or not prop_value:
                    continue
                # Служебные поля не показываем в характеристиках карточки.
                if prop_name.strip().lower() in ('марка', 'бренд', 'brand'):
                    continue
                if prop_name.lower() in ('артикул', 'артикул1', 'article', 'article1'):
                    continue
                _add_char(prop_name, prop_value)
                if _is_applicability_key(prop_name):
                    _add_app(prop_value)

        characteristics_text = '\n'.join(characteristics_parts).strip()
        applicability_text = ', '.join(applicability_parts).strip()
        return characteristics_text, applicability_text

    for offer_elem in offers:
        close_old_connections()
        product_id_elem = _find(offer_elem, 'Ид')
        if product_id_elem is None or not product_id_elem.text:
            continue
        product_id = product_id_elem.text.strip()
        if not product_id:
            continue

        name_elem = _find(offer_elem, 'Наименование')
        raw_offer_name = name_elem.text.strip() if (name_elem is not None and name_elem.text) else ''
        offer_name = _clean_offer_product_name(raw_offer_name) if raw_offer_name else product_id
        supplier_article = _extract_supplier_article(offer_elem)
        number_article = _extract_number(offer_elem)
        # Уникальный ключ для карточки — артикул из свойств (06033), а не «Номер» (H7/H11):
        # иначе два разных SKU с одним цоколем сливаются при поиске Product(article=...).
        article = (supplier_article or number_article or '').strip()
        brand = _extract_brand(offer_elem)
        characteristics_text, applicability_text = _extract_characteristics_and_applicability(offer_elem)
        cross_numbers_text = _extract_cross_numbers(offer_elem)
        quantity = _parse_quantity(offer_elem)
        retail_price, wholesale_price = _parse_prices(offer_elem)

        for catalog_type in ('retail', 'wholesale'):
            try:
                product = _find_offer_product(catalog_type, product_id, article, supplier_article)
                created = product is None
                category = get_category_for_product(offer_name, use_db_subcategories=True)
                if not category:
                    category = Category.objects.filter(parent=None, is_active=True).first()
                if created:
                    product = Product(
                        external_id=product_id,
                        article=article,
                        supplier_article=supplier_article,
                        brand=brand,
                        name=offer_name,
                        category=category,
                        catalog_type=catalog_type,
                        characteristics=characteristics_text,
                        applicability=applicability_text,
                        cross_numbers=cross_numbers_text,
                        quantity=0,
                        availability='out_of_stock',
                        is_active=False,
                    )

                product.external_id = product_id
                product.name = offer_name
                if article:
                    product.article = article
                if supplier_article:
                    product.supplier_article = supplier_article
                if brand:
                    product.brand = brand
                product.characteristics = characteristics_text
                product.applicability = applicability_text
                if cross_numbers_text:
                    product.cross_numbers = cross_numbers_text
                product.quantity = quantity
                product.availability = 'in_stock' if quantity > 0 else 'out_of_stock'
                product.is_active = True
                # Не перетираем ручную категорию из админки при каждом обмене 1С.
                # Категорию из 1С/автораспределения ставим только для новых товаров
                # или если у существующего товара категория еще не задана.
                if category and (created or not product.category_id):
                    product.category = category
                if catalog_type == 'retail' and retail_price is not None:
                    product.price = retail_price
                if catalog_type == 'wholesale' and wholesale_price is not None:
                    product.wholesale_price = wholesale_price
                _inherit_base_price(product, catalog_type, product_id)

                if created:
                    save_with_retry(product)
                    stats[catalog_type]['created'] += 1
                else:
                    fields = [
                        'external_id', 'name', 'article', 'supplier_article', 'brand',
                        'characteristics', 'applicability', 'quantity', 'availability', 'is_active',
                    ]
                    if cross_numbers_text:
                        fields.append('cross_numbers')
                    if created or not product.category_id:
                        fields.append('category')
                    fields.append('price' if catalog_type == 'retail' else 'wholesale_price')
                    save_with_retry(product, update_fields=fields)
                    stats[catalog_type]['updated'] += 1

                stats[catalog_type]['processed'] += 1
                stats[catalog_type]['processed_external_ids'].add(product_id)
                if product.pk:
                    stats[catalog_type]['processed_pks'].add(product.pk)
                for art_key in (article, supplier_article):
                    if art_key and str(art_key).strip():
                        art_norm = str(art_key).strip().upper()
                        stats[catalog_type]['processed_articles'].add(art_norm)
                        if quantity > 0:
                            stats[catalog_type]['articles_with_stock'].add(art_norm)
            except Exception as e:
                stats[catalog_type]['errors'].append({'offer_id': product_id, 'error': str(e)})

    if request:
        if not hasattr(request, '_offers_processed_external_ids'):
            request._offers_processed_external_ids = {'retail': set(), 'wholesale': set()}
        # Накапливаем между несколькими offers-файлами в одном запросе (не затираем).
        for ct in ('retail', 'wholesale'):
            prev = set(request._offers_processed_external_ids.get(ct) or ())
            request._offers_processed_external_ids[ct] = prev | set(
                stats[ct]['processed_external_ids']
            )
        if not hasattr(request, '_offers_processed_pks'):
            request._offers_processed_pks = {'retail': set(), 'wholesale': set()}
        for ct in ('retail', 'wholesale'):
            prev = set(request._offers_processed_pks.get(ct) or ())
            request._offers_processed_pks[ct] = prev | set(stats[ct].get('processed_pks') or ())
        if not hasattr(request, '_offers_processed_articles'):
            request._offers_processed_articles = {'retail': set(), 'wholesale': set()}
        for ct in ('retail', 'wholesale'):
            prev = set(request._offers_processed_articles.get(ct) or ())
            request._offers_processed_articles[ct] = prev | set(
                stats[ct].get('processed_articles') or ()
            )

    # Копим id за сессию (несколько offers*.xml = разные HTTP-запросы) и обнуляем по накопленному набору.
    # 1С часто не присылает qty=0 вовсе — без этого шага на сайте остаются «призраки».
    merged_state = _merge_offers_exchange_state(stats)

    if getattr(settings, 'ONE_C_HIDE_MISSING_PRODUCTS', False):
        for catalog_type in ('retail', 'wholesale'):
            bucket = merged_state.get(catalog_type) or {}
            ids_in_exchange = set(bucket.get('ids') or ()) | set(
                stats[catalog_type]['processed_external_ids']
            )
            updated_pks = set(bucket.get('pks') or ()) | set(
                stats[catalog_type].get('processed_pks') or ()
            )
            articles_in_exchange = set(bucket.get('articles') or ()) | set(
                stats[catalog_type].get('processed_articles') or ()
            )
            articles_with_stock = set(stats[catalog_type].get('articles_with_stock', set()))
            processed_count = stats[catalog_type]['processed']
            errors_count = len(stats[catalog_type]['errors'])
            total_attempts = processed_count + errors_count
            error_rate = errors_count / total_attempts if total_attempts > 0 else 0

            if not ids_in_exchange and not updated_pks:
                logger.warning(
                    f"⚠ offers.xml: нет external_id/pk для {catalog_type} "
                    f"(processed={processed_count}, errors={errors_count}) — пропускаем обнуление"
                )
                continue
            if error_rate >= 0.5:
                logger.warning(
                    f"⚠ offers.xml: слишком много ошибок для {catalog_type} "
                    f"({error_rate*100:.1f}%) — пропускаем обнуление"
                )
                continue

            logger.info(
                f"offers.xml hide {catalog_type}: accumulated ids={len(ids_in_exchange)}, "
                f"pks={len(updated_pks)} (текущий файл processed={processed_count})"
            )
            hidden_count = _zero_stale_stock_not_in_exchange(
                catalog_type,
                ids_in_exchange=ids_in_exchange,
                updated_pks=updated_pks,
                min_exchange_ids=getattr(settings, 'ONE_C_HIDE_MIN_EXCHANGE_IDS', 50),
                min_ratio_of_stock=getattr(settings, 'ONE_C_HIDE_MIN_RATIO_OF_STOCK', 0.25),
                source='offers.xml',
            )
            if hidden_count:
                stats[catalog_type]['deleted'] = hidden_count

            # Safety net: позиции из текущего обмена должны быть активны (чанками).
            if updated_pks:
                reactivated = _chunked_pk_update(updated_pks, is_active=True)
            else:
                reactivated = 0
                # Fallback: реактивация по id чанками (без огромного одного IN).
                id_list = list(ids_in_exchange)
                for i in range(0, len(id_list), _SQLITE_IN_CHUNK):
                    chunk = id_list[i:i + _SQLITE_IN_CHUNK]
                    reactivated += Product.objects.filter(
                        catalog_type=catalog_type,
                        external_id__in=chunk,
                        is_active=False,
                    ).update(is_active=True)
            if reactivated:
                logger.info(
                    f"✓ offers.xml: повторно активировано {reactivated} товаров "
                    f"в каталоге {catalog_type} (есть в exchange)"
                )

            # Хвосты без external_id: обнуляем, если артикула нет среди позиций с остатком.
            if articles_in_exchange:
                protect = {a.upper() for a in articles_with_stock} if articles_with_stock else set()
                stale_pks = []
                products_no_external = Product.objects.filter(
                    catalog_type=catalog_type,
                    quantity__gt=0,
                ).filter(
                    Q(external_id__isnull=True) | Q(external_id='')
                ).exclude(
                    article__isnull=True
                ).exclude(
                    article=''
                ).only('pk', 'article', 'supplier_article')
                for product in products_no_external.iterator(chunk_size=500):
                    arts = {
                        str(product.article or '').strip().upper(),
                        str(product.supplier_article or '').strip().upper(),
                    }
                    arts.discard('')
                    if arts & protect:
                        continue
                    stale_pks.append(product.pk)
                stale_count = _chunked_pk_update(
                    stale_pks,
                    quantity=0,
                    is_active=True,
                    availability='out_of_stock',
                )
                if stale_count:
                    logger.info(
                        f"✓ offers.xml: обнулён остаток у {stale_count} товаров без external_id "
                        f"в каталоге {catalog_type}"
                    )
                    stats[catalog_type]['deleted'] = stats[catalog_type].get('deleted', 0) + stale_count

    all_errors = stats['retail']['errors'] + stats['wholesale']['errors']
    all_ids = set(stats['retail']['processed_external_ids']).union(stats['wholesale']['processed_external_ids'])
    return {
        'status': 'success' if not all_errors else 'partial',
        'processed': stats['retail']['processed'] + stats['wholesale']['processed'],
        'updated': stats['retail']['updated'] + stats['wholesale']['updated'],
        'errors': all_errors,
        'processed_external_ids': all_ids,
    }


def process_offers_file(root, namespaces, filename, request=None, catalog_type='retail'):
    """
    Обрабатывает файл предложений (offers.xml) - обновляет цены и остатки.
    
    Args:
        root: Корневой элемент XML
        namespaces: Словарь с namespace
        filename: Имя файла
        request: Объект запроса Django
        catalog_type: Тип каталога ('retail' или 'wholesale')
    """
    # Совместимость: любой старый вызов process_offers_file(...) перенаправляем
    # в однопроходную обработку, чтобы исключить повторный прогон retail/wholesale.
    logger.info(
        f"process_offers_file(catalog_type={catalog_type}) перенаправлен в single-pass обработку"
    )
    return process_offers_file_single_pass(root, namespaces, filename, request)
    
    
    def process_offer_with_retry(offer_elem, idx, max_retries=3):
        """Обрабатывает предложение с повторными попытками при ошибке 'database is locked'"""
        for attempt in range(max_retries):
            try:
                with transaction.atomic():
                    return process_single_offer(offer_elem, idx)
            except OperationalError as e:
                error_str = str(e).lower()
                if 'database is locked' in error_str or 'locked' in error_str:
                    if attempt < max_retries - 1:
                        # Экспоненциальная задержка: 0.1, 0.2, 0.4, 0.8 секунд
                        wait_time = 0.1 * (2 ** attempt)
                        logger.warning(f"⚠ База данных заблокирована для предложения #{idx+1}, попытка {attempt+1}/{max_retries}, ждем {wait_time:.2f} сек...")
                        time.sleep(wait_time)
                        continue
                    else:
                        logger.error(f"✗ Не удалось обработать предложение #{idx+1} после {max_retries} попыток: database is locked")
                        return {'error': 'database is locked', 'offer_id': None}
                else:
                    # Другая ошибка - пробрасываем дальше
                    raise
            except Exception as e:
                # Другие ошибки - пробрасываем дальше
                logger.error(f"✗ Ошибка обработки предложения #{idx+1}: {e}")
                raise
    
    def process_single_offer(offer_elem, idx):
        """Обрабатывает одно предложение"""
        # Ищем Ид товара
        product_id_elem = None
        if namespace:
            product_id_elem = offer_elem.find(f'{{{namespace}}}Ид')
        if product_id_elem is None:
            product_id_elem = offer_elem.find('.//Ид')
        if product_id_elem is None and 'catalog' in namespaces:
            try:
                product_id_elem = offer_elem.find('catalog:Ид', namespaces)
            except (KeyError, ValueError):
                pass
        
        if product_id_elem is None or not product_id_elem.text:
            if idx < 5:
                logger.warning(f"Предложение #{idx+1}: не найден Ид товара")
            return {'error': 'no product_id', 'offer_id': None}
        
        product_id = product_id_elem.text.strip()
        
        # Ищем товар по external_id сначала в нужном типе каталога, потом в любом
        product = Product.objects.filter(external_id=product_id, catalog_type=catalog_type).first()
        if not product:
            # Пробуем по артикулу в нужном типе каталога
            product = Product.objects.filter(article=product_id, catalog_type=catalog_type).first()
        
        # Если не нашли в нужном типе каталога, ищем в любом каталоге
        if not product:
            product = Product.objects.filter(external_id=product_id).first()
        if not product:
            product = Product.objects.filter(article=product_id).first()
        
        # Продолжаем обработку товара...
        # (остальной код обработки товара)
        return {'success': True, 'offer_id': product_id}
    
    for idx, offer_elem in enumerate(offers):
        # Каждое предложение обрабатывается в отдельной транзакции с retry
        product_id = None
        # Используем retry логику для обработки ошибок "database is locked"
        max_retries = 3
        processed_successfully = False
        
        for attempt in range(max_retries):
            try:
                with transaction.atomic():
                    # Ищем Ид товара
                    product_id_elem = None
                    if namespace:
                        product_id_elem = offer_elem.find(f'{{{namespace}}}Ид')
                    if product_id_elem is None:
                        product_id_elem = offer_elem.find('.//Ид')
                    if product_id_elem is None and 'catalog' in namespaces:
                        try:
                            product_id_elem = offer_elem.find('catalog:Ид', namespaces)
                        except (KeyError, ValueError):
                            pass
                    
                    if product_id_elem is None or not product_id_elem.text:
                        if idx < 5:
                            logger.warning(f"Предложение #{idx+1}: не найден Ид товара")
                        continue
                    
                    product_id = product_id_elem.text.strip()
                    
                    # ВАЖНО: В CommerceML 2.0 Ид может быть составным: "uuid#характеристика".
                    # Например: "14393176-aa13-4ac2-8095-1a5459b743c7#a1f57d8f-cc9a-11eb-80d8-00155d01d802"
                    # ВАЖНО: Используем ПОЛНЫЙ Ид (включая часть после #) как external_id.
                    # Это гарантирует, что каждое предложение с уникальным полным Ид создаст отдельную карточку.
                    # Часть после # - это идентификатор характеристики, и она важна для различения товаров.
                    
                    # ВАЖНО: Логируем обработку каждого товара для диагностики (первые 100 и товары с артикулом 8-97086-338-2)
                    should_log = (
                        idx < 100 or 
                        '8-97086-338-2' in str(product_id) or 
                        '86491d95-6cf4-44be-969c-e7f53c1bdb64' in str(product_id)
                    )
                    if should_log:
                        # Извлекаем base_id только для логирования
                        product_base_id = product_id.split('#', 1)[0].strip() if '#' in product_id else product_id
                        logger.info(f"🔄 Обработка предложения #{idx+1} в offers.xml: ПОЛНЫЙ Ид={product_id}, base_id={product_base_id}")
                    
                    # ВАЖНО: Извлекаем артикул из характеристик товара в offers.xml
                    # Ищем элемент ХарактеристикиТовара или ЗначенияСвойства
                    article_from_xml = None
                    characteristics_elem = None
                    if namespace:
                        characteristics_elem = offer_elem.find(f'.//{{{namespace}}}ХарактеристикиТовара')
                    if characteristics_elem is None:
                        characteristics_elem = offer_elem.find('.//ХарактеристикиТовара')
                    if characteristics_elem is None and 'catalog' in namespaces:
                        try:
                            characteristics_elem = offer_elem.find('.//catalog:ХарактеристикиТовара', namespaces)
                        except (KeyError, ValueError):
                            pass
                    
                    if characteristics_elem is not None:
                        # Ищем Артикул1 в характеристиках
                        for char_elem in characteristics_elem.findall('.//*'):
                            char_name = None
                            char_value = None
                            
                            # Ищем название характеристики
                            name_elem = None
                            if namespace:
                                name_elem = char_elem.find(f'{{{namespace}}}Наименование')
                            if name_elem is None:
                                name_elem = char_elem.find('Наименование')
                            if name_elem is not None and name_elem.text:
                                char_name = name_elem.text.strip().lower()
                            
                            # Ищем значение характеристики
                            value_elem = None
                            if namespace:
                                value_elem = char_elem.find(f'{{{namespace}}}Значение')
                            if value_elem is None:
                                value_elem = char_elem.find('Значение')
                            if value_elem is not None and value_elem.text:
                                char_value = value_elem.text.strip()
                            
                            # Проверяем, является ли это Артикул1
                            if char_name and char_value:
                                if char_name in ['артикул1', 'артикул 1', 'article1', 'article 1']:
                                    article_from_xml = char_value
                                    if idx < 10:
                                        logger.info(f"Найден артикул в XML для товара {product_id}: {article_from_xml}")
                                    break
                    
                    # Если не нашли в характеристиках, пробуем в ЗначенияСвойства
                    if not article_from_xml:
                        properties_elem = None
                        if namespace:
                            properties_elem = offer_elem.find(f'.//{{{namespace}}}ЗначенияСвойства')
                        if properties_elem is None:
                            properties_elem = offer_elem.find('.//ЗначенияСвойства')
                        if properties_elem is not None:
                            # Ищем свойство с Ид = Артикул1
                            # Обычно Ид свойства для Артикул1: bbd40f55-aa4e-11ea-ba83-e0d55e9e70f8
                            for prop_elem in properties_elem.findall('.//*'):
                                prop_id = None
                                prop_value = None
                                
                                # Ищем Ид свойства
                                id_elem = None
                                if namespace:
                                    id_elem = prop_elem.find(f'{{{namespace}}}Ид')
                                if id_elem is None:
                                    id_elem = prop_elem.find('Ид')
                                if id_elem is not None and id_elem.text:
                                    prop_id = id_elem.text.strip()
                                
                                # Ищем значение свойства
                                value_elem = None
                                if namespace:
                                    value_elem = prop_elem.find(f'{{{namespace}}}Значение')
                                if value_elem is None:
                                    value_elem = prop_elem.find('Значение')
                                if value_elem is not None and value_elem.text:
                                    prop_value = value_elem.text.strip()
                                
                                # Проверяем, является ли это Артикул1 (по Ид или по значению)
                                if prop_id == 'bbd40f55-aa4e-11ea-ba83-e0d55e9e70f8' or (prop_value and prop_value and len(prop_value) > 3):
                                    # Если это похоже на артикул (содержит цифры и дефисы), используем его
                                    if prop_value and ('-' in prop_value or prop_value.replace('-', '').replace('.', '').isdigit()):
                                        article_from_xml = prop_value
                                        if idx < 10:
                                            logger.info(f"Найден артикул в ЗначенияСвойства для товара {product_id}: {article_from_xml}")
                                        break
                    
                    # ВАЖНО: Логируем поиск товара для диагностики (особенно для товара 8-97086-338-2 и 22680-AD210)
                    should_log_search = (
                        '86491d95-6cf4-44be-969c-e7f53c1bdb64' in str(product_id) or
                        article_from_xml == '8-97086-338-2' or
                        product_id == '8-97086-338-2' or
                        article_from_xml == '22680-AD210' or
                        '22680-AD210' in str(product_id) or
                        idx < 10
                    )
                    
                    # ВАЖНО: Для схемы "1 предложение = 1 карточка" ищем товар ТОЛЬКО по точному external_id.
                    # Используем ПОЛНЫЙ Ид (включая часть после #), например:
                    # "14393176-aa13-4ac2-8095-1a5459b743c7#a1f57d8f-cc9a-11eb-80d8-00155d01d802"
                    # Если не найден - создаём новый товар, игнорируя поиск по base_id/артикулу.
                    # Это гарантирует, что каждое предложение с уникальным полным Ид создаст отдельную карточку.
                    product = Product.objects.filter(
                        external_id=product_id,  # ВАЖНО: Используем ПОЛНЫЙ Ид, включая часть после #
                        catalog_type=catalog_type
                    ).first()
                    
                    if should_log_search:
                        if product:
                            logger.info(f"🔍 [ПОИСК ТОВАРА] Товар найден по ТОЧНОМУ external_id в каталоге {catalog_type}: Ид={product_id}, артикул={product.article}")
                        else:
                            logger.warning(f"🔍 [ПОИСК ТОВАРА] Товар НЕ найден по ТОЧНОМУ external_id в каталоге {catalog_type}: Ид={product_id}, артикул из XML={article_from_xml}. Будет создан новый товар.")
                    
                    # ВАЖНО: Логируем статистику для первых 100 товаров, чтобы понять паттерн
                    if idx < 100 and not product:
                        logger.info(f"📊 [СТАТИСТИКА] Предложение #{idx+1}: Ид={product_id}, артикул={article_from_xml}, товар НЕ найден - будет создан")
                    elif idx < 100 and product:
                        logger.info(f"📊 [СТАТИСТИКА] Предложение #{idx+1}: Ид={product_id}, артикул={article_from_xml}, товар НАЙДЕН (ID={product.id})")
                    
                    # Если не нашли в нужном каталоге, проверяем, есть ли в другом (для создания копии)
                    existing_product = None
                    if not product:
                        existing_product = Product.objects.filter(
                            external_id=product_id
                        ).first()
                        if existing_product and idx < 10:
                            logger.info(f"Товар {product_id} найден в каталоге {existing_product.catalog_type}, но нужен {catalog_type}. Будет создана копия.")
                    
                    # Если товар не найден в нужном каталоге, но найден в другом - создаем копию
                    if not product and existing_product:
                        # Создаем новый товар в нужном каталоге на основе найденного
                        # ВАЖНО: Используем ПОЛНЫЙ product_id как external_id (не existing_product.external_id),
                        # чтобы каждый каталог имел товар с правильным идентификатором из offers.xml
                        product_external_id = product_id.strip() if product_id and product_id.strip() else None
                        product = Product(
                            external_id=product_external_id,
                            article=existing_product.article or '',
                            name=existing_product.name or '',
                            brand=existing_product.brand or '',
                            category=existing_product.category,
                            description=existing_product.description or '',
                            short_description=existing_product.short_description or '',
                            applicability=existing_product.applicability or '',
                            cross_numbers=existing_product.cross_numbers or '',
                            characteristics=existing_product.characteristics or '',
                            farpost_url=existing_product.farpost_url or '',
                            condition=existing_product.condition or 'new',
                            catalog_type=catalog_type,
                            is_active=False,  # Будет активирован после обновления цены/остатка
                        )
                        # Устанавливаем цену в зависимости от типа каталога
                        if catalog_type == 'wholesale':
                            product.wholesale_price = existing_product.wholesale_price or existing_product.price
                            product.price = existing_product.price
                        else:
                            product.price = existing_product.price
                            product.wholesale_price = existing_product.wholesale_price
                        save_with_retry(product)
                        # ВАЖНО: НЕ копируем изображения - оптовые товары используют изображения розничных аналогов
                        # через методы get_main_image() и get_all_images() в модели Product
                        if idx < 5:
                            logger.info(f"Создан товар в каталоге {catalog_type} на основе товара из другого каталога: {product_id}")
                
                # ВАЖНО: Если товар найден, обновляем его название из offers.xml (если оно есть)
                # Это гарантирует, что название всегда синхронизировано с 1С
                if product:
                    # Пытаемся получить название из предложения
                    offer_name = None
                    try:
                        if namespace:
                            name_elem = offer_elem.find(f'.//{{{namespace}}}Наименование')
                        else:
                            name_elem = offer_elem.find('.//Наименование')
                        if name_elem is not None and name_elem.text:
                            offer_name = name_elem.text.strip()
                    except Exception:
                        offer_name = None
                    
                    # Приводим название к «чистому» виду так же, как при импорте из import.xml
                    if offer_name:
                        try:
                            import re
                            clean_name = offer_name
                            clean_name = re.sub(r',+', ',', clean_name)
                            clean_name = re.sub(r'\s+', ' ', clean_name)
                            clean_name = re.sub(r'\(\s*,', '(', clean_name)
                            clean_name = re.sub(r',\s*\)', ')', clean_name)
                            clean_name = re.sub(r'\(\s*\)', '', clean_name)
                            clean_name = re.sub(r',\s*,', ',', clean_name)
                            clean_name = clean_name.strip(' ,()')
                            offer_name = clean_name
                        except Exception:
                            pass
                    
                    # Если название найдено в offers.xml и отличается от текущего - обновляем
                    if offer_name and offer_name != product.name:
                        old_name = product.name or ''
                        product.name = offer_name
                        if idx < 10:
                            logger.info(
                                f"✓ Обновлено название товара {product_id} (артикул: {product.article}): "
                                f"'{old_name[:50]}' → '{offer_name[:50]}'"
                            )
                
                if not product:
                    # Товар не найден ни в одном каталоге и не был создан из import.xml.
                    # Для схемы 1 предложение = 1 карточка создаём НОВЫЙ товар напрямую из offers.xml.
                    if idx < 50:
                        logger.warning(
                            f"⚠ Товар с Ид {product_id} не найден в базе (catalog_type={catalog_type}). "
                            f"Создаём новый товар напрямую из offers.xml"
                        )
                    # Пытаемся получить человекочитаемое имя товара из предложения
                    offer_name = None
                    try:
                        if namespace:
                            name_elem = offer_elem.find(f'.//{{{namespace}}}Наименование')
                        else:
                            name_elem = offer_elem.find('.//Наименование')
                        if name_elem is not None and name_elem.text:
                            offer_name = name_elem.text.strip()
                    except Exception:
                        offer_name = None
                    
                    # Приводим название к «чистому» виду так же, как при импорте из import.xml
                    # (убираем лишние запятые, пробелы, пустые скобки и т.п.), чтобы не было дублей
                    # с «сырым» и отформатированным вариантом одного и того же названия.
                    if offer_name:
                        try:
                            import re
                            clean_name = offer_name
                            clean_name = re.sub(r',+', ',', clean_name)
                            clean_name = re.sub(r'\s+', ' ', clean_name)
                            clean_name = re.sub(r'\(\s*,', '(', clean_name)
                            clean_name = re.sub(r',\s*\)', ')', clean_name)
                            clean_name = re.sub(r'\(\s*\)', '', clean_name)
                            clean_name = re.sub(r',\s*,', ',', clean_name)
                            clean_name = clean_name.strip(' ,()')
                            offer_name = clean_name
                        except Exception:
                            # При любой ошибке просто используем исходное offer_name
                            pass
                    # Если имени нет, используем артикул или Ид
                    if not offer_name:
                        offer_name = article_from_xml or product_id or 'Товар из offers.xml'

                    # Определяем категорию по названию товара
                    category = None
                    if offer_name:
                        try:
                            from .services import get_category_for_product
                            category = get_category_for_product(offer_name, use_db_subcategories=True)
                        except Exception:
                            pass
                    
                    # Если категория не найдена, используем первую активную корневую категорию
                    if not category:
                        try:
                            from .models import Category
                            category = Category.objects.filter(parent=None, is_active=True).first()
                        except Exception:
                            pass

                    # ВАЖНО: Используем ПОЛНЫЙ product_id (включая часть после #) как external_id
                    # Это гарантирует уникальность каждого товара по полному идентификатору из 1С
                    product_external_id = product_id.strip() if product_id and product_id.strip() else None
                    product = Product(
                        external_id=product_external_id,  # Полный Ид: "uuid#characteristic_id"
                        article=article_from_xml or '',
                        name=offer_name,
                        brand='',
                        category=category,
                        description='',
                        short_description='',
                        applicability='',
                        cross_numbers='',
                        characteristics='',
                        farpost_url='',
                        condition='new',
                        catalog_type=catalog_type,
                        quantity=0,
                        availability='out_of_stock',
                        is_active=False,  # Будет активирован после обновления цены/остатка
                    )
                    save_with_retry(product)
                    # ВАЖНО: Увеличиваем счетчики сразу после создания товара
                    processed_count += 1
                    created_count += 1
                    # ВАЖНО: Помечаем товар как только что созданный, чтобы не увеличивать updated_count
                    product._just_created = True
                    # ВАЖНО: Логируем ВСЕ создания товаров (не только первые 50), чтобы видеть реальную статистику
                    logger.info(
                        f"✅ Создан новый товар из offers.xml (#{idx+1}): external_id={product_external_id}, "
                        f"article={product.article}, name={product.name[:80]}, catalog_type={catalog_type}, "
                        f"created_count={created_count}"
                    )
                    # Добавляем external_id в список обработанных
                    if product.external_id:
                        processed_external_ids.add(str(product.external_id).strip())
                    elif product_id:
                        processed_external_ids.add(str(product_id).strip())
                
                # ВАЖНО: Проверяем, что товар найден перед обновлением количества
                # Эта проверка будет выполнена позже, после извлечения количества из XML
                
                # Обновляем цену из предложений (приоритет - цены из offers.xml)
                # В offers.xml может быть несколько типов цен:
                # f6708032-0bd5-11f1-811f-00155d01d802 - розничная цена
                # b12f44c0-1208-11f1-811f-00155d01d802 - оптовая цена
                
                # Определяем ID типов цен
                RETAIL_PRICE_TYPE_ID = 'f6708032-0bd5-11f1-811f-00155d01d802'
                WHOLESALE_PRICE_TYPE_ID = 'b12f44c0-1208-11f1-811f-00155d01d802'
                
                # Ищем все цены в предложении
                prices_elem = None
                if namespace:
                    prices_elem = offer_elem.find(f'.//{{{namespace}}}Цены')
                if prices_elem is None:
                    prices_elem = offer_elem.find('.//Цены')
                if prices_elem is None and 'catalog' in namespaces:
                    try:
                        prices_elem = offer_elem.find('.//catalog:Цены', namespaces)
                    except (KeyError, ValueError):
                        pass
                
                price = None
                if prices_elem is not None:
                    # Ищем все элементы Цена
                    price_elems = []
                    if namespace:
                        price_elems = prices_elem.findall(f'{{{namespace}}}Цена')
                    if not price_elems:
                        price_elems = prices_elem.findall('Цена')
                    if not price_elems and 'catalog' in namespaces:
                        try:
                            price_elems = prices_elem.findall('catalog:Цена', namespaces)
                        except (KeyError, ValueError):
                            pass
                    
                    # Ищем нужную цену по типу каталога
                    for price_elem in price_elems:
                        # Ищем ИдТипаЦены
                        price_type_id_elem = None
                        if namespace:
                            price_type_id_elem = price_elem.find(f'{{{namespace}}}ИдТипаЦены')
                        if price_type_id_elem is None:
                            price_type_id_elem = price_elem.find('ИдТипаЦены')
                        if price_type_id_elem is None and 'catalog' in namespaces:
                            try:
                                price_type_id_elem = price_elem.find('catalog:ИдТипаЦены', namespaces)
                            except (KeyError, ValueError):
                                pass
                
                        if price_type_id_elem is not None and price_type_id_elem.text:
                            price_type_id = price_type_id_elem.text.strip()
                            
                            # Проверяем, подходит ли эта цена для текущего типа каталога
                            is_correct_price_type = False
                            if catalog_type == 'wholesale':
                                # Для оптового каталога нужна оптовая цена
                                is_correct_price_type = (price_type_id == WHOLESALE_PRICE_TYPE_ID)
                            else:
                                # Для розничного каталога нужна розничная цена
                                is_correct_price_type = (price_type_id == RETAIL_PRICE_TYPE_ID)
                            
                            if is_correct_price_type:
                                # Ищем ЦенаЗаЕдиницу
                                price_value_elem = None
                                if namespace:
                                    price_value_elem = price_elem.find(f'{{{namespace}}}ЦенаЗаЕдиницу')
                                if price_value_elem is None:
                                    price_value_elem = price_elem.find('ЦенаЗаЕдиницу')
                                if price_value_elem is None and 'catalog' in namespaces:
                                    try:
                                        price_value_elem = price_elem.find('catalog:ЦенаЗаЕдиницу', namespaces)
                                    except (KeyError, ValueError):
                                        pass
                                
                                if price_value_elem is not None and price_value_elem.text:
                                    try:
                                        price_str = price_value_elem.text.strip().replace(',', '.').replace(' ', '').replace('\xa0', '')
                                        if price_str:
                                            price = float(price_str)
                                            if price > 0:
                                                # Для оптового каталога обновляем wholesale_price, для розничного - price
                                                if catalog_type == 'wholesale':
                                                    product.wholesale_price = price
                                                    if idx < 10:
                                                        logger.info(f"✓ Обновлена оптовая цена для товара {product_id}: {price} (тип цены: {price_type_id})")
                                                else:
                                                    product.price = price
                                                    product._price_updated = True  # Флаг для сохранения
                                                    if idx < 10:
                                                        logger.info(f"✓ Обновлена розничная цена для товара {product_id}: {price} (тип цены: {price_type_id})")
                                                # Видимость задаётся только блоком остатков ниже (не держать карточку «под заказ» при quantity=0)
                                                break  # Нашли нужную цену, выходим из цикла
                                    except (ValueError, AttributeError, TypeError) as e:
                                        if idx < 5:
                                            logger.warning(f"Не удалось распарсить цену для товара {product_id}: {price_value_elem.text}, ошибка: {e}")
                
                # Если не нашли цену по типу, пробуем взять нужную цену (fallback)
                # ВАЖНО: Для оптового каталога ищем оптовую цену, для розничного - розничную
                if price is None or price == 0:
                    if prices_elem is not None:
                        price_elems = []
                        if namespace:
                            price_elems = prices_elem.findall(f'{{{namespace}}}Цена')
                        if not price_elems:
                            price_elems = prices_elem.findall('Цена')
                        if not price_elems and 'catalog' in namespaces:
                            try:
                                price_elems = prices_elem.findall('catalog:Цена', namespaces)
                            except (KeyError, ValueError):
                                pass
                        
                        # Сначала пытаемся найти нужный тип цены (оптовая для оптового каталога, розничная для розничного)
                        for price_elem in price_elems:
                            price_type_id_elem = None
                            if namespace:
                                price_type_id_elem = price_elem.find(f'{{{namespace}}}ИдТипаЦены')
                            if price_type_id_elem is None:
                                price_type_id_elem = price_elem.find('ИдТипаЦены')
                            if price_type_id_elem is None and 'catalog' in namespaces:
                                try:
                                    price_type_id_elem = price_elem.find('catalog:ИдТипаЦены', namespaces)
                                except (KeyError, ValueError):
                                    pass
                            
                            if price_type_id_elem is not None and price_type_id_elem.text:
                                price_type_id = price_type_id_elem.text.strip()
                                # Проверяем, подходит ли эта цена для текущего типа каталога
                                is_correct_price_type = False
                                if catalog_type == 'wholesale':
                                    is_correct_price_type = (price_type_id == WHOLESALE_PRICE_TYPE_ID)
                                else:
                                    is_correct_price_type = (price_type_id == RETAIL_PRICE_TYPE_ID)
                                
                                if is_correct_price_type:
                                    price_value_elem = None
                                    if namespace:
                                        price_value_elem = price_elem.find(f'{{{namespace}}}ЦенаЗаЕдиницу')
                                    if price_value_elem is None:
                                        price_value_elem = price_elem.find('ЦенаЗаЕдиницу')
                                    if price_value_elem is None and 'catalog' in namespaces:
                                        try:
                                            price_value_elem = price_elem.find('catalog:ЦенаЗаЕдиницу', namespaces)
                                        except (KeyError, ValueError):
                                            pass
                                    
                                    if price_value_elem is not None and price_value_elem.text:
                                        try:
                                            price_str = price_value_elem.text.strip().replace(',', '.').replace(' ', '').replace('\xa0', '')
                                            if price_str:
                                                price = float(price_str)
                                                if price > 0:
                                                    # Для оптового каталога обновляем wholesale_price, для розничного - price
                                                    if catalog_type == 'wholesale':
                                                        product.wholesale_price = price
                                                        if idx < 5:
                                                            logger.info(f"Обновлена оптовая цена (fallback по типу) для товара {product_id}: {price}")
                                                    else:
                                                        product.price = price
                                                        if idx < 5:
                                                            logger.info(f"Обновлена розничная цена (fallback по типу) для товара {product_id}: {price}")
                                                    break
                                        except (ValueError, AttributeError, TypeError):
                                            pass
                        
                        # Если все еще не нашли, берем первую ненулевую цену (последний fallback)
                        if (price is None or price == 0) and catalog_type == 'wholesale':
                            # Для оптового каталога в крайнем случае берем любую цену, но логируем
                            for price_elem in price_elems:
                                price_value_elem = None
                                if namespace:
                                    price_value_elem = price_elem.find(f'{{{namespace}}}ЦенаЗаЕдиницу')
                                if price_value_elem is None:
                                    price_value_elem = price_elem.find('ЦенаЗаЕдиницу')
                                if price_value_elem is None and 'catalog' in namespaces:
                                    try:
                                        price_value_elem = price_elem.find('catalog:ЦенаЗаЕдиницу', namespaces)
                                    except (KeyError, ValueError):
                                        pass
                                
                                if price_value_elem is not None and price_value_elem.text:
                                    try:
                                        price_str = price_value_elem.text.strip().replace(',', '.').replace(' ', '').replace('\xa0', '')
                                        if price_str:
                                            price = float(price_str)
                                            if price > 0:
                                                product.wholesale_price = price
                                                if idx < 5:
                                                    logger.warning(f"⚠ Обновлена оптовая цена (fallback - любая цена) для товара {product_id}: {price}")
                                                break
                                    except (ValueError, AttributeError, TypeError):
                                        pass
                
                # ВАЖНО: Обновляем остаток из offers.xml
                # Количество может быть в:
                # 1. <Количество>268</Количество> или <Количество>0</Количество>
                # 2. <Склад КоличествоНаСкладе="268"/> или <Склад КоличествоНаСкладе="0"/>
                # ВАЖНО: Количество = 0 - это валидное значение! Товар должен быть скрыт.
                quantity = None
                quantity_elem = None
                found_quantity_in_xml = False  # Флаг, что количество найдено в XML
                
                # Вариант 1: Ищем элемент <Количество> (используем findall для поиска всех вложенных элементов)
                # ВАЖНО: Может быть несколько элементов <Количество>, суммируем их
                quantity_elems = []
                if namespace:
                    quantity_elems = offer_elem.findall(f'.//{{{namespace}}}Количество')
                    if idx < 10:
                        logger.debug(f"Поиск <Количество> с namespace '{namespace}': найдено {len(quantity_elems)} элементов")
                if not quantity_elems:
                    quantity_elems = offer_elem.findall('.//Количество')
                    if idx < 10:
                        logger.debug(f"Поиск <Количество> без namespace: найдено {len(quantity_elems)} элементов")
                if not quantity_elems and 'catalog' in namespaces:
                    try:
                        quantity_elems = offer_elem.findall('.//catalog:Количество', namespaces)
                        if idx < 10:
                            logger.debug(f"Поиск <Количество> с префиксом catalog:: найдено {len(quantity_elems)} элементов")
                    except (KeyError, ValueError):
                        pass
                
                # ВАЖНО: Если не нашли элементы, логируем структуру XML для отладки
                if not quantity_elems and idx < 10:
                    # Пробуем найти любые элементы с похожими названиями
                    all_elems = offer_elem.findall('.//*')
                    qty_like_elems = [e for e in all_elems if e.tag and ('количество' in e.tag.lower() or 'quantity' in e.tag.lower())]
                    if qty_like_elems:
                        logger.warning(f"⚠ Найдены похожие элементы для товара {product_id}: {[e.tag for e in qty_like_elems[:5]]}")
                    else:
                        logger.warning(f"⚠ Элемент <Количество> не найден для товара {product_id}. Доступные элементы: {[e.tag for e in all_elems[:10] if e.tag]}")
                
                # Суммируем количество из всех элементов <Количество>
                # ВАЖНО: Если в XML указано количество = 0, это валидное значение (товар без остатка)
                total_quantity_from_elems = None
                found_quantity_in_xml = False
                for qty_elem in quantity_elems:
                    if qty_elem is not None and qty_elem.text is not None:
                        # ВАЖНО: Проверяем даже пустую строку или "0" - это валидное значение
                        qty_text = qty_elem.text.strip()
                        try:
                            qty_value = int(float(qty_text.replace(',', '.')))
                            if total_quantity_from_elems is None:
                                total_quantity_from_elems = 0
                            total_quantity_from_elems += qty_value
                            found_quantity_in_xml = True
                            if idx < 10 or qty_value == 0:  # Логируем больше товаров и обязательно товары с количеством = 0
                                logger.info(f"Найдено количество в элементе <Количество> для товара {product_id}: {qty_value} (текст: '{qty_text}')")
                        except (ValueError, AttributeError) as e:
                            if idx < 10:
                                logger.warning(f"Не удалось распарсить остаток из <Количество> для товара {product_id}: '{qty_elem.text}', ошибка: {e}")
                    elif qty_elem is not None and qty_elem.text == '':
                        # Пустая строка - это тоже 0
                        if total_quantity_from_elems is None:
                            total_quantity_from_elems = 0
                        found_quantity_in_xml = True
                        if idx < 10:
                            logger.info(f"Найдено пустое количество в элементе <Количество> для товара {product_id} - считаем как 0")
                
                if found_quantity_in_xml:
                    # Количество найдено в XML (даже если = 0) - используем его
                    quantity = total_quantity_from_elems if total_quantity_from_elems is not None else 0
                    # ВАЖНО: Логируем ВСЕ товары с количеством = 0 для диагностики
                    # ВАЖНО: quantity = 0 - это валидное значение! Товар должен быть скрыт.
                    should_log_qty = (
                        idx < 10 or 
                        quantity == 0 or 
                        (product and '8-97086-338-2' in str(product.article)) or
                        article_from_xml == '8-97086-338-2' or
                        '86491d95-6cf4-44be-969c-e7f53c1bdb64' in str(product_id) or
                        article_from_xml == '22680-AD210' or
                        '22680-AD210' in str(product_id)
                    )
                    if should_log_qty:
                        logger.info(f"✓ Общее количество из элементов <Количество> для товара {product_id} (артикул: {product.article if product else 'N/A'}, артикул из XML: {article_from_xml}): {quantity} (было: {product.quantity if product else 'N/A'}), found_quantity_in_xml={found_quantity_in_xml}")
                    # ВАЖНО: found_quantity_in_xml уже установлен в True выше, не нужно устанавливать снова
                
                # Вариант 2: Если не нашли в элементе, ищем в атрибуте <Склад КоличествоНаСкладе="..."/>
                # ВАЖНО: Может быть несколько складов, нужно суммировать количество со всех складов
                # ВАЖНО: Проверяем quantity is None, чтобы не перезаписать количество, найденное в <Количество>
                if not found_quantity_in_xml or quantity is None:
                    warehouse_elems = []
                    if namespace:
                        warehouse_elems = offer_elem.findall(f'.//{{{namespace}}}Склад')
                    if not warehouse_elems:
                        warehouse_elems = offer_elem.findall('.//Склад')
                    if not warehouse_elems and 'catalog' in namespaces:
                        try:
                            warehouse_elems = offer_elem.findall('.//catalog:Склад', namespaces)
                        except (KeyError, ValueError):
                            pass
                    
                    # Суммируем количество со всех складов
                    # ВАЖНО: Если в XML указано количество = 0, это валидное значение (товар без остатка)
                    total_warehouse_quantity = None
                    found_warehouse_quantity = False
                    for warehouse_elem in warehouse_elems:
                        # Ищем атрибут КоличествоНаСкладе
                        quantity_attr = warehouse_elem.get('КоличествоНаСкладе')
                        if not quantity_attr:
                            # Пробуем английское название атрибута
                            quantity_attr = warehouse_elem.get('QuantityInStock')
                        
                        if quantity_attr:
                            try:
                                warehouse_qty = int(float(str(quantity_attr).strip().replace(',', '.')))
                                if total_warehouse_quantity is None:
                                    total_warehouse_quantity = 0
                                total_warehouse_quantity += warehouse_qty
                                found_warehouse_quantity = True
                                if idx < 5:
                                    logger.info(f"Найдено количество на складе для товара {product_id}: {warehouse_qty} (всего складов: {len(warehouse_elems)})")
                            except (ValueError, AttributeError) as e:
                                if idx < 5:
                                    logger.warning(f"Не удалось распарсить остаток из атрибута Склад для товара {product_id}: {quantity_attr}, ошибка: {e}")
                    
                    if found_warehouse_quantity:
                        # Количество найдено в XML (даже если = 0) - используем его
                        quantity = total_warehouse_quantity if total_warehouse_quantity is not None else 0
                        found_quantity_in_xml = True  # Отмечаем, что количество найдено
                        # ВАЖНО: Логируем ВСЕ товары с количеством = 0 для диагностики
                        should_log_warehouse = (
                            idx < 10 or 
                            quantity == 0 or 
                            (product and '8-97086-338-2' in str(product.article)) or
                            article_from_xml == '8-97086-338-2' or
                            '86491d95-6cf4-44be-969c-e7f53c1bdb64' in str(product_id)
                        )
                        if should_log_warehouse:
                            logger.info(f"✓ Общее количество со всех складов для товара {product_id} (артикул: {product.article if product else 'N/A'}, артикул из XML: {article_from_xml}): {quantity} (было: {product.quantity if product else 'N/A'}), found_quantity_in_xml={found_quantity_in_xml}")
                
                # Обновляем количество и наличие ТОЛЬКО если товар найден
                if not product:
                    if idx < 10:
                        logger.warning(f"⚠ Товар {product_id} не найден, пропускаем обновление количества. found_quantity_in_xml={found_quantity_in_xml}, quantity={quantity}")
                    continue
                
                if found_quantity_in_xml:
                    # Если количество найдено в XML (даже если 0) — просто устанавливаем его,
                    # и определяем активность ТОЛЬКО по количеству (без проверки цены).
                    if quantity is None:
                        quantity = 0
                    product.quantity = quantity
                    product.availability = 'in_stock' if quantity > 0 else 'out_of_stock'
                    product.is_active = True
                    # Сохраняем товар после обновления активности
                    update_fields = ['quantity', 'availability', 'is_active', 'name']
                    if catalog_type == 'wholesale':
                        update_fields.append('wholesale_price')
                    else:
                        update_fields.append('price')
                    save_with_retry(product, update_fields=update_fields)
                else:
                    # Если количество не найдено в XML — не трогаем существующее количество
                    # и определяем активность ТОЛЬКО по нему (цена не участвует).
                    existing_quantity = product.quantity or 0
                    product.availability = 'in_stock' if existing_quantity > 0 else 'out_of_stock'
                    product.is_active = True
                    save_with_retry(product, update_fields=['availability', 'is_active', 'name'])
                
                # ВАЖНО: НЕ переопределяем категорию при каждом обмене из offers.xml!
                # Категория должна устанавливаться только из import.xml
                # Переопределение категории приводит к тому, что товары попадают в неактивные категории
                # и потом скрываются
                # Категория обновляется ТОЛЬКО если текущая категория неактивна
                # ВАЖНО: Проверяем, что товар не находится в неактивной категории
                if product.category:
                    if not product.category.is_active:
                        from .services import get_category_for_product
                        # Только если категория неактивна, ищем активную
                        new_category = get_category_for_product(product.name, use_db_subcategories=True)
                        if new_category and new_category.is_active:
                            old_category = product.category
                            product.category = new_category
                            # Сохраняем категорию сразу
                            save_with_retry(product, update_fields=['category'])
                            # Логируем ВСЕ перемещения из неактивных категорий
                            should_log_category = (
                                idx < 10 or 
                                '8-97086-338-2' in str(product.article) or
                                article_from_xml == '8-97086-338-2' or
                                '86491d95-6cf4-44be-969c-e7f53c1bdb64' in str(product_id)
                            )
                            if should_log_category:
                                logger.warning(f"  ⚠ Товар {product_id} (артикул: {product.article}) был в неактивной категории '{old_category.name}', перемещен в активную '{new_category.name}'")
                        elif not new_category or not new_category.is_active:
                            # Ищем активную родительскую категорию
                            current_cat = product.category
                            while current_cat.parent:
                                if current_cat.parent.is_active:
                                    old_category = product.category
                                    product.category = current_cat.parent
                                    save_with_retry(product, update_fields=['category'])
                                    # Логируем ВСЕ перемещения в родительские категории
                                    should_log_category = (
                                        idx < 10 or 
                                        '8-97086-338-2' in str(product.article) or
                                        article_from_xml == '8-97086-338-2' or
                                        '86491d95-6cf4-44be-969c-e7f53c1bdb64' in str(product_id)
                                    )
                                    if should_log_category:
                                        logger.warning(f"  ⚠ Товар {product_id} (артикул: {product.article}) перемещен в активную родительскую категорию '{product.category.name}' (было: '{old_category.name}')")
                                    break
                                current_cat = current_cat.parent
                    # ВАЖНО: Дополнительная проверка - если категория стала неактивной после обновления
                    # (например, если категория была деактивирована в админке после последнего обмена)
                    elif not product.category.is_active:
                        # Это не должно происходить, но на всякий случай проверяем
                        logger.error(f"  ⚠ ОШИБКА: Товар {product_id} (артикул: {product.article}) находится в неактивной категории '{product.category.name}' после проверки!")
                
                save_with_retry(product)
                
                # ВАЖНО: Добавляем external_id в список обработанных для логики скрытия
                # Это предотвращает скрытие товаров из offers.xml при обработке import.xml
                if product.external_id:
                    processed_external_ids.add(str(product.external_id).strip())
                elif product_id:
                    # Если external_id не установлен, используем product_id из offers.xml
                    processed_external_ids.add(str(product_id).strip())
                
                # ВАЖНО: НЕ инвалидируем кеш при обновлении товаров из offers.xml
                # Это предотвращает изменение количества при каждом обновлении страницы
                # Кеш будет обновляться автоматически через 30 минут
                # Или при создании/удалении товаров из import.xml (force=True)
                
                processed_count += 1
                # ВАЖНО: Увеличиваем updated_count только если товар был найден (не создан)
                # Если товар был создан выше, updated_count не увеличиваем
                if not getattr(product, '_just_created', False):
                    updated_count += 1
                
                # Логируем успешное обновление для первых товаров
                if idx < 10:
                    current_price = product.price if catalog_type == 'retail' else product.wholesale_price
                    logger.info(f"✓ Товар обновлен: Ид={product_id}, название={product.name[:50]}, цена={current_price}, остаток={product.quantity}, активен={product.is_active}, каталог={catalog_type}, updated_count={updated_count}")
                
                # Успешно обработано - выходим из retry цикла
                processed_successfully = True
                break
                    
            except OperationalError as e:
                error_str = str(e).lower()
                if 'database is locked' in error_str or 'locked' in error_str:
                    if attempt < max_retries - 1:
                        # Экспоненциальная задержка: 0.1, 0.2, 0.4 секунд
                        wait_time = 0.1 * (2 ** attempt)
                        logger.warning(f"⚠ База данных заблокирована для предложения #{idx+1}, попытка {attempt+1}/{max_retries}, ждем {wait_time:.2f} сек...")
                        time.sleep(wait_time)
                        continue
                    else:
                        logger.error(f"✗ Не удалось обработать предложение #{idx+1} после {max_retries} попыток: database is locked")
                        errors.append({
                            'offer_id': product_id if product_id else f'offer_{idx}',
                            'error': 'database is locked'
                        })
                        break
                else:
                    # Другая ошибка - пробрасываем дальше
                    raise
                        
            except Exception as e:
                # Исключение при обработке предложения - транзакция автоматически откатывается
                error_msg = str(e)
                logger.error(f"✗ Исключение при обработке предложения #{idx+1}: {error_msg}", exc_info=True)
                errors.append({
                    'offer_id': product_id if product_id else f'offer_{idx}',
                    'error': error_msg
                })
                # Транзакция автоматически откатывается при исключении
                # Продолжаем обработку следующего предложения
                break  # Выходим из retry цикла при любой другой ошибке
    
    processing_time = (timezone.now() - start_time).total_seconds()
    request_ip = get_client_ip(request) if request else None
    
    logger.info("=" * 80)
    logger.info(f"📊 ИТОГИ ОБРАБОТКИ offers.xml для каталога {catalog_type}:")
    logger.info(f"📊 Обработано товаров: {processed_count}")
    logger.info(f"📊 Создано новых товаров: {created_count}")
    logger.info(f"📊 Обновлено товаров: {updated_count}")
    logger.info(f"📊 Ошибок: {len(errors)}")
    logger.info(f"📊 Уникальных external_id: {len(processed_external_ids)}")
    logger.info("=" * 80)
    
    # ВАЖНО: Статус 'success' только если товары действительно обработаны
    if processed_count == 0:
        status = 'failure'
        message = f'Файл {filename} обработан, но товары не были обновлены для каталога {catalog_type}'
    elif errors:
        status = 'partial'
        message = f'Обработано предложений из файла {filename} для каталога {catalog_type} (с ошибками)'
    else:
        status = 'success'
        message = f'Обработано предложений из файла {filename} для каталога {catalog_type}'
    
    # ВАЖНО: Проверяем существование таблицы SyncLog перед использованием
    from django.db import connection
    table_exists = False
    try:
        with connection.cursor() as cursor:
            if 'sqlite' in connection.vendor:
                cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='catalog_synclog'")
            else:
                cursor.execute("SELECT table_name FROM information_schema.tables WHERE table_name='catalog_synclog'")
            table_exists = cursor.fetchone() is not None
    except Exception:
        pass
    
    if table_exists:
        sync_log = SyncLog.objects.create(
            operation_type='file_upload',
            status=status,
            message=message,
            processed_count=processed_count,
            created_count=created_count,  # ВАЖНО: Используем реальное количество созданных товаров
            updated_count=updated_count,
            errors_count=len(errors),
            errors=errors,
            request_ip=request_ip,
            request_format='CommerceML 2 (offers)',
            filename=filename,
            processing_time=processing_time
        )
    
    logger.info(f"Обработка предложений завершена: обработано {processed_count}, создано {created_count}, обновлено {updated_count}, ошибок {len(errors)}")
    
    return {
        'status': 'success',
        'processed': processed_count,
        'created': 0,
        'updated': updated_count,
        'errors': len(errors),
        'processed_external_ids': processed_external_ids.copy()  # Сохраняем для возможного использования
    }


def _build_import_category_matcher():
    """Загружает категории один раз для быстрого import.xml."""
    default = Category.objects.filter(parent__isnull=True, is_active=True).order_by('id').first()
    matchers = []
    for cat in Category.objects.filter(is_active=True, parent__isnull=False):
        name_kw = (cat.name or '').strip().lower()
        if name_kw:
            matchers.append((len(name_kw), name_kw, cat))
        try:
            for kw in cat.get_keywords_list():
                kw_l = (kw or '').strip().lower()
                if kw_l:
                    matchers.append((len(kw_l), kw_l, cat))
        except Exception:
            pass
    matchers.sort(key=lambda x: x[0], reverse=True)
    return default, matchers


def _import_category_for_name(name, default_cat, matchers, cache):
    key = (name or '')[:100].lower()
    if key in cache:
        return cache[key]
    nl = (name or '').lower()
    for _ln, kw, cat in matchers:
        if kw in nl:
            cache[key] = cat
            return cat
    cache[key] = default_cat
    return default_cat


def _import_slug_for_product(external_id, catalog_type, existing_slugs):
    from .models import transliterate_slug
    base = transliterate_slug(f"{catalog_type}-{external_id}".replace('#', '-'))[:480]
    slug = base
    n = 1
    while slug in existing_slugs:
        slug = f"{base}-{n}"[:500]
        n += 1
    existing_slugs.add(slug)
    return slug


def _format_import_characteristics(product_data):
    parts = []
    for c in product_data.get('characteristics') or []:
        if isinstance(c, dict):
            n = (c.get('name') or '').strip()
            v = (c.get('value') or '').strip()
            if n and v:
                parts.append(f"{n}: {v}")
    return '\n'.join(parts)


def bulk_ensure_missing_import_products(products_data, catalog_type, batch_size=500):
    """
    Быстрый import.xml: создаёт только отсутствующие оптовые карточки (qty=0, видимы в опте).
    Розничные карточки создаются из offers.xml при наличии на складе.
    """
    existing_ids = set(
        Product.objects.filter(catalog_type=catalog_type)
        .exclude(external_id__isnull=True)
        .exclude(external_id='')
        .values_list('external_id', flat=True)
    )

    default_cat, cat_matchers = _build_import_category_matcher()
    category_cache = {}
    existing_slugs = set(Product.objects.values_list('slug', flat=True))

    to_create = []
    created = 0
    skipped_existing = 0
    errors = []
    seen_in_file = set()

    for pd in products_data:
        ext_id = _get_full_external_id_from_product_data(pd)
        if not ext_id:
            errors.append({'sku': pd.get('sku'), 'error': 'нет external_id'})
            continue
        if ext_id in seen_in_file:
            continue
        seen_in_file.add(ext_id)

        if ext_id in existing_ids:
            skipped_existing += 1
            continue

        name = (pd.get('name') or '').strip()
        if not name:
            errors.append({'external_id': ext_id, 'error': 'нет названия'})
            continue

        article = (pd.get('article') or pd.get('supplier_article') or '').strip()
        supplier_article = (pd.get('supplier_article') or article or '').strip()
        brand = (pd.get('brand') or '').strip()
        cross = pd.get('cross_numbers') or []
        if isinstance(cross, list):
            cross_text = ', '.join(str(x).strip() for x in cross if str(x).strip())
        else:
            cross_text = str(cross).strip()

        category = _import_category_for_name(name, default_cat, cat_matchers, category_cache)
        slug = _import_slug_for_product(ext_id, catalog_type, existing_slugs)

        to_create.append(Product(
            external_id=ext_id,
            name=name[:500],
            slug=slug,
            article=article,
            # Артикул1 из import.xml — как у offers (колонка «Артикул» в опте)
            supplier_article=supplier_article,
            brand=brand,
            category=category,
            catalog_type=catalog_type,
            quantity=0,
            availability='out_of_stock',
            is_active=True,
            cross_numbers=cross_text,
            characteristics=_format_import_characteristics(pd),
        ))
        existing_ids.add(ext_id)

        if len(to_create) >= batch_size:
            with transaction.atomic():
                Product.objects.bulk_create(to_create, batch_size=batch_size)
            created += len(to_create)
            logger.info(f"[import fast/{catalog_type}] создано {created} новых карточек...")
            to_create = []

    if to_create:
        with transaction.atomic():
            Product.objects.bulk_create(to_create, batch_size=batch_size)
        created += len(to_create)

    logger.info(
        f"[import fast/{catalog_type}] готово: создано={created}, "
        f"уже были={skipped_existing}, ошибок={len(errors)}"
    )

    return {
        'created': created,
        'skipped_existing': skipped_existing,
        'updated': 0,
        'errors': errors,
        'processed_external_ids': seen_in_file,
    }


def process_product_from_commerceml(product_data, catalog_type='retail'):
    """
    Обрабатывает товар из CommerceML формата.
    Использует логику из process_bulk_import для правильной обработки товаров.
    """
    from .services import parse_product_name, get_category_for_product
    from .models import Product, ProductCharacteristic
    import re
    
    try:
        # Получаем основные данные
        # ВАЖНО: Используем ПОЛНЫЙ external_id как пришло из XML (не обрезаем до base_id!)
        external_id = _get_full_external_id_from_product_data(product_data).strip()
        if not external_id:
            external_id = None
        
        name = product_data.get('name', '').strip()
        article = product_data.get('article', '').strip()
        
        if not name:
            return None, "Отсутствует название товара", False
        
        # Парсим название для извлечения бренда, артикула и т.д.
        # ВАЖНО: Делаем это ДО проверки на наличие идентификатора, чтобы извлечь артикул из названия
        parsed = parse_product_name(name)
        
        # Используем артикул из данных или из парсинга
        # ВАЖНО: external_id НЕ должен использоваться как артикул!
        # Артикул должен быть только из поля "Артикул" в XML, "Артикул1" в характеристиках или из парсинга названия
        if not article and parsed.get('article'):
            article = parsed['article']
        
        # Проверяем наличие идентификатора (external_id или article)
        if not external_id and not article:
            return None, "Отсутствует идентификатор товара (Ид или Артикул)", False
        
        # Логируем для диагностики (только первые 3 товара)
        if hasattr(process_product_from_commerceml, '_log_count'):
            process_product_from_commerceml._log_count += 1
        else:
            process_product_from_commerceml._log_count = 1
        
        if process_product_from_commerceml._log_count <= 3:
            logger.info(f"Обработка товара: external_id={external_id}, article={article}, name={name[:50]}")
        
        # Определяем бренд - всегда строка, не None
        # Сначала берем из XML, потом из парсинга названия, потом пытаемся определить из названия напрямую
        brand = (product_data.get('brand', '') or '').strip()
        if not brand:
            brand = (parsed.get('brand', '') or '').strip()
        if not brand:
            # Если бренд не найден, пытаемся определить из названия напрямую
            from .services import detect_brand
            detected_brand = detect_brand(name)
            if detected_brand:
                brand = detected_brand
        brand = brand or ''  # Всегда строка, не None
        
        # Формируем чистое название товара на основе парсинга
        # Сначала убираем лишние запятые, скобки и пробелы из исходного названия
        clean_name = name
        
        # Убираем множественные запятые и пробелы
        clean_name = re.sub(r',+', ',', clean_name)  # Множественные запятые -> одна
        clean_name = re.sub(r'\s+', ' ', clean_name)  # Множественные пробелы -> один
        clean_name = re.sub(r'\(\s*,', '(', clean_name)  # Пробелы и запятые после открывающей скобки
        clean_name = re.sub(r',\s*\)', ')', clean_name)  # Пробелы и запятые перед закрывающей скобкой
        clean_name = re.sub(r'\(\s*\)', '', clean_name)  # Пустые скобки
        clean_name = re.sub(r',\s*,', ',', clean_name)  # Запятые подряд
        clean_name = clean_name.strip(' ,()')  # Убираем запятые и скобки в начале/конце
        
        # Если название начинается с категории и содержит скобки, правильно обрабатываем скобки
        # Пример: "Датчик кислородный (TOYOTA,, 89467-71020,,,, 2UZFE/1GRFE,,,...)"
        # Должно стать: "Датчик кислородный (TOYOTA, 89467-71020, 2UZFE/1GRFE)"
        if '(' in clean_name:
            # Находим все открывающие и закрывающие скобки
            open_brackets = [i for i, char in enumerate(clean_name) if char == '(']
            close_brackets = [i for i, char in enumerate(clean_name) if char == ')']
            
            # Если есть незакрытые скобки, добавляем закрывающую скобку в конец
            if len(open_brackets) > len(close_brackets):
                clean_name = clean_name + ')'
            
            # Обрабатываем содержимое скобок
            bracket_matches = list(re.finditer(r'\(([^)]*)\)', clean_name))
            if bracket_matches:
                # Обрабатываем каждую пару скобок
                for match in reversed(bracket_matches):  # Обрабатываем с конца, чтобы индексы не сбились
                    content = match.group(1)
                    # Убираем лишние запятые и пробелы из содержимого
                    content = re.sub(r',+', ',', content)  # Множественные запятые -> одна
                    content = re.sub(r'\s+', ' ', content).strip()  # Множественные пробелы -> один
                    content = content.strip(',').strip()  # Убираем запятые в начале/конце
                    
                    # Заменяем содержимое скобок
                    start, end = match.span()
                    clean_name = clean_name[:start+1] + content + clean_name[end-1:]
            else:
                # Если есть открывающая скобка, но нет закрывающей, обрабатываем содержимое до конца
                last_open = clean_name.rfind('(')
                if last_open >= 0:
                    content = clean_name[last_open+1:]
                    # Убираем лишние запятые и пробелы
                    content = re.sub(r',+', ',', content)
                    content = re.sub(r'\s+', ' ', content).strip()
                    content = content.strip(',').strip()
                    clean_name = clean_name[:last_open+1] + content + ')'
        
        # Убираем оставшиеся лишние запятые и пробелы
        clean_name = re.sub(r',\s*,', ',', clean_name)  # Запятые подряд
        clean_name = re.sub(r'\s+', ' ', clean_name).strip()  # Множественные пробелы
        
        # Финальная очистка: убираем запятые в начале и конце, множественные запятые
        clean_name = re.sub(r'^,+|,+$', '', clean_name)  # Запятые в начале/конце
        clean_name = re.sub(r',\s*,', ',', clean_name)  # Множественные запятые
        clean_name = clean_name.strip()
        
        # Дополнительная очистка: убираем запятые перед закрывающей скобкой и после открывающей
        clean_name = re.sub(r',\s*\)', ')', clean_name)  # Запятая перед )
        clean_name = re.sub(r'\(\s*,', '(', clean_name)  # Запятая после (
        
        # Убираем запятые, которые стоят отдельно (окружены пробелами с обеих сторон)
        clean_name = re.sub(r'\s+,\s+', ' ', clean_name)  # Запятая между пробелами -> пробел
        
        # Финальная нормализация пробелов
        clean_name = re.sub(r'\s+', ' ', clean_name).strip()
        
        # Определяем категорию
        # ВАЖНО: Всегда определяем категорию по названию товара, игнорируя категорию из XML
        # Категория из XML часто слишком общая (например, "ЗАПЧАСТИ" или "Двигатель и выхлопная система")
        # и приводит к тому, что все товары попадают в одну категорию
        category_name = product_data.get('category_name', '').strip()
        category = None
        
        # ВАЖНО: Для определения категории используем исходное name (до очистки), 
        # так как в нём могут быть важные ключевые слова для определения категории
        # clean_name используется только для отображения (убирает лишние запятые)
        category_input = name if name and name.strip() else clean_name
        category = get_category_for_product(category_input, use_db_subcategories=True)
        
        if process_product_from_commerceml._log_count <= 3:
            logger.info(f"  Категория определена по названию '{category_input[:50]}' -> '{category.name if category else 'НЕ НАЙДЕНА'}'")
            if category:
                logger.info(f"    Категория: {category.name}, родитель: {category.parent.name if category.parent else 'НЕТ'}")
            if category_name:
                logger.info(f"    (Категория из XML '{category_name}' проигнорирована - определяем по названию товара)")
        
        # ВАЖНО: Если категория всё равно не найдена, берём первую основную категорию (fallback)
        if not category:
            from .models import Category as CategoryModel
            category = CategoryModel.objects.filter(parent=None, is_active=True).first()
            if process_product_from_commerceml._log_count <= 3:
                logger.warning(f"  ⚠ Категория не найдена, используется fallback: '{category.name if category else 'НЕТ КАТЕГОРИЙ'}'")
        
        # ВАЖНО: Проверяем, что категория активна перед присвоением товару
        # Если категория неактивна, используем родительскую категорию или первую активную корневую
        if category and not category.is_active:
            if process_product_from_commerceml._log_count <= 3:
                logger.warning(f"  ⚠ Найдена неактивная категория '{category.name}', ищем активную родительскую")
            # Пробуем найти активную родительскую категорию (поднимаемся по дереву)
            current_cat = category
            active_parent = None
            while current_cat:
                if current_cat.parent and current_cat.parent.is_active:
                    active_parent = current_cat.parent
                    break
                current_cat = current_cat.parent
            
            if active_parent:
                category = active_parent
                if process_product_from_commerceml._log_count <= 3:
                    logger.info(f"  ✓ Товар перемещен в активную родительскую категорию: '{category.name}'")
            else:
                # Если нет активной родительской, используем первую активную корневую
                from .models import Category as CategoryModel
                fallback_category = CategoryModel.objects.filter(parent=None, is_active=True).first()
                if fallback_category:
                    category = fallback_category
                    if process_product_from_commerceml._log_count <= 3:
                        logger.warning(f"  ⚠ Используется fallback корневая категория: '{category.name}'")
                else:
                    # Если нет активных категорий вообще, оставляем существующую категорию товара (если она есть)
                    if process_product_from_commerceml._log_count <= 3:
                        logger.error(f"  ✗ Нет активных категорий в системе! Товар останется в текущей категории")
                    category = None  # Не обновляем категорию, если нет активных
        
        # Обрабатываем цену (как в Excel импорте - убираем пробелы и невидимые символы)
        price = 0
        if 'price' in product_data:
            try:
                price_str = str(product_data['price']).strip().replace(',', '.').replace(' ', '').replace('\xa0', '')
                if price_str and price_str.lower() not in ['none', 'null', '']:
                    price = float(price_str)
                    if price < 0:
                        price = 0
            except (ValueError, TypeError):
                price = 0
        
        # Обрабатываем остаток
        quantity = 0
        if 'stock' in product_data:
            try:
                quantity = int(float(str(product_data['stock']).replace(',', '.')))
            except (ValueError, TypeError):
                quantity = 0
        
        # Наличие при создании из import: без остатка, но видим на сайте (остаток обновит offers.xml).
        if quantity > 0:
            availability = 'in_stock'
            is_active = True
        else:
            availability = 'out_of_stock'
            is_active = True
        
        # Ищем товар по external_id или по артикулу в нужном типе каталога
        # ВАЖНО: 1С может давать новое Ид одному и тому же товару, поэтому поиск по артикулу имеет приоритет
        # ВАЖНО: В CommerceML 2.0 товар с вариантами характеристик имеет составной Ид вида "uuid#characteristic_id"
        # Например: "14393176-aa13-4ac2-8095-1a5459b743c7#51374053-fd66-11ea-80ce-00155d01d802"
        # ВАЖНО: Используем ПОЛНЫЙ Ид (включая часть после #) для поиска и создания товаров.
        # Это гарантирует, что каждый товар с уникальным полным Ид обрабатывается отдельно.
        product = None
        from django.db.models import Q
        
        # ВАЖНО: Сначала ищем по артикулу (если он есть), так как 1С может давать новое Ид одному и тому же товару
        # Артикул более стабилен и не меняется при обновлении товара в 1С
        if article and article.strip():
            article = article.strip()  # Нормализуем артикул
            # ВАЖНО: В базе могут быть ДУБЛИКАТЫ по артикулу в одном и том же каталоге.
            # Тогда .first() даёт случайный товар → обновляется "не тот", а на сайте открывается другой по slug.
            # Поэтому:
            # - выбираем "правильный" товар (предпочтительно по ПОЛНОМУ external_id из 1С)
            # - удаляем остальные дубликаты в этом catalog_type
            candidates = list(Product.objects.filter(article=article, catalog_type=catalog_type))
            if candidates:
                # Выбор целевого товара
                product = None
                if external_id:
                    # ВАЖНО: Используем ПОЛНЫЙ external_id для точного совпадения
                    ext = external_id.strip()
                    for p in candidates:
                        # Ищем точное совпадение по полному external_id
                        if p.external_id == ext:
                            product = p
                            break
                if not product:
                    # fallback: берём самый "свежий" по updated_at/id
                    product = sorted(
                        candidates,
                        key=lambda p: (getattr(p, 'updated_at', None) is not None, getattr(p, 'updated_at', None) or 0, p.id),
                        reverse=True
                    )[0]
                
                # Удаляем остальные дубликаты в этом каталоге (чтобы дальше обновлялся один товар)
                duplicates = [p for p in candidates if p.id != product.id and p.catalog_type == catalog_type]
                if duplicates:
                    logger.warning(
                        f"⚠ Найдены дубликаты по артикулу {article} (catalog_type={catalog_type}): "
                        f"оставляем id={product.id}, удаляем {len(duplicates)} шт: {[p.id for p in duplicates][:10]}"
                    )
                    for dup in duplicates:
                        try:
                            dup.delete()
                        except Exception as e:
                            logger.error(f"Не удалось удалить дубликат товара id={dup.id}: {e}", exc_info=True)
                
                if process_product_from_commerceml._log_count <= 3:
                    logger.info(f"✓ Товар найден по артикулу {article}: {product.name[:50]}")
                    logger.info(f"  Текущие данные товара:")
                    logger.info(f"    external_id: {product.external_id}")
                    logger.info(f"    article: {product.article}")
                    logger.info(f"    name: {product.name[:80]}")
                    logger.info(f"    body: {product_data.get('body', 'НЕТ')}")
                    logger.info(f"    characteristics: {len(product_data.get('characteristics', []))} шт.")
                    logger.info(f"  Данные из 1С:")
                    logger.info(f"    external_id: {external_id}")
                    logger.info(f"    article: {article}")
                    logger.info(f"    name: {name[:80]}")
                    logger.info(f"    body: {product_data.get('body', 'НЕТ')}")
                    logger.info(f"    characteristics: {len(product_data.get('characteristics', []))} шт.")
                # ВАЖНО: Если нашли товар по артикулу, обновляем external_id на новый из 1С
                # Это позволяет связать товар с новым Ид из 1С
                # НО: Проверяем, не используется ли новый external_id другим товаром
                if external_id and external_id.strip():
                    new_external_id = external_id.strip()
                    old_external_id = product.external_id
                    
                    # Проверяем, не используется ли новый external_id другим товаром в том же каталоге
                    if new_external_id != old_external_id:
                        conflicting_product = Product.objects.filter(
                            external_id=new_external_id,
                            catalog_type=catalog_type
                        ).exclude(pk=product.pk).first()
                        
                        if conflicting_product:
                            # Если другой товар уже использует этот external_id, это дубликат
                            # Объединяем данные: удаляем конфликтующий товар и обновляем текущий
                            if process_product_from_commerceml._log_count <= 3:
                                logger.warning(f"  ⚠ Найден конфликт: external_id {new_external_id} уже используется товаром {conflicting_product.pk}")
                                logger.warning(f"  → Удаляем дубликат и обновляем текущий товар")
                            # Удаляем конфликтующий товар (это дубликат)
                            conflicting_product.delete()
                        
                        # Обновляем external_id на новый из 1С
                        product.external_id = new_external_id
                        if process_product_from_commerceml._log_count <= 3 and old_external_id != new_external_id:
                            logger.info(f"  Будет обновлен external_id с {old_external_id} на {new_external_id}")
                # ВАЖНО: Если товар найден по артикулу, НЕ ищем по external_id дальше
                # Товар уже найден и будет обновлен, не нужно искать еще раз
                # Это предотвращает перезапись переменной product другим товаром
                skip_external_id_search = True
            else:
                skip_external_id_search = False
        else:
            skip_external_id_search = False
        
        # Если не нашли по артикулу, ищем по ПОЛНОМУ external_id
        if not skip_external_id_search and not product and external_id:
            # ВАЖНО: Ищем товар по точному совпадению external_id (не по base_id!)
            # Это гарантирует, что каждый товар с уникальным external_id обрабатывается отдельно.
            product = Product.objects.filter(
                external_id=external_id,
                catalog_type=catalog_type
            ).first()
            
            # Логируем результат поиска для диагностики
            if process_product_from_commerceml._log_count <= 3:
                if product:
                    logger.info(f"✓ Товар найден по external_id={external_id}: {product.article} - {product.name[:50]}")
                else:
                    logger.info(f"⚠ Товар не найден по external_id={external_id}")
        
        # retail и wholesale — отдельные карточки; не обновляем товар из другого каталога.
        if product is not None and product.catalog_type != catalog_type:
            if process_product_from_commerceml._log_count <= 3:
                logger.info(
                    f"⚠ Найден товар id={product.id} в каталоге {product.catalog_type}, "
                    f"но обрабатываем {catalog_type} — создаём отдельную карточку"
                )
            product = None
        
        was_created = product is None
        
        if was_created:
            product_name = (clean_name or name or '').strip()
            supplier_article = (
                product_data.get('supplier_article') or article or ''
            ).strip()
            product = Product(
                external_id=external_id,
                article=article or '',
                supplier_article=supplier_article,
                name=product_name,
                brand=brand or '',
                category=category,
                catalog_type=catalog_type,
                quantity=0,
                availability='out_of_stock',
                is_active=True,
            )
            if catalog_type == 'wholesale':
                if price > 0:
                    product.wholesale_price = price
            elif price > 0:
                product.price = price
            if process_product_from_commerceml._log_count <= 3:
                logger.info(
                    f"✓ Создан товар из import.xml ({catalog_type}): external_id={external_id}, "
                    f"article={article}, name={product_name[:50]}"
                )
        else:
            # Обновляем существующий товар
            # ВАЖНО: Всегда обновляем ВСЕ данные из 1С, даже если они уже были установлены
            # Это позволяет синхронизировать любые изменения из 1С
            
            # Логируем обновление товара (только первые 3 товара)
            if process_product_from_commerceml._log_count <= 3:
                old_name = product.name[:50] if product.name else ''
                old_article = product.article or ''
                old_external_id = product.external_id or ''
                new_name = clean_name[:50] if clean_name else (name[:50] if name else '')
                new_article = article or ''
                new_external_id = external_id or ''
                logger.info(f"ОБНОВЛЕНИЕ товара: external_id={new_external_id}, article={new_article}")
                logger.info(f"  Старое название: {old_name}")
                logger.info(f"  Новое название: {new_name}")
                logger.info(f"  Старый артикул: {old_article}")
                logger.info(f"  Новый артикул: {new_article}")
                logger.info(f"  Старый external_id: {old_external_id}")
                logger.info(f"  Новый external_id: {new_external_id}")
                if old_name != new_name or old_article != new_article or old_external_id != new_external_id:
                    logger.info(f"  → БУДУТ ОБНОВЛЕНЫ: название={old_name != new_name}, артикул={old_article != new_article}, external_id={old_external_id != new_external_id}")
            
            # ВАЖНО: Всегда обновляем external_id из данных 1С
            # Но проверяем, не используется ли новый external_id другим товаром
            if external_id and external_id.strip():
                new_external_id = external_id.strip()
                old_external_id = product.external_id
                
                # Проверяем, не используется ли новый external_id другим товаром в том же каталоге
                if new_external_id != old_external_id:
                    conflicting_product = Product.objects.filter(
                        external_id=new_external_id,
                        catalog_type=catalog_type
                    ).exclude(pk=product.pk).first()
                    
                    if conflicting_product:
                        # Если другой товар уже использует этот external_id, это дубликат
                        # Объединяем данные: удаляем конфликтующий товар и обновляем текущий
                        if process_product_from_commerceml._log_count <= 3:
                            logger.warning(f"  ⚠ Найден конфликт при обновлении: external_id {new_external_id} уже используется товаром {conflicting_product.pk}")
                            logger.warning(f"  → Удаляем дубликат и обновляем текущий товар")
                        # Удаляем конфликтующий товар (это дубликат)
                        conflicting_product.delete()
                    
                    # Обновляем external_id на новый из 1С
                    product.external_id = new_external_id
            # ВАЖНО: Всегда обновляем артикул из данных 1С, даже если он пустой
            # Это позволяет синхронизировать изменения артикула из 1С (включая удаление)
            if article:
                product.article = article
            elif 'article' in product_data:
                # Если артикул явно указан в данных (даже если пустой), обновляем его
                product.article = product_data.get('article', '').strip()
            supplier_article = (product_data.get('supplier_article') or '').strip()
            if supplier_article:
                product.supplier_article = supplier_article
            elif article and not (product.supplier_article or '').strip():
                # Для карточек из import без supplier_article — как у offers
                product.supplier_article = article
            # Если артикул не указан в данных, оставляем существующий (не удаляем)
            # ВАЖНО: Всегда обновляем название товара из 1С, даже если оно уже было установлено
            # Это позволяет синхронизировать изменения названий из 1С
            # Обновляем название ВСЕГДА из данных 1С, чтобы синхронизировать изменения
            # ВАЖНО: Название должно обновляться ВСЕГДА из исходного name из XML
            # Приоритет: исходное name из XML (чтобы сохранить все данные из 1С)
            old_name_value = product.name
            # ВАЖНО: Используем clean_name (очищенное название) вместо сырого name из XML
            # Это гарантирует правильное отображение названий без лишних запятых и пробелов
            if clean_name and clean_name.strip():
                product.name = clean_name.strip()
                if process_product_from_commerceml._log_count <= 3 and old_name_value != clean_name.strip():
                    logger.info(f"  ✓ Название обновлено: '{old_name_value[:50]}' -> '{clean_name.strip()[:50]}'")
            elif name and name.strip():
                # Если clean_name пустой, используем исходное name из XML
                product.name = name.strip()
                if process_product_from_commerceml._log_count <= 3 and old_name_value != name.strip():
                    logger.info(f"  ✓ Название обновлено (name): '{old_name_value[:50]}' -> '{name.strip()[:50]}'")
            elif product_data.get('name'):
                # Если и clean_name и name пустые, используем name из product_data
                new_name_value = product_data.get('name', '').strip()
                product.name = new_name_value
                if process_product_from_commerceml._log_count <= 3 and old_name_value != new_name_value:
                    logger.info(f"  ✓ Название обновлено (product_data): '{old_name_value[:50]}' -> '{new_name_value[:50]}'")
            # ВАЖНО: Название должно обновляться ВСЕГДА при обновлении товара
            product.brand = brand or ''  # Всегда строка, не None
            # Обновляем цену только если она указана (не 0)
            # Это позволяет сохранить цену из offers.xml, если она уже была установлена
            # Для оптового каталога обновляем wholesale_price, для розничного - price
            price_updated = False
            if price > 0:
                if catalog_type == 'wholesale':
                    product.wholesale_price = price
                else:
                    product.price = price
                price_updated = True
            
            # ВАЖНО: При обновлении из import.xml НЕ меняем quantity/availability.
            # Остатки/наличие обновляются ТОЛЬКО из offers.xml.
            # Остаток из import не меняем здесь (его даёт offers). Видимость — только по текущему quantity.
            if price_updated:
                current_quantity = product.quantity or 0
                product.availability = 'in_stock' if current_quantity > 0 else 'out_of_stock'
                product.is_active = True
            # ВАЖНО: Всегда обновляем категорию из данных 1С, чтобы товары правильно распределялись по категориям
            # НО: только если категория активна, чтобы товары не попадали в неактивные категории
            if category:
                if category.is_active:
                    old_category = product.category
                    # ВАЖНО: Проверяем, что старая категория тоже активна или товар перемещается из неактивной
                    if old_category and not old_category.is_active:
                        # Товар был в неактивной категории - перемещаем в активную
                        product.category = category
                        if process_product_from_commerceml._log_count <= 3:
                            logger.warning(f"  ⚠ Товар перемещен из неактивной категории '{old_category.name}' в активную '{category.name}'")
                    elif old_category != category:
                        # Категория изменилась, но обе активны - это нормально
                        product.category = category
                        if process_product_from_commerceml._log_count <= 3:
                            logger.info(f"  ✓ Категория обновлена: '{old_category.name if old_category else 'НЕТ'}' -> '{category.name}'")
                    elif not old_category:
                        # Товар без категории - устанавливаем активную
                        product.category = category
                        if process_product_from_commerceml._log_count <= 3:
                            logger.info(f"  ✓ Категория установлена: '{category.name}'")
                else:
                    # Если категория неактивна, ищем активную родительскую категорию
                    current_cat = category
                    active_parent = None
                    while current_cat:
                        if current_cat.parent and current_cat.parent.is_active:
                            active_parent = current_cat.parent
                            break
                        current_cat = current_cat.parent
                    
                    if active_parent:
                        old_category = product.category
                        product.category = active_parent
                        if process_product_from_commerceml._log_count <= 3:
                            logger.warning(f"  ⚠ Категория '{category.name}' неактивна, товар перемещен в активную родительскую: '{active_parent.name}' (было: '{old_category.name if old_category else 'НЕТ'}')")
                    else:
                        # Если нет активной родительской, не обновляем категорию товара (оставляем существующую)
                        # НО: если текущая категория тоже неактивна, ищем любую активную корневую категорию
                        if product.category and not product.category.is_active:
                            # Ищем любую активную корневую категорию как fallback
                            fallback_category = Category.objects.filter(parent=None, is_active=True).first()
                            if fallback_category:
                                old_category = product.category
                                product.category = fallback_category
                                if process_product_from_commerceml._log_count <= 3:
                                    logger.warning(f"  ⚠ Категория '{category.name}' неактивна и нет активной родительской, товар перемещен в активную корневую категорию: '{fallback_category.name}' (было: '{old_category.name}')")
                            else:
                                if process_product_from_commerceml._log_count <= 3:
                                    logger.error(f"  ⚠ ОШИБКА: Категория '{category.name}' неактивна, нет активной родительской и нет активных корневых категорий!")
                        else:
                            if process_product_from_commerceml._log_count <= 3:
                                logger.warning(f"  ⚠ Категория '{category.name}' неактивна и нет активной родительской, категория товара не обновлена (остается: '{product.category.name if product.category else 'НЕТ'}')")
        
        old_characteristics = product.characteristics or ''
        
        # Описание (отображается как "Применимость") — заполняем из "Кузов" и "Двигатель" из 1С
        description_parts = []
        # Кузов из 1С
        if product_data.get('body'):
            body_list = product_data['body'] if isinstance(product_data['body'], list) else [product_data['body']]
            for body_item in body_list:
                if body_item and body_item.strip():
                    description_parts.append(f"Кузов: {body_item.strip()}")
        # Двигатель из 1С
        if product_data.get('engine'):
            engine_list = product_data['engine'] if isinstance(product_data['engine'], list) else [product_data['engine']]
            for engine_item in engine_list:
                if engine_item and engine_item.strip():
                    description_parts.append(f"Двигатель: {engine_item.strip()}")
        # ВАЖНО: Всегда обновляем описание из данных 1С, даже если оно пустое
        # Это позволяет синхронизировать изменения описания из 1С
        if description_parts:
            product.description = '\n'.join(description_parts)
        elif product_data.get('description'):
            product.description = product_data.get('description')
        else:
            # Если описание пустое в 1С, очищаем его на сайте
            product.description = ''
        
        # Применимость - используем из парсинга или из данных
        # ВАЖНО: Артикулы НЕ должны попадать в применимость!
        applicability = None
        applicability_parts = []
        
        # Добавляем "Кузов" и "Двигатель" в применимость для всех типов каталогов
        # ВАЖНО: Разбиваем значения по слешам, чтобы избежать дубликатов
        # Например, "1HD/1HZ" должно стать ["1HD", "1HZ"], а не ["1HD/1HZ", "1HD", "1HZ"]
        
        # ВАЖНО: если кузов пришёл из 1С, используем его как источник истины для кодов кузова/модели
        # Это нужно, чтобы не подмешивать лишние коды из названия (например, "NHW/ZVW30" при кузове "ZVW30")
        body_codes_upper = set()
        if product_data.get('body'):
            body_list = product_data['body'] if isinstance(product_data['body'], list) else [product_data['body']]
            for body_item in body_list:
                if body_item and str(body_item).strip():
                    # Разбиваем по слешам: "NHW30/ZVW30" -> ["NHW30", "ZVW30"]
                    body_parts = str(body_item).replace(',', '/').split('/')
                    for part in body_parts:
                        part = part.strip()
                        if part:
                            part_upper = part.upper()
                            body_codes_upper.add(part_upper)
                            # Добавляем каждую часть отдельно в применимость
                            if part_upper not in [p.upper() for p in applicability_parts]:
                                applicability_parts.append(part)
        
        # Двигатель из 1С
        # ВАЖНО: Сохраняем коды двигателей из XML, чтобы не добавлять их из названия
        engine_codes_upper = set()
        if product_data.get('engine'):
            engine_list = product_data['engine'] if isinstance(product_data['engine'], list) else [product_data['engine']]
            for engine_item in engine_list:
                if engine_item and engine_item.strip():
                    # Разбиваем по слешам: "1HD/1HZ" -> ["1HD", "1HZ"]
                    engine_parts = str(engine_item).replace(',', '/').split('/')
                    for part in engine_parts:
                        part = part.strip()
                        if part:
                            part_upper = part.upper()
                            engine_codes_upper.add(part_upper)
                            # Добавляем каждую часть отдельно в применимость
                            if part_upper not in [p.upper() for p in applicability_parts]:
                                applicability_parts.append(part)
        
        # ВАЖНО: Используем ТОЛЬКО данные из XML (Кузов, Двигатель)
        # НЕ извлекаем применимость из названия товара или парсинга

        # ВАЖНО: если кузов (body) пришёл из 1С, он является источником истины.
        # Тогда удаляем из применимости "коды кузова/модели", которые не совпадают с body,
        # потому что парсер названия может подмешивать лишнее (например, NHW из "NHW/ZVW30").
        if body_codes_upper:
            filtered_parts = []
            # Коды стороны/позиции оставляем всегда
            allowed_short = {'RH', 'LH', 'R', 'L', 'F', 'FR', 'FL', 'RR', 'RL'}
            # "Коды кузова/модели": NHW, ZVW30, NHW30, J10 и т.п.
            model_code_re = re.compile(r'^[A-Z]{2,6}\d{0,3}[A-Z0-9]{0,3}$', re.IGNORECASE)
            for item in applicability_parts:
                if not item:
                    continue
                item_u = str(item).strip().upper()
                if not item_u:
                    continue
                if item_u in allowed_short:
                    filtered_parts.append(item_u)
                    continue
                # Если это код модели/кузова и он НЕ входит в body_codes_upper — выкидываем
                if model_code_re.match(item_u) and item_u not in body_codes_upper:
                    continue
                filtered_parts.append(item_u)
            applicability_parts = filtered_parts
        
        # ВАЖНО: TIS-166/GUIS-66 - это ПРИМЕНИМОСТЬ, не артикул!
        # Артикул = OEM номер (кросс-номер)
        # Применимость может содержать артикулы альтернативные (TIS-166, GUIS-66) - это нормально
        # Убираем дубликаты и фильтруем пустые значения
        # ВАЖНО: Исключаем артикулы (значения, начинающиеся с "/") из применимости
        # Доп. эвристика: если парсер названия добавил "NHW" (без цифр) вместе с более точным кодом (например ZVW30),
        # то "NHW" почти всегда лишний и даёт неправильную применимость на карточке.
        # Убираем ТОЛЬКО ровно "NHW" (не трогаем NHW20/NHW30 и т.п.).
        parts_upper = [str(p).strip().upper() for p in applicability_parts if p and str(p).strip()]
        if 'NHW' in parts_upper:
            has_specific = any(re.match(r'^[A-Z]{2,6}\d{1,4}[A-Z0-9]{0,3}$', pu) for pu in parts_upper)
            if has_specific:
                applicability_parts = [p for p in applicability_parts if str(p).strip().upper() != 'NHW']

        # ВАЖНО: Финальная проверка - разбиваем все значения со слешами перед удалением дубликатов
        # Это гарантирует, что значения типа "1HD/1HZ" будут разбиты на ["1HD", "1HZ"]
        final_applicability_parts = []
        for p in applicability_parts:
            if p and str(p).strip():
                p_str = str(p).strip()
                # Пропускаем артикулы, начинающиеся с "/" (например, /EW80A - это Артикул2)
                if p_str.startswith('/'):
                    continue
                # Разбиваем значения со слешами: "1HD/1HZ" -> ["1HD", "1HZ"]
                if '/' in p_str:
                    slash_parts = [sp.strip() for sp in p_str.split('/') if sp.strip()]
                    final_applicability_parts.extend(slash_parts)
                else:
                    final_applicability_parts.append(p_str)
        
        # Удаляем дубликаты, сохраняя порядок
        unique_applicability = []
        seen = set()
        for p_str in final_applicability_parts:
            if p_str and str(p_str).strip():
                p_str = str(p_str).strip()
                p_upper = p_str.upper()
                if p_upper not in seen:
                    seen.add(p_upper)
                    unique_applicability.append(p_str)
        
        # Извлекаем вольтаж из применимости и переносим в характеристики
        # ВАЖНО: Вольтаж (12V, 24V и т.д.) должен быть в характеристиках, а не в применимости!
        voltage_from_applicability = None
        if unique_applicability:
            # Проверяем, есть ли вольтаж в применимости
            import re
            voltage_pattern = re.compile(r'\b(\d+V(?:-\d+V)?)\b', re.IGNORECASE)
            filtered_applicability = []
            for item in unique_applicability:
                voltage_match = voltage_pattern.search(item)
                if voltage_match:
                    # Найден вольтаж - извлекаем его и не добавляем в применимость
                    voltage_from_applicability = voltage_match.group(1).upper()
                else:
                    # Это не вольтаж - добавляем в применимость
                    filtered_applicability.append(item)
            unique_applicability = filtered_applicability

        # ВАЖНО: финальная очистка применимости от "NHW" (без цифр), если рядом есть более точный код (с цифрами)
        # Это покрывает случаи, когда NHW попадает из parse_product_name или других источников.
        #
        # Логирование делаем через INFO и привязываем к external_id/product.id (а не к article),
        # потому что в CommerceML часто <Артикул/> пустой и проверки по article могут не сработать.
        if unique_applicability:
            # Точечная диагностика проблемного base_id (рулевая рейка 45510-47060) — чтобы понять,
            # почему "NHW" не вычищается в рознице.
            try:
                base_id_dbg = str(external_id).split('#', 1)[0] if external_id else ''
            except Exception:
                base_id_dbg = ''
            if base_id_dbg == '13a33496-235b-4440-ab12-15b1eb281f06' or getattr(product, 'id', None) == 50132:
                logger.info(
                    "APPLICABILITY_DBG "
                    f"(product_id={getattr(product, 'id', None)}, catalog_type={catalog_type}, "
                    f"external_id='{external_id}', article='{article}') "
                    f"applicability_parts={applicability_parts} unique_before={list(unique_applicability)}"
                )

            before_unique_applicability = list(unique_applicability)
            ua_upper = [str(x).strip().upper() for x in unique_applicability if x and str(x).strip()]
            removed_nhw = False
            if 'NHW' in ua_upper:
                has_specific = any(re.match(r'^[A-Z]{2,6}\d{1,4}[A-Z0-9]{0,3}$', s) for s in ua_upper)
                if has_specific:
                    unique_applicability = [x for x in unique_applicability if str(x).strip().upper() != 'NHW']
                    removed_nhw = True

            # Пишем лог только если NHW присутствует/удалён — чтобы не раздувать лог на каждом товаре.
            after_upper = [str(x).strip().upper() for x in unique_applicability if x and str(x).strip()]
            if removed_nhw or ('NHW' in after_upper) or ('NHW' in ua_upper):
                logger.info(
                    "APPLICABILITY_CLEANUP "
                    f"(product_id={getattr(product, 'id', None)}, "
                    f"catalog_type={catalog_type}, "
                    f"external_id='{external_id}', "
                    f"article='{article}') "
                    f"before={before_unique_applicability} after={unique_applicability}"
                )

            if base_id_dbg == '13a33496-235b-4440-ab12-15b1eb281f06' or getattr(product, 'id', None) == 50132:
                logger.info(
                    "APPLICABILITY_DBG "
                    f"(product_id={getattr(product, 'id', None)}, catalog_type={catalog_type}, "
                    f"external_id='{external_id}', article='{article}') "
                    f"ua_upper={ua_upper} removed_nhw={removed_nhw} unique_after={list(unique_applicability)}"
                )
        
        # ВАЖНО: Всегда обновляем применимость из данных 1С, даже если она пустая
        # Это позволяет синхронизировать изменения применимости из 1С
        old_applicability = product.applicability or ''
        if unique_applicability:
            applicability = ', '.join(unique_applicability)
            product.applicability = applicability
            if process_product_from_commerceml._log_count <= 3:
                if old_applicability != applicability:
                    logger.info(f"  ✓ Применимость обновлена: '{old_applicability[:80]}' -> '{applicability[:80]}'")
                else:
                    logger.info(f"  → Применимость без изменений: '{applicability[:80]}'")
        else:
            # Если применимость пустая в 1С, очищаем её на сайте
            product.applicability = ''
            if process_product_from_commerceml._log_count <= 3:
                if old_applicability:
                    logger.info(f"  ✓ Применимость очищена (было: '{old_applicability[:80]}')")
                else:
                    logger.info(f"  → Применимость пустая (без изменений)")
        
        # Кросс-номера - объединяем из разных источников
        cross_numbers_parts = []
        
        # Если cross_numbers пришёл как список (из характеристик)
        if product_data.get('cross_numbers'):
            if isinstance(product_data.get('cross_numbers'), list):
                cross_numbers_parts.extend(product_data.get('cross_numbers'))
            else:
                cross_numbers_parts.append(product_data.get('cross_numbers'))
        
        # Добавляем из парсинга
        if parsed.get('oem_number'):
            cross_numbers_parts.append(parsed.get('oem_number'))
        
        # Добавляем кросс-номера из парсинга (если они были извлечены из артикула со слешем)
        if parsed.get('cross_numbers'):
            if isinstance(parsed.get('cross_numbers'), list):
                cross_numbers_parts.extend(parsed.get('cross_numbers'))
            else:
                cross_numbers_parts.append(parsed.get('cross_numbers'))
        
        # ВАЖНО: Всегда обновляем кросс-номера из данных 1С, даже если они пустые
        # Это позволяет синхронизировать изменения кросс-номеров из 1С
        if cross_numbers_parts:
            cross_numbers = ', '.join([p for p in cross_numbers_parts if p and str(p).strip()])
            product.cross_numbers = cross_numbers
        else:
            # Если кросс-номера пустые в 1С, очищаем их на сайте
            product.cross_numbers = ''
        
        # Характеристики - используем ТОЛЬКО из XML (Размер)
        # ВАЖНО: НЕ используем характеристики из парсинга названия
        characteristics_parts = []
        import re
        excluded_materials = ['прокладка', 'gasket', 'паронит', 'paronit', 'материал', 'material']
        
        # Затем добавляем характеристики из XML (как список словарей)
        # ИСКЛЮЧАЕМ служебные характеристики: Артикул1, Артикул2, Марка, Двигатель
        excluded_chars = ['артикул1', 'артикул 1', 'article1', 'article 1',
                          'артикул2', 'артикул 2', 'article2', 'article 2', 'oem', 'oem номер',
                          'марка', 'brand', 'бренд',
                          'двигатель', 'engine', 'мотор',
                          'кузов', 'body', 'тип кузова']
        
        if product_data.get('characteristics'):
            char_list = product_data.get('characteristics', [])
            if isinstance(char_list, list):
                import re
                excluded_materials = ['прокладка', 'gasket', 'паронит', 'paronit', 'материал', 'material']
                
                for char_data in char_list:
                    if isinstance(char_data, dict):
                        char_name = char_data.get('name', '').strip()
                        # ВАЖНО: Не используем strip() для значения, чтобы сохранить полное значение "Размер"
                        # Значение уже было правильно извлечено из XML с помощью itertext()
                        char_value = char_data.get('value', '')
                        if char_name:
                            char_name_lower = char_name.lower()
                            
                            # ВАЖНО: "Размер" всегда должен попадать в характеристики БЕЗ фильтрации!
                            # Значение может быть любым: "12V/80А/ПЛ. РЕМ.5Д/ОВ.Ф./ЗКОНТ", "20*450", "70*117*27" и т.д.
                            # Обрабатываем "Размер" ПЕРВЫМ, до всех других проверок, чтобы гарантировать попадание в характеристики
                            if 'размер' in char_name_lower or 'size' in char_name_lower:
                                # ВАЖНО: Обрабатываем "Размер" даже если значение пустое или не проходит другие проверки
                                if not char_value:
                                    char_value = ''  # Разрешаем пустое значение для "Размер"
                                # ВАЖНО: Значение "Размер" должно попадать в "Характеристика", а не создавать отдельную строку "Размер"!
                                # Логируем для отладки (только первые 3 товара)
                                if hasattr(process_product_from_commerceml, '_log_size_count'):
                                    process_product_from_commerceml._log_size_count += 1
                                else:
                                    process_product_from_commerceml._log_size_count = 1
                                if process_product_from_commerceml._log_size_count <= 3:
                                    logger.info(f"✓ Найден 'Размер' в XML: name='{char_name}', value='{char_value}' (длина={len(char_value)})")
                                
                                # Добавляем значение из "Размер" в "Характеристика" (не создаем строку "Размер"!)
                                char_str = f"Характеристика: {char_value}"
                                characteristics_parts.append(char_str)
                                if process_product_from_commerceml._log_size_count <= 3:
                                    logger.info(f"  Добавлено значение из 'Размер' в 'Характеристика': '{char_str}'")
                                continue

                            if char_name_lower in ('характеристика', 'характеристики') and char_value:
                                char_str = f'Характеристика: {char_value}'
                                if char_str not in characteristics_parts:
                                    characteristics_parts.append(char_str)
                                continue
                            
                            # Пропускаем служебные характеристики
                            if char_name_lower in excluded_chars:
                                continue
                            
                            # Пропускаем материалы
                            if any(material in char_name_lower for material in excluded_materials):
                                continue
                            
                            # Для остальных характеристик проверяем, что значение не пустое и не является кодом модели/применимости
                            if not char_value:
                                continue
                            
                            from catalog.services import _looks_like_model_code_not_characteristic
                            if _looks_like_model_code_not_characteristic(char_value):
                                continue

                            # Добавляем характеристику
                            char_str = f"{char_name}: {char_value}"
                            # Проверяем, нет ли уже такой характеристики
                            if not any(char_str in existing for existing in characteristics_parts):
                                characteristics_parts.append(char_str)
        
        # Добавляем вольтаж из применимости в характеристики (если он был найден)
        if voltage_from_applicability:
            voltage_char = f"Напряжение: {voltage_from_applicability}"
            # Проверяем, нет ли уже такой характеристики
            if not any('Напряжение:' in char and voltage_from_applicability in char for char in characteristics_parts):
                characteristics_parts.append(voltage_char)
        
        # Также проверяем, есть ли вольтаж в уже сохраненной применимости товара
        if product.applicability:
            voltage_match = re.search(r'\b(\d+V(?:-\d+V)?)\b', product.applicability, re.IGNORECASE)
            if voltage_match:
                voltage_value = voltage_match.group(1).upper()
                voltage_char = f"Напряжение: {voltage_value}"
                # Проверяем, нет ли уже такой характеристики
                if not any('Напряжение:' in char and voltage_value in char for char in characteristics_parts):
                    characteristics_parts.append(voltage_char)

        # Сохраняем «Характеристика» из предыдущей выгрузки, если в этом XML поля нет
        if not any(p.startswith('Характеристика:') for p in characteristics_parts):
            for line in (old_characteristics or '').split('\n'):
                line = line.strip()
                if line.lower().startswith('характеристика:'):
                    if line not in characteristics_parts:
                        characteristics_parts.append(line)
                    break

        # RH/LH/F/R из применимости 1С → в «Характеристика» (часто в 1С это не поле «Размер»)
        if not any(p.startswith('Характеристика:') for p in characteristics_parts):
            from catalog.services import is_side_or_position_characteristic
            side_parts = []
            for item in (unique_applicability or []):
                if is_side_or_position_characteristic(item):
                    side_parts.append(str(item).strip().upper())
            if side_parts:
                uniq = []
                for s in side_parts:
                    if s not in uniq:
                        uniq.append(s)
                if set(uniq) == {'RH', 'LH'}:
                    side_val = 'RH/LH'
                elif len(uniq) == 1:
                    side_val = uniq[0]
                else:
                    side_val = '/'.join(uniq)
                characteristics_parts.append(f'Характеристика: {side_val}')

        # Объединяем все характеристики
        # ВАЖНО: Всегда обновляем характеристики при импорте из XML, чтобы исправить неправильные значения
        # ВАЖНО: Обновляем характеристики ВСЕГДА из данных 1С, даже если они пустые
        # Это позволяет синхронизировать изменения характеристик из 1С
        if characteristics_parts:
            new_characteristics = '\n'.join(characteristics_parts)
            # Логируем изменение характеристик для отладки (только первые 3 товара)
            if hasattr(process_product_from_commerceml, '_log_char_update_count'):
                process_product_from_commerceml._log_char_update_count += 1
            else:
                process_product_from_commerceml._log_char_update_count = 1
            if process_product_from_commerceml._log_char_update_count <= 3:
                logger.info(f"Обновление характеристик товара {product.external_id or product.article}:")
                logger.info(f"  Старые: '{old_characteristics[:100]}...' (длина={len(old_characteristics)})")
                logger.info(f"  Новые: '{new_characteristics[:100]}...' (длина={len(new_characteristics)})")
                if old_characteristics != new_characteristics:
                    logger.info(f"  ✓ Характеристики будут обновлены")
                else:
                    logger.info(f"  → Характеристики без изменений")
            product.characteristics = new_characteristics
        else:
            # ВАЖНО: Если характеристики пустые в 1С, очищаем их на сайте
            # Это позволяет синхронизировать изменения характеристик из 1С
            product.characteristics = ''
            if process_product_from_commerceml._log_count <= 3:
                if old_characteristics:
                    logger.info(f"  ✓ Характеристики очищены (было: '{old_characteristics[:100]}...')")
                else:
                    logger.info(f"  → Характеристики пустые (без изменений)")
        
        # ВАЖНО: Сохраняем товар ПЕРЕД обработкой ProductCharacteristic
        # Это гарантирует, что товар будет создан даже если ProductCharacteristic не работает
        try:
            # Финальная "железная" очистка применимости:
            # если применимость уже собрана строкой и содержит ровно "NHW" (без цифр),
            # а рядом есть хотя бы один более точный код с цифрами (например, ZVW30),
            # удаляем "NHW". Это защищает от любых путей, где NHW мог проскочить.
            if product.applicability:
                try:
                    import re as _re
                    _base_id_dbg = ''
                    try:
                        _base_id_dbg = str(external_id).split('#', 1)[0] if external_id else ''
                    except Exception:
                        _base_id_dbg = ''

                    # Разделители в применимости могут быть разными: ",", ";", " , " и т.п.
                    _raw = str(product.applicability)
                    _tokens = [t.strip() for t in _re.split(r'[;,]', _raw) if t and str(t).strip()]
                    _upper = [t.upper() for t in _tokens]
                    _has_nhw = any(tok == 'NHW' for tok in _upper)
                    _has_specific_digits = any(any(ch.isdigit() for ch in tok) for tok in _upper if tok != 'NHW')

                    # Для проблемной рейки (base_id) логируем состояние перед финальной чисткой.
                    if _base_id_dbg == '13a33496-235b-4440-ab12-15b1eb281f06' or getattr(product, 'id', None) == 50132:
                        logger.info(
                            "APPLICABILITY_FINAL_DBG "
                            f"(product_id={getattr(product, 'id', None)}, catalog_type={catalog_type}, "
                            f"external_id='{external_id}', article='{article}') "
                            f"raw='{_raw}' tokens={_tokens} has_nhw={_has_nhw} has_digits={_has_specific_digits}"
                        )

                    if _has_nhw and _has_specific_digits:
                        _new_tokens = [t for t in _tokens if t.strip().upper() != 'NHW']
                        if _new_tokens != _tokens:
                            old_app = product.applicability
                            product.applicability = ', '.join(_new_tokens)
                            logger.info(
                                "APPLICABILITY_FINAL "
                                f"(product_id={getattr(product, 'id', None)}, catalog_type={catalog_type}, "
                                f"external_id='{external_id}', article='{article}') "
                                f"'{old_app}' -> '{product.applicability}'"
                            )
                except Exception:
                    # Никогда не ломаем импорт из-за чистки строки
                    pass

            # ВАЖНО: При обновлении товара принудительно сохраняем все поля
            # Используем save() без update_fields, чтобы гарантировать сохранение ВСЕХ полей
            save_with_retry(product)
            
            # ВАЖНО: Инвалидируем кеш при создании И при обновлении товара
            # Это гарантирует, что изменения сразу отображаются на сайте
            if product.category:
                invalidate_category_cache(product.category, force=True)
            
            if was_created:
                logger.info(f"✓ Товар сохранен в БД: {product.external_id or product.article} (catalog_type={catalog_type})")
            else:
                if process_product_from_commerceml._log_count <= 3:
                    logger.info(f"✓ Товар обновлен в БД: {product.external_id or product.article} - {product.name[:50]}")
                    logger.info(f"  Проверка сохраненных данных:")
                    logger.info(f"    external_id: {product.external_id}")
                    logger.info(f"    article: {product.article}")
                    logger.info(f"    name: {product.name[:80]}")
                    logger.info(f"    applicability: {product.applicability[:100] if product.applicability else 'ПУСТО'}")
                    logger.info(f"    description: {product.description[:100] if product.description else 'ПУСТО'}")
                    logger.info(f"    characteristics: {product.characteristics[:100] if product.characteristics else 'ПУСТО'}")
        except Exception as save_error:
            error_msg = f"Ошибка сохранения товара: {str(save_error)}"
            logger.error(error_msg, exc_info=True)
            return None, error_msg, False
        
        # Обрабатываем характеристики для ProductCharacteristic (если нужно)
        # Но основное поле characteristics уже заполнено выше
        # ВАЖНО: Проверяем существование таблицы ПЕРЕД использованием, чтобы не сломать транзакцию
        if product_data.get('characteristics') and isinstance(product_data.get('characteristics'), list):
            # Проверяем существование таблицы ProductCharacteristic
            from django.db import connection
            table_exists = False
            try:
                with connection.cursor() as cursor:
                    if 'sqlite' in connection.vendor:
                        cursor.execute("""
                            SELECT name FROM sqlite_master 
                            WHERE type='table' AND name='catalog_productcharacteristic'
                        """)
                    else:
                        cursor.execute("""
                            SELECT table_name FROM information_schema.tables 
                            WHERE table_schema = 'public' AND table_name = 'catalog_productcharacteristic'
                        """)
                    table_exists = cursor.fetchone() is not None
            except Exception:
                table_exists = False
            
            if table_exists:
                try:
                    # Пытаемся удалить старые ProductCharacteristic
                    ProductCharacteristic.objects.filter(product=product).delete()
                    
                    # Создаем новые ProductCharacteristic
                    for idx, char_data in enumerate(product_data.get('characteristics', [])):
                        if isinstance(char_data, dict):
                            char_name = char_data.get('name', '').strip()
                            char_value = char_data.get('value', '').strip()
                            if char_name and char_value:
                                ProductCharacteristic.objects.create(
                                    product=product,
                                    name=char_name,
                                    value=char_value,
                                    order=idx
                                )
                except Exception as char_error:
                    # Если произошла ошибка - просто пропускаем создание характеристик,
                    # но не ломаем обработку товара
                    error_msg = str(char_error)
                    # Логируем только если это не ошибка отсутствия таблицы (чтобы не засорять логи)
                    if 'no such table' not in error_msg.lower() and 'does not exist' not in error_msg.lower():
                        logger.warning(f"Не удалось обработать ProductCharacteristic для товара {product.external_id or product.article}: {error_msg}")
                    # Характеристики уже сохранены в поле product.characteristics, так что это не критично
            # Если таблица не существует, просто пропускаем - характеристики уже сохранены в product.characteristics
        
        return product, None, was_created
        
    except Exception as e:
        error_msg = f"Ошибка обработки товара: {str(e)}"
        logger.error(error_msg, exc_info=True)
        return None, error_msg, False
