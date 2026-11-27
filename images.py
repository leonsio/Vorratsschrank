"""Fetch product information without making scanning depend on the network."""
import io
import json
import logging
import re
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup
from PIL import Image, ImageOps


def text_value(value, limit=220):
    return ' '.join(value.split())[:limit] if isinstance(value, str) else ''


def product_image(root, ean):
    manual = root / (ean + '.manual.jpg')
    return manual if manual.is_file() else root / (ean + '.jpg')


def save_jpeg(data, target, formats=None):
    with Image.open(io.BytesIO(data), formats=formats) as source:
        if source.width * source.height > 12_000_000:
            raise ValueError('Das Bild darf höchstens 12 Megapixel haben.')
        image = ImageOps.exif_transpose(source).convert('RGB')
        image.thumbnail((360, 360))
        with NamedTemporaryFile(dir=target.parent, delete=False) as temporary:
            path = Path(temporary.name)
            try:
                image.save(temporary, 'JPEG')
                temporary.flush()
                path.replace(target)
            finally:
                path.unlink(missing_ok=True)


class Images:
    def __init__(self, directory, contact='', shops=True):
        self.root = Path(directory)
        self.root.mkdir(parents=True, exist_ok=True)
        self.shops = shops
        self.session = requests.Session()
        self.session.headers['User-Agent'] = (
            f'BarcodeVorrat/2.0 ({contact or "private Raspberry Pi inventory"})')

    def download(self, url, limit):
        with self.session.get(url, timeout=(3, 5), stream=True) as response:
            response.raise_for_status()
            data = bytearray()
            for chunk in response.iter_content(16384):
                data.extend(chunk)
                if len(data) > limit:
                    raise ValueError('Antwort zu groß')
            return bytes(data)

    def cached(self, ean):
        return product_image(self.root, ean).is_file()

    def cache_image(self, ean, urls, replace_image=False):
        target = self.root / (ean + '.jpg')
        if product_image(self.root, ean) != target or (target.is_file() and not replace_image):
            return True
        for url in urls:
            if not isinstance(url, str) or urlsplit(url).scheme != 'https':
                continue
            try:
                save_jpeg(self.download(url, 4_000_000), target)
                return True
            except (requests.RequestException, ValueError, OSError, Image.DecompressionBombError) as error:
                logging.info('Produktbild nicht abrufbar: %s', error)

        return False

    def lookup(self, ean, replace_image=False):
        shop, image_saved = {}, False
        if self.shops and (replace_image or not self.cached(ean)):
            shop, image_saved = self.shop_lookup(ean, replace_image)
        return {**shop, **self.food_lookup(ean, replace_image and not image_saved)}

    def food_lookup(self, ean, replace_image=False):
        fields = ('product_name_de,product_name,brands,quantity,ingredients_text_de,'
                  'ingredients_text,nutriscore_grade,categories,shelf_life_days')
        url = f'https://world.openfoodfacts.org/api/v2/product/{ean}.json?fields={fields},image_front_url,image_url'
        try:
            response = self.session.get(url, timeout=(3, 5))
            if response.status_code != 404:
                response.raise_for_status()
            product = response.json().get('product') or {}
            name = text_value(product.get('product_name_de') or product.get('product_name'))
            if product and (name or product.get('image_front_url') or product.get('image_url')):
                self.cache_image(ean, [product.get('image_front_url'), product.get('image_url')], replace_image)
                result = {
                    'name': name, 'brand': text_value(product.get('brands')),
                    'package_size': text_value(product.get('quantity')),
                    'ingredients': text_value(product.get('ingredients_text_de') or product.get('ingredients_text'), 1200),
                    'nutriscore': text_value(product.get('nutriscore_grade')).upper(),
                    'product_categories': text_value(product.get('categories')),
                    'source': 'Open Food Facts', 'source_url': f'https://world.openfoodfacts.org/product/{ean}',
                }
                self.set_shelf_life(result, product.get('shelf_life_days'))
                return {k: v for k, v in result.items() if v}
        except (requests.RequestException, ValueError) as error:
            logging.info('Open Food Facts nicht verfügbar: %s', error)
        return {}

    @staticmethod
    def set_shelf_life(result, value):
        if re.fullmatch(r'[0-9]{1,5}', str(value)) and 1 <= int(value) <= 36500:
            result['shelf_life_days'] = int(value)

    def shop_lookup(self, ean, replace_image=False):
        shops = (
            ('idealo', 'https://www.idealo.de', '/preisvergleich/MainSearchProductCategory.html?q=', '/OffersOfProduct/'),
            ('Amazon', 'https://www.amazon.de', '/s?k=', '/dp/'),
        )
        fallback = {}
        for source, host, search, marker in shops:
            try:
                soup = self.page(host + search + ean)
                candidates = [host + search + ean]
                candidates.extend(dict.fromkeys(
                    urljoin(host, a['href']) for a in soup.select('a[href]')
                    if marker in a['href'] and urljoin(host, a['href']).startswith(host + '/')))
                for link in candidates[:3]:
                    detail = soup if link == candidates[0] else self.page(link)
                    for script in detail.select('script[type="application/ld+json"]'):
                        try:
                            objects = json.loads(script.string or script.get_text())
                        except ValueError:
                            continue
                        for product in self.products(objects):
                            codes = [str(product.get(key, '')) for key in
                                     ('gtin', 'gtin8', 'gtin12', 'gtin13', 'gtin14')]
                            name = text_value(product.get('name'))
                            if not name or not any(c.isdigit() and c.lstrip('0') == ean.lstrip('0') for c in codes):
                                continue
                            images = product.get('image') or []
                            if isinstance(images, (str, dict)):
                                images = [images]
                            image_saved = self.cache_image(
                                ean, [i.get('url') if isinstance(i, dict) else i for i in images[:3]], replace_image)
                            brand = product.get('brand')
                            result = dict(name=name, source=source, source_url=link,
                                        brand=text_value(brand.get('name') if isinstance(brand, dict) else brand))
                            if image_saved:
                                return {key: value for key, value in result.items() if value}, True
                            if not fallback:
                                fallback = result
            except (requests.RequestException, ValueError) as error:
                logging.info('%s-Suche nicht verfügbar: %s', source, error)
        return {key: value for key, value in fallback.items() if value}, False

    def page(self, url):
        return BeautifulSoup(self.download(url, 3_000_000), 'html.parser')

    def products(self, obj):
        if isinstance(obj, list):
            for item in obj:
                yield from self.products(item)
        elif isinstance(obj, dict):
            kind = obj.get('@type', [])
            if kind == 'Product' or isinstance(kind, list) and 'Product' in kind:
                yield obj
            for value in obj.values():
                if isinstance(value, (dict, list)):
                    yield from self.products(value)
