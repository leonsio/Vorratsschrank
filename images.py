"""Fetch product information without making scanning depend on the network."""
import io
import json
import logging
import math
import re
import sqlite3
from contextlib import closing
from email.utils import parsedate_to_datetime
import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit, parse_qsl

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


KWERY_IMAGE_HOSTS = {'m.media-amazon.com', 'images-na.ssl-images-amazon.com',
                     'images-eu.ssl-images-amazon.com', 'images.amazon.com',
                     'cdn.idealo.com', 'cdn.idealo.de'}
KWERY_LABELS = (
    ('kwery_source', 'Kwery-Anbieter'), ('kwery_gtin', 'Kwery-GTIN'),
    ('kwery_product_id', 'Produkt-ID'), ('kwery_brand', 'Marke (Kwery)'),
    ('kwery_manufacturer', 'Hersteller'), ('kwery_description', 'Beschreibung'),
    ('kwery_ingredients', 'Zutaten (Kwery)'), ('kwery_categories', 'Kategorien (Kwery)'),
    ('kwery_product_type', 'Produkttyp'), ('kwery_weight', 'Gewicht'),
    ('kwery_dimensions', 'Abmessungen'), ('kwery_variant', 'Variante'),
    ('kwery_model_number', 'Modellnummer'), ('kwery_important_information', 'Wichtige Hinweise'),
    ('kwery_features', 'Merkmale'), ('kwery_specs', 'Produkteigenschaften'),
    ('kwery_product_details', 'Produktdetails'), ('kwery_product_overview', 'Produktübersicht'),
    ('kwery_bullet_text', 'Produktmerkmale'), ('kwery_color', 'Farbe'), ('kwery_material', 'Material'),
    ('kwery_rating', 'Bewertung (Rohwert)'),
    ('kwery_rating_count', 'Anzahl Bewertungen'), ('kwery_price', 'Preis bei Abruf'),
    ('kwery_currency', 'Währung'), ('kwery_trust_score', 'Kwery-Vertrauenswert'),
    ('kwery_identity', 'Kwery-Identität'), ('kwery_observed_at', 'Datenstand'),
    ('kwery_url', 'Kwery-Produktseite'),
)


def kwery_display(value):
    if isinstance(value, dict):
        return '; '.join(f'{key}: {kwery_display(item)}' for key, item in value.items())
    if isinstance(value, list):
        return '; '.join(kwery_display(item) for item in value)
    return str(value)


def bounded_field(value, depth=0):
    if depth > 3 or value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        return text_value(value, 2000) or None
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, list):
        return [v for item in value[:40] if (v := bounded_field(item, depth + 1)) is not None] or None
    if isinstance(value, dict):
        return {str(k)[:120]: v for k, item in list(value.items())[:50]
                if (v := bounded_field(item, depth + 1)) is not None} or None
    return None


def read_kwery_usage(path):
    """Read shared counters without creating a database from the WebGUI."""
    result = dict(jobs=0, reserved=0, data_calls=0, balance_calls=0,
                  last_attempt=None, balance_at=None, balance=None,
                  used=None, included=None, status='')
    path = Path(path)
    if not path.is_file():
        return result
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'kwery_usage' in tables:
                row = db.execute('SELECT calls,reserved FROM kwery_usage WHERE id=1').fetchone()
                if row:
                    result.update(jobs=row['calls'], reserved=row['reserved'])
            if 'kwery_monitor' in tables:
                row = db.execute('SELECT * FROM kwery_monitor WHERE id=1').fetchone()
                if row:
                    result.update({k: row[k] for k in row.keys() if k != 'id'})
    except sqlite3.Error:
        result['unavailable'] = True
    return result


class Images:
    def __init__(self, directory, contact='', shops=True, *, throttle=False, stop=None,
                 web_search=None, kwery=None, http_debug=False):
        self.root = Path(directory)
        self.root.mkdir(parents=True, exist_ok=True)
        self.shops = shops
        self.stop = stop
        self.throttle = throttle
        self.retry_at = None
        self.http_debug = http_debug is True
        self.http_debug_seq = 0
        kw = kwery if isinstance(kwery, dict) else {}
        self.kwery_key = str(kw.get('api_key') or '').strip() if kw.get('enabled') is True else ''
        self.kwery_limit = kw.get('credit_limit', 900)
        if type(self.kwery_limit) is not int or self.kwery_limit < 0:
            self.kwery_limit = 900
        self.kwery_disabled = False
        self.kwery_dashboard_token = (str(kw.get('dashboard_session_jwt') or '').strip()
                                      if self.kwery_key else '')
        self.kwery_balance_interval = kw.get('balance_interval_seconds', 3600)
        if type(self.kwery_balance_interval) is not int:
            self.kwery_balance_interval = 3600
        self.kwery_balance_interval = max(300, self.kwery_balance_interval)
        self.kwery_balance_disabled = False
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
        if throttle or self.web_enabled or self.kwery_key:
            with closing(sqlite3.connect(self.rate_db)) as db, db:
                db.execute('CREATE TABLE IF NOT EXISTS providers (host TEXT PRIMARY KEY, next_request REAL NOT NULL, paused_until REAL NOT NULL)')
                db.execute('CREATE TABLE IF NOT EXISTS web_usage (month TEXT PRIMARY KEY, calls INTEGER NOT NULL)')
                db.execute('CREATE TABLE IF NOT EXISTS kwery_usage (id INTEGER PRIMARY KEY CHECK(id=1), calls INTEGER NOT NULL, reserved REAL NOT NULL)')
                db.execute('CREATE TABLE IF NOT EXISTS kwery_cache (source TEXT NOT NULL, gtin TEXT NOT NULL, state TEXT NOT NULL, payload TEXT NOT NULL, updated REAL NOT NULL, PRIMARY KEY(source,gtin))')
                db.execute("""CREATE TABLE IF NOT EXISTS kwery_monitor (
                    id INTEGER PRIMARY KEY CHECK(id=1),
                    data_calls INTEGER NOT NULL DEFAULT 0,
                    balance_calls INTEGER NOT NULL DEFAULT 0,
                    last_attempt REAL, balance_at REAL, balance REAL,
                    used REAL, included REAL, status TEXT NOT NULL DEFAULT ''
                )""")
                db.execute('INSERT OR IGNORE INTO kwery_monitor(id) VALUES (1)')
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

    @staticmethod
    def debug_sensitive_key(key):
        key = re.sub(r'[^a-z0-9]', '', str(key).lower())
        return (key in {'authorization', 'proxyauthorization', 'cookie', 'setcookie',
                        'password', 'passwd', 'secret', 'token', 'jwt', 'apikey',
                        'key', 'credential', 'credentials', 'signature', 'session',
                        'sessionid', 'xsubscriptiontoken', 'xapikey', 'useremail',
                        'email', 'userid', 'rapidapiuser', 'contact'}
                or key.endswith(('token', 'password', 'secret', 'apikey', 'jwt', 'signature')))

    def debug_text(self, text):
        for secret in (self.kwery_key, self.kwery_dashboard_token, self.web_key):
            if secret:
                text = text.replace(secret, '[MASKIERT]')
        text = re.sub(r'(?i)\bBearer\s+[^\s",;]+', 'Bearer [MASKIERT]', text)
        return re.sub(r'[\x00-\x08\x0b-\x1f\x7f]', '?', text)

    def debug_url(self, url):
        try:
            u = urlsplit(str(url))
            host = u.netloc.rsplit('@', 1)[-1]
            query = urlencode([(k, '[MASKIERT]' if self.debug_sensitive_key(k) else v)
                               for k, v in parse_qsl(u.query, keep_blank_values=True)])
            return self.debug_text(urlunsplit((u.scheme, host, u.path, query, '')))
        except (ValueError, TypeError):
            return '[UNGÜLTIGE URL]'

    def debug_value(self, value):
        if isinstance(value, dict):
            return {str(k): ('[MASKIERT]' if self.debug_sensitive_key(k)
                             and not (k == 'key' and v in ('gtin', 'asin', 'ean', 'upc'))
                             else self.debug_value(v)) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.debug_value(v) for v in value]
        if isinstance(value, str):
            if value.startswith(('https://', 'http://')):
                return self.debug_url(value)
            return self.debug_text(value)
        return value

    def debug_log(self, ident, label, value, limit=256_000):
        if not self.http_debug:
            return
        try:
            data = self.debug_text(json.dumps(self.debug_value(value), ensure_ascii=False,
                                              separators=(',', ':'), default=str))
            original = len(data)
            data = data[:limit]
            chunks = [data[i:i+2000] for i in range(0, len(data), 2000)] or ['']
            for i, part in enumerate(chunks, 1):
                logging.info('HTTP-DEBUG #%s %s [%d/%d]%s %s', ident, label, i, len(chunks),
                             f' (gekürzt, {original} Zeichen)' if original > limit else '', part)
        except Exception:
            logging.warning('HTTP-DEBUG #%s %s konnte nicht protokolliert werden', ident, label)

    def debug_headers(self, headers):
        allowed = {'accept', 'accept-language', 'content-type', 'content-length',
                   'content-encoding', 'user-agent', 'retry-after', 'location',
                   'date', 'server', 'x-request-id'}
        result = {}
        for k, v in headers.items():
            if self.debug_sensitive_key(k):
                result[k] = '[MASKIERT]'
            elif k.lower() in allowed:
                result[k] = self.debug_url(v) if k.lower() == 'location' else self.debug_text(str(v))
        return result

    def debug_response_body(self, ident, response, data):
        if not self.http_debug:
            return
        content_type = response.headers.get('Content-Type', '').lower()
        if 'json' in content_type or data.lstrip().startswith((b'{', b'[')):
            try:
                self.debug_log(ident, 'RESPONSE JSON', json.loads(data))
            except (ValueError, UnicodeError):
                logging.info('HTTP-DEBUG #%s ungültiges JSON (%d Bytes), kein Rohtext wegen möglicher Geheimnisse',
                             ident, len(data))
        elif 'html' in content_type or 'text/' in content_type:
            logging.info('HTTP-DEBUG #%s HTML/Text %d Bytes (Inhalt nicht protokolliert)', ident, len(data))
        else:
            logging.info('HTTP-DEBUG #%s Binärdaten %d Bytes', ident, len(data))

    def http_send(self, url, method='GET', **kwargs):
        if not self.http_debug:
            return self.session.post(url, **kwargs) if method == 'POST' else self.session.get(url, **kwargs)
        self.http_debug_seq += 1
        ident = self.http_debug_seq
        started = time.monotonic()
        try:
            headers = dict(self.session.headers)
            headers.update(kwargs.get('headers') or {})
            self.debug_log(ident, 'REQUEST', dict(method=method, url=self.debug_url(url),
                           params=kwargs.get('params'), headers=self.debug_headers(headers),
                           json=kwargs.get('json'), timeout=kwargs.get('timeout'),
                           stream=bool(kwargs.get('stream')), redirects=kwargs.get('allow_redirects', True)))
        except Exception:
            logging.warning('HTTP-DEBUG #%s Anfrage konnte nicht protokolliert werden', ident)
        try:
            response = self.session.post(url, **kwargs) if method == 'POST' else self.session.get(url, **kwargs)
        except requests.RequestException as error:
            self.debug_log(ident, 'ERROR', dict(type=type(error).__name__, message=str(error),
                           duration=round(time.monotonic()-started, 3)))
            raise
        try:
            response._barcode_debug_id = ident
            self.debug_log(ident, 'RESPONSE', dict(status=response.status_code,
                           url=self.debug_url(response.url), headers=self.debug_headers(response.headers),
                           duration=round(time.monotonic()-started, 3)))
            if not kwargs.get('stream'):
                self.debug_response_body(ident, response, response.content)
        except Exception:
            logging.warning('HTTP-DEBUG #%s Antwort konnte nicht protokolliert werden', ident)
        return response

    def request(self, url, *, method='GET', **kwargs):
        host = self.provider(url)
        self.before_request(host)
        if self.kwery_key and host == 'api.kwery.co' and urlsplit(url).path.startswith('/job'):
            with closing(sqlite3.connect(self.rate_db)) as db, db:
                db.execute('UPDATE kwery_monitor SET data_calls=data_calls+1 WHERE id=1')
                count = db.execute('SELECT data_calls FROM kwery_monitor WHERE id=1').fetchone()[0]
            logging.info('Kwery: Daten-API-Aufruf Nr. %d (%s)', count, method)
        response = self.http_send(url, method, **kwargs)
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
            if self.http_debug:
                self.debug_response_body(getattr(response, '_barcode_debug_id', '?'), response, bytes(data))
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

    def lookup(self, ean, replace_image=False, preserve_shop_image=False, allow_kwery=True):
        self.retry_at = None
        logging.info('EAN %s: Produktsuche (Bild erneuern: %s)', ean, replace_image)
        need_image = not self.cached(ean) or (replace_image and not
                     (self.root / (ean + '.manual.jpg')).is_file())
        use_kwery = self.shops and bool(self.kwery_key) and allow_kwery
        if use_kwery:
            shop, saved = self.shop_lookup(ean, replace_image, stage='primary')
        else:
            shop, saved = self.shop_lookup(ean, replace_image) if self.shops else ({}, False)
        self.check_stop()
        if use_kwery and not (shop.get('name') and (saved or not need_image)):
            found, kwery_saved = self.kwery_lookup(ean, replace_image,
                                                  download_image=need_image and not saved)
            shop = {**found, **shop}
            saved = saved or kwery_saved
        self.check_stop()
        if use_kwery and not (shop.get('name') and (saved or not need_image)):
            found, other_saved = self.shop_lookup(ean, replace_image, stage='other')
            shop = {**found, **shop}
            saved = saved or other_saved
        self.check_stop()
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
    def normalize_gtin(code):
        # Preserve packaging-level indicators: only leading zero padding is equivalent.
        if isinstance(code, bool) or not isinstance(code, (str, int)):
            return ''
        code = re.sub(r'[\s\u200e\u200f\u202a-\u202e\u2066-\u2069]', '', str(code))
        return code.zfill(14) if re.fullmatch(r'[0-9]{8}|[0-9]{12,14}', code) else ''

    @classmethod
    def code_matches(cls, code, ean):
        actual = cls.normalize_gtin(code)
        return bool(actual) and actual == cls.normalize_gtin(ean)

    @staticmethod
    def barcode_field(key):
        key = re.sub(r'[^a-z0-9]', '', str(key).lower())
        return key in ('gtin', 'gtin8', 'gtin12', 'gtin13', 'gtin14',
                       'ean', 'ean8', 'ean13', 'eancode', 'eannummer',
                       'upc', 'upca', 'upccode', 'barcode', 'barcodes',
                       'globaltradeidentificationnumber', 'globaltradeitemnumber',
                       'globaltradeitemnumbergtin', 'globaltradeidentificationnumbergtin')

    @classmethod
    def structured_codes(cls, product, *, include_code=False):
        # Only product-level barcode fields, never a request, seller offer,
        # related product, description or arbitrary identifier.
        if not isinstance(product, dict):
            return []
        codes = []
        def add(value):
            if isinstance(value, (list, tuple)):
                for item in value:
                    add(item)
            elif value is not None and value != '':
                codes.append(value)
        for key, value in product.items():
            if cls.barcode_field(key) or (include_code and key == 'code'):
                add(value)
        # Some providers expose product specifications as named properties.
        for key in ('specs', 'product_details', 'product_overview', 'additionalProperty'):
            block = product.get(key)
            if isinstance(block, dict):
                for name, value in block.items():
                    if cls.barcode_field(name):
                        add(value)
            elif isinstance(block, list):
                for item in block:
                    if isinstance(item, dict) and cls.barcode_field(item.get('name') or item.get('label')):
                        add(item.get('value'))
        return codes

    @classmethod
    def structured_matches(cls, product, ean, *, include_code=False):
        codes = cls.structured_codes(product, include_code=include_code)
        return bool(codes) and all(cls.code_matches(code, ean) for code in codes)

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
            envelope = response.json()
            product = envelope.get('product') or {}
            if not isinstance(product, dict) or not product:
                return {}
            codes = self.structured_codes(product, include_code=True)
            if envelope.get('code'):
                codes.append(envelope['code'])
            if not codes or not all(self.code_matches(code, ean) for code in codes):
                logging.warning('EAN %s: Open Food Facts abgelehnt: fehlender oder abweichender Barcode', ean)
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
        label = (r'(?:ean(?:[- ]?(?:8|13|nummer|code))?|gtin(?:[- ]?(?:8|12|13|14))?'
                 r'|upc(?:[- ]?(?:a|code))?|barcode'
                 r'|global\s+trade\s+identification\s+number(?:\s*\(gtin\))?'
                 r'|globale\s+artikelnummer(?:\s*\(gtin\))?'
                 r'|global\s+trade\s+item\s+number(?:\s*\(gtin\))?)')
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

    def html_substring_match(self, root, ean):
        # A substring is weaker than a labelled barcode. Ignore navigation,
        # search fields, links and scripts that may merely repeat the query.
        if not re.fullmatch(r'[0-9]{12,14}', ean):
            return False
        pattern = re.compile('|'.join(re.escape(code) for code in self.search_codes(ean)
                                      if len(code) >= 12))
        ignored = ('form', 'nav', 'header', 'footer', 'script', 'style',
                   'input', 'textarea', 'select', 'noscript', 'a', 'template')
        for node in root.find_all(string=pattern):
            if node.parent and node.parent.name not in ignored and not node.find_parent(ignored):
                return True
        # Some product data is only exposed through HTML data attributes.
        for node in root.find_all(True):
            if node.name in ignored or node.find_parent(ignored):
                continue
            for key, value in node.attrs.items():
                if key.startswith('data-') or key == 'content':
                    if isinstance(value, str) and pattern.search(value) and '://' not in value:
                        return True
        return False

    def html_product(self, root, ean, detail=False, allow_substring=False):
        codes = self.labelled_codes(root)
        partial = False
        if codes and not all(self.code_matches(code, ean) for code in codes):
            if detail:
                logging.info('EAN %s: HTML abgelehnt: abweichende/mehrdeutige Codes %s',
                             ean, ', '.join(dict.fromkeys(codes)))
            return None
        if not codes:
            partial = detail and allow_substring and self.html_substring_match(root, ean)
            if not partial:
                if detail:
                    logging.info('EAN %s: HTML abgelehnt: kein expliziter GTIN/EAN/UPC-Wert', ean)
                return None
        if detail and not partial:
            logging.info('EAN %s: HTML verifiziert: %s', ean, ', '.join(dict.fromkeys(codes)))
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
        if partial and not images:
            logging.info('EAN %s: HTML-Teilstring abgelehnt: kein Produktbild', ean)
            return None
        brand = root.select_one('[itemprop="brand"]')
        result = dict(name=name, image=images,
                      brand=text_value(self.node_value(brand)) if brand else '')
        if partial:
            result['_substring_match'] = True
            logging.info('EAN %s: HTML-Teilstring gefunden (indirekt verifiziert): %s', ean, name)
        return result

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

    def verified_products(self, root, ean, detail=False, host='', source='', allow_substring=None):
        conflicting_json = False
        exact_json = False
        for script in root.select('script[type="application/ld+json"]'):
            try:
                objects = json.loads(script.string or script.get_text())
            except ValueError:
                continue
            for product in self.products(objects):
                codes = self.structured_codes(product)
                if codes and all(self.code_matches(code, ean) for code in codes):
                    exact_json = True
                    yield product
                elif detail:
                    if codes:
                        conflicting_json = True
                    logging.info('EAN %s: JSON-LD abgelehnt (%s): %s', ean,
                                 self.name_value(product.get('name')) or 'ohne Titel',
                                 'abweichender Code' if codes else 'kein GTIN/EAN/UPC-Wert')
        if detail:
            if allow_substring is None:
                allow_substring = source in ('Amazon', 'idealo', 'Kaufland', 'Tavato')
            product = self.html_product(root, ean, detail=True,
                                        allow_substring=allow_substring
                                        and not conflicting_json and not exact_json)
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

    def shop_lookup(self, ean, replace_image=False, *, stage='all'):
        shops = (
            ('Amazon', 'https://www.amazon.de', '/s?k='),
            ('idealo', 'https://www.idealo.de', '/preisvergleich/MainSearchProductCategory.html?q='),
            ('Kaufland', 'https://www.kaufland.de', '/s/?search_value='),
            ('Tavato', 'https://www.tavato.de', '/p/'),
        )
        if stage == 'primary':
            shops = shops[:2]
        elif stage == 'other':
            shops = shops[2:]
        elif stage != 'all':
            raise ValueError('Unbekannte Suchstufe')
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
                                evidence_source = source + ' (EAN-Teilstring)' if product.get('_substring_match') else source
                                result = dict(name=name, source=evidence_source, source_url=product_link,
                                              name_source=evidence_source, name_source_url=product_link,
                                              brand=text_value(brand.get('name') if isinstance(brand, dict) else brand))
                                result = {key: value for key, value in result.items() if value}
                                logging.info('EAN %s: %s Treffer %s (%s), %d Bild-URLs',
                                             ean, evidence_source, name, product_link, len(urls))
                                if not fallback:
                                    fallback = result
                                if not need_image:
                                    return fallback, False
                                image_url = self.cache_image(ean, urls, replace_image)
                                if image_url:
                                    return {**result, **fallback,
                                            **self.image_metadata(evidence_source, product_link, image_url)}, True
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
        if stage == 'primary':
            return fallback, False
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

    def kwery_balance_due(self):
        if not self.kwery_dashboard_token or self.kwery_balance_disabled:
            return False
        status = read_kwery_usage(self.rate_db)
        if status.get('unavailable'):
            return False
        return status['last_attempt'] is None or time.time() - status['last_attempt'] >= self.kwery_balance_interval

    def kwery_balance_check(self):
        if not self.kwery_balance_due():
            return
        self.check_stop()
        # Separate account plane: no product request, no paid job, no shop cooldown.
        with closing(sqlite3.connect(self.rate_db)) as db, db:
            db.execute("UPDATE kwery_monitor SET balance_calls=balance_calls+1,last_attempt=?,status='Abfrage läuft' WHERE id=1",
                       (time.time(),))
        status = 'Guthabenabfrage fehlgeschlagen'
        try:
            with self.http_send('https://api.kwery.co/v1/account/credits',
                                  headers={'Authorization': 'Bearer ' + self.kwery_dashboard_token,
                                           'Accept': 'application/json'},
                                  timeout=(3, 5), allow_redirects=False) as response:
                if response.status_code in (401, 403):
                    self.kwery_balance_disabled = True
                    status = 'Dashboard-Token ungültig oder abgelaufen'
                elif response.status_code != 200:
                    status = 'Guthabenabfrage: HTTP ' + str(response.status_code)
                else:
                    data = response.json()
                    values = [data.get(k) for k in ('balance', 'used', 'included')]
                    if all(type(v) in (float, int) and math.isfinite(v) for v in values):
                        with closing(sqlite3.connect(self.rate_db)) as db, db:
                            db.execute("UPDATE kwery_monitor SET balance_at=?,balance=?,used=?,included=?,status='OK' WHERE id=1",
                                       (time.time(), *values))
                        logging.info('Kwery: Kontostand %.2f Credits, verbraucht %.2f', values[0], values[1])
                        return
                    status = 'Ungültige Guthabenantwort'
        except (requests.RequestException, ValueError, TypeError, AttributeError, OverflowError) as error:
            status = 'Guthabenabfrage fehlgeschlagen (' + type(error).__name__ + ')'
        with closing(sqlite3.connect(self.rate_db)) as db, db:
            db.execute('UPDATE kwery_monitor SET status=? WHERE id=1', (status,))
        logging.warning('Kwery: %s', status)

    def kwery_cached(self, source, code):
        with closing(sqlite3.connect(self.rate_db)) as db:
            row = db.execute('SELECT state,payload,updated FROM kwery_cache WHERE source=? AND gtin=?',
                             (source, code)).fetchone()
        if row and (row[0] in ('found', 'pending') or time.time() - row[2] <
                    (30 * 86400 if row[0] == 'miss' else 86400)):
            return row[0], json.loads(row[1])
        return None, {}

    def kwery_save(self, source, code, state, payload):
        with closing(sqlite3.connect(self.rate_db)) as db, db:
            db.execute('INSERT OR REPLACE INTO kwery_cache VALUES (?,?,?,?,?)',
                       (source, code, state, json.dumps(payload, ensure_ascii=False), time.time()))

    def kwery_reserve(self):
        # Reserve one whole credit per submission, even for cheaper sources.
        # Unknown charges remain reserved; this is a conservative lifetime cap.
        with closing(sqlite3.connect(self.rate_db)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            calls, used = db.execute('SELECT calls,reserved FROM kwery_usage WHERE id=1').fetchone() or (0, 0)
            if used + 1 > self.kwery_limit:
                logging.info('Kwery: lokales Gesamtlimit erreicht (%s/%s)', used, self.kwery_limit)
                return False
            db.execute('INSERT OR REPLACE INTO kwery_usage VALUES (1,?,?)', (calls + 1, used + 1))
            logging.info('Kwery: Anfragen %d, maximal reservierte Credits %.2f/%d',
                         calls + 1, used + 1, self.kwery_limit)
            return True

    def kwery_settle(self, response):
        # Only refund when the API explicitly reports the charge, or all results are cached.
        charged = (response.get('job') or {}).get('credits_charged')
        rows = response.get('results') or []
        if charged is None and rows and all(isinstance(r, dict) and r.get('served_from') == 'cache' for r in rows):
            charged = 0
        if type(charged) in (int, float) and 0 <= charged <= 1:
            with closing(sqlite3.connect(self.rate_db)) as db, db:
                db.execute('UPDATE kwery_usage SET reserved=MAX(0,reserved-?) WHERE id=1', (1-charged,))

    def kwery_job(self, source, code, deadline=None):
        if deadline is None:
            deadline = time.monotonic() + 120
        state, cached = self.kwery_cached(source, code)
        if state in ('found', 'miss'):
            logging.info('EAN %s: Kwery/%s lokaler Cache (%s)', code, source, state)
            return state, cached
        if state == 'error' or self.kwery_disabled:
            return 'error', {}
        base = 'https://api.kwery.co/job'
        headers = {'Authorization': 'Bearer ' + self.kwery_key, 'Accept': 'application/json'}
        self.check_stop()
        pending = state == 'pending'
        job_id = cached.get('job_id', '')
        if pending and not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', job_id):
            self.kwery_save(source, code, 'error', {})
            return 'error', {}
        if pending and time.time() - cached.get('created', 0) > 72 * 3600:
            self.kwery_save(source, code, 'error', {})
            return 'error', {}
        if not pending:
            if not self.kwery_reserve():
                return 'error', {}
            # Persist an attempt before submitting, so an ambiguous network failure
            # or power loss cannot immediately issue a duplicate paid request.
            self.kwery_save(source, code, 'error', {})
        try:
            if pending:
                response = self.request(base + '/' + job_id, params={'wait': 20}, headers=headers,
                                        timeout=(3, 28), allow_redirects=False)
            else:
                logging.info('EAN %s: Kwery/%s GTIN-Suche', code, source)
                response = self.request(base, method='POST', headers=headers,
                                        json={'source': source, 'country': 'de', 'key': 'gtin',
                                              'values': [code], 'max_pages': 1,
                                              'max_age': 86400, 'not_found_max_age': 30},
                                        timeout=(3, 18), allow_redirects=False)
            with response:
                if response.status_code in (401, 402):
                    self.kwery_disabled = True
                    logging.warning('Kwery: HTTP %s, bis Dienstneustart deaktiviert', response.status_code)
                    return 'error', {}
                if response.status_code != 200:
                    response.raise_for_status()
                    return 'error', {}
                data = response.json()
            if data.get('error'):
                logging.info('EAN %s: Kwery/%s API-Fehler', code, source)
                if 'credit' in str(data.get('message', '')).lower():
                    self.kwery_disabled = True
                self.kwery_save(source, code, 'error', {})
                return 'error', {}
            rows = data.get('results') or []
            if not rows:
                job = data.get('job') or {}
                job_id = job.get('_id') or data.get('job_id') or job_id
                status = job.get('status') or data.get('status') or 'unbekannt'
                if not isinstance(job_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', job_id):
                    logging.info('EAN %s: Kwery/%s keine Job-ID', code, source)
                    return 'error', {}
                self.kwery_save(source, code, 'pending', {
                    'job_id': job_id, 'created': cached.get('created', time.time())})
                logging.info('EAN %s: Kwery/%s Job %s Status=%s', code, source, job_id, status)
                if status == 'finished':
                    # A status response can be finished without inline results.
                    with self.request(base + '/' + job_id + '/download', headers=headers,
                                      timeout=(3, 15), allow_redirects=False) as download:
                        if download.status_code != 200:
                            download.raise_for_status()
                            return 'pending', {}
                        details = download.json()
                    if details.get('error'):
                        logging.info('EAN %s: Kwery/%s Download fehlgeschlagen', code, source)
                        return 'pending', {}
                    rows = details.get('results') or []
                    if not rows:
                        logging.info('EAN %s: Kwery/%s Download noch ohne Ergebnis', code, source)
                        return 'pending', {}
                    # Keep billing information supplied by the status response.
                    data = {**data, **details, 'job': job, 'results': rows}
                elif status in ('failed', 'cancelled', 'canceled', 'error'):
                    self.kwery_save(source, code, 'error', {})
                    return 'error', {}
                elif time.monotonic() < deadline:
                    # Same job, never another paid submission. The provider rate
                    # limiter spaces status requests; bound recursion when disabled.
                    if not self.throttle:
                        if self.stop is not None:
                            if self.stop.wait(2):
                                raise LookupCancelled()
                        else:
                            time.sleep(2)
                    return self.kwery_job(source, code, deadline)
                else:
                    logging.info('EAN %s: Kwery/%s noch nicht fertig; manuellen Refresh zum Fortsetzen nutzen', code, source)
                    return 'pending', {}
            # Only one returned entry may match the submitted source and GTIN.
            matching = [r for r in rows if isinstance(r, dict) and isinstance(r.get('query'), dict)
                        and r['query'].get('source') == source and r['query'].get('country') == 'de'
                        and r['query'].get('key') == 'gtin'
                        and self.code_matches(r['query'].get('value'), code)]
            self.kwery_settle(data)
            if len(matching) != 1 or matching[0].get('success') is not True:
                logging.info('EAN %s: Kwery/%s keine passende erfolgreiche Antwort (Treffer=%d, Grund=%s)',
                             code, source, len(matching),
                             text_value(matching[0].get('reason')) if len(matching) == 1 else '')
                self.kwery_save(source, code, 'error', {})
                return 'error', {}
            row = matching[0]
            content = row.get('content')
            if row.get('reason') == 'not found':
                logging.info('EAN %s: Kwery/%s kein Produkt vorhanden', code, source)
                self.kwery_save(source, code, 'miss', {'reason': 'not found'})
                return 'miss', {}
            if not isinstance(content, dict):
                self.kwery_save(source, code, 'error', {})
                return 'error', {}
            trust = row.get('trust') or {}
            identity = (trust.get('components') or {}).get('identity')
            # Kwery documents 0.7 as the neutral first-observation identity score.
            # An echoed query is not independent proof; keep the exact GTIN gate.
            codes = self.structured_codes(content)
            gtin = codes[0] if codes else None
            name = self.name_value(content.get('name'))
            reasons = []
            if not self.structured_matches(content, code):
                reasons.append('GTIN fehlt' if not codes else 'GTIN weicht ab')
            if not name:
                reasons.append('Titel fehlt')
            if type(identity) in (int, float) and identity < .7:
                reasons.append('Identität unter 0,7')
            logging.info('EAN %s: Kwery/%s Antwort GTIN=%s, Titel=%s, Identität=%s, Bild=%s',
                         code, source, text_value(str(gtin), 40), name, identity,
                         bool(content.get('image_url') or content.get('image_urls')))
            if reasons:
                logging.info('EAN %s: Kwery/%s Treffer abgelehnt: %s', code, source, ', '.join(reasons))
                self.kwery_save(source, code, 'miss', {'reason': ', '.join(reasons)})
                return 'miss', {}
            # Store only relevant product fields, not thousands of seller offers.
            keys = ('gtin', 'name', 'url', 'product_id', 'brand_name', 'manufacturer',
                    'description', 'ingredients', 'categories', 'category', 'product_type',
                    'weight', 'dimensions', 'variant', 'model_number', 'color', 'material', 'important_information',
                    'features', 'specs', 'product_details', 'product_overview', 'bullet_text', 'description_text', 'rating',
                    'rating_count', 'currency', 'price_min', 'buybox', 'image_url', 'image_urls')
            clean = {k: v for k in keys if (v := bounded_field(content.get(k))) is not None}
            # Store a normalized verified code regardless of the original field name.
            clean['gtin'] = code
            # Price snapshot only; never use other sellers' titles or logos.
            if isinstance(clean.get('buybox'), dict):
                clean['buybox'] = {'price': clean['buybox'].get('price')}
            payload = {'content': clean, 'trust_score': bounded_field(trust.get('score')),
                       'identity': bounded_field(identity),
                       'observed_at': bounded_field(row.get('observed_at') or row.get('updated_at'))}
            self.kwery_save(source, code, 'found', payload)
            return 'found', payload
        except ProviderPaused:
            if not pending:
                with closing(sqlite3.connect(self.rate_db)) as db, db:
                    db.execute('UPDATE kwery_usage SET calls=MAX(0,calls-1),reserved=MAX(0,reserved-1) WHERE id=1')
                    db.execute('DELETE FROM kwery_cache WHERE source=? AND gtin=?', (source, code))
            return 'pending', {}
        except (requests.RequestException, ValueError, TypeError, AttributeError) as error:
            # Do not log request headers or server bodies containing credentials.
            logging.info('EAN %s: Kwery/%s nicht verfügbar (%s)', code, source, type(error).__name__)
            return 'error', {}

    def kwery_lookup(self, ean, replace_image=False, download_image=True):
        code = self.search_codes(ean)[0]
        if len(code) != 13:
            logging.info('EAN %s: Kwery übersprungen (GTIN-13 erforderlich)', ean)
            return {}, False
        fallback = {}
        for source in ('amazon', 'idealo'):
            self.check_stop()
            state, payload = self.kwery_job(source, code)
            if state == 'miss':
                continue
            if state != 'found':
                # Don't spend a second credit while Amazon has an unfinished job,
                # or while authentication, budget or API availability is unclear.
                return fallback, False
            content = payload['content']
            name = self.name_value(content.get('name'))
            hosts = {'amazon.de'} if source == 'amazon' else {'idealo.de'}
            link = content.get('url', '')
            if not self.approved_url(link, hosts):
                link = ''
            label = 'Kwery/Amazon' if source == 'amazon' else 'Kwery/idealo'
            result = dict(name=name, name_source=label, name_source_url=link,
                          source=label, source_url=link, kwery_source=label,
                          kwery_url=link, kwery_gtin=content.get('gtin'))
            fields = {
                'product_id': 'product_id', 'brand': 'brand_name', 'manufacturer': 'manufacturer',
                'description': 'description', 'ingredients': 'ingredients', 'categories': 'categories',
                'product_type': 'product_type', 'weight': 'weight', 'dimensions': 'dimensions',
                'variant': 'variant', 'model_number': 'model_number',
                'important_information': 'important_information', 'features': 'features',
                'specs': 'specs', 'product_details': 'product_details', 'product_overview': 'product_overview',
                'bullet_text': 'bullet_text', 'color': 'color', 'material': 'material', 'rating': 'rating',
                'rating_count': 'rating_count', 'currency': 'currency',
            }
            result.update({'kwery_' + k: content[v] for k, v in fields.items() if v in content})
            if not result.get('kwery_description') and content.get('description_text'):
                result['kwery_description'] = content['description_text']
            if not result.get('kwery_categories') and content.get('category'):
                result['kwery_categories'] = content['category']
            buybox = content.get('buybox')
            result['kwery_price'] = (buybox.get('price') if source == 'amazon' and isinstance(buybox, dict)
                                     else content.get('price_min'))
            result.update(kwery_trust_score=payload.get('trust_score'), kwery_identity=payload.get('identity'),
                          kwery_observed_at=payload.get('observed_at'))
            if content.get('brand_name'):
                result['brand'] = text_value(content['brand_name'])
            urls = content.get('image_urls') or []
            if not isinstance(urls, list):
                urls = []
            urls = [content.get('image_url')] + urls
            urls = list(dict.fromkeys(u for u in urls if isinstance(u, str) and
                                      self.approved_url(u, KWERY_IMAGE_HOSTS)))
            if urls:
                result['kwery_image_urls'] = urls[:10]
            result = {k: v for k, v in result.items() if v is not None and v != ''}
            logging.info('EAN %s: %s GTIN-Treffer %s, %d Bild-URLs', ean, label, name, len(urls))
            image = self.cache_image(ean, urls[:5], replace_image,
                                     approved_hosts=KWERY_IMAGE_HOSTS) if download_image else ''
            if image:
                result.update(self.image_metadata(label, link, image))
            if image or not download_image:
                return result, bool(image)
            if not fallback:
                fallback = result
            logging.info('EAN %s: %s ohne nutzbares Bild, nächste Quelle', ean, label)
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
                            if not self.structured_matches(variant, ean):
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
                    try:
                        document = BeautifulSoup(raw, 'lxml')
                    except FeatureNotFound:
                        document = BeautifulSoup(raw, 'html.parser')
                    # The relaxed check is permitted only on identifiable product
                    # pages, not search/category/home pages returned by Brave.
                    path = product_link.path.lower()
                    product_marker = document.select_one(
                        'meta[property="og:type"][content="product"], [itemtype$="/Product"], '
                        '#productTitle, #landingImage, form[action*="/cart/add"]')
                    known_path = bool(re.search(r'/(?:products?|p|dp|offersofproduct)/[^/]+', path))
                    listing = (not path.strip('/') or bool(re.search(
                        r'/(?:search|collections|categories|category|s)(?:/|$)|mainsearch', path)))
                    is_detail = not listing and (known_path or product_marker is not None)
                    products = list(self.verified_products(document, ean, detail=True,
                                                          source='Websuche', allow_substring=is_detail))
                for product in products:
                    name = self.name_value(product.get('name'))
                    if not name:
                        continue
                    brand = product.get('brand')
                    evidence_source = 'Websuche (EAN-Teilstring)' if product.get('_substring_match') else 'Websuche'
                    data = dict(name=name, name_source=evidence_source, name_source_url=link,
                                source=evidence_source, source_url=link,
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
                        return {**data, **fallback, **self.image_metadata(evidence_source, link, saved)}, True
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
                    if not self.structured_matches(variant, ean):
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
