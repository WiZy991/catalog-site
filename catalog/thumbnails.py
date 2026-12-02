"""Превью для карточек каталога. Исходные файлы в media не изменяются и не удаляются."""
import hashlib
import os
from io import BytesIO

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage

CARD_MAX_PX = 480
CARD_MIN_BYTES = 180_000


def card_image_url(image_field):
    """URL уменьшенной копии. Если сделать превью нельзя — URL исходного файла."""
    if not image_field:
        return ''
    try:
        original_name = image_field.name
    except Exception:
        return ''
    if not original_name:
        try:
            return image_field.url
        except Exception:
            return ''
    try:
        if not default_storage.exists(original_name):
            return image_field.url
        size = default_storage.size(original_name)
        if size and size < CARD_MIN_BYTES:
            return image_field.url

        stem = os.path.splitext(os.path.basename(original_name))[0] or 'image'
        digest = hashlib.md5(original_name.encode('utf-8')).hexdigest()[:8]
        thumb_name = f'products/cards/{stem}-{digest}.jpg'
        if default_storage.exists(thumb_name):
            try:
                if default_storage.get_modified_time(thumb_name) >= default_storage.get_modified_time(original_name):
                    return default_storage.url(thumb_name)
            except Exception:
                return default_storage.url(thumb_name)
            default_storage.delete(thumb_name)

        from PIL import Image

        with default_storage.open(original_name, 'rb') as source:
            img = Image.open(source)
            img.load()
        if img.mode in ('RGBA', 'LA', 'P'):
            rgba = img.convert('RGBA')
            background = Image.new('RGB', rgba.size, (255, 255, 255))
            background.paste(rgba, mask=rgba.split()[-1])
            img = background
        else:
            img = img.convert('RGB')
        img.thumbnail((CARD_MAX_PX, CARD_MAX_PX), Image.Resampling.LANCZOS)
        buffer = BytesIO()
        img.save(buffer, format='JPEG', quality=72, optimize=True)
        saved_name = default_storage.save(thumb_name, ContentFile(buffer.getvalue()))
        return default_storage.url(saved_name)
    except Exception:
        try:
            return image_field.url
        except Exception:
            return ''
