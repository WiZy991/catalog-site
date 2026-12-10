"""
Сервисы автоматизации для каталога товаров.
"""
import hashlib
import re
import os
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Count, Q, Value
from django.db.models.functions import Lower, Replace
from django.utils.text import capfirst
from .models import Category, Product, ProductImage, Brand


# =============================================================================
# 4 ОСНОВНЫЕ КАТЕГОРИИ И КЛЮЧЕВЫЕ СЛОВА ДЛЯ АВТОРАСПРЕДЕЛЕНИЯ
# =============================================================================
MAIN_CATEGORIES = {
    'Автоэлектрика': [
        'реле', 'проводка', 'блок управления',
        'аккумулятор', 'предохранитель', 'лампа',
        'фара', 'фонарь', 'сигнал', 'электро',
        'провод', 'блок управления двигателем', 'эбу', 'ecu',
        # Датчики общего назначения (не двигателя) - более специфичные первыми
        'датчик abs', 'датчик скорости', 'датчик парковки', 'датчик света',
        'датчик дождя', 'датчик света фар', 'датчик давления шин',
        'датчик уровня', 'датчик света салона', 'датчик движения',
        # Общее слово "датчик" - проверяется последним (низкий приоритет)
        'датчик', 'sensor',
    ],
    'Двигатель и выхлопная система': [
        'двигатель', 'мотор', 'поршень', 'кольца поршневые', 'коленвал', 'распредвал',
        'клапан', 'прокладка гбц', 'гбц', 'блок цилиндров', 'турбина', 'турбокомпрессор',
        'форсунка', 'тнвд', 'насос топливный', 
        # Фильтры двигателя (должны быть перед общим "фильтр")
        'фильтр топливный', 'фильтр масляный', 'фильтр воздушный',
        'топливный фильтр', 'масляный фильтр', 'воздушный фильтр',
        'масляный насос', 'помпа', 'водяной насос', 
        'термостат', 'термостаты', 'радиатор', 'вентилятор', 'вискомуфта',
        'ремень грм', 'цепь грм', 'натяжитель', 'ролик', 'выхлоп', 'глушитель',
        'катализатор', 'коллектор', 'engine', 'piston', 'valve', 'turbo', 'injector',
        'вкладыш', 'шатун', 'маслосъемн', 'сальник', 'маслоохладитель',
        'высоковольтн', 'высоковольтные провода',
        'интеркулер', 'egr', 'дроссель', 'впуск', 'плунжер', 'трубк', 'обратк',
        'трубка обратки', 'трубки обратки', 'обратка', 'обратки',
        'топливн', 'ремкомплект грм', 'ремкомплект двигателя',
        'печк', 'прокладка', 'ремень', 'oil seal',
        # Дополнительные компоненты двигателя
        'маслоотделитель', 'адсорбер', 'клапан egr', 'клапан pcv',
        'масляный щуп', 'крышка клапанов', 'головка блока', 'блок двигателя',
        'thermostat', 'fuel filter', 'oil filter', 'air filter',
        # Генераторы и стартеры - это части двигателя
        'стартер', 'генератор', 'starter', 'generator', 'alternator',
        # Система зажигания - часть двигателя
        'катушка зажигания', 'катушка', 'свеча', 'свеча накала', 'свеча зажигания',
        'свечи накала', 'свечи зажигания', 'свечи', 'spark plug', 'glow plug',
        'sparkplug', 'glowplug', 'spark', 'glow', 'coil', 'ignition',
        # Датчики двигателя (должны быть перед общим "датчик")
        'датчик температуры', 'датчик давления масла', 'датчик давления топлива',
        'датчик кислорода', 'датчик детонации', 'датчик распредвала', 
        'датчик коленвала', 'датчик массового расхода', 'датчик положения дросселя',
        'датчик холостого хода', 'датчик температуры охлаждающей жидкости',
        'датчик температуры двигателя', 'датчик давления во впускном коллекторе',
        'датчик положения распредвала', 'датчик положения коленвала',
    ],
    'Детали подвески': [
        'амортизатор', 'пружина', 'рычаг', 'сайлентблок', 
        # Шаровые опоры и опоры подвески (не опоры двигателя)
        'шаровая опора', 'шаровая', 'опора амортизатора', 'опора стойки',
        'стойка амортизатора', 'стойка', 'втулка стабилизатора', 'стабилизатор', 
        'подшипник ступицы', 'ступица', 'кулак', 'цапфа', 
        # Тяги подвески (не тяги других систем)
        'тяга стабилизатора', 'тяга рулевая', 'наконечник рулевой',
        'наконечник', 'пыльник', 'отбойник',
        'suspension', 'shock', 'spring', 'arm', 'bushing', 'bearing', 'hub',
        'подвеск', 'подрамник', 'кронштейн подвески',
    ],
    'Трансмиссия и тормозная система': [
        'кпп', 'коробка передач', 'акпп', 'мкпп', 'сцепление', 'корзина сцепления',
        'диск сцепления', 'выжимной', 'маховик', 'редуктор', 'дифференциал',
        'полуось', 'шрус', 'кардан', 'крестовина', 'раздатка', 'раздаточная',
        # Рулевое управление (должно быть перед общим "рулевая")
        'рулевая рейка', 'рулевой механизм', 'рулевая колонка', 'рулевой вал',
        'рулевой наконечник', 'рулевая тяга', 'рулевой шарнир', 'рулевой насос',
        'гидроусилитель руля', 'электроусилитель руля', 'гур', 'эур',
        'рулевая', 'рулевое', 'steering', 'rack', 'pinion',
        # Тормозная система (должны быть перед общим "тормоз")
        'тормозная колодка', 'тормозной диск', 'тормозной суппорт',
        'тормозной цилиндр', 'тормозной шланг', 'тормозная жидкость',
        'тормоз', 'колодки', 'диск тормозной', 'суппорт', 'цилиндр тормозной',
        'шланг тормозной', 'abs', 'transmission', 'clutch', 'brake', 'gearbox',
        'трансмисс', 'привод', 'гидроблок', 'мехатроник', 'соленоид',
        'хаб', 'лок хаб', 'лок/хаб', 'крышка хаба', 'крышка электрического хаба',
        'датчик скорости колеса', 'датчик abs', 'датчик тормозной системы',
    ],
}

# Жестко заданный эталонный список подкатегорий для 4 корневых категорий.
# Эти значения всегда должны присутствовать в keywords родительских категорий.
FIXED_ROOT_SUBCATEGORIES = {
    'Автоэлектрика': [
        'Датчик ABS',
        'Датчик давления масла',
        'Датчик кислородный',
        'Датчик положения коленвала',
        'Датчик положения распредвала',
        'Датчик расхода воздуха',
        'Датчик температурный',
        'Датчик топливного фильтра',
        'Диодный мост',
        'Катушка зажигания',
        'Наконечник катушки зажигания',
        'Подогреватель топливного фильтра',
        'Предпусковой подогреватель двигателя',
        'Регулятор напряжения генератора',
        'Реле генератора',
        'Свеча зажигания',
        'Свеча накала',
        'Шлейф подрулевой',
    ],
    'Двигатель и выхлопная система': [
        'Бендикс',
        'Болт ГБЦ',
        'Вискомуфта',
        'Вкладыш коренной',
        'Вкладыш шатунный',
        'Вставка масляная',
        'Втягивающее реле',
        'ГБЦ в сборе',
        'ГБЦ пустая',
        'Генератор',
        'Гильзы',
        'Клапан VVTi',
        'Клапан впускной',
        'Клапан выпускной',
        'Клапан холостого хода',
        'Коленвал',
        'Кольца поршневые',
        'Кольца глушителя',
        'Кронштейн вискомуфты',
        'Крышка радиатора',
        'Крышка трамблёра',
        'Направляющая клапана',
        'Насос гидроусилителя',
        'Насос масляный',
        'Насос низкого давления',
        'Насос ручной подкачки топлива',
        'Насос топливный',
        'Натяжитель',
        'Опора двигателя',
        'Опора кузова',
        'Плунжер ТНВД',
        'Плунжерная пара',
        'Подшипник генератора',
        'Подшипник компрессора кондиционера',
        'Подшипник натяжной',
        'Подшипник обводной',
        'Подшипник стартера',
        'Помпа водяная',
        'Поршни',
        'Прокладка ГБЦ',
        'Прокладка клапанной крышки',
        'Прокладка форсунки',
        'Радиатор',
        'Распредвал',
        'Распылитель форсунки',
        'Ремкомплект двигателя',
        'Ремкомплект ГРМ',
        'Ремкомплект ТНВД',
        'Ремкомплект турбины',
        'Ролик натяжной',
        'Стартер',
        'Термостат',
        'Трамблёр',
        'Трубка обратки',
        'Турбина',
        'Фильтр воздушный',
        'Фильтр масляный',
        'Фильтр салонный',
        'Фильтр топливный',
        'Фильтр топливный погружной',
        'Форсунка топливная',
        'Шкив генератора',
        'Шкив коленвала',
        'Щёточный узел генератора',
        'Щёточный узел стартера',
    ],
    'Детали подвески': [
        'Амортизатор',
        'Линк стабилизатора',
        'Опора амортизатора',
        'Отбойник амортизатора',
        'Пневмоподушка',
        'Подшипник опорный',
        'Пружина подвески',
        'Пыльник амортизатора',
        'Пыльник шаровой опоры',
        'Подшипник рулевой рейки',
        'Пыльник рулевой рейки',
        'Рулевая рейка',
        'Рулевой наконечник',
        'Рулевой редуктор',
        'Рычаг подвески',
        'Сайлентблок',
        'Тяга подвески',
        'Тяга рулевая',
        'Шаровая опора',
    ],
    'Трансмиссия и тормозная система': [
        'Втулка бронзовая',
        'Главный тормозной цилиндр',
        'Гофра',
        'Диск сцепления',
        'Карданный вал',
        'Колодки барабанные',
        'Колодки дисковые',
        'Корзина сцепления',
        'Крестовина',
        'Крышка электрического хаба',
        'Лок/Хаб',
        'Подшипник выжимной',
        'Подшипник игольчатый',
        'Подшипник КПП',
        'Подшипник подвесной',
        'Подшипник редукторный',
        'Подшипник ступичный',
        'Привод',
        'Пыльник привода',
        'Ремкомплект поворотного кулака',
        'Ступичный узел',
        'Суппорт тормозной',
        'Тормозной шланг',
        'Трос МКПП',
        'Трос спидометра',
        'Шрус внешний',
    ],
}

# Алиасы "старых" / дублирующих названий подкатегорий -> каноническое имя.
CANONICAL_SUBCATEGORY_ALIASES = {
    'плунжерные пары': 'Плунжерная пара',
    'ремкомплекты двигателя': 'Ремкомплект двигателя',
    'водяные помпы': 'Помпа водяная',
    'водянные помпы': 'Помпа водяная',
    'топливные насосы': 'Насос топливный',
}

# Запрещенные подкатегории (не должны создаваться/активироваться).
FORBIDDEN_SUBCATEGORY_NAMES = {
    'автономные отопители',
}

# Правила целевой корневой категории по названию подкатегории.
# Нужны для исправления "исторически" неверного распределения, когда
# тормозные/трансмиссионные подкатегории попадали в "Двигатель и выхлопная система".
ROOT_CATEGORY_TOKEN_RULES = {
    'Трансмиссия и тормозная система': [
        'тормоз', 'колодк', 'суппорт', 'диск тормозн', 'шланг тормозн', 'цилиндр тормозн',
        'главный тормозной', 'ручн', 'стояночн', 'abs', 'трос мкпп', 'сцеплен',
        'кардан', 'кпп', 'коробка', 'шрус', 'ступичн', 'привод', 'полуось', 'редуктор',
        'втулка бронз', 'втулка запор', 'хаб', 'лок/хаб', 'лок хаб',
    ],
}

# Явные правила (приоритет выше токенов): подкатегория -> корневая категория.
# Используем для спорных/коротких названий, чтобы исключить неверное распределение.
ROOT_CATEGORY_EXPLICIT_RULES = {
    'втулка запорная': 'Трансмиссия и тормозная система',
    'втулка рессоры': 'Детали подвески',
    'газлифт': 'Детали подвески',
    'гофра': 'Двигатель и выхлопная система',
}


def _build_root_category_token_rules() -> dict:
    """
    Собирает полные правила распределения подкатегорий по корневым категориям
    из нескольких источников: фиксированный список, keyword-mapping и ручные правила.
    """
    rules = {k: list(v) for k, v in ROOT_CATEGORY_TOKEN_RULES.items()}
    stop_words = {'и', 'или', 'для', 'под', 'над', 'на', 'в', 'по', 'к', 'от', 'до'}
    brand_tokens = {str(b).strip().lower() for b in KNOWN_BRANDS if str(b).strip()}

    def _add(root_name: str, token: str):
        tok = str(token or '').strip().lower()
        if not tok:
            return
        if tok in stop_words:
            return
        if tok in brand_tokens:
            return
        if re.search(r'\d', tok):
            return
        bucket = rules.setdefault(root_name, [])
        if tok not in bucket:
            bucket.append(tok)

    # 1) Эталонные подкатегории: добавляем полное имя + значимые слова.
    for root_name, subcats in FIXED_ROOT_SUBCATEGORIES.items():
        for sub_name in subcats:
            clean = _sanitize_subcategory_name(sub_name)
            if not clean:
                continue
            _add(root_name, clean)
            for part in re.split(r'[\s/\\-]+', clean):
                if len(part) >= 4:
                    _add(root_name, part)

    # 2) Словарь ключевых слов (наиболее точный источник бизнес-правил).
    for kw, root_and_sub in SUBCATEGORY_KEYWORDS.items():
        if not root_and_sub or len(root_and_sub) < 2:
            continue
        root_name, sub_name = root_and_sub
        _add(root_name, kw)
        _add(root_name, sub_name)

    return rules

# Маппинг ключевых слов на подкатегории (внутри основных категорий)
SUBCATEGORY_KEYWORDS = {
    # Автоэлектрика
    'реле': ('Автоэлектрика', 'Реле'),
    'высоковольтн': ('Двигатель и выхлопная система', 'Высоковольтные провода'),
    
    # Двигатель и выхлопная система
    # Генераторы и стартеры - это части двигателя
    'стартер': ('Двигатель и выхлопная система', 'Стартеры'),
    'starter': ('Двигатель и выхлопная система', 'Стартеры'),
    'генератор': ('Двигатель и выхлопная система', 'Генераторы'),
    'generator': ('Двигатель и выхлопная система', 'Генераторы'),
    'alternator': ('Двигатель и выхлопная система', 'Генераторы'),
    # Система зажигания - часть двигателя
    'свеча накала': ('Двигатель и выхлопная система', 'Свечи накала'),
    'свечи накала': ('Двигатель и выхлопная система', 'Свечи накала'),
    'свеча зажигания': ('Двигатель и выхлопная система', 'Свечи зажигания'),
    'свечи зажигания': ('Двигатель и выхлопная система', 'Свечи зажигания'),
    'свеча': ('Двигатель и выхлопная система', 'Свечи зажигания'),  # По умолчанию свечи зажигания
    'spark plug': ('Двигатель и выхлопная система', 'Свечи зажигания'),
    'glow plug': ('Двигатель и выхлопная система', 'Свечи накала'),
    'катушка зажигания': ('Двигатель и выхлопная система', 'Катушки зажигания'),
    'катушка': ('Двигатель и выхлопная система', 'Катушки зажигания'),
    'турбина': ('Двигатель и выхлопная система', 'Турбины'),
    'турбокомпрессор': ('Двигатель и выхлопная система', 'Турбины'),
    'форсунка': ('Двигатель и выхлопная система', 'Форсунки'),
    'тнвд': ('Двигатель и выхлопная система', 'ТНВД'),
    'насос топливный': ('Двигатель и выхлопная система', 'Насос топливный'),
    'топливный насос': ('Двигатель и выхлопная система', 'Насос топливный'),
    'фильтр': ('Двигатель и выхлопная система', 'Фильтры'),
    'фильтры': ('Двигатель и выхлопная система', 'Фильтры'),
    'термостат': ('Двигатель и выхлопная система', 'Термостаты'),
    'термостаты': ('Двигатель и выхлопная система', 'Термостаты'),
    'трубк': ('Двигатель и выхлопная система', 'Трубки обратки'),
    'обратк': ('Двигатель и выхлопная система', 'Трубки обратки'),
    'трубка обратки': ('Двигатель и выхлопная система', 'Трубки обратки'),
    'трубки обратки': ('Двигатель и выхлопная система', 'Трубки обратки'),
    'радиатор': ('Двигатель и выхлопная система', 'Радиаторы'),
    'термостат': ('Двигатель и выхлопная система', 'Термостаты'),
    'помпа': ('Двигатель и выхлопная система', 'Помпа водяная'),
    'водяной насос': ('Двигатель и выхлопная система', 'Помпа водяная'),
    'вентилятор': ('Двигатель и выхлопная система', 'Вентиляторы'),
    'вискомуфта': ('Двигатель и выхлопная система', 'Вискомуфты'),
    'коленвал': ('Двигатель и выхлопная система', 'Коленвалы'),
    'распредвал': ('Двигатель и выхлопная система', 'Распредвалы'),
    'клапан': ('Двигатель и выхлопная система', 'Клапаны'),
    'поршень': ('Двигатель и выхлопная система', 'Поршни'),
    'кольца поршневые': ('Двигатель и выхлопная система', 'Кольца поршневые'),
    'вкладыш': ('Двигатель и выхлопная система', 'Вкладыши'),
    'гбц': ('Двигатель и выхлопная система', 'ГБЦ'),
    'прокладка гбц': ('Двигатель и выхлопная система', 'ГБЦ'),
    'масляный насос': ('Двигатель и выхлопная система', 'Масляные насосы'),
    'ремкомплект грм': ('Двигатель и выхлопная система', 'Ремкомплекты ГРМ'),
    'ремкомплект двигателя': ('Двигатель и выхлопная система', 'Ремкомплект двигателя'),
    'плунжер': ('Двигатель и выхлопная система', 'Плунжерная пара'),
    'трубк': ('Двигатель и выхлопная система', 'Трубки обратки'),
    'обратк': ('Двигатель и выхлопная система', 'Трубки обратки'),
    'опора двигателя': ('Двигатель и выхлопная система', 'Опора двигателя'),
    'подушка двигателя': ('Двигатель и выхлопная система', 'Опора двигателя'),
    'сальник': ('Двигатель и выхлопная система', 'Сальники'),
    'прокладка': ('Двигатель и выхлопная система', 'Прокладки'),
    'ремень': ('Двигатель и выхлопная система', 'Ремни'),
    
    # Детали подвески
    'амортизатор': ('Детали подвески', 'Амортизаторы'),
    'пружина': ('Детали подвески', 'Пружины'),
    'рычаг': ('Детали подвески', 'Рычаги'),
    'сайлентблок': ('Детали подвески', 'Сайлентблоки'),
    'шаровая': ('Детали подвески', 'Шаровые опоры'),
    'подшипник ступицы': ('Детали подвески', 'Подшипники ступицы'),
    'ступица': ('Детали подвески', 'Ступицы'),
    'стойка': ('Детали подвески', 'Стойки'),
    'тяга': ('Детали подвески', 'Тяги'),
    'наконечник': ('Детали подвески', 'Наконечники'),
    
    # Трансмиссия и тормозная система
    'кпп': ('Трансмиссия и тормозная система', 'КПП'),
    'коробка передач': ('Трансмиссия и тормозная система', 'КПП'),
    'сцепление': ('Трансмиссия и тормозная система', 'Сцепление'),
    'корзина сцепления': ('Трансмиссия и тормозная система', 'Сцепление'),
    'диск сцепления': ('Трансмиссия и тормозная система', 'Сцепление'),
    'редуктор': ('Трансмиссия и тормозная система', 'Редукторы'),
    'полуось': ('Трансмиссия и тормозная система', 'Полуоси'),
    'шрус': ('Трансмиссия и тормозная система', 'ШРУСы'),
    'кардан': ('Трансмиссия и тормозная система', 'Карданы'),
    'крестовина': ('Трансмиссия и тормозная система', 'Крестовины'),

    'Запорная втулка': ('Трансмиссия и тормозная система', 'Втулка бронзовая'),
    'хаб': ('Трансмиссия и тормозная система', 'Лок/Хаб'),
    'лок хаб': ('Трансмиссия и тормозная система', 'Лок/Хаб'),
    'лок/хаб': ('Трансмиссия и тормозная система', 'Лок/Хаб'),
    'крышка хаба': ('Трансмиссия и тормозная система', 'Крышка электрического хаба'),
    'крышка электрического хаба': ('Трансмиссия и тормозная система', 'Крышка электрического хаба'),
    'тормоз': ('Трансмиссия и тормозная система', 'Тормозные колодки'),
    'колодки': ('Трансмиссия и тормозная система', 'Тормозные колодки'),
    'диск тормозной': ('Трансмиссия и тормозная система', 'Тормозные диски'),
    'суппорт': ('Трансмиссия и тормозная система', 'Суппорты'),
}

# Базовые бренды (используются если БД недоступна)
_DEFAULT_BRANDS = [
    # Японские автопроизводители
    'Toyota', 'Isuzu', 'Hino', 'Mitsubishi', 'Nissan', 'Mazda', 'Honda', 'Suzuki',
    'Daihatsu', 'Subaru', 'Lexus', 'Infiniti', 'Acura',
    # Корейские автопроизводители
    'Hyundai', 'Kia', 'Daewoo', 'Ssangyong', 'Genesis',
    # Европейские автопроизводители
    'Volvo', 'Scania', 'MAN', 'Mercedes', 'BMW', 'Audi', 'Volkswagen',
    'DAF', 'Iveco', 'Renault', 'Peugeot', 'Citroen', 'Opel',
    # Американские автопроизводители
    'Ford', 'Chevrolet', 'Cadillac', 'Jeep', 'Dodge', 'Chrysler',
    # Китайские автопроизводители
    'Chery', 'Geely', 'Haval', 'Great Wall', 'BYD', 'Lifan', 'Changan',
    # Производители запчастей - электрика
    'Bosch', 'Denso', 'Aisin', 'NGK', 'HKT', 'Valeo', 'Hitachi', 'Delco',
    # Производители запчастей - подвеска/трансмиссия
    'KYB', 'Monroe', 'Sachs', 'LUK', 'INA', 'SKF', 'NTN', 'Koyo', 'NSK',
    'Mobis', 'Mando', 'CTR', 'GMB', 'FEBEST', 'ASAKASHI', 'MASUMA', 'GKN',
    'TOYO', 'GUT', 'Kayaba', 'Tokico',
    # Производители запчастей - двигатель/фильтры
    'NPR', 'Mahle', 'Knecht', 'Mann', 'Filtron', 'Nipparts', 'Japan Parts',
    'Teikin', 'TP', 'Riken', 'Hastings',
    # Производители запчастей - сальники/прокладки/ремни
    'NOK', 'Corteco', 'Elring', 'Victor Reinz', 'Goetze', 'Payen',
    'Gates', 'Dayco', 'Continental', 'Bando', 'Mitsuboshi',
    # Производители запчастей - тормоза
    'Akebono', 'Advics', 'Nisshinbo', 'Sumitomo', 'TRW', 'ATE', 'Brembo',
    # Производители запчастей - турбины
    'Garrett', 'IHI', 'MHI', 'Holset', 'BorgWarner',
    # Прочие бренды
    'ACDelco', 'Motorcraft', 'Mopar', 'OE', 'Genuine',
]

# Кэш для брендов из БД
_brands_cache = None
_brands_cache_time = None

def get_known_brands():
    """
    Получает список известных брендов из базы данных.
    Кэширует результат на 5 минут.
    Если справочник пуст — использует базовые бренды.
    """
    global _brands_cache, _brands_cache_time
    import time
    
    current_time = time.time()
    
    # Если кэш действителен (менее 5 минут), возвращаем его
    if _brands_cache is not None and _brands_cache_time is not None:
        if current_time - _brands_cache_time < 300:  # 5 минут
            return _brands_cache
    
    try:
        from catalog.models import Brand
        # Получаем активные бренды из БД
        db_brands = list(Brand.objects.filter(is_active=True).values_list('name', flat=True))
        
        # Если справочник не пуст — используем только его
        if db_brands:
            _brands_cache = db_brands
        else:
            # Если справочник пуст — используем базовые (для автоопределения при импорте)
            _brands_cache = _DEFAULT_BRANDS
        
        _brands_cache_time = current_time
        return _brands_cache
    except Exception:
        # Если БД недоступна, используем базовые
        return _DEFAULT_BRANDS

def clear_brands_cache():
    """Очищает кэш брендов (вызывать после изменений в админке)."""
    global _brands_cache, _brands_cache_time
    _brands_cache = None
    _brands_cache_time = None

# Для обратной совместимости
KNOWN_BRANDS = _DEFAULT_BRANDS


def detect_category(text):
    """
    Автоматически определяет категорию по ключевым словам.
    
    1. Сначала ищет в категориях из базы данных (по полю keywords)
    2. Если не найдено, использует жёстко заданные MAIN_CATEGORIES
       (проверяет более длинные/специфичные ключевые слова первыми)
    3. По умолчанию возвращает 'Двигатель и выхлопная система'
    """
    text_lower = text.lower()
    
    # 1. Сначала проверяем категории из базы данных (корневые с ключевыми словами)
    try:
        from .models import Category
        # Получаем корневые категории с заполненными ключевыми словами
        db_categories = Category.objects.filter(
            parent__isnull=True,
            is_active=True,
            keywords__isnull=False
        ).exclude(keywords='')
        
        # Сортируем ключевые слова по длине (более длинные = более специфичные первыми)
        for category in db_categories:
            keywords_list = category.get_keywords_list()
            # Сортируем по длине в убывающем порядке
            sorted_keywords = sorted(keywords_list, key=lambda x: len(x), reverse=True)
            for keyword in sorted_keywords:
                if keyword in text_lower:
                    return category.name
    except Exception:
        # Если база данных недоступна, используем hardcoded
        pass
    
    # 2. Если не нашли в БД, используем hardcoded категории
    # Сортируем ключевые слова по длине для каждой категории (более специфичные первыми)
    # Сначала собираем все ключевые слова с их категориями и сортируем глобально по длине
    all_keywords = []
    for category_name, keywords in MAIN_CATEGORIES.items():
        for keyword in keywords:
            all_keywords.append((len(keyword), keyword.lower(), category_name))
    
    # Сортируем по длине в убывающем порядке (самые длинные/специфичные первыми)
    all_keywords.sort(key=lambda x: x[0], reverse=True)
    
    # Проверяем в порядке от самых специфичных к общим
    for length, keyword, category_name in all_keywords:
        if keyword in text_lower:
            return category_name
    
    # По умолчанию - Двигатель и выхлопная система
    return 'Двигатель и выхлопная система'


def detect_subcategory_info(text, use_db_subcategories: bool = True):
    """
    Определяет подкатегорию по ключевым словам.
    Возвращает кортеж (основная_категория, подкатегория) или None.
    """
    text_lower = text.lower()

    if use_db_subcategories:
        # 0) Сначала проверяем подкатегории из БД (динамические, настраиваются в админке).
        # Подкатегория = Category с parent != None.
        # ВАЖНО: не требуем заполненный keywords, иначе подкатегории без keywords
        # вообще не участвуют в распределении и товары падают в корень.
        try:
            db_subcats = Category.objects.filter(
                parent__isnull=False,
                is_active=True,
            )

            # Собираем все (keyword -> (parent_name, subcat_name)), сортируем по длине keyword
            candidates = []
            for subcat in db_subcats.select_related('parent'):
                parent = subcat.parent
                if not parent or not parent.is_active:
                    continue
                for kw in subcat.get_keywords_list():
                    candidates.append((len(kw), kw, parent.name, subcat.name))
                name_kw = (subcat.name or '').strip().lower()
                if name_kw:
                    candidates.append((len(name_kw), name_kw, parent.name, subcat.name))

            candidates.sort(key=lambda x: x[0], reverse=True)
            for _len, kw, parent_name, subcat_name in candidates:
                if kw and kw in text_lower:
                    return (parent_name, subcat_name)
        except Exception:
            # Если БД недоступна/ошибка — fallback на хардкод ниже
            pass
    
    for keyword, (main_cat, subcat) in SUBCATEGORY_KEYWORDS.items():
        if keyword.lower() in text_lower:
            return (main_cat, subcat)
    
    return None


def _sanitize_subcategory_name(raw_name: str) -> str:
    """Нормализует название подкатегории перед созданием/сравнением."""
    name = str(raw_name or '').strip()
    if not name:
        return ''
    # Убираем служебные хвосты вида "(12)".
    name = re.sub(r'\(\s*\d+\s*\)', '', name)
    # Убираем крайние разделители/мусор.
    name = name.strip(" \t\r\n,;:|/\\-_")
    # Схлопываем пробелы.
    name = re.sub(r'\s+', ' ', name).strip()
    return name


def _is_valid_subcategory_name(raw_name: str) -> bool:
    """Фильтр от пустых/мусорных автоподкатегорий."""
    name = _sanitize_subcategory_name(raw_name)
    if not name:
        return False

    lowered = name.lower()
    if lowered in FORBIDDEN_SUBCATEGORY_NAMES:
        return False

    # Не создаём слишком короткие и служебные значения.
    stop_words = {'и', 'или', 'для', 'под', 'над', 'на', 'в', 'по', 'к', 'от', 'до'}
    if lowered in stop_words:
        return False
    if len(lowered) < 3:
        return False
    if len(name) > 60:
        return False
    if ',' in name:
        return False
    if len(name.split()) > 4:
        return False
    # Отсекаем OEM/размеры/коды, чтобы не плодить "подкатегории-названия товаров".
    if re.search(r'\d', name):
        return False
    # Отсекаем слова-бренды (KOYO, TOYOTA и т.п.) из названия подкатегорий.
    brand_tokens = {str(b).strip().lower() for b in KNOWN_BRANDS if str(b).strip()}
    name_tokens = {t.strip().lower() for t in re.split(r'[\s/\\-]+', name) if t and t.strip()}
    if name_tokens.intersection(brand_tokens):
        return False

    # Должны присутствовать буквы (а не только цифры/знаки).
    if not re.search(r'[а-яёa-z]', lowered, re.IGNORECASE):
        return False
    return True


def _detect_target_root_for_subcategory(subcategory_name: str) -> str | None:
    """Определяет целевую корневую категорию для подкатегории по полным правилам."""
    name_lower = str(subcategory_name or '').strip().lower()
    if not name_lower:
        return None

    # 0) Сначала проверяем явные правила (самый высокий приоритет).
    explicit_target = ROOT_CATEGORY_EXPLICIT_RULES.get(name_lower)
    if explicit_target:
        return explicit_target

    rules = _build_root_category_token_rules()

    # Считаем "вес" совпадений по каждому корню и выбираем самый сильный.
    scores = {}
    for root_name, tokens in rules.items():
        score = 0
        for token in tokens:
            tok = str(token or '').strip().lower()
            if not tok:
                continue
            if name_lower == tok:
                score += 10  # полное совпадение имени — максимальный приоритет
            elif tok in name_lower:
                score += 2
        if score > 0:
            scores[root_name] = score

    if not scores:
        return None

    # Если два корня с одинаковым score, ничего не меняем (избегаем спорных переносов).
    best = sorted(scores.items(), key=lambda x: x[1], reverse=True)
    if len(best) > 1 and best[0][1] == best[1][1]:
        return None
    return best[0][0]


def rebalance_subcategory_roots() -> dict:
    """
    Переносит подкатегории под корректные корневые категории по доменным правилам.
    Если в целевой корневой уже есть подкатегория с тем же именем — переносит товары в неё
    и деактивирует дубликат.
    """
    stats = {'moved': 0, 'merged': 0}
    roots = {
        c.name.strip().lower(): c
        for c in Category.objects.filter(parent__isnull=True, is_active=True)
    }
    if not roots:
        return stats

    subcats = Category.objects.filter(parent__isnull=False).select_related('parent')
    for child in subcats:
        child_name = (child.name or '').strip()
        if not child_name:
            continue
        target_root_name = _detect_target_root_for_subcategory(child_name)
        if not target_root_name:
            continue
        target_root = roots.get(target_root_name.strip().lower())
        if not target_root:
            continue
        if child.parent_id == target_root.id:
            continue

        # Если такая подкатегория уже существует под нужным корнем, объединяем.
        target_same = Category.objects.filter(
            parent=target_root,
            name__iexact=child_name,
        ).first()

        if target_same and target_same.id != child.id:
            Product.objects.filter(category=child).update(category=target_same)
            if child.is_active:
                child.is_active = False
                child.save(update_fields=['is_active', 'updated_at'])
            stats['merged'] += 1
            continue

        child.parent = target_root
        if not child.is_active:
            child.is_active = True
            child.save(update_fields=['parent', 'is_active', 'updated_at'])
        else:
            child.save(update_fields=['parent', 'updated_at'])
        stats['moved'] += 1

    return stats


def sync_subcategories_from_keywords(parent_category: Category, *, deactivate_removed: bool = True):
    """
    Синхронизирует подкатегории (children) из ключевых слов родительской категории.

    Логика:
    - parent_category.keywords = "шаровая, амортизатор, пружина"
    - создаст/обновит дочерние категории с именами: "Шаровая", "Амортизатор", "Пружина"
    - каждой дочке выставит keywords равным своему имени (чтобы detect_subcategory_info мог находить)
    - если ключевые слова удалены, а deactivate_removed=True — отключит лишние дочерние категории (is_active=False)
    - предотвращает дублирование подкатегорий (например, "Радиатор" и "Радиаторы" → только "Радиатор")
    """
    if not parent_category:
        return (0, 0, 0)

    # Источник истины — keywords в админке.
    # Не добавляем "эталонные" ключи принудительно, иначе удалённые админом
    # подкатегории будут возвращаться после каждого обмена.
    fixed_keywords_raw = FIXED_ROOT_SUBCATEGORIES.get((parent_category.name or '').strip(), [])
    manual_keywords_raw = [k.strip() for k in str(parent_category.keywords or '').split(',') if k and k.strip()]

    # Используем только ручные (админские) ключевые слова.
    merged_keywords_raw = []
    seen_merged = set()
    for kw in list(manual_keywords_raw):
        kw_clean = _sanitize_subcategory_name(kw)
        if not kw_clean:
            continue
        kw_clean = CANONICAL_SUBCATEGORY_ALIASES.get(kw_clean.lower(), kw_clean)
        if not _is_valid_subcategory_name(kw_clean):
            continue
        k_norm = kw_clean.lower()
        if k_norm in seen_merged:
            continue
        seen_merged.add(k_norm)
        merged_keywords_raw.append(kw_clean)

    keywords = [k.lower() for k in merged_keywords_raw] if merged_keywords_raw else parent_category.get_keywords_list()
    # Не синхронизируем, если ключевых слов нет
    if not keywords:
        return (0, 0, 0)

    def _is_cyrillic_keyword(s: str) -> bool:
        # Создаём подкатегории только по ключам с кириллицей, чтобы не плодить engine/piston/valve и т.п.
        # (англ. ключевые слова могут оставаться в keywords для автоопределения категории).
        return bool(re.search(r'[а-яё]', s, re.IGNORECASE))

    def _normalize_to_singular(word: str) -> str:
        """
        Приводит русское слово к единственному числу для группировки дубликатов.
        Например: "радиаторы" → "радиатор", "генераторы" → "генератор", "стартеры" → "стартер"
        """
        word_lower = word.lower().strip()
        if not word_lower:
            return word_lower
        
        # Множественное число: заканчивается на -ы, -и, -а, -я
        # Убираем окончания множественного числа
        
        # Самый частый случай: окончание -ы (радиаторы, генераторы, стартеры, термостаты)
        if word_lower.endswith('ы') and len(word_lower) > 2:
            return word_lower[:-1]  # радиаторы → радиатор
        
        # Окончание -и (более редкое, но встречается)
        elif word_lower.endswith('и') and len(word_lower) > 3:
            # Проверяем, что перед "и" согласная (не гласная)
            # Это поможет отличить множественное число от других слов
            prev_char = word_lower[-2]
            if prev_char not in 'аеёиоуыэюя':
                return word_lower[:-1]  # генераторы → генератор (если было "генератори")
        
        # Окончание -а (дома → дом, но осторожно, так как много слов на -а в единственном числе)
        elif word_lower.endswith('а') and len(word_lower) > 4:
            # Только если перед "а" согласная и слово достаточно длинное
            prev_char = word_lower[-2]
            if prev_char not in 'аеёиоуыэюя':
                # Дополнительная проверка: не обрабатываем слова, которые могут быть в единственном числе
                # Например, "пружина" не трогаем, но "дома" → "дом"
                return word_lower[:-1]
        
        # Окончание -я (поля → поле, но редко в наших категориях)
        # Пока не обрабатываем, так как это может быть часть слова
        
        return word_lower

    # Подготавливаем список keyword в нижнем регистре для детекта "обрезков".
    lowered_keywords = []
    for kw in keywords:
        kw_clean = (kw or '').strip().lower()
        if kw_clean:
            lowered_keywords.append(kw_clean)

    def _looks_like_truncated_keyword(kw_lower: str) -> bool:
        """
        Определяет "обрезанные" ключи (стемы), которые не должны становиться подкатегориями.
        Примеры: "автономн", "топливн", "трубк" при наличии более длинных вариантов.
        """
        if not kw_lower or ' ' in kw_lower:
            return False
        # Если есть более длинный keyword, начинающийся с этого стема — это обрезок.
        for other in lowered_keywords:
            if other == kw_lower:
                continue
            # Если это обычная пара ед./мн. числа, это не обрезок.
            if _normalize_to_singular(other) == kw_lower:
                continue
            if len(other) <= len(kw_lower) + 1:
                continue
            if other.startswith(kw_lower):
                # Считаем обрезком только если продолжение идет БЕЗ разделителя.
                # "прокладка гбц" -> не обрезок, "топливные" для "топливн" -> обрезок.
                next_char = other[len(kw_lower)]
                if not next_char.isalpha():
                    continue
                # Для "обрезков" обычно после стема идет гласная: топливн->топливные, трубк->трубки.
                # Случаи вроде провод->проводка (после основы согласная "к") не считаем обрезком.
                if next_char.lower() not in 'аеёиоуыэюя':
                    continue
                return True
        return False

    # Группируем ключевые слова по нормализованной форме (единственное число)
    # чтобы избежать дубликатов типа "Радиатор" и "Радиаторы"
    normalized_groups = {}  # {normalized_key: (display_name, keyword_lower)}
    fixed_display_by_lower = {str(x).strip().lower(): str(x).strip() for x in fixed_keywords_raw}
    
    for kw in keywords:
        kw_clean = _sanitize_subcategory_name(kw)
        if not kw_clean:
            continue
        kw_clean = CANONICAL_SUBCATEGORY_ALIASES.get(kw_clean.lower(), kw_clean)
        if not _is_valid_subcategory_name(kw_clean):
            continue
        if not _is_cyrillic_keyword(kw_clean):
            continue
        if _looks_like_truncated_keyword(kw_clean.lower()):
            # Не создаем подкатегории из "обрезанных" стемов.
            continue
        
        # Нормализуем к единственному числу для группировки
        normalized = _normalize_to_singular(kw_clean)
        
        # Если уже есть слово с такой нормализованной формой, выбираем более короткое
        # (обычно единственное число короче множественного)
        display_name = fixed_display_by_lower.get(kw_clean.lower(), capfirst(kw_clean))
        if normalized not in normalized_groups:
            normalized_groups[normalized] = (display_name, kw_clean.lower())
        else:
            existing_name, existing_kw = normalized_groups[normalized]
            # Предпочитаем единственное число (более короткое слово)
            if len(kw_clean) < len(existing_kw):
                normalized_groups[normalized] = (display_name, kw_clean.lower())
            # Если одинаковой длины, предпочитаем то, что уже в единственном числе
            elif len(kw_clean) == len(existing_kw):
                if not kw_clean.lower().endswith(('ы', 'и', 'а', 'я')):
                    normalized_groups[normalized] = (display_name, kw_clean.lower())

    # Формируем список уникальных имен подкатегорий
    desired_names = [name for name, _ in normalized_groups.values()]
    # Словарь для быстрого поиска: normalized_key -> (display_name, keyword)
    normalized_to_display = {_normalize_to_singular(kw.lower()): (name, kw.lower()) 
                             for name, kw in normalized_groups.values()}

    created = 0
    updated = 0
    deactivated = 0

    # Существующие дети под этим родителем.
    # Создаем индексы и заранее схлопываем exact-дубли по имени.
    existing_children = list(Category.objects.filter(parent=parent_category).annotate(products_count=Count('products')))
    existing_children_by_name = {}
    exact_duplicates_to_deactivate = []
    for child in existing_children:
        key = child.name.strip().lower()
        if key not in existing_children_by_name:
            existing_children_by_name[key] = child
            continue
        keeper = existing_children_by_name[key]
        # Оставляем наиболее "ценную" категорию: больше товаров, активная, меньший id.
        keeper_score = (getattr(keeper, 'products_count', 0), int(bool(keeper.is_active)), -keeper.id)
        child_score = (getattr(child, 'products_count', 0), int(bool(child.is_active)), -child.id)
        if child_score > keeper_score:
            exact_duplicates_to_deactivate.append(keeper)
            existing_children_by_name[key] = child
        else:
            exact_duplicates_to_deactivate.append(child)

    for duplicate in exact_duplicates_to_deactivate:
        if duplicate.is_active:
            duplicate.is_active = False
            duplicate.save(update_fields=['is_active', 'updated_at'])
            deactivated += 1

    existing_children_by_normalized = {}
    duplicates_to_deactivate = []  # Список дубликатов для деактивации
    
    for name_lower, child in existing_children_by_name.items():
        normalized = _normalize_to_singular(name_lower)
        # Если уже есть запись с такой нормализацией, выбираем более короткое имя
        if normalized not in existing_children_by_normalized:
            existing_children_by_normalized[normalized] = child
        else:
            existing = existing_children_by_normalized[normalized]
            existing_name_lower = existing.name.strip().lower()
            # Предпочитаем более короткое имя (обычно единственное число)
            if len(name_lower) < len(existing_name_lower):
                # Старая запись становится дубликатом
                duplicates_to_deactivate.append(existing)
                existing_children_by_normalized[normalized] = child
            else:
                # Текущая запись - дубликат
                duplicates_to_deactivate.append(child)
    
    # Деактивируем найденные дубликаты (если они автосгенерированные)
    for duplicate in duplicates_to_deactivate:
        duplicate_keywords = (duplicate.keywords or '').strip().lower()
        duplicate_name = duplicate.name.strip().lower()
        # Деактивируем только автосгенерированные (keywords совпадает с именем)
        if duplicate_keywords == duplicate_name or _normalize_to_singular(duplicate_keywords) == _normalize_to_singular(duplicate_name):
            if duplicate.is_active:
                duplicate.is_active = False
                duplicate.save(update_fields=['is_active', 'updated_at'])
                deactivated += 1

    # Принудительно отключаем запрещённые подкатегории (независимо от способа создания).
    for child in Category.objects.filter(parent=parent_category, is_active=True):
        if child.name.strip().lower() in FORBIDDEN_SUBCATEGORY_NAMES:
            child.is_active = False
            child.save(update_fields=['is_active', 'updated_at'])
            deactivated += 1

    # Для старых/дублирующих алиасов: если подкатегория пустая, отключаем её.
    alias_names_lower = set(CANONICAL_SUBCATEGORY_ALIASES.keys())
    for child in Category.objects.filter(parent=parent_category, is_active=True):
        child_name_lower = child.name.strip().lower()
        if child_name_lower not in alias_names_lower:
            continue
        has_products = child.products.exists()
        if not has_products:
            child.is_active = False
            child.save(update_fields=['is_active', 'updated_at'])
            deactivated += 1

    for name in desired_names:
        name = _sanitize_subcategory_name(name)
        if not _is_valid_subcategory_name(name):
            continue
        key = name.strip().lower()
        normalized_key = _normalize_to_singular(key)
        
        # Сначала ищем по точному совпадению
        child = existing_children_by_name.get(key)
        
        # Если не нашли, ищем по нормализованному ключу (для объединения дубликатов)
        if not child and normalized_key in existing_children_by_normalized:
            child = existing_children_by_normalized[normalized_key]
            # Если имя отличается, обновляем его на желаемое (единственное число)
            if child.name.strip().lower() != key:
                child.name = name.strip()
                child.save(update_fields=['name', 'updated_at'])
        
        if child:
            changed = False
            if child.parent_id != parent_category.id:
                child.parent = parent_category
                changed = True
            if not child.is_active:
                child.is_active = True
                changed = True
            # Обновляем keywords: добавляем все варианты (единственное и множественное число)
            desired_kw = normalized_to_display.get(normalized_key, (name, key))[1]
            current_kw = (child.keywords or '').strip().lower()
            if current_kw != desired_kw:
                child.keywords = desired_kw
                changed = True
            if changed:
                child.save(update_fields=['parent', 'is_active', 'keywords', 'updated_at'])
                updated += 1
        else:
            # Создаем новую подкатегорию
            desired_kw = normalized_to_display.get(normalized_key, (name, key))[1]
            Category.objects.create(
                name=name.strip(),
                parent=parent_category,
                is_active=True,
                keywords=desired_kw,
            )
            created += 1

    if deactivate_removed:
        # Создаем множество нормализованных ключей желаемых подкатегорий
        desired_normalized_set = set(_normalize_to_singular(n.strip().lower()) 
                                     for n in desired_names if n.strip())
        
        for name_lower, child in existing_children_by_name.items():
            if not child.is_active:
                continue
            
            normalized_name = _normalize_to_singular(name_lower)
            
            # Проверяем, есть ли эта подкатегория в желаемых (по нормализованному ключу)
            if normalized_name in desired_normalized_set:
                continue  # Эта подкатегория нужна, не деактивируем
            
            # Отключаем только те, которые выглядят как "автосгенерированные" (keyword == name)
            child_keywords = (child.keywords or '').strip().lower()
            if child_keywords == name_lower or _normalize_to_singular(child_keywords) == normalized_name:
                child.is_active = False
                child.save(update_fields=['is_active', 'updated_at'])
                deactivated += 1

    return (created, updated, deactivated)


def sync_all_subcategories_from_keywords(*, root_only: bool = True, deactivate_removed: bool = False):
    """
    Синхронизирует подкатегории по keywords для всех категорий.
    Обычно вызывается перед/после обмена или при массовом обновлении.
    """
    qs = Category.objects.filter(is_active=True, keywords__isnull=False).exclude(keywords='')
    if root_only:
        qs = qs.filter(parent__isnull=True)

    totals = {'created': 0, 'updated': 0, 'deactivated': 0}
    for cat in qs:
        c, u, d = sync_subcategories_from_keywords(cat, deactivate_removed=deactivate_removed)
        totals['created'] += c
        totals['updated'] += u
        totals['deactivated'] += d

    # Дополнительно выравниваем корни у уже существующих подкатегорий
    # по доменным правилам (особенно для тормозных/трансмиссионных).
    rebalance_stats = rebalance_subcategory_roots()
    totals['moved'] = rebalance_stats.get('moved', 0)
    totals['merged'] = rebalance_stats.get('merged', 0)
    return totals


def merge_duplicate_subcategories(*, dry_run: bool = True, delete_empty_duplicates: bool = False) -> dict:
    """
    Сливает дубли подкатегорий под одним родителем (регистронезависимо по имени).
    Логика:
    - выбирает "основную" категорию (больше товаров -> активная -> меньший id);
    - переносит товары из дублей в основную;
    - переносит дочерние категории дублей к основной;
    - объединяет keywords;
    - дубли деактивирует.
    """
    stats = {
        'groups': 0,
        'merged_categories': 0,
        'moved_products': 0,
        'moved_children': 0,
        'deactivated': 0,
        'deleted': 0,
    }

    subcats = list(
        Category.objects.filter(parent__isnull=False).select_related('parent').annotate(
            products_count=Count('products')
        )
    )

    grouped = {}
    for cat in subcats:
        normalized_name = _sanitize_subcategory_name(cat.name or '').lower()
        key = (cat.parent_id, normalized_name)
        grouped.setdefault(key, []).append(cat)

    for (_parent_id, _name_key), cats in grouped.items():
        if len(cats) < 2:
            continue
        stats['groups'] += 1

        cats_sorted = sorted(
            cats,
            key=lambda c: (getattr(c, 'products_count', 0), int(bool(c.is_active)), -c.id),
            reverse=True,
        )
        keeper = cats_sorted[0]
        duplicates = cats_sorted[1:]

        # Объединяем keywords в keeper.
        keeper_keywords = {k.strip().lower() for k in str(keeper.keywords or '').split(',') if k and k.strip()}
        for dup in duplicates:
            dup_keywords = [k.strip().lower() for k in str(dup.keywords or '').split(',') if k and k.strip()]
            keeper_keywords.update(dup_keywords)
        merged_kw = ', '.join(sorted(keeper_keywords))
        if merged_kw != (keeper.keywords or '').strip():
            if not dry_run:
                keeper.keywords = merged_kw
                keeper.save(update_fields=['keywords', 'updated_at'])

        for dup in duplicates:
            moved_products = Product.objects.filter(category=dup).count()
            moved_children = Category.objects.filter(parent=dup).exclude(id=keeper.id).count()

            stats['moved_products'] += moved_products
            stats['moved_children'] += moved_children
            stats['merged_categories'] += 1

            if dry_run:
                continue

            if moved_products:
                Product.objects.filter(category=dup).update(category=keeper)
            if moved_children:
                Category.objects.filter(parent=dup).exclude(id=keeper.id).update(parent=keeper)

            if dup.is_active:
                dup.is_active = False
                dup.save(update_fields=['is_active', 'updated_at'])
                stats['deactivated'] += 1

            # Опционально удаляем полностью пустые дубли,
            # чтобы они исчезли из админки и не путали операторов.
            if delete_empty_duplicates:
                has_products_after = Product.objects.filter(category=dup).exists()
                has_children_after = Category.objects.filter(parent=dup).exists()
                if (not has_products_after) and (not has_children_after):
                    dup.delete()
                    stats['deleted'] += 1

    return stats


def detect_brand(text):
    """
    Автоматически определяет бренд по тексту.
    Использует бренды из базы данных.
    
    Важно: TOYO и TOYOTA - это разные бренды!
    Проверяет более длинные совпадения первыми, чтобы если в тексте есть "TOYOTA",
    то находился именно "TOYOTA", а не "TOYO".
    Но если в тексте только "TOYO", то находится именно "TOYO".
    """
    text_upper = text.upper()
    known_brands = get_known_brands()
    
    # Сортируем бренды по длине в убывающем порядке, чтобы более длинные совпадения проверялись первыми
    # Это важно для случаев, когда один бренд является частью другого (например, TOYO и TOYOTA)
    sorted_brands = sorted(known_brands, key=lambda x: len(x), reverse=True)
    
    for brand in sorted_brands:
        brand_upper = brand.upper()
        # Используем более точную проверку: бренд должен быть отдельным словом
        # Учитываем различные разделители: пробелы, запятые, начало/конец строки
        # Паттерн: начало строки ИЛИ не буква/цифра, затем бренд, затем не буква/цифра ИЛИ конец строки
        # Это гарантирует, что "TOYO" не будет найден в "TOYOTA", и наоборот
        pattern = r'(?:^|[^A-Z0-9])' + re.escape(brand_upper) + r'(?:[^A-Z0-9]|$)'
        if re.search(pattern, text_upper):
            return brand
    
    return None


def extract_article(text):
    """
    Извлекает артикул из текста.
    Артикул обычно содержит буквы и цифры, например: 23300-78090, ME220745, 1-13200-469-0
    Для крестовин TOYO формат: TT-124, TU-1210, GUT-25
    """
    t = (text or '').strip()
    if re.fullmatch(r'\d{5,12}', t):
        return t.upper()
    # Паттерны для артикулов (в порядке приоритета)
    patterns = [
        # TOYO/GUT style: TT-124, TU-1210, GUT-25, GU-1210 (2-3 буквы + дефис + 1-4 цифры)
        r'\b([A-Z]{2,3}-\d{1,4})\b',
        # OEM с буквой во второй части: 48510-B1020, 23731-35U10, 16100-6935R
        r'\b(\d{5}-[A-Z0-9]{3,6})\b',
        r'\b(\d{5}-\d{5})\b',  # Toyota style: 23300-78090
        r'\b([A-Z]{2}\d{6})\b',  # Mitsubishi style: ME220745
        r'\b(\d-\d{5}-\d{3}-\d)\b',  # Isuzu style: 1-13200-469-0
        r'\b(\d{6})\b',  # 6-digit codes: 332120, 331008
        r'\b(\d{7})\b',  # 7-digit codes (кросс-номера в имени файла)
        r'\b([A-Z0-9\-]{6,20})\b',  # Generic alphanumeric with dashes
    ]
    
    known_brands = get_known_brands()
    known_brands_upper = [b.upper() for b in known_brands]
    
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            candidate = match.group(1).upper()
            # Исключаем известные бренды
            if candidate not in known_brands_upper:
                return candidate
    
    return None


def parse_product_name(name):
    """
    Парсит название товара и извлекает данные.
    Возвращает словарь с полями: brand, article, category, clean_name, oem_number, applicability, characteristics
    
    Поддерживает 4 типа номенклатуры:
    1. Наименование и размер: "Газлифт 20*450"
       - Извлекает: размер (20*450) → characteristics
    2. Характеристика с одним OEM: "Клапан VVTI TOYOTA 15330-20010 1MZFE"
       - Извлекает: бренд (TOYOTA), OEM (15330-20010) → article и cross_numbers, применимость (1MZFE)
    3. Характеристика с фирменным артикулом и OEM: "Диск сцепления TOYOTA TYD150U 31250-25160 1KDFTV 260*170*10*29"
       - Извлекает: бренд (TOYOTA), артикул (TYD150U) → article, OEM (31250-25160) → cross_numbers, 
         применимость (1KDFTV), размер (260*170*10*29) → characteristics
    4. Характеристика с двумя фирменными артикулами и OEM: "Свеча зажигания DENSO IK16#4(5303#4)/BKR5EIX-11(5464) 90919-01209 1GFE IRIDIUM"
       - Извлекает: бренд (DENSO), артикулы (IK16#4(5303#4)/BKR5EIX-11(5464)) → article, 
         OEM (90919-01209) → cross_numbers, применимость (1GFE), материал (IRIDIUM) → characteristics
    """
    result = {
        'brand': None,
        'article': None,
        'category': None,
        'clean_name': name,
        'oem_number': None,
        'applicability': None,
        'characteristics': None,
        'cross_numbers': [],  # Кросс-номера (второй артикул из TIS-166/GUIS-66 и т.д.)
    }
    
    # Определяем категорию
    result['category'] = detect_category(name)
    
    # Определяем бренд
    result['brand'] = detect_brand(name)
    
    # Ищем OEM номер в разных форматах
    # Форматы OEM: 15330-20010, 31250-25160, 90919-01209, 48510-B1020, 51601-S5P-G03
    # Паттерн: 5 цифр + дефис + 5 цифр/букв (Toyota/Nissan/Honda стиль)
    # Или: 5 цифр + дефис + буквы + цифры (Nissan стиль: 22620-AA000)
    
    # Сначала ищем стандартный формат OEM: 5 цифр-5 цифр или 5 цифр-буквы-цифры
    # ВАЖНО: Также ищем форматы типа 8-97080-505-0 (1 цифра-5 цифр-3 цифры-1 цифра) и 97080-505 (5 цифр-3 цифры)
    oem_patterns = [
        r'\b(\d{1}-\d{5}-\d{3}-\d{1})\b',  # Формат: 8-97080-505-0
        r'\b(\d{5}-\d{3})\b',  # Формат: 97080-505
        r'\b(\d{5}-\d{5})\b',  # Toyota/Honda: 15330-20010, 31250-25160, 90919-01209
        r'\b(\d{5}-[A-Z]{1,2}\d{3}[A-Z]?)\b',  # Nissan: 22620-AA000, 16546-ED00A
        r'\b(\d{5}-[A-Z0-9]{3,6})\b',  # Общий формат: 48510-B1020, 51601-S5P-G03
    ]
    
    # ВАЖНО: Собираем ВСЕ OEM номера для кросс-номеров
    all_oem_numbers = []
    for pattern in oem_patterns:
        oem_matches = re.findall(pattern, name)
        if oem_matches:
            for oem in oem_matches:
            # Проверяем, что это не часть артикула или другого кода
            # OEM обычно не содержит специальных символов кроме дефиса
                # Поддерживаем форматы: 8-97080-505-0, 97080-505, 15330-20010, 22620-AA000
                if (re.match(r'^\d{1}-\d{5}-\d{3}-\d{1}$', oem, re.IGNORECASE) or  # 8-97080-505-0
                    re.match(r'^\d{5}-\d{3}$', oem, re.IGNORECASE) or  # 97080-505
                    re.match(r'^\d{5}-[A-Z0-9\-]{3,10}$', oem, re.IGNORECASE)):  # 15330-20010, 22620-AA000
                    oem_upper = oem.upper()
                    if oem_upper not in all_oem_numbers:
                        all_oem_numbers.append(oem_upper)
    
    if all_oem_numbers:
        # Берем первый найденный OEM как основной (для артикула)
        result['oem_number'] = all_oem_numbers[0]
        # Все OEM номера добавляем в кросс-номера
        if 'cross_numbers' not in result:
            result['cross_numbers'] = []
        for oem in all_oem_numbers:
            if oem not in result['cross_numbers']:
                result['cross_numbers'].append(oem)
    
    # Если не нашли через паттерны, пробуем найти после слеша (старый формат)
    if not result['oem_number']:
        slash_positions = [i for i, char in enumerate(name) if char == '/']
        if slash_positions:
            # Берем последний слеш
            last_slash_pos = slash_positions[-1]
            after_last_slash = name[last_slash_pos + 1:].strip()
            
            # Ищем OEM номер как единое целое (до первого пробела)
            oem_match = re.match(r'^([A-Z0-9\-]{3,20})(?:\s|$)', after_last_slash)
            if oem_match:
                oem_candidate = oem_match.group(1)
                if len(oem_candidate) <= 20 and ' ' not in oem_candidate:
                    engine_pattern = re.compile(r'^\d?[A-Z]{2,4}-?F[E|D]$', re.IGNORECASE)
                    if not engine_pattern.match(oem_candidate):
                        result['oem_number'] = oem_candidate
    
    # Извлекаем фирменный артикул производителя
    # ЛОГИКА для 4 типов номенклатуры:
    # Тип 1: "Газлифт 20*450" - артикула нет
    # Тип 2: "Клапан VVTI TOYOTA 15330-20010 1MZFE" - артикула нет, только OEM
    # Тип 3: "Диск сцепления TOYOTA TYD150U 31250-25160" - фирменный артикул TYD150U
    # Тип 4: "Свеча зажигания DENSO IK16#4(5303#4)/BKR5EIX-11(5464) 90919-01209" - два артикула через слеш
    
    if result['brand']:
        brand_upper = result['brand'].upper()
        brand_escaped = re.escape(result['brand'])
        
        # Ищем фирменный артикул после бренда, перед OEM номером
        # Формат: БРЕНД [АРТИКУЛ] OEM
        if result.get('oem_number'):
            # Если есть OEM, ищем артикул между брендом и OEM
            brand_pos = name.upper().find(brand_upper)
            if brand_pos != -1:
                after_brand = name[brand_pos + len(result['brand']):].strip()
                # Ищем позицию OEM номера
                oem_pos = after_brand.upper().find(result['oem_number'].upper())
                if oem_pos > 0:
                    # Между брендом и OEM должен быть артикул
                    article_part = after_brand[:oem_pos].strip()
                    
                    # Паттерны для фирменных артикулов (в порядке приоритета)
                    article_patterns = [
                        # Тип 4: Два артикула через слеш с скобками: IK16#4(5303#4)/BKR5EIX-11(5464)
                        r'\b([A-Z0-9#\-]+(?:\([A-Z0-9#\-]+\))?/[A-Z0-9#\-]+(?:\([A-Z0-9#\-]+\))?)\b',
                        # Тип 4: Два артикула через слеш без скобок: IK16#4/BKR5EIX-11
                        r'\b([A-Z0-9#\-]+/[A-Z0-9#\-]+)\b',
                        # Тип 3: Артикул с скобками: IK16#4(5303#4)
                        r'\b([A-Z]{2,8}\d{0,4}[A-Z0-9#\-]*\([A-Z0-9#\-]+\))\b',
                        # Тип 3: Простой артикул: TYD150U, IK16#4, BKR5EIX-11
                        r'\b([A-Z]{2,8}\d{0,4}[A-Z0-9#\-]{0,10})\b',
                    ]
                    
                    for pattern in article_patterns:
                        article_match = re.search(pattern, article_part, re.IGNORECASE)
                        if article_match:
                            candidate = article_match.group(1).strip()
                            # Проверяем, что это не OEM номер (OEM обычно 5 цифр-5 цифр)
                            if not re.match(r'^\d{5}-\d{5}$', candidate):
                                # Проверяем, что это не код двигателя
                                if not re.match(r'^\d?[A-Z]{2,4}-?F[E|D]$', candidate, re.IGNORECASE):
                                    # ВАЖНО: Если содержит слеш (например, TIS-166/GUIS-66), это ПРИМЕНИМОСТЬ, не артикул!
                                    # Артикул - это OEM номер (кросс-номер)
                                    if '/' in candidate:
                                        # Это применимость, не артикул - пропускаем
                                        continue
                                    else:
                                        result['article'] = candidate.upper()
                                        break
        
        # Если не нашли через OEM, ищем стандартные форматы
        if not result['article']:
            # Для TOYO, GMB, FEBEST и подобных - ищем артикул типа TT-124, TU-1210, GUT-25
            if brand_upper in ['TOYO', 'GMB', 'FEBEST', 'ASAKASHI', 'MASUMA', 'GUT', 'GKN']:
                toyo_article_match = re.search(rf'\b{brand_escaped}\s+([A-Z]{{2,3}}-\d{{1,4}})\b', name, re.IGNORECASE)
                if toyo_article_match:
                    result['article'] = toyo_article_match.group(1).upper()
            
            # Ищем формат: бренд + пробел + артикул (буквы+цифры, может быть с дефисом, #, скобками)
            if not result['article']:
                # Паттерн: бренд + пробел + артикул (2-30 символов: буквы, цифры, дефисы, #, скобки, слеши)
                brand_article_match = re.search(rf'\b{brand_escaped}\s+([A-Z0-9#\-\(\)/]{{2,30}})\b', name, re.IGNORECASE)
                if brand_article_match:
                    candidate = brand_article_match.group(1).strip()
                    # Проверяем, что это не OEM номер (5 цифр-5 цифр)
                    if not re.match(r'^\d{5}-\d{5}$', candidate):
                        # Проверяем, что это не код двигателя
                        if not re.match(r'^\d?[A-Z]{2,4}-?F[E|D]$', candidate, re.IGNORECASE):
                            # Проверяем, что это похоже на артикул (содержит буквы)
                            if re.search(r'[A-Z]', candidate, re.IGNORECASE):
                                result['article'] = candidate.upper()
    
    # ВАЖНО: Артикул = OEM номер (кросс-номер)
    # Если не нашли фирменный артикул, используем OEM как артикул (код детали)
    # Это для типов 1 и 2, где нет фирменного артикула
    if not result['article'] and result.get('oem_number'):
        result['article'] = result['oem_number']
    
    # Если все еще не нашли, пробуем стандартные методы
    if not result['article']:
        # Ищем 6-значные числа
        article_matches = re.findall(r'\b(\d{6})\b', name)
        if article_matches:
            for match in reversed(article_matches):
                if match not in ['202512', '202518', '202425']:
                    result['article'] = match
                    break
        
        # Последняя попытка - стандартный метод
        if not result['article']:
            result['article'] = extract_article(name)
    
    # Извлекаем применимость (коды двигателей, модели и т.д.)
    # Паттерн для кодов двигателей: 1MZFE, 1KDFTV, 1GFE, 1ZRFE, 2ZRFE, 1NZ-FE, 4M40, LD20, RD28 и т.д.
    engine_pattern = r'\b(\d?[A-Z]{1,3}\d?[A-Z]{0,3}-?[A-Z]{0,2}\d{0,2}[A-Z]?)\b'
    
    applicability_parts = []
    
    # Ищем коды двигателей (формат: 1MZFE, 1KDFTV, 1GFE и т.д.)
    # Обычно они идут после OEM номера или в конце названия
    engine_matches = re.findall(r'\b(\d[A-Z]{2,5}[A-Z]?)\b', name, re.IGNORECASE)
    for eng in engine_matches:
        eng_upper = eng.upper()
        # Проверяем, что это не часть артикула или OEM номера
        if (eng_upper not in (result.get('article') or '').upper() and 
            eng_upper not in (result.get('oem_number') or '').upper() and
            len(eng_upper) >= 3 and len(eng_upper) <= 8):
            # Проверяем, что это похоже на код двигателя (содержит и буквы, и цифры)
            if re.search(r'[A-Z]', eng_upper) and re.search(r'\d', eng_upper):
                applicability_parts.append(eng_upper)
    
    # Ищем связки через слеш типа "1ZRFE/2ZRFE", "LD20/RD28" или "TIS-166/GUIS-66"
    # ВАЖНО: TIS-166/GUIS-66 - это ПРИМЕНИМОСТЬ, не артикул!
    slash_groups = re.findall(r'([A-Z0-9#\-]+(?:/[A-Z0-9#\-]+)+)', name)
    
    for group in slash_groups:
        # Проверяем, что это не артикул (артикулы обычно содержат #, скобки)
        # Артикулы типа IK16#4(5303#4)/BKR5EIX-11(5464) содержат # или скобки
        if '#' in group or '(' in group:
            continue
        # ВАЖНО: TIS-166/GUIS-66, ME700054/ME701290 - это ПРИМЕНИМОСТЬ, не артикул!
        # Артикул = OEM номер (кросс-номер)
            parts = group.split('/')
        # Проверяем, похоже ли это на применимость (коды моделей, артикулы альтернативные)
        # Формат: буквы-цифры/буквы-цифры (TIS-166/GUIS-66) или буквы+цифры/буквы+цифры
            is_applicability = all(
            re.match(r'^[A-Z0-9\-]{2,10}$', p, re.IGNORECASE)
                for p in parts
            )
            if is_applicability and len(parts) >= 2:
            # Это применимость (например, TIS-166/GUIS-66)
                applicability_parts.extend([p.upper() for p in parts])
    
    # Убираем дубликаты, сохраняя порядок
    if applicability_parts:
        seen = set()
        unique_parts = []
        for p in applicability_parts:
            p_upper = p.upper()
            if p_upper not in seen:
                seen.add(p_upper)
                unique_parts.append(p)
        if unique_parts:
            result['applicability'] = ', '.join(unique_parts)
    
    # Извлекаем характеристики (размеры, вольтаж, материал и т.д.)
    # Характеристики обычно идут в конце названия, после применимости
    characteristics_parts = []
    name_upper = name.upper()  # Используем для поиска, не изменяем исходную строку
    
    # Ищем размеры (формат: 20*450, 260*170*10*29, 20x450)
    # Паттерн: числа через * или x
    # ВАЖНО: Размер должен содержать числа и * или x, не коды моделей!
    size_pattern = r'\b(\d+(?:\*|x)\d+(?:(?:\*|x)\d+)*)\b'
    size_matches = re.findall(size_pattern, name)
    for size in size_matches:
        # Проверяем, что это не часть артикула или OEM
        size_upper = size.upper()
        if (size_upper not in (result.get('article') or '').upper() and
            size_upper not in (result.get('oem_number') or '').upper()):
            # Дополнительная проверка: размер должен содержать хотя бы одну цифру и * или x
            if re.search(r'\d+[*x]\d+', size):
                characteristics_parts.append(f"Размер: {size}")
    
    # Ищем вольтаж и мощность (формат: 12V, 24V, 12V/1.2KW, 12V-11V)
    # ВАЖНО: Ищем комбинации типа "12V/1.2KW" - это вольтаж и мощность вместе
    voltage_power_pattern = r'\b(\d+V(?:-\d+V)?)\s*/\s*(\d+(?:\.\d+)?KW)\b'  # 12V/1.2KW
    voltage_power_matches = re.findall(voltage_power_pattern, name, re.IGNORECASE)
    for voltage, power in voltage_power_matches:
        voltage_clean = voltage.upper().replace(' ', '')
        power_clean = power.upper().replace(' ', '')
        # Проверяем, что это не часть артикула или OEM
        if (voltage_clean not in (result.get('article') or '').upper() and
            voltage_clean not in (result.get('oem_number') or '').upper() and
            power_clean not in (result.get('article') or '').upper() and
            power_clean not in (result.get('oem_number') or '').upper()):
            # Добавляем и вольтаж, и мощность
            if not any('Напряжение:' in p and voltage_clean in p for p in characteristics_parts):
                characteristics_parts.append(f"Напряжение: {voltage_clean}")
            if not any('Мощность:' in p and power_clean in p for p in characteristics_parts):
                characteristics_parts.append(f"Мощность: {power_clean}")
    
    # Ищем отдельно вольтаж (если не нашли в комбинации)
    voltage_patterns = [
        r'\b(\d+V(?:-\d+V)?)\b',  # 12V, 24V, 12V-11V
        r'\b(\d+\s*V(?:-\d+\s*V)?)\b',  # 12 V, 24 V (с пробелом)
    ]
    for pattern in voltage_patterns:
        voltage_matches = re.findall(pattern, name, re.IGNORECASE)
        for voltage in voltage_matches:
            voltage_clean = voltage.upper().replace(' ', '')
            # Пропускаем, если уже добавлен в комбинации с мощностью
            if any('Напряжение:' in p and voltage_clean in p for p in characteristics_parts):
                continue
            # Проверяем, что это не часть артикула или OEM
            if (voltage_clean not in (result.get('article') or '').upper() and
                voltage_clean not in (result.get('oem_number') or '').upper()):
                # Проверяем, что еще не добавлено
                if not any('Напряжение:' in p and voltage_clean in p for p in characteristics_parts):
                    characteristics_parts.append(f"Напряжение: {voltage_clean}")
    
    # Ищем отдельно мощность (если не нашли в комбинации)
    power_patterns = [
        r'\b(\d+(?:\.\d+)?KW)\b',  # 1.2KW, 2KW
        r'\b(\d+(?:\.\d+)?\s*KW)\b',  # 1.2 KW (с пробелом)
    ]
    for pattern in power_patterns:
        power_matches = re.findall(pattern, name, re.IGNORECASE)
        for power in power_matches:
            power_clean = power.upper().replace(' ', '')
            # Пропускаем, если уже добавлен в комбинации с вольтажом
            if any('Мощность:' in p and power_clean in p for p in characteristics_parts):
                continue
            # Проверяем, что это не часть артикула или OEM
            if (power_clean not in (result.get('article') or '').upper() and
                power_clean not in (result.get('oem_number') or '').upper()):
                # Проверяем, что еще не добавлено
                if not any('Мощность:' in p and power_clean in p for p in characteristics_parts):
                    characteristics_parts.append(f"Мощность: {power_clean}")
    
    # Ищем материал (IRIDIUM, PLATINUM, COPPER и т.д.)
    # ВАЖНО: ПАРОНИТ и ПРОКЛАДКА - это материалы, а не размеры!
    material_keywords = [
        'IRIDIUM', 'ИРИДИЙ', 'ИРИДИЕВЫЙ',
        'PLATINUM', 'ПЛАТИНА', 'ПЛАТИНОВЫЙ',
        'COPPER', 'МЕДЬ', 'МЕДНЫЙ',
        'NICKEL', 'НИКЕЛЬ', 'НИКЕЛЕВЫЙ',
        'SILVER', 'СЕРЕБРО', 'СЕРЕБРЯНЫЙ',
        'PARONIT', 'ПАРОНИТ', 'ПАРОНИТОВЫЙ',
        'GASKET', 'ПРОКЛАДКА', 'ПРОКЛАДОЧНЫЙ',
    ]
    for keyword in material_keywords:
        # Ищем ключевое слово как отдельное слово
        pattern = r'\b' + re.escape(keyword) + r'\b'
        if re.search(pattern, name_upper):
            # Проверяем, что это не часть артикула или бренда
            keyword_upper = keyword.upper()
            if (keyword_upper not in (result.get('article') or '').upper() and
                keyword_upper not in (result.get('brand') or '').upper()):
                # Определяем русское название
                material_map = {
                    'IRIDIUM': 'Иридий',
                    'ИРИДИЙ': 'Иридий',
                    'ИРИДИЕВЫЙ': 'Иридий',
                    'PLATINUM': 'Платина',
                    'ПЛАТИНА': 'Платина',
                    'ПЛАТИНОВЫЙ': 'Платина',
                    'COPPER': 'Медь',
                    'МЕДЬ': 'Медь',
                    'МЕДНЫЙ': 'Медь',
                    'NICKEL': 'Никель',
                    'НИКЕЛЬ': 'Никель',
                    'НИКЕЛЕВЫЙ': 'Никель',
                    'SILVER': 'Серебро',
                    'СЕРЕБРО': 'Серебро',
                    'СЕРЕБРЯНЫЙ': 'Серебро',
                }
                material_name = material_map.get(keyword_upper, keyword_upper)
                # Проверяем, что еще не добавлено
                if not any('Материал:' in p and material_name in p for p in characteristics_parts):
                    characteristics_parts.append(f"Материал: {material_name}")
                break
    
    # Ищем другие характеристики в конце названия
    # После применимости и OEM могут быть дополнительные характеристики
    # Определяем позицию последнего значимого элемента (OEM или применимость)
    last_element_pos = -1
    if result.get('oem_number'):
        oem_pos = name_upper.rfind(result['oem_number'].upper())
        if oem_pos > last_element_pos:
            last_element_pos = oem_pos + len(result['oem_number'])
    
    if result.get('applicability'):
        applicability_pos = name_upper.rfind(result['applicability'].upper())
        if applicability_pos > last_element_pos:
            last_element_pos = applicability_pos + len(result['applicability'])
    
    # Берем текст после последнего элемента
    if last_element_pos > 0:
        after_last = name[last_element_pos:].strip()
        # Убираем уже найденные характеристики из строки для поиска
        search_text = after_last
        for char_part in characteristics_parts:
            if ':' in char_part:
                char_value = char_part.split(':', 1)[1].strip()
                search_text = search_text.replace(char_value, '', 1)
        
        # Ищем оставшиеся слова (длина 3-20 символов, только буквы)
        # ВАЖНО: Не извлекаем отдельные слова из сложных значений типа "12V/80А/ПЛ. РЕМ.5Д/ОВ.Ф./ЗКОНТ"
        # Такие значения должны приходить из XML как характеристика "Размер"
        remaining_words = re.findall(r'\b([A-ZА-Я]{3,20})\b', search_text, re.IGNORECASE)
        for word in remaining_words:
            word_upper = word.upper()
            # Пропускаем, если это часть артикула, OEM, применимости или известные материалы
            if (word_upper not in (result.get('article') or '').upper() and
                word_upper not in (result.get('oem_number') or '').upper() and
                word_upper not in (result.get('applicability') or '').upper() and
                word_upper not in material_keywords and
                len(word_upper) >= 3):
                # Это может быть дополнительная характеристика
                # Добавляем только если это не код двигателя
                if not re.match(r'^\d[A-Z]{2,5}$', word_upper):
                    # ВАЖНО: Пропускаем короткие слова (3-4 символа), которые могут быть частью сложных значений
                    # Например, "РЕМ", "ОТК", "РЕД" из "12V/80А/ПЛ. РЕМ.5Д/ОВ.Ф./ЗКОНТ" - это не отдельные характеристики
                    # Такие значения должны приходить из XML как "Размер"
                    if len(word_upper) <= 4:
                        # Пропускаем короткие слова, которые могут быть частью сложных значений
                        continue
                    # Также пропускаем слова, которые могут быть аббревиатурами из сложных значений
                    # Проверяем, есть ли в исходном названии более сложные конструкции со слешами
                    if '/' in name and word_upper in name.upper():
                        # Если слово находится в части со слешами, это может быть часть сложного значения
                        # Пропускаем такие слова
                        continue
                    # Проверяем, что еще не добавлено
                    if not any('Характеристика:' in p and word_upper in p.upper() for p in characteristics_parts):
                        characteristics_parts.append(f"Характеристика: {word}")
    
    # Формируем строку характеристик
    if characteristics_parts:
        result['characteristics'] = '\n'.join(characteristics_parts)
    
    return result


def detect_subcategory(product_name, parent_category):
    """
    Определяет подкатегорию на основе названия товара и родительской категории.
    """
    if not parent_category or not product_name:
        return None
    
    product_name_lower = product_name.lower()
    
    # Ищем ключевые слова в названии товара
    for keyword, subcategory_name in SUBCATEGORY_KEYWORDS.items():
        if keyword.lower() in product_name_lower:
            return subcategory_name
    
    return None


def get_or_create_category(category_name, parent=None):
    """
    Получает одну из 4 основных категорий по названию.
    НЕ СОЗДАЕТ новые корневые категории!
    Для подкатегорий - создает если нужно.
    """
    if not category_name:
        return None
    
    category_name_clean = category_name.strip()
    
    if parent:
        # Для подкатегорий - ищем или создаем
        existing = Category.objects.filter(
            name__iexact=category_name_clean,
            parent=parent
        ).first()
        
        if existing:
            return existing
        
        # Создаем подкатегорию
        return Category.objects.create(
            name=category_name_clean,
            parent=parent,
            is_active=True
        )
    else:
        # Для корневых - ТОЛЬКО ищем среди 4 основных, НЕ создаем!
        existing = Category.objects.filter(
            name__iexact=category_name_clean,
            parent=None
        ).first()
        
        if existing:
            return existing
        
        # Если не нашли точно, возвращаем "Двигатель и выхлопная система" по умолчанию
        default = Category.objects.filter(
            name='Двигатель и выхлопная система',
            parent=None
        ).first()
        
        return default


def get_category_for_product(product_name, use_db_subcategories: bool = True):
    """
    Определяет категорию и подкатегорию для товара по его названию.
    Возвращает объект Category (подкатегорию если найдена, иначе основную категорию).
    ВАЖНО: Возвращает только активные категории, чтобы товары не попадали в неактивные категории.
    """
    def _reuse_or_create_subcategory(root_category: Category, raw_subcat_name: str):
        """
        Возвращает подкатегорию под нужным корнем без создания дублей:
        - сначала ищет подкатегорию под целевым корнем (в т.ч. неактивную);
        - затем переиспользует лучшего кандидата из любых корней (переносит в нужный);
        - и только если ничего нет — создает новую.
        """
        clean_name = _sanitize_subcategory_name(raw_subcat_name)
        if not root_category or not _is_valid_subcategory_name(clean_name):
            return root_category

        # 1) Уже существует под целевым корнем — просто активируем при необходимости.
        existing_target = Category.objects.filter(
            name__iexact=clean_name,
            parent=root_category,
        ).first()
        if existing_target:
            if not existing_target.is_active:
                existing_target.is_active = True
                existing_target.save(update_fields=['is_active', 'updated_at'])
            return existing_target

        # 2) Переиспользуем наиболее "весомый" дубль из других корней, а не создаем новый.
        # Приоритет: больше товаров -> активная -> меньший id.
        existing_any = Category.objects.filter(
            name__iexact=clean_name,
            parent__isnull=False,
        ).exclude(parent=root_category).annotate(
            products_count=Count('products')
        ).order_by('-products_count', '-is_active', 'id').first()
        if existing_any:
            changed_fields = []
            if existing_any.parent_id != root_category.id:
                existing_any.parent = root_category
                changed_fields.append('parent')
            if not existing_any.is_active:
                existing_any.is_active = True
                changed_fields.append('is_active')
            if changed_fields:
                changed_fields.append('updated_at')
                existing_any.save(update_fields=changed_fields)
            return existing_any

        # 3) Не нашли — создаем новую.
        return Category.objects.create(
            name=capfirst(clean_name),
            parent=root_category,
            is_active=True,
            keywords=clean_name.lower(),
        )

    def _best_existing_child_for_name(root_category: Category, raw_name: str):
        """
        Возвращает наиболее подходящую существующую подкатегорию под root_category
        по пересечению токенов названия.
        Нужен как fallback, чтобы товары не оседали в корне категории.
        """
        if not root_category:
            return None
        clean_name = _sanitize_subcategory_name(raw_name)
        if not clean_name:
            return None

        name_tokens = {
            t for t in re.split(r'[\s/\\,;:()\\-]+', clean_name.lower())
            if t and len(t) >= 3 and not re.search(r'\d', t)
        }
        if not name_tokens:
            return None

        best = None
        best_score = 0
        for child in Category.objects.filter(parent=root_category, is_active=True):
            child_name = _sanitize_subcategory_name(child.name or '')
            child_tokens = {
                t for t in re.split(r'[\s/\\,;:()\\-]+', child_name.lower())
                if t and len(t) >= 3 and not re.search(r'\d', t)
            }
            if not child_tokens:
                continue
            score = len(name_tokens & child_tokens)
            # Бонус за вхождение полного имени подкатегории в название товара.
            if child_name and child_name.lower() in clean_name.lower():
                score += 2
            if score > best_score:
                best_score = score
                best = child

        # Минимальный порог, чтобы не класть товар в случайную подкатегорию.
        return best if best_score >= 2 else None

    def _ensure_non_root_category(root_category: Category, raw_name: str):
        """
        Гарантирует, что товар не останется в корневой категории:
        1) пытается подобрать существующую подкатегорию;
        2) создает/переиспользует подкатегорию по названию товара (без "Прочее").
        """
        if not root_category:
            return None
        if root_category.parent_id is not None:
            return root_category

        # 1) Сначала пробуем подобрать наиболее подходящую существующую подкатегорию.
        best_existing_child = _best_existing_child_for_name(root_category, raw_name)
        if best_existing_child:
            return best_existing_child

        # 2) Формируем кандидат подкатегории из имени товара.
        # Стараемся не отбрасывать товар в корень даже при "грязном" названии.
        base = _sanitize_subcategory_name(clean_product_name(raw_name))
        if ',' in base:
            base = base.split(',', 1)[0].strip()
        # Убираем токены брендов и токены с цифрами/кодами.
        brand_tokens = {str(b).strip().lower() for b in KNOWN_BRANDS if str(b).strip()}
        base_parts = []
        for part in re.split(r'[\s/\\,;:()\-]+', base):
            p = (part or '').strip()
            if not p:
                continue
            if p.lower() in brand_tokens:
                continue
            if re.search(r'\d', p):
                continue
            if len(p) < 2:
                continue
            base_parts.append(p)
        base_candidate = _sanitize_subcategory_name(' '.join(base_parts))

        # Если после фильтрации пусто, пробуем смягчённую очистку исходного названия.
        if not base_candidate:
            fallback_raw = _sanitize_subcategory_name(str(raw_name or ''))
            fallback_raw = re.sub(r'\d+', ' ', fallback_raw)
            fallback_raw = re.sub(r'\s+', ' ', fallback_raw).strip()
            fallback_parts = [
                p for p in re.split(r'[\s/\\,;:()\-]+', fallback_raw)
                if p and len(p) >= 2 and p.lower() not in brand_tokens
            ]
            base_candidate = _sanitize_subcategory_name(' '.join(fallback_parts[:4]))

        # Если имя всё ещё спорное, оставляем только "буквенные" слова.
        if base_candidate and not _is_valid_subcategory_name(base_candidate):
            letter_parts = [
                p for p in re.split(r'[\s/\\,;:()\-]+', base_candidate)
                if p and re.search(r'[а-яёa-z]', p, re.IGNORECASE)
            ]
            base_candidate = _sanitize_subcategory_name(' '.join(letter_parts[:4]))

        # Жесткий fallback: формируем "чистое" имя подкатегории напрямую из сырого названия.
        # Никаких служебных "Прочее" — только из имени товара.
        if not base_candidate or not _is_valid_subcategory_name(base_candidate):
            raw_forced = _sanitize_subcategory_name(str(raw_name or ''))
            forced_tokens = []
            for token in re.split(r'[\s/\\,;:()\-]+', raw_forced):
                tok = (token or '').strip()
                if not tok:
                    continue
                if tok.lower() in brand_tokens:
                    continue
                # Оставляем только буквенную основу токена.
                tok = re.sub(r'[^а-яёa-z]', '', tok, flags=re.IGNORECASE)
                if len(tok) < 2:
                    continue
                forced_tokens.append(tok)
                if len(forced_tokens) >= 4:
                    break
            if forced_tokens:
                forced_name = _sanitize_subcategory_name(' '.join(forced_tokens))[:60].strip()
                if _is_valid_subcategory_name(forced_name):
                    base_candidate = forced_name

        if base_candidate:
            created_or_reused = _reuse_or_create_subcategory(root_category, base_candidate)
            if isinstance(created_or_reused, Category) and created_or_reused.parent_id is not None:
                return created_or_reused

        # Последний шаг: пытаемся выбрать любую существующую подкатегорию корня,
        # чтобы товар не оставался в root.
        best_existing_child = _best_existing_child_for_name(root_category, raw_name)
        if best_existing_child:
            return best_existing_child

        any_active_child = Category.objects.filter(
            parent=root_category,
            is_active=True,
        ).order_by('id').first()
        if any_active_child:
            return any_active_child

        # Если у корня нет детей (крайне редкий случай), пробуем создать из буквенных токенов.
        raw_forced = _sanitize_subcategory_name(str(raw_name or ''))
        forced_tokens = [
            t for t in re.split(r'[\s/\\,;:()\-]+', raw_forced)
            if t and re.search(r'[а-яёa-z]{3,}', t, re.IGNORECASE)
        ]
        if forced_tokens:
            forced_name = _sanitize_subcategory_name(' '.join(forced_tokens[:3]))
            if _is_valid_subcategory_name(forced_name):
                created_or_reused = _reuse_or_create_subcategory(root_category, forced_name)
                if isinstance(created_or_reused, Category) and created_or_reused.parent_id is not None:
                    return created_or_reused

        return root_category

    # 0) Приоритет явных правил/нормализации по типу детали.
    # Это должно срабатывать даже если текущая БД "кривая".
    preferred_root = None
    base_name = _sanitize_subcategory_name(clean_product_name(product_name))
    explicit_root_name = _detect_target_root_for_subcategory(base_name)
    if explicit_root_name:
        explicit_root = Category.objects.filter(
            name__iexact=explicit_root_name,
            parent=None,
            is_active=True
        ).first()
        if explicit_root:
            preferred_root = explicit_root
            existing_explicit_sub = _reuse_or_create_subcategory(explicit_root, base_name)
            if isinstance(existing_explicit_sub, Category) and existing_explicit_sub.parent_id is not None:
                return existing_explicit_sub

    # 1) Пытаемся определить подкатегорию
    subcat_info = detect_subcategory_info(product_name, use_db_subcategories=use_db_subcategories)
    
    if subcat_info:
        main_cat_name, subcat_name = subcat_info
        # Находим основную категорию (только активную)
        main_category = Category.objects.filter(
            name__iexact=main_cat_name,
            parent=None,
            is_active=True  # ВАЖНО: Только активные категории
        ).first()
        
        if main_category:
            # Если явные доменные правила уже определили другой целевой корень,
            # отдаём приоритет ему, чтобы не уводить товар в "чужую" ветку
            # из-за слишком общих keywords у подкатегорий.
            if preferred_root and preferred_root.id != main_category.id:
                clean_subcat_name = _sanitize_subcategory_name(subcat_name)
                if _is_valid_subcategory_name(clean_subcat_name):
                    return _reuse_or_create_subcategory(preferred_root, clean_subcat_name)
                return preferred_root
            # Ищем подкатегорию (только активную)
            subcategory = Category.objects.filter(
                name__iexact=subcat_name,
                parent=main_category,
                is_active=True  # ВАЖНО: Только активные подкатегории
            ).first()
            
            if subcategory:
                return subcategory
            # Если подкатегория не найдена — создаем ее автоматически (если валидна),
            # чтобы новые товары из 1С сразу попадали в нужную подкатегорию.
            clean_subcat_name = _sanitize_subcategory_name(subcat_name)
            if _is_valid_subcategory_name(clean_subcat_name):
                return _reuse_or_create_subcategory(main_category, clean_subcat_name)
            # Невалидное имя подкатегории — не оставляем товар в корне.
            return _ensure_non_root_category(main_category, product_name)
    
    # Если подкатегория не определена, определяем основную категорию.
    # При наличии preferred_root используем его как безопасный fallback, но
    # не прерываем основной пайплайн определения подкатегории раньше времени.
    if preferred_root:
        main_category = preferred_root
    else:
        main_cat_name = detect_category(product_name)
        main_category = Category.objects.filter(
            name__iexact=main_cat_name,
            parent=None,
            is_active=True  # ВАЖНО: Только активные категории
        ).first()
    
    # Если основная категория не найдена, берем первую активную из корневых
    if not main_category:
        main_category = Category.objects.filter(parent=None, is_active=True).first()

    # Fallback: если конкретная подкатегория не определилась по keywords,
    # пробуем использовать "тип детали" из названия (до скобок):
    # "Хаб (TOYOTA, ...)" -> "Хаб".
    # Создаём подкатегорию только для валидных имен (без мусора/пустых значений).
    if main_category and product_name:
        try:
            base_name = clean_product_name(product_name)
            if ',' in base_name:
                base_name = base_name.split(',', 1)[0].strip()
            # Убираем из base_name токены-бренды, чтобы не создавать
            # подкатегории вида "Втулка рессоры TOYOTA".
            brand_tokens = {str(b).strip().lower() for b in KNOWN_BRANDS if str(b).strip()}
            filtered_parts = [
                p for p in re.split(r'[\s]+', base_name)
                if p and p.strip() and p.strip().lower() not in brand_tokens
            ]
            base_name = ' '.join(filtered_parts).strip()
            subcat_name = _sanitize_subcategory_name(base_name)
            if _is_valid_subcategory_name(subcat_name):
                existing_subcat = Category.objects.filter(
                    name__iexact=subcat_name,
                    parent=main_category,
                ).first()
                if existing_subcat:
                    if not existing_subcat.is_active:
                        existing_subcat.is_active = True
                        existing_subcat.save(update_fields=['is_active', 'updated_at'])
                    return existing_subcat
                return _reuse_or_create_subcategory(main_category, subcat_name)
        except Exception:
            pass

    # Финальный этап: для корневой категории всегда выбираем/создаем подкатегорию.
    # Это исключает "оседание" товаров в корне без подкатегории.
    if main_category and product_name:
        return _ensure_non_root_category(main_category, product_name)

    return _ensure_non_root_category(main_category, '') or main_category


def learn_subcategory_keyword_from_product(product: Product, category: Category):
    """
    Дообучает keywords выбранной ПОДкатегории по ручной правке товара в админке.
    Это позволяет новым похожим позициям из 1С автоматически попадать
    в ту же подкатегорию при следующем обмене.

    Возвращает список добавленных ключевых слов (lowercase).
    """
    if not product or not category or category.parent_id is None:
        return []

    existing = [k.strip().lower() for k in str(category.keywords or '').split(',') if k and k.strip()]
    existing_set = set(existing)
    added = []

    def _add_kw(raw: str):
        kw = str(raw or '').strip().lower()
        if not kw:
            return
        if len(kw) < 3 or len(kw) > 60:
            return
        if re.search(r'\d', kw):
            return
        if kw in {'и', 'или', 'для', 'под', 'над', 'на', 'в', 'по', 'к', 'от', 'до'}:
            return
        if kw in existing_set:
            return
        existing_set.add(kw)
        added.append(kw)

    # Базовый ключ из имени подкатегории (если подкатегория создана вручную и keywords пустые).
    subcategory_name_kw = _sanitize_subcategory_name(category.name or '')
    if subcategory_name_kw:
        _add_kw(subcategory_name_kw)

    # Дополнительный ключ: первый буквенный токен из названия товара.
    clean_name = _sanitize_subcategory_name(clean_product_name(getattr(product, 'name', '') or ''))
    brand_tokens = {str(b).strip().lower() for b in KNOWN_BRANDS if str(b).strip()}
    for token in re.split(r'[\s/\\,;:()\-]+', clean_name):
        t = (token or '').strip().lower()
        if not t:
            continue
        if t in brand_tokens:
            continue
        if len(t) < 3 or re.search(r'\d', t):
            continue
        _add_kw(t)
        break

    if not added:
        return []

    category.keywords = ', '.join(dict.fromkeys(existing + added))
    category.save(update_fields=['keywords', 'updated_at'])
    return added


def get_or_create_subcategory(product_name, parent_category):
    """
    Получает существующую подкатегорию или создаёт новую на основе названия товара.
    Если товар "амортизатор" и категория "Подвеска", создаст подкатегорию "Амортизаторы".
    Ищет существующую подкатегорию регистронезависимо.
    """
    if not parent_category or not product_name:
        return parent_category
    
    # Определяем название подкатегории
    subcategory_name = detect_subcategory(product_name, parent_category)
    
    if not subcategory_name:
        return parent_category
    
    subcategory_name_clean = _sanitize_subcategory_name(subcategory_name)
    if not _is_valid_subcategory_name(subcategory_name_clean):
        return parent_category
    
    # Сначала ищем существующую подкатегорию (регистронезависимый поиск)
    existing = Category.objects.filter(
        name__iexact=subcategory_name_clean,
        parent=parent_category
    ).first()
    
    if existing:
        return existing
    
    # Создаём только если не нашли существующую
    subcategory = Category.objects.create(
        name=capfirst(subcategory_name_clean),
        parent=parent_category,
        is_active=True,
        keywords=subcategory_name_clean.lower(),
    )
    
    return subcategory


def process_bulk_import(data_rows, auto_category=True, auto_brand=True):
    """
    Массовый импорт товаров с автоматизацией.
    
    data_rows: список словарей с данными товаров
    auto_category: автоматически определять категорию
    auto_brand: автоматически определять бренд
    
    Возвращает статистику импорта.
    """
    stats = {
        'total': len(data_rows),
        'created': 0,
        'updated': 0,
        'errors': 0,
        'error_details': [],
        'wholesale_created': 0,
        'wholesale_updated': 0,
    }
    
    with transaction.atomic():
        for i, row in enumerate(data_rows, 1):
            try:
                # Получаем название товара из поля 'name'
                name = str(row.get('name', '')).strip()
                
                if not name or name.lower() in ['none', 'null', '']:
                    stats['errors'] += 1
                    stats['error_details'].append(f'Строка {i}: пустое название товара')
                    continue
                
                # Парсим название
                parsed = parse_product_name(name)
                
                # Определяем артикул (Артикул1 или из названия)
                article = str(row.get('article', '')).strip()
                # Если артикул не указан в отдельной колонке, пытаемся извлечь из названия
                if not article and parsed['article']:
                    article = parsed['article']
                
                # OEM номер (Артикул2) → добавляем в кросс-номера
                oem_number = str(row.get('oem_number', '')).strip().lstrip('/')
                
                # Определяем бренд (из колонки Марка или автоопределение)
                if auto_brand:
                    brand = row.get('brand', '').strip() or parsed['brand'] or ''
                else:
                    brand = row.get('brand', '').strip()
                
                # Определяем категорию
                # Сначала пробуем из колонки category_name (Номенклатура из 1С)
                category_name = str(row.get('category_name', '')).strip()
                if category_name:
                    category = get_category_for_product(category_name)
                else:
                    category = get_category_for_product(name)
                
                # Обрабатываем розничную цену
                # Формат может быть: "2 000,00" (пробел - тысячи, запятая - десятичные) или просто число
                price_value = 0
                # Сначала проверяем числовое значение (если было сохранено)
                if row.get('price_num') is not None:
                    try:
                        price_value = float(row['price_num'])
                    except (ValueError, TypeError):
                        price_value = 0
                elif row.get('price'):
                    price_str = str(row['price']).strip()
                    if price_str and price_str.lower() not in ['none', 'null', '']:
                        # Убираем все пробелы и неразрывные пробелы (разделители тысяч)
                        price_str = price_str.replace(' ', '').replace('\xa0', '').replace('\u00A0', '').replace('\u2009', '').replace('\u202F', '')
                        # Заменяем запятую на точку для десятичного разделителя
                        price_str = price_str.replace(',', '.')
                        try:
                            price_value = float(price_str)
                        except (ValueError, TypeError):
                            price_value = 0
                
                # Обрабатываем оптовую цену (если есть в данных)
                wholesale_price_value = 0
                if row.get('wholesale_price_num') is not None:
                    try:
                        wholesale_price_value = float(row['wholesale_price_num'])
                    except (ValueError, TypeError):
                        wholesale_price_value = 0
                elif row.get('wholesale_price'):
                    wholesale_price_str = str(row['wholesale_price']).strip()
                    if wholesale_price_str and wholesale_price_str.lower() not in ['none', 'null', '']:
                        # Убираем все пробелы и неразрывные пробелы (разделители тысяч)
                        wholesale_price_str = wholesale_price_str.replace(' ', '').replace('\xa0', '').replace('\u00A0', '').replace('\u2009', '').replace('\u202F', '')
                        # Заменяем запятую на точку для десятичного разделителя
                        wholesale_price_str = wholesale_price_str.replace(',', '.')
                        try:
                            wholesale_price_value = float(wholesale_price_str)
                        except (ValueError, TypeError):
                            wholesale_price_value = 0
                
                # Обрабатываем остаток на складе
                # Формат: "4,000" или "4 000" (запятая/пробел как разделитель тысяч) - это целое число
                quantity_value = 0
                # Сначала проверяем числовое значение (если было сохранено)
                if row.get('quantity_num') is not None:
                    try:
                        quantity_value = int(float(row['quantity_num']))
                    except (ValueError, TypeError):
                        quantity_value = 0
                # Также проверяем альтернативные ключи для остатка
                elif row.get('остаток_num') is not None:
                    try:
                        quantity_value = int(float(row['остаток_num']))
                    except (ValueError, TypeError):
                        quantity_value = 0
                elif row.get('quantity') or row.get('остаток'):
                    quantity_str = str(row.get('quantity') or row.get('остаток', '')).strip()
                    if quantity_str and quantity_str.lower() not in ['none', 'null', '']:
                        # Убираем все разделители тысяч (пробелы и запятые)
                        quantity_str = quantity_str.replace(' ', '').replace('\xa0', '').replace('\u00A0', '').replace('\u2009', '').replace('\u202F', '').replace(',', '')
                        try:
                            # Преобразуем в float на случай если есть точка, потом в int
                            quantity_value = int(float(quantity_str))
                        except (ValueError, TypeError):
                            quantity_value = 0
                
                # Нормализуем артикул: убираем ведущие слэши
                if article:
                    article = article.lstrip('/')

                # Проверяем существует ли товар ТОЛЬКО в основном каталоге
                # Приоритет: external_id > article > name
                product = None
                external_id = str(row.get('external_id', '')).strip()
                
                if external_id:
                    product = Product.objects.filter(
                        external_id=external_id,
                        catalog_type='retail'
                    ).first()
                
                if not product and article:
                    product = Product.objects.filter(
                        article=article,
                        catalog_type='retail'
                    ).first()
                
                if not product:
                    product = Product.objects.filter(
                        name=name,
                        catalog_type='retail'
                    ).first()
                
                # Формируем применимость из полей: двигатель, кузов, модель
                applicability_parts = []
                if row.get('engine'):
                    applicability_parts.append(str(row['engine']).strip())
                if row.get('body'):
                    applicability_parts.append(str(row['body']).strip())
                if row.get('model'):
                    applicability_parts.append(str(row['model']).strip())
                
                # Добавляем применимость из парсинга или колонки
                if row.get('applicability'):
                    applicability_parts.append(str(row['applicability']).strip())
                elif parsed.get('applicability'):
                    applicability_parts.append(parsed['applicability'])
                
                applicability = ', '.join([p for p in applicability_parts if p])
                
                # Формируем характеристики из полей: размер, вольтаж, цвет, год и т.д.
                characteristics_parts = []
                
                # Размер - может быть вольтаж (12V-11V), материал (IRIDIUM), или габариты
                size_val = str(row.get('size', '')).strip()
                if size_val:
                    # Проверяем, это вольтаж?
                    if 'V' in size_val.upper() and any(c.isdigit() for c in size_val):
                        characteristics_parts.append(f"Напряжение: {size_val}")
                    # Проверяем, это материал?
                    elif size_val.upper() in ['IRIDIUM', 'PLATINUM', 'COPPER', 'ИРИДИЙ', 'ПЛАТИНА', 'МЕДЬ']:
                        characteristics_parts.append(f"Материал: {size_val}")
                    else:
                        characteristics_parts.append(f"Размер: {size_val}")
                
                # Позиционирование
                if row.get('side'):
                    characteristics_parts.append(f"Сторона: {row['side']}")
                if row.get('position'):
                    characteristics_parts.append(f"Позиция: {row['position']}")
                if row.get('direction'):
                    characteristics_parts.append(f"Направление: {row['direction']}")
                
                # Другие характеристики
                if row.get('year'):
                    characteristics_parts.append(f"Год: {row['year']}")
                if row.get('color'):
                    characteristics_parts.append(f"Цвет: {row['color']}")
                if row.get('note'):
                    characteristics_parts.append(f"Примечание: {row['note']}")
                
                # Добавляем существующие характеристики
                if row.get('characteristics'):
                    characteristics_parts.append(str(row['characteristics']).strip())
                
                characteristics = '\n'.join([p for p in characteristics_parts if p])
                
                # Формируем кросс-номера (OEM + существующие)
                cross_numbers_parts = []
                if oem_number:
                    cross_numbers_parts.append(oem_number)
                if row.get('cross_numbers'):
                    cross_numbers_parts.append(str(row['cross_numbers']).strip())
                cross_numbers = ', '.join([p for p in cross_numbers_parts if p])
                
                # Определяем наличие на основе остатка
                availability = row.get('availability', 'in_stock')
                if quantity_value == 0:
                    availability = 'out_of_stock'
                elif quantity_value > 0:
                    availability = 'in_stock'
                
                # Определяем состояние товара
                condition = 'new'
                if row.get('condition'):
                    cond_val = str(row['condition']).strip().lower()
                    if cond_val in ['да', 'новый', 'new', 'yes', '1', 'true']:
                        condition = 'new'
                    elif cond_val in ['нет', 'б/у', 'used', 'no', '0', 'false', 'бу']:
                        condition = 'used'
                
                if product:
                    # Обновляем существующий товар в ОСНОВНОМ каталоге
                    # Убеждаемся, что catalog_type остаётся 'retail'
                    if product.catalog_type != 'retail':
                        # Если товар был из другого каталога, создаём новый
                        product = None
                    else:
                        product.name = name
                        if article:
                            product.article = article
                        # Обновляем external_id если он есть
                        if external_id:
                            product.external_id = external_id
                        if brand:
                            product.brand = brand
                        if category:
                            product.category = category
                        if price_value > 0:
                            product.price = price_value
                        if row.get('description'):
                            product.description = row['description']
                        if row.get('short_description'):
                            product.short_description = row['short_description']
                        if applicability:
                            product.applicability = applicability
                        if cross_numbers:
                            product.cross_numbers = cross_numbers
                        if characteristics:
                            product.characteristics = characteristics
                        if row.get('farpost_url'):
                            product.farpost_url = row['farpost_url']
                        if quantity_value >= 0:
                            product.quantity = quantity_value
                        product.condition = condition
                        product.availability = availability
                        product.catalog_type = 'retail'  # Гарантируем, что остаётся в основном каталоге
                        # Если есть оптовая цена, сохраняем её
                        if wholesale_price_value > 0:
                            product.wholesale_price = wholesale_price_value
                        product.save()
                        stats['updated'] += 1
                        
                        # Синхронизируем с оптовым каталогом
                        if article:
                            wholesale_product = Product.objects.filter(
                                article=article,
                                catalog_type='wholesale'
                            ).first()
                        else:
                            wholesale_product = Product.objects.filter(
                                name=name,
                                catalog_type='wholesale'
                            ).first()
                        
                        if not wholesale_product:
                            # Создаём товар в оптовом каталоге
                            Product.objects.create(
                                name=name,
                                article=article,
                                external_id=external_id if external_id else None,
                                brand=brand,
                                category=category,
                                price=price_value,  # Розничная цена (для совместимости)
                                wholesale_price=wholesale_price_value if wholesale_price_value > 0 else price_value,  # Оптовая цена
                                description=row.get('description', '') or product.description,
                                short_description=row.get('short_description', '') or product.short_description,
                                applicability=applicability or product.applicability,
                                cross_numbers=cross_numbers or product.cross_numbers,
                                characteristics=characteristics or product.characteristics,
                                farpost_url=row.get('farpost_url', '') or product.farpost_url,
                                condition=condition,
                                availability=availability,
                                quantity=quantity_value if quantity_value >= 0 else product.quantity,
                                catalog_type='wholesale',
                                is_active=True,
                            )
                            stats['wholesale_created'] = stats.get('wholesale_created', 0) + 1
                        else:
                            # Обновляем существующий товар в оптовом каталоге
                            wholesale_product.name = name
                            if brand:
                                wholesale_product.brand = brand
                            if category:
                                wholesale_product.category = category
                            # Обновляем оптовую цену (приоритет - оптовая цена из данных)
                            if wholesale_price_value > 0:
                                wholesale_product.wholesale_price = wholesale_price_value
                            elif price_value > 0:
                                # Если оптовая цена не указана, но есть розничная, используем её
                                if not wholesale_product.wholesale_price or wholesale_product.wholesale_price == 0:
                                    wholesale_product.wholesale_price = price_value
                            # Обновляем остальные поля
                            if row.get('description'):
                                wholesale_product.description = row['description']
                            if row.get('short_description'):
                                wholesale_product.short_description = row['short_description']
                            if applicability:
                                wholesale_product.applicability = applicability
                            if cross_numbers:
                                wholesale_product.cross_numbers = cross_numbers
                            if characteristics:
                                wholesale_product.characteristics = characteristics
                            if quantity_value >= 0:
                                wholesale_product.quantity = quantity_value
                            wholesale_product.availability = availability
                            wholesale_product.is_active = True
                            wholesale_product.save()
                            stats['wholesale_updated'] = stats.get('wholesale_updated', 0) + 1
                else:
                    # Создаём новый товар в ОСНОВНОМ каталоге
                    product = Product.objects.create(
                        name=name,
                        article=article,
                        external_id=external_id if external_id else None,
                        brand=brand,
                        category=category,
                        price=price_value,
                        wholesale_price=wholesale_price_value if wholesale_price_value > 0 else 0,  # Оптовая цена
                        description=row.get('description', ''),
                        short_description=row.get('short_description', ''),
                        applicability=applicability,
                        cross_numbers=cross_numbers,
                        characteristics=characteristics,
                        farpost_url=row.get('farpost_url', ''),
                        condition=condition,
                        availability=availability,
                        quantity=quantity_value,
                        catalog_type='retail',  # ОСНОВНОЙ КАТАЛОГ!
                        is_active=True,
                    )
                    stats['created'] += 1
                    
                    # Создаём товар в оптовом каталоге
                    if article:
                        wholesale_product = Product.objects.filter(
                            article=article,
                            catalog_type='wholesale'
                        ).first()
                    else:
                        wholesale_product = Product.objects.filter(
                            name=name,
                            catalog_type='wholesale'
                        ).first()
                    
                    if not wholesale_product:
                        # Создаём товар в оптовом каталоге
                        Product.objects.create(
                            name=name,
                            article=article,
                            external_id=external_id if external_id else None,
                            brand=brand,
                            category=category,
                            price=price_value,  # Розничная цена (для совместимости)
                            wholesale_price=wholesale_price_value if wholesale_price_value > 0 else price_value,  # Оптовая цена
                            description=row.get('description', ''),
                            short_description=row.get('short_description', ''),
                            applicability=applicability,
                            cross_numbers=cross_numbers,
                            characteristics=characteristics,
                            farpost_url=row.get('farpost_url', ''),
                            condition=condition,
                            availability=availability,
                            quantity=quantity_value,
                            catalog_type='wholesale',  # ОПТОВЫЙ КАТАЛОГ!
                            is_active=True,
                        )
                        stats['wholesale_created'] = stats.get('wholesale_created', 0) + 1
                    else:
                        # Обновляем существующий товар в оптовом каталоге
                        wholesale_product.name = name
                        if brand:
                            wholesale_product.brand = brand
                        if category:
                            wholesale_product.category = category
                        # Обновляем оптовую цену (приоритет - оптовая цена из данных)
                        if wholesale_price_value > 0:
                            wholesale_product.wholesale_price = wholesale_price_value
                        elif price_value > 0:
                            # Если оптовая цена не указана, но есть розничная, используем её
                            if not wholesale_product.wholesale_price or wholesale_product.wholesale_price == 0:
                                wholesale_product.wholesale_price = price_value
                        # Обновляем остальные поля
                        if row.get('description'):
                            wholesale_product.description = row['description']
                        if row.get('short_description'):
                            wholesale_product.short_description = row['short_description']
                        if applicability:
                            wholesale_product.applicability = applicability
                        if cross_numbers:
                            wholesale_product.cross_numbers = cross_numbers
                        if characteristics:
                            wholesale_product.characteristics = characteristics
                        if quantity_value >= 0:
                            wholesale_product.quantity = quantity_value
                        wholesale_product.availability = availability
                        wholesale_product.is_active = True
                        wholesale_product.save()
                        stats['wholesale_updated'] = stats.get('wholesale_updated', 0) + 1
                    
            except Exception as e:
                stats['errors'] += 1
                stats['error_details'].append(f'Строка {i}: {str(e)}')
    
    return stats


def _bulk_image_basename_for_match(filename):
    """
    Имя файла без пути и расширения для сопоставления с артикулом / кросс-номером.
    Не обрезает «хвост» из цифр у чисто числовых имён (332120.jpg) — иначе ключ
    становится пустым и все фото могут ошибочно попасть на один товар.
    Снимает только типичные суффиксы копий: _1, _12, « (2)».
    Примеры: MD972003_1.jpg и MD972003_2.jpg → ключ MD972003 (розница, один товар — несколько фото).
    """
    s = os.path.basename((filename or '').strip())
    s = os.path.splitext(s)[0].strip()
    if not s:
        return ''
    s = re.sub(r'\s*\(\d+\)\s*$', '', s, flags=re.IGNORECASE)
    s = re.sub(r'_\d{1,4}$', '', s, flags=re.IGNORECASE)
    return s.strip()


def _oem_compact(s: str) -> str:
    """Сравнение OEM без дефисов и пробелов (16100-69355 ≡ 1610069355)."""
    return re.sub(r'[\s\-/]+', '', (s or '')).upper()


def _cross_numbers_tokens(text: str):
    """Токены кросс-номеров как в карточке (запятая, ;, перевод строки, слэш)."""
    if not (text or '').strip():
        return []
    parts = re.split(r'[,;\n/]+', text)
    return [p.strip() for p in parts if p.strip()]


def _product_retail_cross_compact_match(k_orig: str, k_compact: str):
    """
    Ищет товар, у которого в cross_numbers есть токен, совпадающий с k_orig или k_compact
    (второй — без дефисов). Сначала узкий icontains по исходной строке, затем по compact.
    Сначала retail, затем wholesale (партнёрский каталог).
    """
    if not k_compact or len(k_compact) < 4:
        return None
    for catalog_type in ('retail', 'wholesale'):
        base = Product.objects.filter(catalog_type=catalog_type).exclude(cross_numbers='')
        qs = None
        if len(k_orig) >= 6:
            qs = base.filter(cross_numbers__icontains=k_orig.strip())
        if qs is None or not qs.exists():
            qs = base.filter(cross_numbers__icontains=k_compact) if len(k_compact) >= 6 else base.none()
        for p in qs[:500]:
            for tok in _cross_numbers_tokens(p.cross_numbers):
                if _oem_compact(tok) == k_compact or tok.strip().lower() == k_orig.strip().lower():
                    return p
    return None


def _product_retail_by_article_compact(k_compact: str):
    """article/supplier_article после удаления дефисов/пробелов = k_compact."""
    if not k_compact or len(k_compact) < 4:
        return None
    norm_article = Lower(Replace(Replace('article', Value('-'), Value('')), Value(' '), Value('')))
    norm_supplier = Lower(Replace(Replace('supplier_article', Value('-'), Value('')), Value(' '), Value('')))
    for catalog_type in ('retail', 'wholesale'):
        p = (
            Product.objects.filter(catalog_type=catalog_type)
            .exclude(Q(article='') & Q(supplier_article=''))
            .annotate(_art_c=norm_article, _sup_c=norm_supplier)
            .filter(Q(_art_c=k_compact.lower()) | Q(_sup_c=k_compact.lower()))
            .first()
        )
        if p:
            return p
    return None


def _product_retail_by_article_or_cross(key: str):
    """Точное совпадение с article/supplier_article или одним из кросс-номеров."""
    k = (key or '').strip().lstrip('/')
    if not k:
        return None
    for catalog_type in ('retail', 'wholesale'):
        p = Product.objects.filter(
            Q(article__iexact=k) | Q(supplier_article__iexact=k),
            catalog_type=catalog_type
        ).first()
        if p:
            return p
    kc = _oem_compact(k)
    p = _product_retail_by_article_compact(kc)
    if p:
        return p

    cq = (
        Q(cross_numbers__iexact=k)
        | Q(cross_numbers__istartswith=k + ',')
        | Q(cross_numbers__istartswith=k + ' ,')
        | Q(cross_numbers__iendswith=',' + k)
        | Q(cross_numbers__iendswith=', ' + k)
        | Q(cross_numbers__iendswith=';' + k)
        | Q(cross_numbers__icontains=',' + k + ',')
        | Q(cross_numbers__icontains=', ' + k + ',')
        | Q(cross_numbers__icontains=',' + k + ' ,')
        | Q(cross_numbers__icontains=';' + k + ';')
        | Q(cross_numbers__icontains=';' + k + ',')
    )
    for catalog_type in ('retail', 'wholesale'):
        p = Product.objects.filter(cq, catalog_type=catalog_type).first()
        if p:
            return p
    return _product_retail_cross_compact_match(k, kc)


def _product_by_oem_in_name_or_characteristics(key: str):
    """
    OEM часто попадает в название («…, MD972003») или в characteristics («OEM: MD972003»),
    но не дублируется в поле cross_numbers — тогда article/cross не находят файл MD972003.jpg.
    Ищем сначала в розничном каталоге, при отсутствии — в оптовом (как дубликат карточки).
    Дополнительно: вхождение кода в тексте характеристик без строгой подписи «OEM:».
    """
    k = (key or '').strip().lstrip('/')
    if len(k) < 6 or len(k) > 32:
        return None
    if not re.match(r'^[A-Za-z0-9\-]+$', k, re.IGNORECASE):
        return None
    ct = (Q(catalog_type='retail') | Q(catalog_type='wholesale')) & Q(is_active=True)
    ku, kl = k.upper(), k.lower()
    char_q = (
        Q(characteristics__icontains=f'OEM: {k}')
        | Q(characteristics__icontains=f'OEM:{k}')
        | Q(characteristics__icontains=f'oem: {k}')
        | Q(characteristics__icontains=f'oem:{k}')
        | Q(characteristics__icontains=f'OEM-номер: {k}')
        | Q(characteristics__icontains=f'Артикул2: {k}')
        | Q(characteristics__icontains=f'артикул2: {k}')
        | Q(characteristics__icontains=f'Article2: {k}')
        | Q(characteristics__icontains=f'article2: {k}')
        | Q(characteristics__icontains=f'Артикул 2: {k}')
        | Q(characteristics__icontains=f'артикул 2: {k}')
    )
    if len(k) >= 7:
        char_q |= Q(characteristics__icontains=k)
    body = Q(name__icontains=k)
    if len(k) >= 7:
        body |= Q(short_description__icontains=k)
    if ku != kl:
        body |= Q(name__icontains=ku) | Q(name__icontains=kl)
    qs = Product.objects.filter(ct).filter(char_q | body)
    p = qs.filter(catalog_type='retail').order_by('pk').first()
    if p:
        return p
    return qs.filter(catalog_type='wholesale').order_by('pk').first()


def _filename_looks_like_part_number(raw: str) -> bool:
    """
    Имя файла похоже на артикул/OEM, а не на «starter_isuzu».
    Для таких имён опасно искать по словам в name — цифры из OEM попадают в чужие названия.
    """
    t = (raw or '').strip()
    if len(t) < 4 or len(t) > 48:
        return False
    if re.search(r'[а-яА-ЯёЁ]', t):
        return False
    if not re.search(r'\d', t):
        return False
    return bool(re.fullmatch(r'[\dA-Za-z][\w\-]*[\dA-Za-z]|[\dA-Za-z]{4,}', t))


def _product_by_main_article_prefix(code: str):
    """
    Имя файла с «коротким» артикулом (PF-1234.jpg), в каталоге полный код PF-1234/A-567.
    Точный поиск по article не находит такую карточку; берём первую подходящую по префиксу.
    """
    code = (code or '').strip().lstrip('/')
    if not code or '/' in code or len(code) < 4:
        return None
    prefix_q = (
        Q(article__istartswith=code + '/')
        | Q(article__istartswith=code + '-')
        | Q(supplier_article__istartswith=code + '/')
        | Q(supplier_article__istartswith=code + '-')
    )
    for catalog_type in ('retail', 'wholesale'):
        p = (
            Product.objects.filter(catalog_type=catalog_type)
            .exclude(Q(article='') & Q(supplier_article=''))
            .filter(prefix_q)
            .order_by('pk')
            .first()
        )
        if p:
            return p
    return None


def _product_by_leading_numeric_article(code: str):
    """
    Файл 33946.jpg при артикуле 33946(TP)20999(RIK) — ведущий номер совпадает, дальше скобки/суффиксы.
    Не используем голый istartswith(code): иначе 33946 совпадёт с 339461234.
    """
    code = (code or '').strip().lstrip('/')
    if not code or not re.fullmatch(r'\d{4,14}', code):
        return None
    boundary = (
        Q(article__istartswith=code + '(')
        | Q(article__istartswith=code + '/')
        | Q(article__istartswith=code + '-')
        | Q(article__istartswith=code + ' ')
        | Q(supplier_article__istartswith=code + '(')
        | Q(supplier_article__istartswith=code + '/')
        | Q(supplier_article__istartswith=code + '-')
        | Q(supplier_article__istartswith=code + ' ')
    )
    for catalog_type in ('retail', 'wholesale'):
        p = (
            Product.objects.filter(catalog_type=catalog_type)
            .exclude(Q(article='') & Q(supplier_article=''))
            .filter(boundary)
            .order_by('pk')
            .first()
        )
        if p:
            return p
    return None


def match_image_to_product(filename):
    """
    Находит товар по имени файла изображения.
    Имя файла может содержать артикул или часть названия.

    Примеры:
    - 23300-78090.jpg -> товар с артикулом 23300-78090
    - ME220745_1.jpg -> товар с артикулом ME220745
    - MD972003_1.jpg, MD972003_2.jpg -> один товар по OEM MD972003 (суффикс _1/_2 только для ракурсов)
    - 332120.jpg -> по артикулу или кросс-номеру 332120
    - PF-1234.jpg -> товар с артикулом PF-1234/A-567 (основной код до «/» в имени файла)
    - 33946.jpg -> товар с артикулом 33946(TP)20999(RIK) и аналогичными составными номерами
    - starter_isuzu.jpg -> поиск по ключевым словам
    """
    raw = _bulk_image_basename_for_match(filename)
    if not raw:
        return None

    candidates = []
    seen_lower = set()
    for c in (
        raw,
        raw.replace('_', '-'),
        raw.replace('_', '').replace('-', ''),
        raw.replace('_', ' ').replace('-', ' '),
    ):
        c = c.strip().lstrip('/')
        if not c:
            continue
        ck = c.lower()
        if ck in seen_lower:
            continue
        seen_lower.add(ck)
        candidates.append(c)

    for key in candidates:
        p = _product_retail_by_article_or_cross(key)
        if p:
            return p
        compact = re.sub(r'\s+', '', key)
        if compact and compact != key:
            p = _product_retail_by_article_or_cross(compact)
            if p:
                return p

    for stem in dict.fromkeys((raw, raw.replace('_', '-'))):
        p = _product_by_main_article_prefix(stem)
        if p:
            return p

    for stem in dict.fromkeys((raw, raw.replace('_', '-'))):
        p = _product_by_leading_numeric_article(stem)
        if p:
            return p

    name = raw.replace('_', ' ').replace('-', ' ')
    article = extract_article(raw) or extract_article(name)
    looks_like_pn = _filename_looks_like_part_number(raw)
    if article:
        p = _product_retail_by_article_or_cross(article)
        if p:
            return p
        # icontains по article давал ложные совпадения (один номер — подстрока чужого артикула)
        if not looks_like_pn:
            product = Product.objects.filter(
                article__icontains=article,
                catalog_type='retail',
            ).first()
            if product:
                return product

    oem_meta_keys = [raw]
    if article:
        oem_meta_keys.append(article)
    for mk in dict.fromkeys(oem_meta_keys):
        if mk:
            p = _product_by_oem_in_name_or_characteristics(mk)
            if p:
                return p

    words = name.split()
    if len(words) >= 2 and not looks_like_pn:
        products = Product.objects.filter(catalog_type='retail')
        for word in words:
            if len(word) > 2:
                products = products.filter(name__icontains=word)

        product = products.first()
        if product:
            return product

    return None


def _product_fields_have_code(product, key: str) -> bool:
    """Код из имени файла совпадает с артикулом / кросс-номером карточки."""
    k = (key or '').strip().lstrip('/')
    if not k or not product:
        return False
    kc = _oem_compact(k)
    for field in (product.supplier_article, product.article):
        val = (field or '').strip()
        if not val:
            continue
        if val.lower() == k.lower() or _oem_compact(val) == kc:
            return True
        if re.fullmatch(r'\d{4,14}', k) and (
            val.lower().startswith(k.lower() + '(')
            or val.lower().startswith(k.lower() + '/')
            or val.lower().startswith(k.lower() + '-')
            or val.lower().startswith(k.lower() + ' ')
        ):
            return True
        if '/' in val or '-' in val:
            head = re.split(r'[/\-]', val, maxsplit=1)[0].strip()
            if head.lower() == k.lower() or _oem_compact(head) == kc:
                return True
    for tok in _cross_numbers_tokens(product.cross_numbers or ''):
        if tok.strip().lower() == k.lower() or _oem_compact(tok) == kc:
            return True
    return False


def _product_name_has_code_token(product, key: str) -> bool:
    """OEM в длинном названии (331008.jpg при артикуле 00286, но 331008 в name)."""
    k = (key or '').strip()
    if len(k) < 4:
        return False
    name = (product.name or '')
    if not name:
        return False
    pattern = re.compile(r'(?<![\w\-/])' + re.escape(k) + r'(?![\w\-/])', re.IGNORECASE)
    return bool(pattern.search(name))


def _find_product_with_field_code(key: str, exclude_pk=None):
    """Карточка, у которой key — артикул или кросс-номер (сначала розница)."""
    k = (key or '').strip().lstrip('/')
    if not k:
        return None
    kc = _oem_compact(k)
    base = Product.objects.filter(is_active=True)
    if exclude_pk:
        base = base.exclude(pk=exclude_pk)

    for catalog_type in ('retail', 'wholesale'):
        hit = base.filter(
            Q(supplier_article__iexact=k) | Q(article__iexact=k),
            catalog_type=catalog_type,
        ).first()
        if hit:
            return hit

    for catalog_type in ('retail', 'wholesale'):
        qs = base.filter(catalog_type=catalog_type).exclude(Q(article='') & Q(supplier_article=''))
        for p in qs.iterator(chunk_size=500):
            for field in (p.supplier_article, p.article):
                val = (field or '').strip()
                if val and _oem_compact(val) == kc:
                    return p
            for tok in _cross_numbers_tokens(p.cross_numbers or ''):
                if tok.strip().lower() == k.lower() or _oem_compact(tok) == kc:
                    return p
    return None


def _confirm_bulk_image_product(filename, product):
    """
    Только для массовой заливки: перед сохранением убедиться, что фото
    не «залипнет» на чужой карточке (код в имени = другой товар).
    """
    if not product:
        return None, 'none'
    key = _bulk_image_basename_for_match(filename)
    if not key or not _filename_looks_like_part_number(key):
        return product, 'ok'

    if _product_fields_have_code(product, key):
        return product, 'ok'

    owner = _find_product_with_field_code(key, exclude_pk=product.pk)
    if owner:
        return owner, 'reassigned'

    if _product_name_has_code_token(product, key):
        return product, 'ok'

    return None, 'rejected'


def _normalize_bulk_image_basename_for_dedupe(basename_no_ext: str) -> str:
    """
    Ключ для проверки «тот же файл уже загружен» при массовой загрузке.
    Убирает только суффикс уникальности Django (_AbCdEfGh) и копию « (2)».
    Суффикс ракурса _1, _2, _3 НЕ убираем — иначе вторые/третьи фото одного артикула
    ошибочно считаются дубликатом первого.
    """
    s = (basename_no_ext or '').strip()
    s = re.sub(r'_[A-Za-z0-9]{7,8}$', '', s)
    s = re.sub(r'\s*\(\d+\)\s*$', '', s, flags=re.IGNORECASE)
    return s.lower()


def process_bulk_images(images, create_products=False):
    """
    Массовая загрузка изображений с автоматической привязкой к товарам.
    
    images: список кортежей (filename, file_content)
    create_products: создавать товары, если не найдены
    
    Возвращает статистику.
    """
    stats = {
        'total': len(images),
        'matched': 0,
        'created_products': 0,
        'not_matched': 0,
        'not_matched_files': [],
        'reassigned': 0,
        'reassigned_files': [],
        'rejected_mismatch': 0,
        'rejected_mismatch_files': [],
        'duplicates': 0,
        'duplicate_files': [],
    }
    
    for filename, file_content in images:
        product = match_image_to_product(filename)
        
        if not product and create_products:
            # Создаём товар из имени файла
            raw_bn = _bulk_image_basename_for_match(filename)
            name = raw_bn.replace('_', ' ').replace('-', ' ').title() if raw_bn else ''
            
            parsed = parse_product_name(name)
            category = get_category_for_product(name)
            article_new = parsed['article'] or ''
            if not article_new and re.fullmatch(r'\d{5,12}', raw_bn.strip()):
                article_new = raw_bn.strip()

            product = Product.objects.create(
                name=name or raw_bn,
                article=article_new,
                brand=parsed['brand'] or '',
                category=category,
                catalog_type='retail',  # ОСНОВНОЙ КАТАЛОГ!
                is_active=True,
            )
            stats['created_products'] += 1
        
        if product:
            product, attach_status = _confirm_bulk_image_product(filename, product)
            if attach_status == 'reassigned' and product:
                stats['reassigned'] += 1
                stats['reassigned_files'].append(filename)
            elif attach_status == 'rejected':
                stats['rejected_mismatch'] += 1
                stats['rejected_mismatch_files'].append(filename)
                continue

        if product:
            incoming_stem = os.path.splitext(os.path.basename((filename or '').strip()))[0].strip()
            base_filename = _normalize_bulk_image_basename_for_dedupe(incoming_stem)
            new_digest = hashlib.md5(file_content).hexdigest()

            existing_images = product.images.all()
            is_duplicate = False
            for existing_img in existing_images:
                stored_bn = _normalize_bulk_image_basename_for_dedupe(
                    os.path.splitext(os.path.basename(existing_img.image.name))[0]
                )
                if base_filename and stored_bn == base_filename:
                    is_duplicate = True
                    break
                try:
                    with existing_img.image.open('rb') as ef:
                        if hashlib.md5(ef.read()).hexdigest() == new_digest:
                            is_duplicate = True
                            break
                except Exception:
                    pass

            if is_duplicate:
                # Пропускаем дубликат
                stats['duplicates'] += 1
                stats['duplicate_files'].append(filename)
                continue
            
            # Создаём изображение
            is_main = not product.images.exists()
            
            img = ProductImage(
                product=product,
                is_main=is_main,
            )
            img.image.save(filename, ContentFile(file_content), save=True)
            stats['matched'] += 1
        else:
            stats['not_matched'] += 1
            stats['not_matched_files'].append(filename)
    
    return stats


def generate_product_title(product):
    """
    Автоматически генерирует заголовок товара для SEO.
    """
    parts = []
    
    # Определяем тип товара
    category_name = detect_category(product.name)
    if category_name:
        parts.append(category_name)
    
    # Добавляем бренд
    if product.brand:
        parts.append(product.brand)
    
    # Добавляем артикул
    if product.article:
        parts.append(product.article)
    
    # Если ничего не собрали, используем название
    if not parts:
        return product.name
    
    return ' '.join(parts)


def clean_product_name(name):
    """
    Очищает название товара от информации в скобках.
    Пример: "Лок/Хаб (TOYOTA, 43530-60042, HZJ70/HZJ80, MT/30SP)" -> "Лок/Хаб"
    """
    if not name:
        return ''
    
    # Преобразуем в строку
    cleaned = str(name)
    
    # Находим первую открывающую скобку (обычную или квадратную)
    pos_round = cleaned.find('(')
    pos_square = cleaned.find('[')
    
    # Определяем позицию первой скобки
    if pos_round >= 0 and pos_square >= 0:
        # Если есть оба типа, берем самую раннюю
        first_pos = min(pos_round, pos_square)
    elif pos_round >= 0:
        first_pos = pos_round
    elif pos_square >= 0:
        first_pos = pos_square
    else:
        # Нет скобок - возвращаем как есть, только обрезаем пробелы
        return cleaned.strip()
    
    # Обрезаем до первой скобки и убираем пробелы
    cleaned = cleaned[:first_pos].strip()
    
    return cleaned


def generate_farpost_title(product):
    """
    Генерирует заголовок для Farpost согласно ТЗ.
    Формат: Бренд + Артикул + Краткая характеристика
    Пример: "Starter Isuzu 10PD1 / 12PD1, 24V — оригинал"
    """
    parts = []
    
    # Определяем тип товара из категории или названия
    category_name = detect_category(product.name)
    if category_name:
        parts.append(category_name.rstrip('ы'))  # Стартеры -> Стартер
    
    # Добавляем бренд
    if product.brand:
        parts.append(product.brand)
    
    # Добавляем артикул если есть
    if product.article:
        parts.append(product.article)
    
    # Если ничего не собрали, используем название
    if not parts:
        return product.name
    
    return ' '.join(parts)


def _normalize_leading_zero_engine_typo(token: str) -> str:
    t = str(token or '').strip()
    if len(t) >= 4 and t[0] == '0' and t[1].isalpha():
        return 'O' + t[1:]
    return t


def extract_engine_from_description(text: str) -> str:
    """
    1С часто кладёт двигатель в описание строкой «Двигатель: …» (см. commerceml_views).
    """
    raw = str(text or '').replace('\r\n', '\n').strip()
    if not raw:
        return ''
    for line in raw.split('\n'):
        line = line.strip()
        if not line:
            continue
        m = re.match(r'(?i)^двигатель\s*:\s*(.+)$', line)
        if not m:
            continue
        val = m.group(1).strip()
        if not val:
            continue
        val = val.split(',')[0].split('/')[0].strip()
        if val:
            return val
    return ''


def _lone_token_as_engine_candidate(token: str) -> str:
    """
    Один токен из применимости/описания: похож на код двигателя, не на кузов/OEM/вольтаж.
    """
    t = _normalize_leading_zero_engine_typo(str(token or '').strip())
    if not t or t.startswith('/'):
        return ''
    sl = t.lower()
    if re.search(r'\d+\s*v', sl):
        return ''
    if 'задн' in sl or 'пер.' in sl or 'пл.рем' in sl or 'руч' in sl or 'конт' in sl:
        return ''
    if re.search(r'\d+\s*/\s*\d+\s*a', sl):
        return ''
    if re.fullmatch(r'\d{3,}', t):
        return ''
    if re.fullmatch(r'[A-Z]{2}\d{5,}', t, re.I):
        return ''
    if re.fullmatch(r'^[A-Za-z]{2}\d{3,4}$', t):
        return ''
    m_lead = re.match(r'^([A-Za-z]+)(\d)', t)
    if m_lead and len(m_lead.group(1)) >= 3:
        return ''
    if re.fullmatch(r'\d[A-Za-z]{1,5}\d{0,4}[A-Za-z]?', t, re.I):
        return t.upper()
    if re.fullmatch(r'[A-Za-z]{1,3}\d{2,5}[A-Za-z]{0,2}', t, re.I):
        return t.upper()
    return ''


def extract_engine_from_applicability_items(items, skip_normalized=None) -> str:
    if not items:
        return ''
    sk = {str(x).strip().lower() for x in (skip_normalized or set()) if str(x).strip()}
    flat = []
    for item in items:
        s = str(item or '').strip()
        if not s:
            continue
        for part in re.split(r'[/／]+', s):
            p = part.strip()
            if p:
                flat.append(p)
    for t in reversed(flat):
        cand = _lone_token_as_engine_candidate(t)
        if not cand:
            continue
        if cand.lower() in sk:
            continue
        return cand
    return ''


def augment_engine_raw_for_export(product, engine_raw, article, oem, model_raw):
    """
    Если «Двигатель» не пришёл в характеристиках XML, подставляем из описания (1С)
    и из применимости (кузов/двигатель собираются в commerceml в фиксированном порядке).
    """
    if str(engine_raw or '').strip():
        return str(engine_raw).strip()
    er = extract_engine_from_description(getattr(product, 'description', None) or '')
    if er:
        return er
    skip = set()
    for x in (article, oem):
        xs = str(x or '').strip().lower()
        if xs:
            skip.add(xs)
    if model_raw:
        for p in re.split(r'[,;/\n]+', str(model_raw)):
            x = p.strip().lower()
            if len(x) > 1:
                skip.add(x)
    try:
        app_list = product.get_applicability_list()
    except Exception:
        app_list = []
    er = extract_engine_from_applicability_items(app_list, skip)
    return er or ''


def extract_engine_hint_from_product_name(name: str) -> str:
    """
    Для названий из 1С в одной строке (часто генераторы): «Генератор MAZDA, RFJ5-18-300B, LR160-412, 12V/…»
    код двигателя может быть:
    - префиксом до первого «-» в токене с номером (RFJ5 из RFJ5-18-300B, SL07 из SL07-18-300);
    - отдельным токеном после запятой (OM810).
    Не подменяет данные из 1С в характеристиках — только дополняет отображение, когда поле «Двигатель» пустое.
    """
    raw = (name or '').replace('\r\n', '\n').strip()
    if not raw:
        return ''

    def _looks_like_voltage_or_specs(s: str) -> bool:
        sl = s.lower()
        if re.search(r'\d+\s*v', sl):
            return True
        if 'задн' in sl or 'пер.' in sl or 'пл.рем' in sl or 'руч' in sl or 'конт' in sl:
            return True
        if re.search(r'\d+\s*/\s*\d+\s*a', sl):
            return True
        return False

    def _oemish_head(head: str) -> bool:
        """Длинный номер вида MD106319 в начале токена — OEM, не код двигателя."""
        h = head.strip()
        if not h:
            return True
        if re.fullmatch(r'[A-Z]{2}\d{5,}', h, re.I):
            return True
        if re.fullmatch(r'\d{5,}', h):
            return True
        return False

    def _from_hyphen_token(token: str) -> str:
        token = token.strip()
        if '-' not in token:
            return ''
        head = token.split('-', 1)[0].strip()
        if not head or head.isdigit() or _oemish_head(head):
            return ''
        # RFJ5, SL07, 1NZ: буквы + цифры, без «длинного OEM»
        if re.fullmatch(r'[A-Za-z]{1,5}\d{1,4}[A-Za-z]?', head):
            return head.upper()
        if re.fullmatch(r'\d?[A-Za-z]{2,4}\d{1,3}', head):
            return head.upper()
        return ''

    def _whole_token(t: str) -> str:
        t = t.strip()
        t = _normalize_leading_zero_engine_typo(t)
        if not t or '-' in t or '/' in t:
            return ''
        if _looks_like_voltage_or_specs(t):
            return ''
        if re.fullmatch(r'\d{3,}', t):
            return ''
        if re.fullmatch(r'[A-Z]{2}\d{5,}', t, re.I):
            return ''
        if re.fullmatch(r'[A-Za-z]{1,5}\d{1,5}[A-Za-z]?', t):
            return t.upper()
        return ''

    parts = [p.strip() for p in raw.split(',') if p and p.strip()]
    candidates = []
    seen = set()
    start = 0
    if parts and ('генератор' in parts[0].lower() or 'generator' in parts[0].lower()):
        start = 1

    for p in parts[start:]:
        if _looks_like_voltage_or_specs(p):
            break
        w = _whole_token(p)
        if w and w.lower() not in seen:
            seen.add(w.lower())
            candidates.append(w)
            continue
        h = _from_hyphen_token(p)
        if h and h.lower() not in seen:
            seen.add(h.lower())
            candidates.append(h)

    return ', '.join(candidates[:3]) if candidates else ''


def build_farpost_compact_name(product):
    """
    Короткое наименование для выгрузки (как в карточке):
    тип, номер, OEM, 1 модель+1 кузов, 1 двигатель, 1 характеристика.
    """
    base_name = str(product.name or '').strip()
    name_parts = [p.strip() for p in base_name.split(',') if p and p.strip()]
    title_base = name_parts[0] if name_parts else base_name
    def _first_token_by_slash(text: str) -> str:
        s = str(text or '').strip()
        if not s:
            return ''
        # Берём только первую часть до "/"
        return s.split('/')[0].strip()
    # Укорачиваем бренд/тип, если там перечисление через "/"
    title_base = _first_token_by_slash(title_base)
    supplier_article = str(getattr(product, 'supplier_article', '') or '').strip()
    if supplier_article:
        # В заголовках не показываем «Артикул (1С)»: убираем точные вхождения как отдельный токен.
        esc = re.escape(supplier_article)
        title_base = re.sub(rf'(?<!\w){esc}(?!\w)', ' ', title_base, flags=re.IGNORECASE)
        title_base = re.sub(r'\s+', ' ', title_base).strip(' ,')

    # Дополнительно ограничиваем первые слова до "Тип Бренд Номер"
    # чтобы не тащить длинные хвосты, пришедшие из 1С в первой секции до запятой.
    try:
        import re as _re
        raw_tokens = [t for t in _re.split(r'\s+', title_base) if t]
        if len(raw_tokens) > 3:
            # Часто шаблон: "Амортизатор HONDA 331048 ..." — берём первые 3 токена.
            title_base = ' '.join(raw_tokens[:3]).strip()
    except Exception:
        pass

    article = str(product.article or '').strip()
    # Определяем OEM: берём первый "похожий на OEM" из кросс-номеров,
    # отличный от артикула. Предпочтение токенам с дефисом/буквами.
    oem = ''
    try:
        cross_list = product.get_cross_numbers_list()
        if cross_list:
            article_norm = str(article or '').strip().lower()
            def is_oem_token(tok: str) -> bool:
                t = str(tok or '').strip()
                if not t:
                    return False
                tl = t.lower()
                if article_norm and tl == article_norm:
                    return False
                # OEM обычно содержит дефис или буквы (в отличие от чисто цифровых артикулов)
                return ('-' in t) or bool(re.search(r'[A-Za-z]', t))
            for token in cross_list:
                if is_oem_token(token):
                    oem = str(token).strip().lstrip('/')
                    break
    except Exception:
        pass
    # Если OEM не нашли в кросс-номерах — пытаемся вытащить его из характеристик (OEM/oem/Артикул2)
    if not oem:
        try:
            for k, v in product.get_characteristics_list():
                key = str(k).strip().lower()
                if key in ('oem', 'oem номер', 'oem-номер', 'артикул2', 'article2'):
                    val = str(v or '').strip().lstrip('/')
                    if val and val.lower() != str(article or '').strip().lower():
                        oem = val
                        break
        except Exception:
            pass
    # Доп. fallback для некоторых новых товаров (например, поршневые кольца):
    # OEM приходит не как "OEM/Артикул2", а как "Номер: 13011-54120".
    if not oem:
        try:
            article_norm_for_oem = str(article or '').strip().lower()
            supplier_article_norm = str(getattr(product, 'supplier_article', '') or '').strip().lower()
            for k, v in product.get_characteristics_list():
                key = str(k).strip().lower()
                if key not in ('номер', 'number', 'номер детали', 'part number', 'partnumber'):
                    continue
                val = str(v or '').strip().lstrip('/')
                if not val:
                    continue
                val_norm = val.lower()
                if val_norm in (article_norm_for_oem, supplier_article_norm):
                    continue
                # В заголовок как OEM берем только "номероподобные" значения:
                # с дефисом/буквами или длинный цифровой код.
                if ('-' in val) or re.search(r'[A-Za-z]', val) or re.fullmatch(r'\d{8,}', val):
                    oem = val
                    break
        except Exception:
            pass

    # Устраняем дубли: если article уже присутствует в title_base — не добавляем его повторно.
    def _norm(s: str) -> str:
        return re.sub(r'[\s,]+', '', str(s or '').strip().lower())
    title_norm = _norm(title_base)
    article_norm = _norm(article)
    if article and article_norm and article_norm in title_norm:
        article = ''

    # Номер производителя — в конец title_base (как «Амортизатор HONDA 331048»),
    # дописываем, не подменяем бренд (ONESIMUS → 40BWD17 ломало заголовок подшипника).
    part_number_raw = product_part_number_value(product)
    if part_number_raw:
        part_number = part_number_raw.split('/')[0].strip() or part_number_raw.strip()
        pn_norm = _norm(part_number)
        if pn_norm and pn_norm not in title_norm and (not oem or pn_norm != _norm(oem)):
            tokens = [t for t in title_base.split() if t]
            if tokens and not any(_norm(t) == pn_norm for t in tokens):
                tokens.append(part_number)
                title_base = ' '.join(tokens)
            title_norm = _norm(title_base)

    # Если OEM уже содержится в title_base — не дублируем.
    if oem and _norm(oem) in title_norm:
        oem = ''

    model_raw = ''
    engine_raw = ''
    characteristic_raw = ''
    for k, v in product.get_characteristics_list():
        key = str(k).strip().lower()
        val = str(v).strip()
        if not val:
            continue
        if not model_raw and key in ('кузов', 'body', 'применимо для моделей'):
            model_raw = val
            continue
        if not engine_raw and key in ('двигатель', 'engine', 'применимо для двигателей'):
            engine_raw = val
            continue
        if not characteristic_raw and key in ('размер', 'size', 'характеристика', 'характеристики'):
            characteristic_raw = val

    if not characteristic_raw:
        characteristic_raw = get_product_characteristic_display_value(product)

    engine_raw = augment_engine_raw_for_export(product, engine_raw, article, oem, model_raw)

    def _first_model_and_body(raw: str) -> str:
        parts = [p.strip() for p in str(raw or '').replace('\n', ' ').split(',') if p and p.strip()]
        if not parts:
            return ''
        first = parts[0].strip()
        if len(parts) >= 2 and ' ' in first:
            body = parts[1].strip()
            if body and ' ' not in body:
                return f'{first} {body}'
        slash_parts = [p.strip() for p in first.split('/') if p.strip()]
        if not slash_parts:
            return first
        if len(slash_parts) >= 2 and ' ' in slash_parts[0]:
            return f'{slash_parts[0]} {slash_parts[1]}'
        return slash_parts[0]

    def _first_engine(raw: str) -> str:
        text = str(raw or '').replace('\n', ' ').strip()
        if not text:
            return ''
        text = text.split(',')[0].strip()
        text = text.split('/')[0].strip()
        return text

    compact_model = _first_model_and_body(model_raw)
    compact_engine = _first_engine(engine_raw)
    if not compact_engine:
        hint = extract_engine_hint_from_product_name(base_name)
        if hint:
            compact_engine = _first_engine(hint)
    chunks = [x for x in [title_base, article, oem, compact_model, compact_engine, characteristic_raw] if x]
    result = ', '.join(chunks) if chunks else base_name

    # Финальная гарантия: «Артикул (1С)» не должен попадать в заголовок нигде.
    if supplier_article:
        esc = re.escape(supplier_article)
        result = re.sub(rf'(?<!\w){esc}(?!\w)', ' ', str(result or ''), flags=re.IGNORECASE)
        result = re.sub(r'\s+', ' ', result)
        result = re.sub(r'\s*,\s*', ', ', result).strip(' ,')
    # Жесткая нормализация разделителей: убираем ", ," и лишние запятые/пробелы.
    result = re.sub(r'\s*,\s*,+\s*', ', ', str(result or ''))
    result = re.sub(r',\s*,+', ', ', result)
    result = re.sub(r'\s+,', ',', result)
    result = re.sub(r',\s*$', '', result)
    result = re.sub(r'\s{2,}', ' ', result).strip(' ,')
    return result


# Порядок полей в блоке «Применимость и характеристики» на карточке товара.
DISPLAY_CHARACTERISTIC_SORT_GROUPS = (
    ('номер производителя', 'номер', 'number', 'номер детали', 'part number', 'partnumber'),
    ('oem', 'артикул2', 'article2', 'oem номер', 'oem-номер'),
    ('применимо для моделей', 'кузов', 'body', 'тип кузова'),
    ('применимо для двигателей', 'двигатель', 'engine', 'мотор'),
    ('кросс-номера', 'кросс-номер', 'кросс номер', 'примечание', 'note'),
    ('характеристика', 'характеристики', 'размер', 'size'),
    ('напряжение', 'вольтаж', 'voltage'),
)


def display_characteristic_sort_key(key: str) -> int:
    """Индекс группы для сортировки полей карточки товара."""
    k = str(key or '').strip().lower()
    for idx, aliases in enumerate(DISPLAY_CHARACTERISTIC_SORT_GROUPS):
        if k in aliases:
            return idx
    return len(DISPLAY_CHARACTERISTIC_SORT_GROUPS)


def sort_display_characteristics(characteristics):
    """Сортирует поля карточки в каноническом порядке, сохраняя порядок внутри группы."""
    if not characteristics:
        return characteristics
    indexed = list(enumerate(characteristics))
    indexed.sort(key=lambda item: (display_characteristic_sort_key(item[1][0]), item[0]))
    return [pair for _, pair in indexed]


def display_characteristics_order_is_canonical(characteristics) -> bool:
    """True, если ключи уже идут в каноническом порядке."""
    if not characteristics:
        return True
    keys = [display_characteristic_sort_key(k) for k, _ in characteristics]
    return keys == sorted(keys)


def _norm_part_code(val):
    import re
    return re.sub(r'[^A-Za-z0-9]+', '', str(val or '').upper())


PART_NUMBER_DISPLAY_LABEL = 'Номер производителя'
PART_NUMBER_SOURCE_KEYS = frozenset({
    'номер', 'number', 'номер детали', 'part number', 'partnumber',
    'номер производителя',
})


def normalize_characteristic_display_key(key: str) -> str:
    """Подпись поля на карточке (1С «Номер» → «Номер производителя»)."""
    kn = str(key or '').strip().lower()
    if kn in PART_NUMBER_SOURCE_KEYS:
        return PART_NUMBER_DISPLAY_LABEL
    return str(key or '').strip()


def apply_characteristic_display_labels(characteristics):
    """Применяет подписи для вывода на сайте."""
    if not characteristics:
        return characteristics
    return [(normalize_characteristic_display_key(k), v) for k, v in characteristics]


def ensure_display_part_number(characteristics, product):
    """
    Добавляет «Номер» из 1С (характеристики или properties), если его ещё нет в списке
    и он не совпадает с OEM.
    """
    if not product:
        return characteristics
    part_keys = PART_NUMBER_SOURCE_KEYS | {PART_NUMBER_DISPLAY_LABEL.lower()}
    if any(str(k).strip().lower() in part_keys for k, _ in characteristics):
        return characteristics
    part_num = product_part_number_value(product)
    if not part_num:
        return characteristics
    oem_norms = {
        _norm_part_code(v)
        for k, v in characteristics
        if str(k).strip().lower() == 'oem' and _norm_part_code(v)
    }
    if _norm_part_code(part_num) in oem_norms:
        return characteristics
    return [(PART_NUMBER_DISPLAY_LABEL, part_num)] + list(characteristics)


def format_models_multiline(value: str) -> str:
    """
    Форматирует применимость для моделей в многострочный вид:
    каждый элемент на новой строке (для CSV/XLS Farpost).
    """
    raw = str(value or '').strip()
    if not raw:
        return ''
    # Пытаемся разбить на строки по началу записи с БРЕНДОМ,
    # чтобы не резать внутри модели "Toyota Crown Majesta".
    brand_list = sorted({str(b).strip() for b in _DEFAULT_BRANDS if str(b).strip()}, key=len, reverse=True)
    brand_pattern = '|'.join(re.escape(b) for b in brand_list)
    chunks = []
    if brand_pattern:
        split_pattern = rf'(?=(?:{brand_pattern})\s+[A-Za-zА-Яа-я0-9-]+(?:\s+[A-Za-zА-Яа-я0-9-]+)*,\s*)'
        chunks = re.split(split_pattern, raw)
    lines = [c.strip(' ,') for c in chunks if c and c.strip(' ,')]
    if lines:
        # Убираем дубли строк, сохраняя порядок.
        out = []
        seen = set()
        for line in lines:
            key = line.lower()
            if key in seen:
                continue
            seen.add(key)
            out.append(line)
        return '\n'.join(out)

    # Fallback: если не удалось выделить модельные строки — режем по разделителям.
    parts = re.split(r'[,/／\\|;\n\r\t]+', raw)
    out = []
    seen = set()
    for p in parts:
        item = p.strip()
        if not item:
            continue
        key = item.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return '\n'.join(out)


def _farpost_char_key_is_engines_column(key_norm: str) -> bool:
    """Ключ характеристики 1С → колонка «Применимо для двигателей» в Farpost."""
    kn = (key_norm or '').strip().lower()
    if kn in ('двигатель', 'engine', 'motor', 'мотор'):
        return True
    if 'двигател' in kn:
        return True
    if 'применимо' in kn and 'двигател' in kn:
        return True
    return False


def _farpost_char_key_is_models_column(key_norm: str) -> bool:
    """Ключ характеристики 1С → колонка «Применимо для моделей» в Farpost."""
    kn = (key_norm or '').strip().lower()
    if _farpost_char_key_is_engines_column(kn):
        return False
    if kn in ('кузов', 'body', 'тип кузова'):
        return True
    if 'применимо' in kn and 'модел' in kn:
        return True
    return False


def _farpost_char_key_skip_duplicate_of_article_columns(key_norm: str) -> bool:
    """Ключи 1С, которые уже выведены в «Артикул»/«Артикул (1С)» — не дублировать в «Характеристика»."""
    kn = (key_norm or '').strip().lower()
    if kn in (
        'номер', 'number', 'номер детали', 'part number', 'partnumber',
        'артикул', 'article', 'артикул 1', 'article 1',
    ):
        return True
    return False


def _farpost_char_key_is_cross_column(key_norm: str) -> bool:
    """Ключ характеристики 1С → колонка «Кросс-номера» (в т.ч. синонимы из свойств)."""
    kn = (key_norm or '').strip().lower()
    if kn in ('примечание', 'note'):
        return True
    if 'кросс' in kn or 'cross' in kn:
        return True
    if 'аналог' in kn or 'взаимозамен' in kn:
        return True
    return False


_SIDE_CHARACTERISTIC_TOKENS = frozenset({
    'RH', 'LH', 'R', 'L', 'F', 'FR', 'FL', 'RR', 'RL',
})


def is_side_or_position_characteristic(value: str) -> bool:
    """
    Сторона/позиция (RH, LH, F/R, R/R/L) — это «Характеристика», не код модели.
    Такие значения раньше ошибочно отбрасывались при импорте из 1С.
    """
    v = str(value or '').strip().upper()
    if not v:
        return False
    if v in _SIDE_CHARACTERISTIC_TOKENS:
        return True
    if '/' in v:
        parts = [p.strip().upper() for p in v.split('/') if p.strip()]
        if parts and all(len(p) <= 3 and p in _SIDE_CHARACTERISTIC_TOKENS for p in parts):
            return True
    if re.fullmatch(r'^F/R(?:/L)?$', v):
        return True
    return False


def _looks_like_model_code_not_characteristic(value: str) -> bool:
    """Эвристика «код модели» из импорта 1С — не применять к стороне/позиции."""
    value_stripped = str(value or '').strip()
    if not value_stripped:
        return False
    if is_side_or_position_characteristic(value_stripped):
        return False
    value_upper = value_stripped.upper()
    return bool(
        re.match(r'^[A-Z0-9#\-/]{1,10}$', value_upper)
        and not re.search(r'[*x]', value_stripped, re.IGNORECASE)
    )


def get_product_characteristic_display_value(product) -> str:
    """
    Значение «Характеристика» для карточки и Farpost: из поля characteristics,
    иначе из применимости (RH/LH) или хвоста названия (F/R, R/R/L).
    """
    if not product:
        return ''

    for key, value in product.get_display_characteristics_list():
        key_lower = str(key).strip().lower()
        if key_lower in ('размер', 'size', 'характеристика', 'характеристики'):
            val = str(value).strip()
            if val:
                return val

    # Сырой текст characteristics (запасной путь)
    if product.characteristics:
        for line in str(product.characteristics).strip().split('\n'):
            if ':' not in line:
                continue
            key, value = line.split(':', 1)
            key_lower = key.strip().lower()
            if key_lower in ('размер', 'size', 'характеристика', 'характеристики'):
                val = value.strip()
                if val:
                    return val

    side_parts = []
    for item in product.get_applicability_list():
        if is_side_or_position_characteristic(item):
            side_parts.append(str(item).strip().upper())
    if side_parts:
        uniq = []
        for s in side_parts:
            if s not in uniq:
                uniq.append(s)
        if set(uniq) == {'RH', 'LH'}:
            return 'RH/LH'
        if len(uniq) == 1:
            return uniq[0]
        return '/'.join(uniq)

    name_parts = [p.strip() for p in str(product.name or '').split(',') if p and p.strip()]
    if name_parts:
        for candidate in reversed(name_parts):
            cand = candidate.strip()
            if is_side_or_position_characteristic(cand):
                return cand
            if '/' in cand:
                segs = [p.strip() for p in cand.split('/') if p.strip()]
                if segs and all(len(p) <= 2 for p in segs):
                    if all(is_side_or_position_characteristic(p) or p.upper() in _SIDE_CHARACTERISTIC_TOKENS for p in segs):
                        return cand

    return ''


def parse_farpost_export_fields(product):
    """
    Поля для CSV/XLS Farpost из product.characteristics + fallback для «Характеристика».
    Возвращает (characteristics_text, models_value, engines_value, export_cross_numbers).
    """
    characteristics = ''
    models_value = ''
    engines_value = ''
    export_cross_numbers = (product.cross_numbers or '').strip()

    if product.characteristics:
        char_list = product.get_display_characteristics_list()
        normalized_lines = []
        seen = set()
        extracted_cross = []
        has_characteristic_line = False
        for k, v in char_list:
            key_norm = str(k).strip().lower()
            val_str = str(v).strip()
            if _farpost_char_key_skip_duplicate_of_article_columns(key_norm):
                continue
            if _farpost_char_key_is_cross_column(key_norm):
                extracted_cross.extend([x.strip() for x in val_str.replace('\n', ',').split(',') if x.strip()])
                continue
            if key_norm in ('артикул2', 'article2', 'oem', 'oem номер', 'oem-номер'):
                extracted_cross.extend([x.strip() for x in val_str.replace('\n', ',').split(',') if x.strip()])
                continue
            if _farpost_char_key_is_models_column(key_norm):
                if not models_value:
                    models_value = val_str
                continue
            if _farpost_char_key_is_engines_column(key_norm):
                if not engines_value:
                    engines_value = val_str
                continue
            if key_norm in ('размер', 'size', 'характеристика', 'характеристики'):
                line = f'Характеристика: {val_str}'
                has_characteristic_line = True
            else:
                line = f'{k}: {val_str}'
            if line not in seen:
                seen.add(line)
                normalized_lines.append(line)
        characteristics = '\n'.join(normalized_lines)
        if not export_cross_numbers and extracted_cross:
            uniq = []
            seen_x = set()
            for x in extracted_cross:
                xl = x.lower()
                if xl not in seen_x:
                    seen_x.add(xl)
                    uniq.append(x)
            export_cross_numbers = ', '.join(uniq)

    if not characteristics or 'Характеристика:' not in characteristics:
        display_val = get_product_characteristic_display_value(product)
        if display_val:
            line = f'Характеристика: {display_val}'
            if characteristics:
                characteristics = f'{characteristics}\n{line}'
            else:
                characteristics = line

    return characteristics, models_value, engines_value, export_cross_numbers


def generate_farpost_description(product, site_url=''):
    """
    Генерирует описание для Farpost.
    Только текстовое описание товара — бренд, артикул, характеристики и т.д.
    уже находятся в отдельных колонках CSV и не дублируются здесь.
    """
    lines = []
    
    # Основное описание товара
    if product.short_description:
        lines.append(product.short_description)
    elif product.description:
        desc = product.description[:500].strip()
        if len(product.description) > 500:
            desc += '...'
        lines.append(desc)
    
    return '\n'.join(lines)


def generate_farpost_images(product, request=None):
    """
    Генерирует список ссылок на изображения для Farpost.
    Для оптовых товаров без фото использует фото розничного аналога.
    """
    images = product.get_all_images()[:5]  # Максимум 5 фото
    
    image_urls = []
    for img in images:
        if img.image:
            if request:
                url = request.build_absolute_uri(img.image.url)
            else:
                # Без request используем относительный путь
                url = img.image.url
            image_urls.append(url)
    
    return image_urls


def farpost_catalog_queryset(selected=None):
    """
    Те же карточки, что розничный каталог показывает как «в наличии», и только с ценой > 0.
    Оптовая строка из админки заменяется своей розничной парой: в файл не должен
    попасть остаток партнёрского каталога.
    """
    visible = Product.for_site_catalog('retail').filter(price__gt=0)
    if selected is None:
        return visible.select_related('category').order_by('id')
    retail_ids = selected.filter(catalog_type='retail').values('pk')
    wholesale_ids = (
        selected.filter(catalog_type='wholesale')
        .exclude(external_id__isnull=True)
        .exclude(external_id='')
        .values('external_id')
    )
    return (
        visible.filter(Q(pk__in=retail_ids) | Q(external_id__in=wholesale_ids))
        .select_related('category')
        .order_by('id')
        .distinct()
    )


def farpost_export_stock(product):
    """
    Остаток для файла Farpost — число с розничной карточки, которую видит каталог.
    Подпись «Наличие» строится из того же условия, а не из отдельного поля.
    """
    site = product
    if getattr(product, 'catalog_type', None) != 'retail':
        try:
            site = product.get_retail_counterpart()
        except Exception:
            site = None
    hidden = (0, 'Нет в наличии')
    if site is None or getattr(site, 'catalog_type', None) != 'retail':
        return hidden
    try:
        qty = int(site.quantity or 0)
    except (TypeError, ValueError):
        return hidden
    price = site.price
    if (
        site.is_active
        and site.availability == 'in_stock'
        and qty > 0
        and price is not None
        and price > 0
    ):
        return qty, 'В наличии'
    return hidden


def farpost_export_unit_price(product):
    """
    Розничная цена для Farpost (как на витрине): всегда из записи основного каталога (retail),
    для оптовой строки — с пары get_retail_counterpart(), без подстановки оптовой цены.
    """
    from decimal import Decimal
    zero = Decimal('0')
    try:
        rc = product.get_retail_counterpart()
    except Exception:
        rc = None
    if rc is not None and rc.price is not None and rc.price > zero:
        return rc.price
    p = getattr(product, 'price', None)
    if p is not None and p > zero:
        return p
    return zero


def farpost_export_brand(product):
    """
    Марка для колонки «Бренд» в Farpost: одно слово (TOYOTA), без хвоста из номеров/применимости.
    Берётся из пары retail и из поля brand; при «мусоре» — первое осмысленное слово.
    """
    _SKIP = frozenset({
        'амортизатор', 'стартер', 'генератор', 'насос', 'фильтр', 'датчик',
        'колодки', 'тормоз', 'рулев', 'привод', 'аккумулятор', 'лампа', 'реле',
        'подшипник', 'ремкомплект', 'сайлентблок', 'втулка', 'шрус', 'муфта',
    })
    sources = []
    try:
        rc = product.get_retail_counterpart()
        if rc and rc.pk != product.pk and rc.brand:
            sources.append(rc.brand)
    except Exception:
        pass
    if product.brand:
        sources.append(product.brand)
    for raw in sources:
        raw = str(raw or '').strip()
        if not raw:
            continue
        for part in re.split(r'[\s,;/|]+', raw):
            p = part.strip()
            if len(p) < 2 or len(p) > 45:
                continue
            if re.fullmatch(r'[\d\-\s./]+', p):
                continue
            if not re.search(r'[A-Za-zА-Яа-яЁё]', p):
                continue
            if p.lower() in _SKIP:
                continue
            return p.upper() if p.isascii() else p
    name = str(product.name or '').strip()
    toks = [t for t in re.split(r'[\s,]+', name) if t]
    for i, t in enumerate(toks):
        tl = t.lower()
        if tl in _SKIP and i + 1 < len(toks):
            cand = toks[i + 1].strip()
            if len(cand) >= 2 and re.search(r'[A-Za-zА-Яа-яЁё]', cand) and not re.fullmatch(r'[\d\-\s./]+', cand):
                return cand.upper() if cand.isascii() else cand
    for t in toks:
        if t.lower() in _SKIP:
            continue
        if len(t) < 2 or re.fullmatch(r'[\d\-\s./]+', t):
            continue
        if re.search(r'[A-Za-zА-Яа-яЁё]', t):
            return t.upper() if t.isascii() else t
    return ''


def _product_characteristic_value_by_keys(product, keys):
    """Первое непустое значение характеристики/свойства по набору ключей 1С."""
    def _clean(v):
        return str(v or '').strip().lstrip('/')

    keys = {str(k).strip().lower() for k in keys if k}

    try:
        for key, value in product.get_display_characteristics_list():
            kn = str(key or '').strip().lower()
            if kn in keys:
                val = _clean(value)
                if val:
                    return val
    except Exception:
        pass

    try:
        for key, value in product.get_characteristics_list():
            kn = str(key or '').strip().lower()
            if kn in keys:
                val = _clean(value)
                if val:
                    return val
    except Exception:
        pass

    props = getattr(product, 'properties', None) or {}
    if isinstance(props, dict):
        for key, value in props.items():
            kn = str(key or '').strip().lower()
            if kn in keys:
                val = _clean(value)
                if val:
                    return val
    return ''


def product_part_number_value(product):
    """
    Поле «Номер производителя» из 1С: характеристики товара или JSON properties.
    Используется в оптовом каталоге в колонке «Номер производителя» (отдельно от артикула).
    """
    part_keys = PART_NUMBER_SOURCE_KEYS | {PART_NUMBER_DISPLAY_LABEL.lower()}
    return _product_characteristic_value_by_keys(product, part_keys)


OEM_SOURCE_KEYS = frozenset({
    'oem', 'артикул2', 'article2', 'oem номер', 'oem-номер', 'oem-номер:',
})


def product_oem_value(product):
    """Поле OEM / Артикул2 из характеристик 1С; fallback — cross_numbers."""
    val = _product_characteristic_value_by_keys(product, OEM_SOURCE_KEYS)
    if val:
        return str(val).strip().lstrip('/')
    cross = getattr(product, 'cross_numbers', None) or ''
    if cross:
        parts = [n.strip().lstrip('/') for n in str(cross).split(',') if n.strip()]
        if parts:
            return ', '.join(parts)
    return ''


def product_catalog_article_value(product):
    """
    Колонка «Артикул» в оптовом каталоге.
    Как у товаров в наличии: supplier_article (Артикул1), иначе article.
    """
    val = str(getattr(product, 'supplier_article', '') or '').strip()
    if val:
        return val
    return str(getattr(product, 'article', '') or '').strip()


def enrich_wholesale_catalog_codes(product):
    """
    Номер производителя + артикул + OEM для таблицы опта.
    Для товаров «нет в наличии» (созданных из import) подставляем те же поля,
    что у карточек в наличии; при пустых — из розничного аналога с тем же external_id.
    """
    part_code = product_part_number_value(product)
    article = product_catalog_article_value(product)
    oem = product_oem_value(product)
    if (part_code and article and oem) or not getattr(product, 'external_id', None):
        return part_code, article, oem
    try:
        retail = (
            Product.objects.filter(
                external_id=product.external_id,
                catalog_type='retail',
            )
            .exclude(pk=getattr(product, 'pk', None))
            .first()
        )
    except Exception:
        retail = None
    if retail:
        if not part_code:
            part_code = product_part_number_value(retail)
        if not article:
            article = product_catalog_article_value(retail)
        if not oem:
            oem = product_oem_value(retail)
    return part_code, article, oem


def farpost_export_article(product):
    """
    Колонка «Артикул» в выгрузке Farpost — номер производителя / OEM из 1С.
    Не подставляем весь список кросс-номеров: иначе остаток этой карточки
    в файле выглядит как остаток каждого номера из списка.
    Если номера производителя нет — артикул, который показан на сайте.
    """
    val = product_part_number_value(product)
    if val:
        return val
    oem = _product_characteristic_value_by_keys(product, OEM_SOURCE_KEYS)
    if oem:
        return str(oem).strip().lstrip('/')
    return product_catalog_article_value(product)


def farpost_csv_cell_excel_text_preserve(value):
    """
    Значение для CSV (разделитель ';'), чтобы Excel не обрезал ведущие нули.
    Чисто числовые артикулы отдаём как формулу =\"...\" — в файле остаётся полная строка цифр.
    """
    if value is None:
        return ''
    s = str(value).strip()
    if not s:
        return ''
    if re.fullmatch(r'\d+', s) or re.fullmatch(r'\d+[.,]\d+', s):
        escaped = s.replace('"', '""')
        return f'="{escaped}"'
    return s


def _farpost_openpyxl_mark_columns_text(ws, cols):
    """Столбцы cols (1-based) хранить как текст (@), чтобы Excel не «съедал» нули."""
    if ws is None or ws.max_row < 1:
        return
    for row_idx in range(1, ws.max_row + 1):
        for col_idx in cols:
            cell = ws.cell(row=row_idx, column=col_idx)
            v = cell.value
            if v is None or v == '':
                cell.number_format = '@'
                continue
            cell.value = str(v)
            cell.number_format = '@'


def generate_farpost_api_file(products, file_format='xls', request=None):
    """
    Генерирует файл для отправки в API Farpost.
    
    products: QuerySet или список товаров (все позиции попадают в один файл)
    file_format: 'xls', 'csv' или 'xml'
    request: объект запроса Django для генерации абсолютных URL изображений
    
    Возвращает: (file_content, filename, content_type)
    """
    import io
    import csv
    from datetime import datetime

    # Если передали QuerySet с prefetch_related('images') на огромный каталог —
    # SQLite падает с too many SQL variables. Сбрасываем prefetch, товары те же все.
    if hasattr(products, '_prefetch_related_lookups') and products._prefetch_related_lookups:
        products = products.prefetch_related(None)
    
    if file_format == 'csv':
        # CSV формат
        output = io.StringIO()
        # QUOTE_ALL: в «Наименовании» есть запятые (build_farpost_compact_name) — иначе Excel
        # открывает файл с разделителем «запятая» и сдвигает столбцы (цена/бренд ломаются).
        writer = csv.writer(output, delimiter=';', quoting=csv.QUOTE_ALL)
        
        # Заголовки (адаптируйте под формат Farpost)
        # ВАЖНО: Первым столбцом должен быть "Наименование" - Фарпост с первого столбца берет наименование товара
        # Удален столбец "Заголовок" - Фарпост не хочет его считывать
        # Столбец "Производитель" возвращен - Фарпост должен получать производителя "Onesimus" из прайс-листа
        writer.writerow([
            'Наименование', 'Цена', 'Артикул', 'Артикул (1С)', 'Бренд',
            'Состояние', 'Наличие', 'Количество', 'Характеристика',
            'Применимо для моделей', 'Применимо для двигателей',
            'Кросс-номера', 'Фото1', 'Фото2', 'Фото3', 'Фото4', 'Фото5',
            'Ссылка на сайт', 'Категория', 'Производитель'
        ])
        
        for product in products:
            site_url = request.build_absolute_uri(product.get_absolute_url()) if request else ''
            photo_urls = generate_farpost_images(product, request)
            
            # Дополняем до 5 фото
            while len(photo_urls) < 5:
                photo_urls.append('')
            
            characteristics, models_value, engines_value, export_cross_numbers = (
                parse_farpost_export_fields(product)
            )

            quantity, availability_label = farpost_export_stock(product)

            # ВАЖНО: Используем полное название товара, а не очищенное
            # Фарпост должен видеть полное наименование товара
            full_name = build_farpost_compact_name(product)

            writer.writerow([
                full_name,  # Полное наименование товара (первый столбец)
                str(farpost_export_unit_price(product)),
                farpost_csv_cell_excel_text_preserve(farpost_export_article(product)),
                farpost_csv_cell_excel_text_preserve(product.supplier_article),
                farpost_export_brand(product),
                product.get_condition_display(),
                availability_label,
                quantity,
                characteristics,
                format_models_multiline(models_value),
                engines_value,
                export_cross_numbers,
                photo_urls[0],
                photo_urls[1],
                photo_urls[2],
                photo_urls[3],
                photo_urls[4],
                site_url,
                product.category.name if product.category else '',
                'Onesimus',  # Производитель по умолчанию
            ])
        
        content = output.getvalue().encode('utf-8-sig')
        filename = f'farpost_export_{datetime.now().strftime("%Y%m%d_%H%M%S")}.csv'
        content_type = 'text/csv; charset=utf-8-sig'
        return content, filename, content_type
    
    elif file_format == 'xls':
        # XLS формат (используем openpyxl, так как он уже в проекте)
        from openpyxl import Workbook
        
        wb = Workbook()
        ws = wb.active
        ws.title = 'Товары'
        
        # Заголовки
        # ВАЖНО: Первым столбцом должен быть "Наименование" - Фарпост с первого столбца берет наименование товара
        # Удален столбец "Заголовок" - Фарпост не хочет его считывать
        # Столбец "Производитель" возвращен - Фарпост должен получать производителя "Onesimus" из прайс-листа
        headers = [
            'Наименование', 'Цена', 'Артикул', 'Артикул (1С)', 'Бренд',
            'Состояние', 'Наличие', 'Количество', 'Характеристика',
            'Применимо для моделей', 'Применимо для двигателей',
            'Кросс-номера', 'Фото1', 'Фото2', 'Фото3', 'Фото4', 'Фото5',
            'Ссылка на сайт', 'Категория', 'Производитель'
        ]
        ws.append(headers)
        
        # Данные
        for product in products:
            site_url = request.build_absolute_uri(product.get_absolute_url()) if request else ''
            photo_urls = generate_farpost_images(product, request)
            
            # Дополняем до 5 фото
            while len(photo_urls) < 5:
                photo_urls.append('')
            
            characteristics, models_value, engines_value, export_cross_numbers = (
                parse_farpost_export_fields(product)
            )

            quantity, availability_label = farpost_export_stock(product)

            # ВАЖНО: Используем полное название товара, а не очищенное
            # Фарпост должен видеть полное наименование товара
            full_name = build_farpost_compact_name(product)

            ws.append([
                full_name,  # Полное наименование товара (первый столбец)
                float(farpost_export_unit_price(product)),
                farpost_export_article(product),
                product.supplier_article or '',
                farpost_export_brand(product),
                product.get_condition_display(),
                availability_label,
                quantity,
                characteristics,
                format_models_multiline(models_value),
                engines_value,
                export_cross_numbers,
                photo_urls[0],
                photo_urls[1],
                photo_urls[2],
                photo_urls[3],
                photo_urls[4],
                site_url,
                product.category.name if product.category else '',
                'Onesimus',  # Производитель по умолчанию
            ])
        # Столбцы C–D: «Артикул», «Артикул (1С)» — явный текст, иначе Excel обрезает ведущие нули
        _farpost_openpyxl_mark_columns_text(ws, (3, 4))
        
        # Сохраняем в BytesIO
        output = io.BytesIO()
        wb.save(output)
        content = output.getvalue()
        filename = f'farpost_export_{datetime.now().strftime("%Y%m%d_%H%M%S")}.xls'
        content_type = 'application/vnd.ms-excel'
        return content, filename, content_type
    
    elif file_format == 'xml':
        # XML формат, совместимый с Farpost (формат offers/offer)
        from xml.etree.ElementTree import Element, SubElement, tostring
        from xml.dom import minidom
        
        root = Element('offers')
        
        for product in products:
            quantity, _availability_label = farpost_export_stock(product)
            available = 'true' if quantity > 0 else 'false'
            
            offer_elem = SubElement(root, 'offer')
            offer_elem.set('available', available)
            if product.article:
                offer_elem.set('id', product.article)
            
            title = generate_farpost_title(product)
            site_url = request.build_absolute_uri(product.get_absolute_url()) if request else ''
            description = generate_farpost_description(product, site_url)
            photo_urls = generate_farpost_images(product, request)
            
            # ВАЖНО: Используем полное название товара, а не очищенное
            # Фарпост должен видеть полное наименование товара
            full_name = build_farpost_compact_name(product)
            SubElement(offer_elem, 'name').text = full_name
            SubElement(offer_elem, 'price').text = str(farpost_export_unit_price(product))
            SubElement(offer_elem, 'currencyId').text = 'RUR'
            SubElement(offer_elem, 'quantity').text = str(quantity)
            
            desc_text = description
            SubElement(offer_elem, 'description').text = desc_text
            
            SubElement(offer_elem, 'ordercode').text = product.article or ''
            
            # ВАЖНО: Производитель "Onesimus" - Фарпост должен получать производителя из прайс-листа
            SubElement(offer_elem, 'vendor').text = 'Onesimus'
            
            _brand = farpost_export_brand(product)
            if _brand:
                SubElement(offer_elem, 'manufacturer').text = _brand
            
            SubElement(offer_elem, 'condition').text = product.get_condition_display()
            
            if product.applicability:
                SubElement(offer_elem, 'applicability').text = product.applicability
            
            if product.cross_numbers:
                SubElement(offer_elem, 'analog_numbers').text = product.cross_numbers
            
            if product.category:
                SubElement(offer_elem, 'category').text = product.category.name
            
            # Фотографии (до 5)
            for url in photo_urls[:5]:
                if url:
                    SubElement(offer_elem, 'picture').text = url
            
            if site_url:
                SubElement(offer_elem, 'url').text = site_url
        
        # Форматируем XML
        rough_string = tostring(root, encoding='utf-8')
        reparsed = minidom.parseString(rough_string)
        pretty_xml = reparsed.toprettyxml(indent="  ", encoding='utf-8')
        
        filename = f'farpost_export_{datetime.now().strftime("%Y%m%d_%H%M%S")}.xml'
        content_type = 'application/xml; charset=utf-8'
        return pretty_xml, filename, content_type
    
    else:
        raise ValueError(f'Неподдерживаемый формат файла: {file_format}')


def process_bulk_import_wholesale(data_rows, auto_category=True, auto_brand=True, update_existing=True):
    """
    Массовый импорт товаров для ПАРТНЁРСКОГО каталога.
    Товары создаются с catalog_type='wholesale' и не пересекаются с основным сайтом.
    
    data_rows: список словарей с данными товаров
    auto_category: автоматически определять категорию
    auto_brand: автоматически определять бренд
    update_existing: обновлять существующие товары
    
    Возвращает статистику импорта.
    """
    stats = {
        'total': len(data_rows),
        'created': 0,
        'updated': 0,
        'errors': 0,
        'error_details': [],
    }
    
    with transaction.atomic():
        for i, row in enumerate(data_rows, 1):
            try:
                # Получаем название товара
                name = str(row.get('name', '')).strip()
                
                if not name or name.lower() in ['none', 'null', '']:
                    stats['errors'] += 1
                    stats['error_details'].append(f'Строка {i}: пустое название товара')
                    continue
                
                # Парсим название
                parsed = parse_product_name(name)
                
                # Определяем артикул
                article = str(row.get('article', '')).strip()
                if not article and parsed['article']:
                    article = parsed['article']
                # Нормализуем артикул: убираем ведущие слэши
                if article:
                    article = article.lstrip('/')
                
                # Определяем OEM номер для cross_numbers
                oem_number = str(row.get('oem_number', '')).strip().lstrip('/')
                if not oem_number and parsed.get('oem_number'):
                    oem_number = parsed['oem_number'].lstrip('/')
                
                # Определяем применимость
                applicability = str(row.get('applicability', '')).strip()
                if not applicability and parsed.get('applicability'):
                    applicability = parsed['applicability']
                
                # Определяем характеристики
                characteristics = str(row.get('characteristics', '')).strip()
                if not characteristics and parsed.get('characteristics'):
                    characteristics = parsed['characteristics']
                elif characteristics and parsed.get('characteristics'):
                    # Объединяем существующие и новые характеристики
                    characteristics = f"{characteristics}\n{parsed['characteristics']}"
                
                # Формируем cross_numbers из OEM номера
                cross_numbers_parts = []
                if oem_number:
                    cross_numbers_parts.append(oem_number)
                if row.get('cross_numbers'):
                    cross_numbers_parts.append(str(row['cross_numbers']).strip())
                cross_numbers = ', '.join([p for p in cross_numbers_parts if p]) if cross_numbers_parts else ''
                
                # Определяем бренд
                # Приоритет: явно указанный бренд в данных > автоматически определенный из названия
                if auto_brand:
                    # Если бренд явно указан в данных, используем его (даже если он не в списке известных)
                    explicit_brand = row.get('brand', '').strip()
                    if explicit_brand:
                        brand = explicit_brand
                    else:
                        # Если бренд не указан, пытаемся определить автоматически
                        brand = parsed['brand'] or ''
                else:
                    # Если auto_brand=False, используем только явно указанный бренд
                    brand = row.get('brand', '').strip()
                
                # Определяем категорию
                category = get_category_for_product(name) if auto_category else None
                
                # Обрабатываем розничную цену
                price_value = 0
                if row.get('price_num') is not None:
                    try:
                        price_value = float(row['price_num'])
                    except (ValueError, TypeError):
                        price_value = 0
                elif row.get('price'):
                    price_str = str(row['price']).strip()
                    if price_str and price_str.lower() not in ['none', 'null', '']:
                        price_str = price_str.replace(' ', '').replace('\xa0', '').replace(',', '.')
                        try:
                            price_value = float(price_str)
                        except (ValueError, TypeError):
                            price_value = 0
                
                # Обрабатываем ОПТОВУЮ цену
                wholesale_price_value = None
                if row.get('wholesale_price_num') is not None:
                    try:
                        wholesale_price_value = float(row['wholesale_price_num'])
                    except (ValueError, TypeError):
                        wholesale_price_value = None
                elif row.get('wholesale_price'):
                    wp_str = str(row['wholesale_price']).strip()
                    if wp_str and wp_str.lower() not in ['none', 'null', '']:
                        wp_str = wp_str.replace(' ', '').replace('\xa0', '').replace(',', '.')
                        try:
                            wholesale_price_value = float(wp_str)
                        except (ValueError, TypeError):
                            wholesale_price_value = None
                
                # Обрабатываем остаток
                quantity_value = 0
                if row.get('quantity_num') is not None:
                    try:
                        quantity_value = int(float(row['quantity_num']))
                    except (ValueError, TypeError):
                        quantity_value = 0
                elif row.get('quantity'):
                    quantity_str = str(row['quantity']).strip()
                    if quantity_str and quantity_str.lower() not in ['none', 'null', '']:
                        quantity_str = quantity_str.replace(' ', '').replace('\xa0', '').replace(',', '')
                        try:
                            quantity_value = int(float(quantity_str))
                        except (ValueError, TypeError):
                            quantity_value = 0
                
                # Определяем наличие
                availability = 'out_of_stock' if quantity_value == 0 else 'in_stock'
                
                # Ищем товар ТОЛЬКО в партнёрском каталоге!
                product = None
                if article:
                    product = Product.objects.filter(
                        article=article, 
                        catalog_type='wholesale'
                    ).first()
                
                if not product:
                    product = Product.objects.filter(
                        name=name, 
                        catalog_type='wholesale'
                    ).first()
                
                if product and update_existing:
                    # Обновляем существующий партнёрский товар
                    product.name = name
                    if brand:
                        product.brand = brand
                    if category:
                        product.category = category
                    if article:
                        product.article = article
                    if cross_numbers:
                        product.cross_numbers = cross_numbers
                    if applicability:
                        product.applicability = applicability
                    if characteristics:
                        # Объединяем с существующими характеристиками, если есть
                        existing_chars = product.characteristics or ''
                        if existing_chars:
                            product.characteristics = f"{existing_chars}\n{characteristics}"
                        else:
                            product.characteristics = characteristics
                    if price_value > 0:
                        product.price = price_value
                    if wholesale_price_value is not None:
                        product.wholesale_price = wholesale_price_value
                    if quantity_value >= 0:
                        product.quantity = quantity_value
                    product.availability = availability
                    product.save()
                    stats['updated'] += 1
                elif not product:
                    # Создаём новый товар в ПАРТНЁРСКОМ каталоге
                    product = Product.objects.create(
                        name=name,
                        article=article,
                        brand=brand,
                        category=category,
                        cross_numbers=cross_numbers,
                        applicability=applicability,
                        characteristics=characteristics,
                        price=price_value,
                        wholesale_price=wholesale_price_value,
                        catalog_type='wholesale',  # ПАРТНЁРСКИЙ КАТАЛОГ!
                        condition=row.get('condition', 'new'),
                        availability=availability,
                        quantity=quantity_value,
                        is_active=True,
                    )
                    stats['created'] += 1
                    
            except Exception as e:
                stats['errors'] += 1
                stats['error_details'].append(f'Строка {i}: {str(e)}')
    
    return stats


def sync_to_farpost_api(products, api_settings, file_format='xls', request=None):
    """
    Синхронизирует товары с API Farpost.
    
    products: QuerySet или список товаров
    api_settings: объект FarpostAPISettings
    file_format: 'xls', 'csv' или 'xml'
    request: объект запроса Django для генерации абсолютных URL изображений
    
    Возвращает: (success: bool, message: str, response_data: dict)
    """
    import requests
    import hashlib
    from django.conf import settings
    from django.utils import timezone
    
    try:
        # Генерируем файл
        file_content, filename, content_type = generate_farpost_api_file(
            products, file_format=file_format, request=request
        )
        
        # Получаем хеш для аутентификации
        # Использует ключ API (если указан) или login:password (для обратной совместимости)
        auth_hash = api_settings.get_auth_hash()
        
        # Подготавливаем данные для отправки
        files = {
            'data': (filename, file_content, content_type)
        }
        
        data = {
            'packetId': api_settings.packet_id,
            'auth': auth_hash
        }
        
        # Отправляем запрос
        api_url = 'https://www.farpost.ru/good/packet/api/sync'
        
        # Увеличиваем таймаут для больших файлов (примерно 1 секунда на 100 товаров, минимум 60)
        products_count = len(products) if hasattr(products, '__len__') else products.count() if hasattr(products, 'count') else 1000
        timeout = max(60, int(products_count / 100) + 30)  # Минимум 60 секунд, +30 сек на каждые 100 товаров
        
        response = requests.post(
            api_url,
            data=data,
            files=files,
            timeout=timeout
        )
        
        # Обновляем настройки
        api_settings.last_sync = timezone.now()
        
        if response.status_code == 200:
            api_settings.last_sync_status = 'success'
            api_settings.last_sync_error = ''
            api_settings.save()
            
            return True, 'Товары успешно синхронизированы с Farpost', {
                'status_code': response.status_code,
                'response_text': response.text[:500]  # Первые 500 символов
            }
        else:
            error_msg = f'Ошибка API Farpost: {response.status_code}'
            try:
                error_text = response.text[:500]
                error_msg += f' - {error_text}'
            except:
                pass
            
            api_settings.last_sync_status = 'error'
            api_settings.last_sync_error = error_msg
            api_settings.save()
            
            return False, error_msg, {
                'status_code': response.status_code,
                'response_text': response.text[:1000] if hasattr(response, 'text') else ''
            }
    
    except requests.exceptions.RequestException as e:
        error_msg = f'Ошибка при отправке запроса к API Farpost: {str(e)}'
        api_settings.last_sync = timezone.now()
        api_settings.last_sync_status = 'error'
        api_settings.last_sync_error = error_msg
        api_settings.save()
        
        return False, error_msg, {'error': str(e)}
    
    except Exception as e:
        error_msg = f'Неожиданная ошибка: {str(e)}'
        api_settings.last_sync = timezone.now()
        api_settings.last_sync_status = 'error'
        api_settings.last_sync_error = error_msg
        api_settings.save()
        
        return False, error_msg, {'error': str(e)}

