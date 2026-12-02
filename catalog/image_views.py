"""Отдача фото товара в размере экрана. Исходный файл не изменяется."""
import os
from io import BytesIO

from django.conf import settings
from django.http import FileResponse, Http404
from django.views.decorators.http import require_GET

from .models import ProductImage

SIZES = {
    'thumb': 160,
    'card': 640,
    'page': 1200,
}


def _cache_path(image_id, size):
    folder = os.path.join(settings.MEDIA_ROOT, 'products', 'cache')
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, f'{image_id}-{size}.jpg')


def _build_cache(image, size, destination):
    from PIL import Image

    max_px = SIZES[size]
    with image.image.open('rb') as source:
        img = Image.open(source)
        if img.format == 'JPEG':
            img.draft('RGB', (max_px, max_px))
        img.load()
    if img.mode in ('RGBA', 'LA', 'P'):
        rgba = img.convert('RGBA')
        background = Image.new('RGB', rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.split()[-1])
        img = background
    else:
        img = img.convert('RGB')
    img.thumbnail((max_px, max_px), Image.Resampling.LANCZOS)
    buffer = BytesIO()
    img.save(buffer, format='JPEG', quality=76, progressive=True)
    temp_path = destination + '.tmp'
    with open(temp_path, 'wb') as handle:
        handle.write(buffer.getvalue())
    os.replace(temp_path, destination)


def _cached_file(image, size):
    original = image.image.path
    if not os.path.isfile(original):
        return None
    destination = _cache_path(image.pk, size)
    if os.path.isfile(destination) and os.path.getmtime(destination) >= os.path.getmtime(original):
        return destination
    try:
        original_size = os.path.getsize(original)
    except OSError:
        original_size = 0
    extension = os.path.splitext(original)[1].lower()
    if original_size and original_size < 160_000 and extension in ('.jpg', '.jpeg') and size != 'thumb':
        return original
    try:
        _build_cache(image, size, destination)
    except Exception:
        return original
    return destination


@require_GET
def product_image(request, image_id, size):
    if size not in SIZES:
        raise Http404
    image = ProductImage.objects.filter(pk=image_id).only('id', 'image').first()
    if image is None or not image.image:
        raise Http404
    path = _cached_file(image, size)
    if not path or not os.path.isfile(path):
        raise Http404
    response = FileResponse(open(path, 'rb'), content_type='image/jpeg')
    response['Cache-Control'] = 'public, max-age=31536000'
    return response
