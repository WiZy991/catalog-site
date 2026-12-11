"""
Импорт клиентов/заявок/заказов из старого db.sqlite3 (Бегет) в текущую БД.

Каталог товаров НЕ трогает. Позиции заказов сопоставляет по external_id/артикулу.

Пример:
  python manage.py import_clients_from_sqlite /path/to/old/db.sqlite3 --dry-run
  python manage.py import_clients_from_sqlite /path/to/old/db.sqlite3
"""
from __future__ import annotations

import sqlite3
from decimal import Decimal, InvalidOperation
from pathlib import Path

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils.dateparse import parse_datetime

from catalog.models import Product
from orders.models import Order, OrderItem
from partners.models import Partner, PartnerOrder, PartnerOrderItem, PartnerRequest


def _dt(value):
    if not value:
        return None
    if hasattr(value, 'isoformat'):
        return value
    parsed = parse_datetime(str(value))
    return parsed


def _dec(value, default='0'):
    try:
        if value is None or value == '':
            return Decimal(default)
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal(default)


class Command(BaseCommand):
    help = 'Импорт розничных/оптовых клиентов и заказов из старого SQLite (без каталога)'

    def add_arguments(self, parser):
        parser.add_argument('sqlite_path', type=str, help='Путь к старому db.sqlite3')
        parser.add_argument('--dry-run', action='store_true', help='Только посчитать, без записи')
        parser.add_argument(
            '--skip-order-items',
            action='store_true',
            help='Не импортировать позиции заказов (только шапки + клиенты)',
        )

    def handle(self, *args, **options):
        path = Path(options['sqlite_path'])
        if not path.is_file():
            raise CommandError(f'Файл не найден: {path}')

        dry = options['dry_run']
        skip_items = options['skip_order_items']
        self.stdout.write(f'Источник: {path}')
        if dry:
            self.stdout.write(self.style.WARNING('DRY-RUN: записи не будет'))

        old = sqlite3.connect(str(path))
        old.row_factory = sqlite3.Row

        stats = {
            'users_created': 0,
            'users_skipped': 0,
            'partners_created': 0,
            'partners_updated': 0,
            'requests_created': 0,
            'requests_skipped': 0,
            'partner_orders_created': 0,
            'partner_orders_skipped': 0,
            'partner_items_created': 0,
            'partner_items_skipped': 0,
            'orders_created': 0,
            'orders_skipped': 0,
            'order_items_created': 0,
            'order_items_skipped': 0,
        }

        # old product id -> (external_id, article, supplier_article, catalog_type, name)
        old_products = {}
        try:
            for row in old.execute(
                'SELECT id, external_id, article, supplier_article, catalog_type, name FROM catalog_product'
            ):
                old_products[row['id']] = row
        except sqlite3.OperationalError:
            # старая схема без supplier_article
            for row in old.execute(
                'SELECT id, external_id, article, catalog_type, name FROM catalog_product'
            ):
                old_products[row['id']] = row

        partner_id_map = {}  # old partner id -> new Partner

        with transaction.atomic():
            # 1) Partners + users
            for prow in old.execute('SELECT * FROM partners_partner ORDER BY id'):
                urow = old.execute(
                    'SELECT * FROM auth_user WHERE id = ?', (prow['user_id'],)
                ).fetchone()
                if not urow:
                    self.stdout.write(self.style.WARNING(
                        f"Партнёр {prow['id']}: user_id={prow['user_id']} не найден, пропуск"
                    ))
                    continue

                username = (urow['username'] or '').strip()
                email = (urow['email'] or '').strip()
                user = None
                if username:
                    user = User.objects.filter(username=username).first()
                if user is None and email:
                    user = User.objects.filter(email__iexact=email).first()

                if user is None:
                    if not dry:
                        user = User(
                            username=username or f"partner_{prow['id']}",
                            email=email,
                            first_name=urow['first_name'] or '',
                            last_name=urow['last_name'] or '',
                            is_active=bool(urow['is_active']),
                            is_staff=False,
                            is_superuser=False,
                            password=urow['password'],  # сохраняем хеш — вход тем же паролем
                        )
                        if urow['date_joined']:
                            user.date_joined = _dt(urow['date_joined']) or user.date_joined
                        user.save()
                    stats['users_created'] += 1
                else:
                    stats['users_skipped'] += 1
                    # не затираем админов и пароли существующих

                if dry:
                    partner_id_map[prow['id']] = None
                    stats['partners_created'] += 1
                    continue

                partner, created = Partner.objects.get_or_create(
                    user=user,
                    defaults={
                        'company_name': prow['company_name'] or '',
                        'full_name': prow['full_name'] or '',
                        'phone': prow['phone'] or '',
                        'city': prow['city'] or '',
                        'inn': prow['inn'] or '',
                        'kpp': prow['kpp'] or '',
                        'legal_address': prow['legal_address'] or '',
                        'is_active': bool(prow['is_active']),
                        'discount_percent': _dec(prow['discount_percent']),
                        'pricing_mode': prow['pricing_mode'] if 'pricing_mode' in prow.keys() else Partner.PRICING_MODE_DISCOUNT,
                        'markup_percent': _dec(prow['markup_percent'] if 'markup_percent' in prow.keys() else 0),
                    },
                )
                if created:
                    if prow['created_at']:
                        Partner.objects.filter(pk=partner.pk).update(
                            created_at=_dt(prow['created_at']) or partner.created_at,
                            updated_at=_dt(prow['updated_at']) or partner.updated_at,
                            last_login=_dt(prow['last_login']),
                        )
                    stats['partners_created'] += 1
                else:
                    # дозаполняем пустые поля
                    changed = False
                    for field, key in [
                        ('company_name', 'company_name'),
                        ('full_name', 'full_name'),
                        ('phone', 'phone'),
                        ('city', 'city'),
                        ('inn', 'inn'),
                        ('kpp', 'kpp'),
                        ('legal_address', 'legal_address'),
                    ]:
                        if not getattr(partner, field) and prow[key]:
                            setattr(partner, field, prow[key])
                            changed = True
                    if changed:
                        partner.save()
                        stats['partners_updated'] += 1
                    else:
                        stats['partners_updated'] += 0
                partner_id_map[prow['id']] = partner

            # 2) Partner requests
            for rrow in old.execute('SELECT * FROM partners_partnerrequest ORDER BY id'):
                email = (rrow['email'] or '').strip()
                exists = PartnerRequest.objects.filter(
                    email__iexact=email,
                    phone=rrow['phone'] or '',
                    full_name=rrow['full_name'] or '',
                ).exists()
                if exists:
                    stats['requests_skipped'] += 1
                    continue
                if dry:
                    stats['requests_created'] += 1
                    continue
                partner = partner_id_map.get(rrow['partner_id']) if rrow['partner_id'] else None
                fields = {
                    'full_name': rrow['full_name'] or '',
                    'phone': rrow['phone'] or '',
                    'email': email,
                    'city': rrow['city'] or '',
                    'comment': rrow['comment'] or '',
                    'status': rrow['status'] or 'pending',
                    'admin_comment': rrow['admin_comment'] or '',
                    'newsletter_consent': bool(rrow['newsletter_consent']) if 'newsletter_consent' in rrow.keys() else False,
                    'partner': partner,
                }
                # company_name появилось позже
                if any(f.name == 'company_name' for f in PartnerRequest._meta.fields):
                    fields['company_name'] = ''
                    if 'company_name' in rrow.keys() and rrow['company_name']:
                        fields['company_name'] = rrow['company_name']
                req = PartnerRequest.objects.create(**fields)
                PartnerRequest.objects.filter(pk=req.pk).update(
                    created_at=_dt(rrow['created_at']) or req.created_at,
                    updated_at=_dt(rrow['updated_at']) or req.updated_at,
                    processed_at=_dt(rrow['processed_at']),
                )
                stats['requests_created'] += 1

            # 3) Partner orders
            old_po_to_new = {}
            for orow in old.execute('SELECT * FROM partners_partnerorder ORDER BY id'):
                partner = partner_id_map.get(orow['partner_id'])
                if partner is None and not dry:
                    stats['partner_orders_skipped'] += 1
                    continue
                created_at = _dt(orow['created_at'])
                if not dry and partner is not None and created_at:
                    exists = PartnerOrder.objects.filter(
                        partner=partner,
                        created_at=created_at,
                        status=orow['status'] or 'draft',
                    ).exists()
                    if exists:
                        stats['partner_orders_skipped'] += 1
                        continue
                if dry:
                    stats['partner_orders_created'] += 1
                    old_po_to_new[orow['id']] = None
                    continue
                po = PartnerOrder.objects.create(
                    partner=partner,
                    status=orow['status'] or 'draft',
                    comment=orow['comment'] or '' if 'comment' in orow.keys() else '',
                )
                PartnerOrder.objects.filter(pk=po.pk).update(
                    created_at=created_at or po.created_at,
                    updated_at=_dt(orow['updated_at']) or po.updated_at,
                )
                old_po_to_new[orow['id']] = po
                stats['partner_orders_created'] += 1

            if not skip_items:
                for irow in old.execute('SELECT * FROM partners_partnerorderitem ORDER BY id'):
                    po = old_po_to_new.get(irow['order_id'])
                    if dry:
                        stats['partner_items_created'] += 1
                        continue
                    if po is None:
                        stats['partner_items_skipped'] += 1
                        continue
                    product = self._resolve_product(old_products.get(irow['product_id']), preferred='wholesale')
                    if product is None:
                        stats['partner_items_skipped'] += 1
                        continue
                    PartnerOrderItem.objects.create(
                        order=po,
                        product=product,
                        quantity=int(irow['quantity'] or 1),
                        price=_dec(irow['price']),
                    )
                    stats['partner_items_created'] += 1

            # 4) Retail orders
            old_order_to_new = {}
            for orow in old.execute('SELECT * FROM orders_order ORDER BY id'):
                created_at = _dt(orow['created_at'])
                exists = Order.objects.filter(
                    customer_phone=orow['customer_phone'] or '',
                    customer_name=orow['customer_name'] or '',
                    created_at=created_at,
                ).exists() if created_at and not dry else False
                if exists:
                    stats['orders_skipped'] += 1
                    continue
                if dry:
                    stats['orders_created'] += 1
                    old_order_to_new[orow['id']] = None
                    continue
                order = Order.objects.create(
                    customer_name=orow['customer_name'] or '',
                    customer_phone=orow['customer_phone'] or '',
                    customer_email=orow['customer_email'] or '',
                    customer_comment=orow['customer_comment'] or '',
                    status=orow['status'] or 'new',
                    total_price=_dec(orow['total_price']),
                )
                Order.objects.filter(pk=order.pk).update(
                    created_at=created_at or order.created_at,
                    updated_at=_dt(orow['updated_at']) or order.updated_at,
                )
                old_order_to_new[orow['id']] = order
                stats['orders_created'] += 1

            if not skip_items:
                for irow in old.execute('SELECT * FROM orders_orderitem ORDER BY id'):
                    order = old_order_to_new.get(irow['order_id'])
                    if dry:
                        stats['order_items_created'] += 1
                        continue
                    if order is None:
                        stats['order_items_skipped'] += 1
                        continue
                    product = self._resolve_product(old_products.get(irow['product_id']), preferred='retail')
                    if product is None:
                        stats['order_items_skipped'] += 1
                        continue
                    OrderItem.objects.create(
                        order=order,
                        product=product,
                        quantity=int(irow['quantity'] or 1),
                        price=_dec(irow['price']),
                    )
                    stats['order_items_created'] += 1

            if dry:
                transaction.set_rollback(True)

        old.close()
        self.stdout.write(self.style.SUCCESS('Готово:'))
        for k, v in stats.items():
            self.stdout.write(f'  {k}: {v}')

    def _resolve_product(self, old_row, preferred='retail'):
        if not old_row:
            return None
        external_id = (old_row['external_id'] or '').strip() if 'external_id' in old_row.keys() else ''
        article = (old_row['article'] or '').strip() if 'article' in old_row.keys() else ''
        supplier = ''
        if 'supplier_article' in old_row.keys() and old_row['supplier_article']:
            supplier = str(old_row['supplier_article']).strip()
        catalog_type = old_row['catalog_type'] if 'catalog_type' in old_row.keys() and old_row['catalog_type'] else preferred

        qs = Product.objects.all()
        if external_id:
            p = qs.filter(external_id=external_id, catalog_type=catalog_type).first()
            if p:
                return p
            p = qs.filter(external_id=external_id).first()
            if p:
                return p
        if supplier:
            p = qs.filter(supplier_article=supplier, catalog_type=catalog_type).first()
            if p:
                return p
        if article:
            p = qs.filter(article=article, catalog_type=catalog_type).first()
            if p:
                return p
            p = qs.filter(supplier_article=article, catalog_type=catalog_type).first()
            if p:
                return p
        return None
