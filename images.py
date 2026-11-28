"""Fetch product information without making scanning depend on the network."""
import io
import json
import logging
import re
import sqlite3
from contextlib import closing
from email.utils import parsedate_to_datetime
import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlencode, urljoin, urlsplit

import requests
from bs4 import BeautifulSoup, FeatureNotFound
from PIL import Image, ImageOps


def text_value(value, limit=220):
    return ' '.join(value.split())[:limit] if isinstance(value, str) else ''


def valid_product_name(value):
    name = text_value(value)
    if not name or name.isdigit():
        return ''
    if re.match(r'^(?:hinzufügen zum einkaufswagen|zum einkaufswagen hinzufügen|in den warenkorb|in den einkaufswagen|add to (?:cart|basket)|buy now|jetzt kaufen|amazon\.de|captcha|robot check|access denied|produkt nicht gefunden|seite nicht gefunden)\b',
                name, re.I):
        return ''
    return name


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


class LookupCancelled(RuntimeError):
    pass


class ProviderPaused(requests.RequestException):
    pass


# Search results are untrusted: only fetch approved public merchant hosts.
WEB_SEARCH_HOSTS = (
    'chao-asia.de', 'cocowoods.cz', 'edeka-foodservice.de',
    'asiatischer-lebensmittelladen.de', 'asian-house-himalaya.de',
    'kizuna-trade.de', 'kocket.de', 'dae-yang.online', 'tavato.de',
    'idealo.de', 'amazon.de', 'kaufland.de',
)
WEB_IMAGE_HOSTS = ('cdn.shopify.com', 'cdn.myshoptet.com', 'm.media-amazon.com',
                   'cdn.idealo.com', 'cdn.idealo.de', 'media.kaufland.de')


class Images:
    def __init__(self, directory, contact='', shops=True, *, throttle=False, stop=None,
                 web_search=None):
        self.root = Path(directory)
        self.root.mkdir(parents=True, exist_ok=True)
        self.shops = shops
        self.stop = stop
        self.throttle = throttle
        self.retry_at = None
        search = web_search if isinstance(web_search, dict) else {}
        self.web_key = str(search.get('api_key') or '').strip() if search.get('enabled') is True else ''
        self.web_enabled = search.get('enabled') is True
        self.web_limit = search.get('monthly_limit', 900)
        if type(self.web_limit) is not int or self.web_limit < 0:
            self.web_limit = 900
        extra = search.get('allowed_hosts', [])
        self.web_hosts = set(WEB_SEARCH_HOSTS)
        if isinstance(extra, list):
            self.web_hosts.update(host.lower().removeprefix('www.') for host in extra
                                  if isinstance(host, str) and re.fullmatch(r'[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+', host)
                                  and not host.rsplit('.', 1)[-1].isdigit())
        self.rate_db = self.root.parent / 'lookup-rate.sqlite3'
        if throttle or self.web_enabled:
            with closing(sqlite3.connect(self.rate_db)) as db, db:
                db.execute('CREATE TABLE IF NOT EXISTS providers (host TEXT PRIMARY KEY, next_request REAL NOT NULL, paused_until REAL NOT NULL)')
                db.execute('CREATE TABLE IF NOT EXISTS web_usage (month TEXT PRIMARY KEY, calls INTEGER NOT NULL)')
        if self.web_enabled and not self.web_key:
            logging.warning('Brave-Websuche aktiviert, aber API-Schlüssel fehlt')
        self.session = requests.Session()
        self.session.headers['User-Agent'] = (
            f'BarcodeVorrat/2.0 ({contact or "private Raspberry Pi inventory"})')

    def check_stop(self):
        if self.stop is not None and self.stop.is_set():
            raise LookupCancelled()

    @staticmethod
    def provider(url):
        host = (urlsplit(url).hostname or '').lower()
        if host.endswith('.media-amazon.com') or host.endswith('.ssl-images-amazon.com'):
            return 'amazon.de'
        if host.endswith('.openfoodfacts.org'):
            return 'openfoodfacts.org'
        if host.endswith('.idealo.com') or host.endswith('.idealo.de'):
            return 'idealo.de'
        return host.removeprefix('www.')

    def before_request(self, host):
        self.check_stop()
        if not self.throttle:
            return
        while True:
            with closing(sqlite3.connect(self.rate_db)) as db, db:
                db.execute('BEGIN IMMEDIATE')
                now = time.time()
                row = db.execute('SELECT next_request, paused_until FROM providers WHERE host=?',
                                 (host,)).fetchone() or (0, 0)
                if row[1] > now:
                    self.note_pause(row[1])
                    raise ProviderPaused(f'{host} pausiert, noch {int(row[1] - now)}s')
                delay = row[0] - now
                if delay <= 0:
                    db.execute('INSERT OR REPLACE INTO providers VALUES (?, ?, ?)',
                               (host, now + 5, row[1]))
                    return
            if self.stop is not None:
                if self.stop.wait(delay):
                    raise LookupCancelled()
            else:
                time.sleep(delay)

    def note_pause(self, until):
        self.retry_at = min(self.retry_at, until) if self.retry_at is not None else until

    def request(self, url, **kwargs):
        host = self.provider(url)
        self.before_request(host)
        response = self.session.get(url, **kwargs)
        if self.throttle and response.status_code in (403, 429, 503):
            now = time.time()
            until = now + 900
            retry = response.headers.get('Retry-After', '')
            try:
                until = max(until, now + int(retry))
            except ValueError:
                try:
                    until = max(until, parsedate_to_datetime(retry).timestamp())
                except (ValueError, TypeError, OverflowError):
                    pass
            with closing(sqlite3.connect(self.rate_db)) as db, db:
                db.execute('UPDATE providers SET paused_until=MAX(paused_until, ?) WHERE host=?',
                           (until, host))
            self.note_pause(until)
            logging.warning('Anbieter %s: HTTP %s, Pause bis %s', host, response.status_code,
                            time.strftime('%H:%M:%S', time.localtime(until)))
        return response

    def download(self, url, limit, *, approved_hosts=None):
        host = urlsplit(url).hostname or ''
        # Use browser-compatible content negotiation for shop HTML only.
        # Keep the application/contact User-Agent for Open Food Facts.
        headers = {}
        if host in ('www.idealo.de', 'www.amazon.de', 'www.kaufland.de', 'www.tavato.de'):
            headers = {
                'User-Agent': ('Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 '
                               '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'),
                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
                'Accept-Language': 'de-DE,de;q=0.9,en;q=0.8',
            }
        options = dict(headers=headers, timeout=(3, 4), stream=True)
        if approved_hosts is not None:
            if not self.approved_url(url, approved_hosts):
                raise ValueError('Nicht freigegebene Zieladresse')
            options['allow_redirects'] = False
        with self.request(url, **options) as response:
            if approved_hosts is not None and 300 <= response.status_code < 400:
                raise ValueError('Weiterleitung bei Websuch-Treffer nicht erlaubt')
            deadline = time.monotonic() + 8
            logging.debug('HTTP %s: %s', response.status_code, url)
            response.raise_for_status()
            data = bytearray()
            for chunk in response.iter_content(16384):
                self.check_stop()
                if time.monotonic() > deadline:
                    raise requests.Timeout('Download-Zeitlimit erreicht')
                data.extend(chunk)
                if len(data) > limit:
                    raise ValueError('Antwort zu groß')
            return bytes(data)

    def cached(self, ean):
        return product_image(self.root, ean).is_file()

    def cache_image(self, ean, urls, replace_image=False, *, approved_hosts=None):
        """Return the downloaded URL, not a cache hit."""
        target = self.root / (ean + '.jpg')
        if product_image(self.root, ean) != target or (target.is_file() and not replace_image):
            return ''
        for url in dict.fromkeys(u for u in urls if isinstance(u, str)):
            if urlsplit(url).scheme != 'https':
                continue
            try:
                data = (self.download(url, 4_000_000) if approved_hosts is None else
                        self.download(url, 4_000_000, approved_hosts=approved_hosts))
                save_jpeg(data, target)
                logging.info('EAN %s: Bild gespeichert: %s', ean, url)
                return url
            except (requests.RequestException, ValueError, OSError, Image.DecompressionBombError) as error:
                logging.info('EAN %s: Bild %s nicht abrufbar: %s', ean, url, error)
        return ''

    @staticmethod
    def image_metadata(source, page, url):
        return dict(image_source=source, image_source_url=page, image_url=url)

    def lookup(self, ean, replace_image=False, preserve_shop_image=False):
        self.retry_at = None
        logging.info('EAN %s: Produktsuche (Bild erneuern: %s)', ean, replace_image)
        shop, saved = self.shop_lookup(ean, replace_image) if self.shops else ({}, False)
        self.check_stop()
        need_image = not self.cached(ean) or (replace_image and not
                     (self.root / (ean + '.manual.jpg')).is_file())
        if self.shops and self.web_key and not (shop.get('name') and (saved or not need_image)):
            found, web_saved = self.web_lookup(ean, replace_image)
            shop = {**found, **shop}
            saved = saved or web_saved
        self.check_stop()
        food = self.food_lookup(ean, replace_image, allow_image=not saved and not (
            preserve_shop_image and self.cached(ean)))
        result = {**food, **shop}
        if (self.root / (ean + '.manual.jpg')).is_file():
            result.update(self.image_metadata('Manuell', '', ''))
        if self.retry_at is not None and not (shop.get('name') and (saved or (
                not replace_image and self.cached(ean)) or preserve_shop_image and self.cached(ean)
                or (self.root / (ean + '.manual.jpg')).is_file())):
            result['_lookup_retry_at'] = max(time.time() + 30, self.retry_at + 5)
        logging.info('EAN %s: Name=%s, Namensquelle=%s, neue Bildquelle=%s',
                     ean, result.get('name'), result.get('name_source'), result.get('image_source'))
        return result

    @staticmethod
    def code_matches(code, ean):
        code = str(code).strip()
        return (len(code) in (8, 12, 13, 14) and code.isascii() and code.isdigit()
                and code.lstrip('0') == ean.lstrip('0'))

    @staticmethod
    def name_value(value):
        return valid_product_name(value)

    def food_lookup(self, ean, replace_image=False, allow_image=True):
        fields = ('code,product_name_de,product_name,product_name_en,product_name_ko,'
                  'generic_name_de,generic_name,generic_name_en,brands,quantity,ingredients_text_de,'
                  'ingredients_text,nutriscore_grade,categories,shelf_life_days,image_front_url,image_url')
        url = f'https://world.openfoodfacts.org/api/v2/product/{ean}.json?fields={fields}'
        page = f'https://world.openfoodfacts.org/product/{ean}'
        try:
            response = self.request(url, timeout=(3, 5))
            if response.status_code == 404:
                return {}
            response.raise_for_status()
            product = response.json().get('product') or {}
            if not isinstance(product, dict) or not product:
                return {}
            if product.get('code') and not self.code_matches(product['code'], ean):
                logging.warning('EAN %s: abweichender Open-Food-Facts-Code', ean)
                return {}
            name = next((name for key in ('product_name_de', 'generic_name_de', 'product_name_en',
                                          'generic_name_en', 'product_name', 'generic_name', 'product_name_ko')
                         if (name := self.name_value(product.get(key)))), '')
            result = {
                'name': name, 'brand': text_value(product.get('brands')),
                'package_size': text_value(product.get('quantity')),
                'ingredients': text_value(product.get('ingredients_text_de') or product.get('ingredients_text'), 1200),
                'nutriscore': text_value(product.get('nutriscore_grade')).upper(),
                'product_categories': text_value(product.get('categories')),
            }
            if result['nutriscore'] not in ('A', 'B', 'C', 'D', 'E'):
                result.pop('nutriscore')
            self.set_shelf_life(result, product.get('shelf_life_days'))
            result = {k: v for k, v in result.items() if v}
            if result:
                result.update(source='Open Food Facts', source_url=page,
                              food_source='Open Food Facts', food_source_url=page)
            if name:
                result.update(name_source='Open Food Facts', name_source_url=page)
            if allow_image:
                image_url = self.cache_image(ean, [product.get('image_front_url'), product.get('image_url')],
                                             replace_image)
                if image_url:
                    result.update(self.image_metadata('Open Food Facts', page, image_url))
            return result
        except (requests.RequestException, ValueError, TypeError) as error:
            logging.info('EAN %s: Open Food Facts nicht verfügbar: %s', ean, error)
        return {}

    @staticmethod
    def set_shelf_life(result, value):
        if re.fullmatch(r'[0-9]{1,5}', str(value)) and 1 <= int(value) <= 36500:
            result['shelf_life_days'] = int(value)

    @staticmethod
    def shop_link(host, source, href):
        url = urlsplit(urljoin(host, href))
        if url.scheme != 'https' or url.netloc != urlsplit(host).netloc:
            return ''
        if source == 'Amazon':
            match = re.search(r'/(?:dp|gp/product)/([A-Z0-9]{10})(?:/|$)', url.path, re.I)
            return host + '/dp/' + match[1] if match else ''
        if source == 'Kaufland':
            match = re.match(r'/product/([0-9]+)(?:/|$)', url.path)
            return host + '/product/' + match[1] + '/' if match else ''
        return host + url.path if '/OffersOfProduct/' in url.path else ''

    @staticmethod
    def node_value(node):
        return node.get('content') or node.get('value') or node.get_text(' ', strip=True)

    def labelled_codes(self, root):
        codes = []
        for node in root.select('[itemprop^="gtin"], [itemprop="ean"], [itemprop="upc"], '
                                '[data-gtin], [data-ean], [data-upc]'):
            for attr in ('data-gtin', 'data-ean', 'data-upc'):
                if node.has_attr(attr):
                    codes.append(str(node[attr]))
            if node.has_attr('itemprop'):
                codes.append(self.node_value(node))
        for attr in ('data-gtin', 'data-ean', 'data-upc'):
            if root.has_attr(attr):
                codes.append(str(root[attr]))
        label = r'(?:ean(?:[- ]?(?:8|13|nummer|code))?|gtin(?:[- ]?(?:8|12|13|14))?|upc(?:[- ]?(?:a|code))?|barcode)'
        # Only visit text containing a code label, not every nested container.
        for value in root.find_all(string=re.compile(r'\b' + label + r'\b', re.I)):
            node = value.parent
            if node.name in ('script', 'style', 'title'):
                continue
            for candidate in (node, node.parent):
                if not candidate or candidate.name in ('body', 'html', '[document]'):
                    continue
                value = re.sub(r'[\u200e\u200f\u202a-\u202e\u2066-\u2069]', '',
                               candidate.get_text(' ', strip=True))
                if len(value) > 150:
                    continue
                match = re.fullmatch(label + r'\s*:?\s*([0-9]{8,14}(?:[\s,;/]+[0-9]{8,14})*)', value, re.I)
                if match:
                    codes.extend(re.findall(r'[0-9]{8,14}', match[1]))
                elif re.fullmatch(label + r'\s*:?', value, re.I):
                    sibling = candidate.find_next_sibling()
                    if sibling:
                        codes.append(self.node_value(sibling))
        return [code.strip() for code in codes
                if isinstance(code, str) and re.fullmatch(r'[0-9]{8}|[0-9]{12,14}', code.strip())]

    def html_product(self, root, ean, detail=False):
        codes = self.labelled_codes(root)
        if not codes or not all(self.code_matches(code, ean) for code in codes):
            if detail:
                logging.info('EAN %s: HTML abgelehnt: %s', ean,
                             'abweichende/mehrdeutige Codes ' + ', '.join(dict.fromkeys(codes))
                             if codes else 'kein expliziter GTIN/EAN/UPC-Wert')
            return None
        # CSS selector lists return document order, not preference order.
        # Amazon often places shopping controls before the actual product title.
        selectors = ('#productTitle', 'h1#title', 'h1', 'meta[property="og:title"]') if detail else (
            'h2', 'h3', '[itemprop="name"]')
        name = ''
        for selector in selectors:
            for node in root.select(selector):
                name = self.name_value(self.node_value(node))
                if name:
                    break
            if name:
                break
        if not name:
            logging.info('EAN %s: HTML abgelehnt: kein gültiger Produkttitel', ean)
            return None
        images = []
        selectors = ('#landingImage, #imgBlkFront, [itemprop="image"], meta[property="og:image"]'
                     if detail else 'img.s-image, [itemprop="image"], img[alt], img')
        nodes = root.select(selectors)
        if not detail:
            preferred = root.select('img.s-image, [itemprop="image"]')
            exact = [node for node in nodes if text_value(node.get('alt')).casefold() == name.casefold()]
            nodes = preferred or exact or (nodes if len(nodes) == 1 else [])
        for node in nodes:
            url = (node.get('data-old-hires') or node.get('content') or node.get('data-src')
                   or node.get('src') or node.get('href'))
            if url:
                images.append(url)
        if detail and not images:
            # Some shops expose only a product photo with an exact title as alt text.
            for node in root.select('img[alt]'):
                if text_value(node.get('alt')).casefold() == name.casefold():
                    url = node.get('data-src') or node.get('src')
                    if url:
                        images.append(url)
        brand = root.select_one('[itemprop="brand"]')
        return dict(name=name, image=images,
                    brand=text_value(self.node_value(brand)) if brand else '')

    def search_cards(self, root):
        # Scope evidence to one product card; never read GTIN from the whole result page.
        return root.select('[data-gtin], [data-ean], [data-upc], [itemtype$="/Product"], '
                           '[data-component-type="s-search-result"], .s-result-item[data-asin], '
                           '[class*="productCard"], [class*="ProductCard"], '
                           '[class*="product-card"], [class*="productListItem"], article')

    def ranked_links(self, root, ean, host, source):
        ranks = {}
        # Product headings and product-specific GTIN evidence rank ahead of navigation links.
        for anchor in root.select('a[href]'):
            link = self.shop_link(host, source, anchor['href'])
            if not link:
                continue
            score = 0
            if anchor.find(['h2', 'h3']) or anchor.find_parent(['h2', 'h3']):
                score += 20
            if anchor.find('img') or text_value(anchor.get('title')):
                score += 5
            ranks[link] = max(ranks.get(link, -1), score)
        for card in self.search_cards(root):
            links = {link for anchor in card.select('a[href]')
                     if (link := self.shop_link(host, source, anchor['href']))}
            if len(links) != 1:
                continue
            link = next(iter(links))
            codes = self.labelled_codes(card)
            exact = bool(codes) and all(self.code_matches(code, ean) for code in codes)
            score = 100 if exact else 10
            if codes and not exact:
                score = -10
            ranks[link] = max(ranks.get(link, -1), score) if score >= 0 else score
        return sorted(ranks, key=ranks.get, reverse=True)

    def verified_products(self, root, ean, detail=False, host='', source=''):
        for script in root.select('script[type="application/ld+json"]'):
            try:
                objects = json.loads(script.string or script.get_text())
            except ValueError:
                continue
            for product in self.products(objects):
                codes = [product.get(key) for key in
                         ('gtin', 'gtin8', 'gtin12', 'gtin13', 'gtin14', 'ean', 'upc')]
                codes = [c for c in codes if c]
                if codes and all(self.code_matches(code, ean) for code in codes):
                    yield product
                elif detail:
                    logging.info('EAN %s: JSON-LD abgelehnt (%s): %s', ean,
                                 self.name_value(product.get('name')) or 'ohne Titel',
                                 'abweichender Code' if codes else 'kein GTIN/EAN/UPC-Wert')
        if detail:
            product = self.html_product(root, ean, detail=True)
            if product:
                yield product
        else:
            for card in self.search_cards(root):
                links = {link for anchor in card.select('a[href]')
                         if host and (link := self.shop_link(host, source, anchor['href']))}
                if len(links) > 1:
                    continue
                product = self.html_product(card, ean)
                if product:
                    if links:
                        product['_link'] = next(iter(links))
                    yield product

    def shop_lookup(self, ean, replace_image=False):
        shops = (
            ('idealo', 'https://www.idealo.de', '/preisvergleich/MainSearchProductCategory.html?q='),
            ('Amazon', 'https://www.amazon.de', '/s?k='),
            ('Kaufland', 'https://www.kaufland.de', '/s/?search_value='),
            ('Tavato', 'https://www.tavato.de', '/p/'),
        )
        fallback = {}
        need_image = not self.cached(ean) or (
            replace_image and not (self.root / (ean + '.manual.jpg')).is_file())
        for source, host, search in shops:
            started = time.monotonic()
            checked = set()
            for code in self.search_codes(ean):
                if time.monotonic() - started > 60:
                    logging.info('EAN %s: %s Zeitlimit, nächste Quelle', ean, source)
                    break
                search_url = host + search + code
                logging.info('EAN %s: %s Suche (Suchcode %s) %s', ean, source, code, search_url)
                try:
                    soup = self.page(search_url)
                    direct = source == 'Tavato'
                    links = [] if direct else self.ranked_links(soup, ean, host, source)
                    logging.info('EAN %s: %s %d Produktlinks gefunden', ean, source, len(links))
                    links = [link for link in links if link not in checked][:max(0, 5 - len(checked))]
                    for link, document in [(search_url, soup)] + [(link, None) for link in links]:
                        if time.monotonic() - started > 60:
                            logging.info('EAN %s: %s Zeitlimit, nächste Quelle', ean, source)
                            break
                        try:
                            detail = direct or document is None
                            if document is None:
                                checked.add(link)
                                logging.info('EAN %s: %s prüft Detailseite %d/5: %s',
                                             ean, source, len(checked), link)
                                document = self.page(link)
                            matches = list(self.verified_products(document, ean, detail, host, source))
                            if not matches:
                                logging.info('EAN %s: %s kein verifizierter Treffer: %s', ean, source, link)
                            for product in matches:
                                name = self.name_value(product.get('name'))
                                if not name:
                                    logging.info('EAN %s: %s Treffer ohne gültigen Titel: %s', ean, source, link)
                                    continue
                                product_link = self.shop_link(host, source, product.get('_link', '')) or link
                                images = product.get('image') or []
                                if isinstance(images, (str, dict)):
                                    images = [images]
                                if not isinstance(images, list):
                                    images = []
                                urls = [(i.get('url') or i.get('contentUrl')) if isinstance(i, dict) else i
                                        for i in images[:5]]
                                urls = [urljoin(product_link, u) for u in urls if isinstance(u, str) and u]
                                brand = product.get('brand')
                                result = dict(name=name, source=source, source_url=product_link,
                                              name_source=source, name_source_url=product_link,
                                              brand=text_value(brand.get('name') if isinstance(brand, dict) else brand))
                                result = {key: value for key, value in result.items() if value}
                                logging.info('EAN %s: %s verifizierter Treffer %s (%s), %d Bild-URLs',
                                             ean, source, name, product_link, len(urls))
                                if not fallback:
                                    fallback = result
                                if not need_image:
                                    return fallback, False
                                image_url = self.cache_image(ean, urls, replace_image)
                                if image_url:
                                    return {**result, **fallback,
                                            **self.image_metadata(source, product_link, image_url)}, True
                                logging.info('EAN %s: %s kein neues Bild gespeichert: %s', ean, source, product_link)
                        except ProviderPaused:
                            raise
                        except requests.HTTPError as error:
                            if error.response is not None and error.response.status_code in (401, 403, 429, 503):
                                raise
                            logging.info('EAN %s: %s Produktseite %s nicht verfügbar: %s', ean, source, link, error)
                        except (requests.RequestException, ValueError, TypeError) as error:
                            logging.info('EAN %s: %s Produktseite %s nicht verfügbar: %s',
                                         ean, source, link, error)
                except ProviderPaused as error:
                    logging.info('EAN %s: %s übersprungen: %s', ean, source, error)
                    break
                except requests.HTTPError as error:
                    logging.info('EAN %s: %s-Suche nicht verfügbar: %s', ean, source, error)
                    status = error.response.status_code if error.response is not None else None
                    if status in (401, 403, 429, 503):
                        break
                except (requests.RequestException, ValueError, TypeError) as error:
                    logging.info('EAN %s: %s-Suche nicht verfügbar: %s', ean, source, error)
            logging.info('EAN %s: %s beendet (%.1fs), kein vollständiger neuer Treffer',
                         ean, source, time.monotonic() - started)
        # Use the documented, public storefront API instead of scraping more
        # search-result pages when the big marketplaces cannot supply a photo.
        for source, host in (
            ('Kizuna', 'https://kizuna-trade.de'),
            ('Kocket', 'https://kocket.de'),
            ('Dae-Yang', 'https://dae-yang.online'),
        ):
            try:
                for product, link, urls in self.shopify_products(host, ean):
                    result = dict(name=product['name'], source=source, source_url=link,
                                  name_source=source, name_source_url=link)
                    if product.get('brand'):
                        result['brand'] = product['brand']
                    logging.info('EAN %s: %s API verifizierter Treffer %s (%s)',
                                 ean, source, result['name'], link)
                    if not fallback:
                        fallback = result
                    if not need_image:
                        return fallback, False
                    image_url = self.cache_image(ean, urls, replace_image)
                    if image_url:
                        return {**result, **fallback,
                                **self.image_metadata(source, link, image_url)}, True
                logging.info('EAN %s: %s API kein weiterer vollständiger Treffer', ean, source)
            except (requests.RequestException, ValueError, TypeError, AttributeError) as error:
                logging.info('EAN %s: %s API nicht verfügbar: %s', ean, source, error)
        return fallback, False

    @staticmethod
    def approved_url(url, hosts):
        try:
            parsed = urlsplit(url)
            host = (parsed.hostname or '').lower()
            return (parsed.scheme == 'https' and parsed.username is None and parsed.password is None
                    and parsed.port in (None, 443) and
                    (host in hosts or host.removeprefix('www.') in hosts))
        except (ValueError, TypeError):
            return False

    def reserve_web_query(self):
        month = time.strftime('%Y-%m', time.gmtime())
        with closing(sqlite3.connect(self.rate_db)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            used = db.execute('SELECT calls FROM web_usage WHERE month=?', (month,)).fetchone()
            count = used[0] if used else 0
            if count >= self.web_limit:
                logging.info('Brave-Websuche: Monatslimit %d erreicht', self.web_limit)
                return False
            db.execute('INSERT OR REPLACE INTO web_usage VALUES (?, ?)', (month, count + 1))
            return True

    def web_results(self, ean):
        # One API request per lookup; never send inventory details or credentials to merchants.
        url = 'https://api.search.brave.com/res/v1/web/search'
        self.check_stop()
        if not self.reserve_web_query():
            return []
        query = '"' + self.search_codes(ean)[0] + '"'
        logging.info('EAN %s: Brave-Websuche %s', ean, query)
        with self.request(url, params={'q': query, 'country': 'DE', 'search_lang': 'de', 'count': 10},
                          headers={'X-Subscription-Token': self.web_key,
                                   'Accept': 'application/json'},
                          timeout=(3, 8), allow_redirects=False) as response:
            if response.status_code != 200:
                response.raise_for_status()
                return []
            result = response.json()
        rows = result.get('web', {}).get('results', [])
        return list(dict.fromkeys(row['url'] for row in rows
                                  if isinstance(row, dict) and isinstance(row.get('url'), str)
                                  and self.approved_url(row['url'], self.web_hosts)))

    def web_lookup(self, ean, replace_image=False):
        fallback = {}
        need_image = not self.cached(ean) or (replace_image and not
                     (self.root / (ean + '.manual.jpg')).is_file())
        try:
            links = self.web_results(ean)
        except (requests.RequestException, ValueError, TypeError, AttributeError) as error:
            logging.info('EAN %s: Brave-Websuche nicht verfügbar: %s', ean, error)
            return {}, False
        logging.info('EAN %s: Brave-Websuche %d freigegebene Treffer', ean, len(links))
        started = time.monotonic()
        for link in links[:5]:
            if time.monotonic() - started > 60:
                break
            self.check_stop()
            host = urlsplit(link).hostname or ''
            logging.info('EAN %s: Websuche prüft %s', ean, link)
            try:
                # A Shopify result can provide an exact variant barcode via its public product API.
                product_link = urlsplit(link)
                products = []
                if re.fullmatch(r'/products/[a-zA-Z0-9_-]+/?', product_link.path):
                    api_url = 'https://' + host + product_link.path.rstrip('/') + '.js'
                    try:
                        data = json.loads(self.download(api_url, 1_500_000, approved_hosts=self.web_hosts))
                        variants = data.get('variants') or []
                        for variant in variants:
                            if not self.code_matches(variant.get('barcode'), ean):
                                continue
                            image = variant.get('featured_image') or ''
                            if isinstance(image, dict):
                                image = image.get('src') or image.get('url') or ''
                            images = [image] if image else (
                                [data.get('featured_image')] + (data.get('images') or [])
                                if len(variants) == 1 else [])
                            products.append(dict(name=data.get('title'), brand=data.get('vendor'),
                                                 image=images))
                    except (requests.RequestException, ValueError, TypeError, AttributeError):
                        pass
                if not products:
                    raw = self.download(link, 3_000_000, approved_hosts=self.web_hosts)
                    document = BeautifulSoup(raw, 'html.parser')
                    products = list(self.verified_products(document, ean, detail=True))
                for product in products:
                    name = self.name_value(product.get('name'))
                    if not name:
                        continue
                    brand = product.get('brand')
                    data = dict(name=name, name_source='Websuche', name_source_url=link,
                                source='Websuche', source_url=link,
                                brand=text_value(brand.get('name') if isinstance(brand, dict) else brand))
                    data = {k: v for k, v in data.items() if v}
                    if not fallback:
                        fallback = data
                    logging.info('EAN %s: Websuche verifizierter Treffer %s (%s)', ean, name, link)
                    if not need_image:
                        return fallback, False
                    images = product.get('image') or []
                    if isinstance(images, (str, dict)):
                        images = [images]
                    if not isinstance(images, list):
                        images = []
                    urls = [(i.get('url') or i.get('contentUrl')) if isinstance(i, dict) else i
                            for i in images[:5]]
                    urls = [urljoin(link, u) for u in urls if isinstance(u, str) and u]
                    saved = self.cache_image(ean, urls, replace_image,
                                             approved_hosts=self.web_hosts | set(WEB_IMAGE_HOSTS))
                    if saved:
                        return {**data, **fallback, **self.image_metadata('Websuche', link, saved)}, True
                if not products:
                    logging.info('EAN %s: Websuch-Treffer ohne bestätigten Barcode: %s', ean, link)
            except (requests.RequestException, ValueError, TypeError, AttributeError) as error:
                logging.info('EAN %s: Websuch-Treffer nicht nutzbar %s: %s', ean, link, error)
        return fallback, False

    @staticmethod
    def search_codes(ean):
        if len(ean) == 12:
            return ['0' + ean, ean]
        if len(ean) == 13 and ean.startswith('0'):
            return [ean, ean[1:]]
        if len(ean) == 14 and ean.startswith('0'):
            return list(dict.fromkeys([ean[1:], ean[2:] if ean.startswith('00') else ean, ean]))
        return [ean]

    def shopify_products(self, host, ean):
        """Search public Shopify Ajax API and verify the actual variant barcode."""
        seen = set()
        for code in self.search_codes(ean):
            query = urlencode({
                'q': code,
                'resources[type]': 'product',
                'resources[limit]': '3',
                'resources[options][unavailable_products]': 'show',
            })
            url = host + '/search/suggest.json?' + query
            logging.info('EAN %s: Shopify-Suche %s (%s)', ean, host, code)
            data = json.loads(self.download(url, 800_000))
            for item in data.get('resources', {}).get('results', {}).get('products', [])[:3]:
                handle = item.get('handle')
                if not isinstance(handle, str) or not re.fullmatch(r'[a-zA-Z0-9_-]+', handle):
                    continue
                if handle in seen:
                    continue
                seen.add(handle)
                link = host + '/products/' + handle
                product = json.loads(self.download(link + '.js', 1_500_000))
                name = self.name_value(product.get('title'))
                if not name:
                    continue
                variants = product.get('variants') or []
                for variant in variants:
                    if not self.code_matches(variant.get('barcode'), ean):
                        continue
                    image = variant.get('featured_image') or ''
                    if isinstance(image, dict):
                        image = image.get('src') or image.get('url') or ''
                    # Don't choose another variant's photo by default.
                    urls = [image] if image else (
                        [product.get('featured_image')] + (product.get('images') or [])
                        if len(variants) == 1 else [])
                    urls = [urljoin(link, u) for u in urls[:5] if isinstance(u, str) and u]
                    yield dict(name=name, brand=text_value(product.get('vendor'))), link, urls

    def page(self, url):
        data = self.download(url, 3_000_000)
        try:
            return BeautifulSoup(data, 'lxml')
        except FeatureNotFound:
            return BeautifulSoup(data, 'html.parser')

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
