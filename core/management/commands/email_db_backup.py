"""
Еженедельный бэкап SQLite: локальная копия + письмо на почту компании.

Использование:
  python manage.py email_db_backup
  python manage.py email_db_backup --keep 4 --dry-run
"""
from __future__ import annotations

import gzip
import sqlite3
from datetime import datetime
from pathlib import Path

from django.conf import settings
from django.core.mail import EmailMessage
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = 'Создаёт gzip-бэкап db.sqlite3, сохраняет в backups/ и отправляет на почту компании'

    def add_arguments(self, parser):
        parser.add_argument(
            '--keep',
            type=int,
            default=4,
            help='Сколько локальных gzip-бэкапов хранить (по умолчанию 4)',
        )
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Только создать локальный файл, письмо не отправлять',
        )
        parser.add_argument(
            '--to',
            type=str,
            default='',
            help='Email получателя (по умолчанию MANAGER_EMAIL / onesimus25@mail.ru)',
        )

    def handle(self, *args, **options):
        db_path = Path(settings.DATABASES['default']['NAME'])
        if not db_path.is_file():
            raise CommandError(f'Файл БД не найден: {db_path}')

        base_dir = Path(settings.BASE_DIR)
        backups_dir = base_dir / 'backups'
        backups_dir.mkdir(parents=True, exist_ok=True)

        stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        date_label = datetime.now().strftime('%Y-%m-%d')
        raw_name = f'db_backup_{stamp}.sqlite3'
        gz_name = f'{raw_name}.gz'
        raw_path = backups_dir / raw_name
        gz_path = backups_dir / gz_name

        self.stdout.write(f'Создаю безопасный дамп {db_path.name} → {raw_path.name}')
        self._sqlite_backup(db_path, raw_path)

        self.stdout.write(f'Сжимаю → {gz_path.name}')
        with open(raw_path, 'rb') as src, gzip.open(gz_path, 'wb') as dst:
            while True:
                chunk = src.read(1024 * 1024)
                if not chunk:
                    break
                dst.write(chunk)
        raw_path.unlink(missing_ok=True)

        keep = max(1, int(options['keep']))
        self._rotate_backups(backups_dir, keep)

        size_mb = gz_path.stat().st_size / (1024 * 1024)
        self.stdout.write(self.style.SUCCESS(
            f'Локальный бэкап готов: {gz_path} ({size_mb:.2f} MB)'
        ))

        if options['dry_run']:
            self.stdout.write(self.style.WARNING('dry-run: письмо не отправлено'))
            return

        recipient = (
            (options['to'] or '').strip()
            or getattr(settings, 'MANAGER_EMAIL', '')
            or getattr(settings, 'SITE_EMAIL', '')
            or 'onesimus25@mail.ru'
        )
        from_email = getattr(settings, 'DEFAULT_FROM_EMAIL', None) or recipient

        subject = f'Onesimus DB backup {date_label}'
        body = (
            f'Автоматический бэкап базы данных сайта Onesimus.\n\n'
            f'Дата: {date_label}\n'
            f'Файл: {gz_name}\n'
            f'Размер: {size_mb:.2f} MB\n'
            f'Локальная копия на сервере: {gz_path}\n'
            f'Хранится последних локальных копий: {keep}\n'
        )

        # Mail.ru обычно ограничивает вложения ~25 MB; при превышении шлём без файла.
        max_attach_mb = 24
        email = EmailMessage(
            subject=subject,
            body=body,
            from_email=from_email,
            to=[recipient],
        )
        if size_mb <= max_attach_mb:
            email.attach(gz_name, gz_path.read_bytes(), 'application/gzip')
        else:
            email.body += (
                f'\nВложение не приложено: файл больше {max_attach_mb} MB. '
                f'Скачайте копию с сервера: {gz_path}\n'
            )
            self.stdout.write(self.style.WARNING(
                f'Файл {size_mb:.2f} MB > {max_attach_mb} MB — письмо без вложения'
            ))

        email.send(fail_silently=False)
        self.stdout.write(self.style.SUCCESS(f'Бэкап отправлен на {recipient}'))

    @staticmethod
    def _sqlite_backup(src: Path, dest: Path) -> None:
        src_conn = sqlite3.connect(str(src))
        try:
            dest_conn = sqlite3.connect(str(dest))
            try:
                src_conn.backup(dest_conn)
            finally:
                dest_conn.close()
        finally:
            src_conn.close()

    @staticmethod
    def _rotate_backups(backups_dir: Path, keep: int) -> None:
        files = sorted(
            backups_dir.glob('db_backup_*.sqlite3.gz'),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for old in files[keep:]:
            old.unlink(missing_ok=True)
