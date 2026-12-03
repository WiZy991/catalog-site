"""
Принудительная сверка витрины с offers.xml:
- позиции из XML получают quantity из файла;
- 1С-товары с остатком, которых нет в XML, обнуляются.

Запуск на сервере после обмена (если «призраки» остались):
  python manage.py zero_stale_from_offers
  python manage.py zero_stale_from_offers --file media/1c_exchange/offers0_1.xml
"""
import os

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db.models import Q

from catalog.commerceml_views import (
    _zero_stale_stock_not_in_exchange,
    _reset_offers_exchange_state,
)
from catalog.models import Product
from catalog.offers_parse import iter_offers_from_file


class Command(BaseCommand):
    help = 'Обнуляет остатки у товаров, которых нет в offers.xml (или qty=0 в XML)'

    def add_arguments(self, parser):
        parser.add_argument(
            '--file',
            type=str,
            default='',
            help='Путь к offers.xml (по умолчанию — последний offers* в 1c_exchange)',
        )
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Только показать, сколько будет обнулено',
        )

    def handle(self, *args, **options):
        file_path = options['file']
        dry_run = options['dry_run']
        exchange_dir = getattr(
            settings, 'ONE_C_EXCHANGE_DIR', os.path.join(settings.MEDIA_ROOT, '1c_exchange')
        )

        if not file_path:
            file_path = self._find_latest_offers(exchange_dir)
        elif not os.path.isabs(file_path):
            file_path = os.path.join(settings.BASE_DIR, file_path)

        if not file_path or not os.path.exists(file_path):
            self.stderr.write(self.style.ERROR(f'offers-файл не найден: {file_path or exchange_dir}'))
            return

        self.stdout.write(f'Файл: {file_path}')
        ids = set()
        articles = set()
        updated_by_offer = 0

        for offer in iter_offers_from_file(file_path):
            eid = (offer.get('external_id') or '').strip()
            qty = int(offer.get('quantity') or 0)
            keys = [k for k in (offer.get('article_keys') or []) if k]
            if eid:
                ids.add(eid)
            for k in keys:
                articles.add(k.strip().upper())

            if dry_run or qty < 0:
                continue

            # Проставляем остаток из XML по external_id / артикулу.
            for catalog_type in ('retail', 'wholesale'):
                qs = Product.objects.filter(catalog_type=catalog_type)
                product = None
                if eid:
                    product = qs.filter(external_id=eid).first()
                if product is None and keys:
                    product = qs.filter(
                        Q(article__in=keys) | Q(supplier_article__in=keys)
                    ).first()
                if product is None:
                    continue
                new_av = 'in_stock' if qty > 0 else 'out_of_stock'
                if product.quantity != qty or product.availability != new_av:
                    product.quantity = qty
                    product.availability = new_av
                    product.is_active = True
                    product.save(update_fields=['quantity', 'availability', 'is_active'])
                    updated_by_offer += 1

        self.stdout.write(f'В XML предложений: {len(ids)}, артикулов: {len(articles)}')
        self.stdout.write(f'Обновлено карточек из XML: {updated_by_offer}')

        if dry_run:
            for catalog_type in ('retail', 'wholesale'):
                in_stock = Product.objects.filter(
                    catalog_type=catalog_type, quantity__gt=0, external_id__isnull=False
                ).exclude(external_id='').count()
                self.stdout.write(f'[dry-run] {catalog_type}: сейчас in-stock с external_id={in_stock}')
            return

        _reset_offers_exchange_state()
        total_zeroed = 0
        for catalog_type in ('retail', 'wholesale'):
            n = _zero_stale_stock_not_in_exchange(
                catalog_type,
                ids_in_exchange=ids,
                updated_pks=set(),
                min_exchange_ids=getattr(settings, 'ONE_C_HIDE_MIN_EXCHANGE_IDS', 50),
                min_ratio_of_stock=getattr(settings, 'ONE_C_HIDE_MIN_RATIO_OF_STOCK', 0.25),
                source='zero_stale_from_offers',
            )
            total_zeroed += n
            self.stdout.write(f'{catalog_type}: обнулено отсутствующих в XML: {n}')

        self.stdout.write(
            self.style.SUCCESS(
                f'Готово. Обновлено из XML: {updated_by_offer}, обнулено отсутствующих: {total_zeroed}'
            )
        )

    def _find_latest_offers(self, exchange_dir):
        if not os.path.isdir(exchange_dir):
            return ''
        candidates = []
        for name in os.listdir(exchange_dir):
            low = name.lower()
            if 'offers' not in low:
                continue
            if low.endswith('.processed') or low.endswith('.json'):
                continue
            path = os.path.join(exchange_dir, name)
            if os.path.isfile(path):
                candidates.append(path)
        if not candidates:
            return ''
        candidates.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        return candidates[0]
