import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests
from bs4 import BeautifulSoup
from PIL import Image

from images import Images, valid_product_name, read_kwery_usage
from store import Store

EAN = '8801047221432'
WRONG = '4006381333931'
PHOTO = 'https://example.org/nori.jpg'


def html(value):
    return BeautifulSoup(value, 'html.parser')


def jpeg():
    buffer = io.BytesIO()
    Image.new('RGB', (40, 40), 'green').save(buffer, 'JPEG')
    return buffer.getvalue()


class ProductLookupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.images = Images(Path(tmp.name) / 'images')
        self.image = self.images.root / (EAN + '.jpg')

    def food(self, **product):
        response = Mock(status_code=200)
        response.json.return_value = {'product': {'code': EAN, **product}}
        return patch.object(self.images.session, 'get', return_value=response)

    def test_kaufland_detail_html_and_source_separation(self):
        def page(url):
            if '/s/?search_value=' in url:
                return html('<a href="/product/377633464/">Nori</a>')
            if '/product/377633464/' in url:
                return html('<h1>Gerösteter Nori Snack 3,5g</h1>'
                            '<dl><dt>EAN</dt><dd>' + EAN + '</dd></dl>'
                            '<meta property="og:image" content="' + PHOTO + '">')
            return html('<input value="' + EAN + '"><h1>Falsches Produkt</h1>')

        with patch.object(self.images, 'page', side_effect=page), \
                patch.object(self.images, 'download', return_value=jpeg()), \
                self.food(product_name_de='Anderer Name', quantity='3.5 g',
                          ingredients_text_de='Seetang, Salz', image_front_url='https://example.org/wrong.jpg'):
            result = self.images.lookup(EAN, replace_image=True)
        self.assertEqual(result['name'], 'Gerösteter Nori Snack 3,5g')
        self.assertEqual(result['name_source'], 'Kaufland')
        self.assertEqual(result['image_source'], 'Kaufland')
        self.assertEqual(result['image_url'], PHOTO)
        self.assertEqual(result['food_source'], 'Open Food Facts')
        self.assertEqual(result['ingredients'], 'Seetang, Salz')
        self.assertTrue(self.image.is_file())

    def test_shop_search_prefers_ean13_and_retries_upc_after_unverified_links(self):
        upc = '084909011725'
        calls = []

        def page(url):
            calls.append(url)
            if 'idealo.de' in url and url.endswith('0' + upc):
                return html('<a href="/preisvergleich/OffersOfProduct/123.html">Other</a>')
            if 'idealo.de' in url and url.endswith('=' + upc):
                return html('<div data-ean="' + upc + '"><h2>Sesam</h2>'
                            '<img src="' + PHOTO + '"></div>')
            return html('')

        with patch.object(self.images, 'page', side_effect=page), \
                patch.object(self.images, 'download', return_value=jpeg()):
            data, saved = self.images.shop_lookup(upc)
        self.assertTrue(saved)
        self.assertEqual(data['name'], 'Sesam')
        self.assertIn('amazon.de', calls[0])
        self.assertTrue(calls[0].endswith('0' + upc))
        idealo_calls = [url for url in calls if 'idealo.de' in url]
        self.assertTrue(idealo_calls[0].endswith('0' + upc))
        self.assertTrue(idealo_calls[2].endswith('=' + upc))
        self.assertTrue((self.images.root / (upc + '.jpg')).is_file())

    def test_shop_search_stops_on_forbidden(self):
        upc = '084909011725'
        calls = []

        def page(url):
            calls.append(url)
            response = requests.Response()
            response.status_code = 403
            raise requests.HTTPError(response=response)

        with patch.object(self.images, 'page', side_effect=page), \
                patch.object(self.images, 'shopify_products', return_value=[]):
            self.images.shop_lookup(upc)
        self.assertEqual(len(calls), 4)
        self.assertTrue(all(url.endswith('0' + upc) for url in calls))

    def test_shopify_uses_upc_and_checks_variant_barcode(self):
        upc = '084909011725'

        def download(url, limit):
            if '/search/suggest.json?' in url:
                products = ([{'handle': 'sesame'}] if 'q=0' + upc in url else [])
                return json.dumps({'resources': {'results': {'products': products}}}).encode()
            return json.dumps({'title': 'Weisse Sesamsamen 227 g', 'vendor': 'COCK',
                               'variants': [{'barcode': '0' + upc}],
                               'featured_image': PHOTO}).encode()

        with patch.object(self.images, 'download', side_effect=download):
            matches = list(self.images.shopify_products('https://example.org', upc))
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0][0]['name'], 'Weisse Sesamsamen 227 g')
        self.assertEqual(matches[0][2], [PHOTO])

    def test_shopify_rejects_unrelated_search_result(self):
        def download(url, limit):
            data = ({'resources': {'results': {'products': [{'handle': 'wrong'}]}}}
                    if '/search/suggest.json?' in url else
                    {'title': 'Unrelated', 'variants': [{'barcode': WRONG}], 'images': [PHOTO]})
            return json.dumps(data).encode()

        with patch.object(self.images, 'download', side_effect=download):
            self.assertEqual(list(self.images.shopify_products('https://example.org', EAN)), [])

    def test_direct_tavato_fallback(self):
        def page(url):
            if url == 'https://www.tavato.de/p/' + EAN:
                return html('<h1>Gerösteter Seetang, 20 g</h1>'
                            '<h3>EAN: ' + EAN + '</h3>'
                            '<meta property="og:image" content="' + PHOTO + '">')
            raise requests.HTTPError('403')
        with patch.object(self.images, 'page', side_effect=page), \
                patch.object(self.images, 'download', return_value=jpeg()), \
                self.food(product_name='Wodorosty morskie nori'):
            result = self.images.lookup(EAN, replace_image=True)
        self.assertEqual(result['name_source'], 'Tavato')
        self.assertEqual(result['image_source'], 'Tavato')
        self.assertEqual(result['name'], 'Gerösteter Seetang, 20 g')

    def test_amazon_title_precedes_cart_controls(self):
        page = html('<span itemprop="name">Hinzufügen zum Einkaufswagen...</span>'
                    '<h1><span id="productTitle">Nori Snack</span></h1>'
                    '<div>UPC: ' + EAN + '</div>')
        product = self.images.html_product(page, EAN, detail=True)
        self.assertEqual(product['name'], 'Nori Snack')
        self.assertEqual(valid_product_name('Hinzufügen zum Einkaufswagen...'), '')

    def test_wrong_code_and_echoed_query_are_rejected(self):
        page = html('<input value="' + EAN + '"><h1>Falsches Produkt</h1>'
                    '<meta property="og:image" content="' + PHOTO + '">'
                    '<dl><dt>EAN</dt><dd>' + WRONG + '</dd></dl>')
        self.assertEqual(list(self.images.verified_products(page, EAN, detail=True)), [])
        page = html('<h1>Falsches Produkt</h1><input value="' + EAN + '">')
        self.assertEqual(list(self.images.verified_products(page, EAN, detail=True)), [])

    def test_detail_substring_is_indirect_and_search_echo_is_rejected(self):
        ean = '4316734073996'
        head = '<h1 id="productTitle">Ricefield Reisbandnudeln</h1><img id="landingImage" src="' + PHOTO + '">'
        page = html(head + '<p>Artikelnummer: 04316734073996</p>')
        result = list(self.images.verified_products(page, ean, detail=True, source='Amazon'))
        self.assertTrue(result[0]['_substring_match'])
        self.assertEqual(result[0]['image'], [PHOTO])
        self.assertEqual(list(self.images.verified_products(page, ean, source='Amazon')), [])
        for extra in ('<input value="' + ean + '">',
                      '<form><span>' + ean + '</span></form>',
                      '<a href="/s?k=' + ean + '">Suche</a>',
                      '<p>' + ean + '</p><p>EAN: ' + WRONG + '</p>',
                      '<p>' + ean + '</p><script type="application/ld+json">'
                      '{"@type":"Product","gtin13":"' + WRONG + '"}</script>'):
            self.assertEqual(list(self.images.verified_products(html(head + extra), ean,
                                                                 detail=True, source='Amazon')), [])
        data_page = html(head + '<div data-product-code="prefix-' + ean + '-suffix"></div>')
        self.assertTrue(list(self.images.verified_products(data_page, ean, detail=True,
                                                           source='Amazon'))[0]['_substring_match'])

    def test_common_structured_gtin_validation(self):
        ean = '4316734073996'
        for product in ({'gtin14': '04316734073996'},
                        {'EAN': ean},
                        {'global_trade_identification_number': '04316734073996'},
                        {'specs': [{'name': 'Global Trade Identification Number', 'value': '04316734073996'}]},
                        {'barcode': '0' + ean}):
            self.assertTrue(self.images.structured_matches(product, ean))
        self.assertFalse(self.images.structured_matches({'gtin': ean, 'ean': WRONG}, ean))
        self.assertFalse(self.images.structured_matches({'query': {'gtin': ean}}, ean))
        self.assertFalse(self.images.structured_matches({'gtin14': '14316734073996'}, ean))
        self.assertFalse(self.images.structured_matches({'description': ean}, ean))

    def test_substring_fallback_tavato_and_web_product_only(self):
        ean = '4316734073996'
        page = html('<h1>Reisbandnudeln</h1><p>Artikelnummer: 04316734073996</p>'
                    '<meta property="og:image" content="' + PHOTO + '">')
        self.assertTrue(list(self.images.verified_products(page, ean, detail=True,
                                                           source='Tavato'))[0]['_substring_match'])
        self.assertTrue(list(self.images.verified_products(page, ean, detail=True,
                                                           source='Websuche', allow_substring=True))[0]['_substring_match'])
        self.assertEqual(list(self.images.verified_products(page, ean, detail=True,
                                                            source='Websuche', allow_substring=False)), [])

    def test_amazon_full_gtin_label_and_leading_zero(self):
        ean = '4316734073996'
        page = html('<h1 id="productTitle">Ricefield Reisbandnudeln</h1>'
                    '<img id="landingImage" src="' + PHOTO + '">'
                    '<table><tr><th>Hersteller</th><td>RICEFIELD</td></tr>'
                    '<tr><th class="a-color-secondary a-size-base voyager-ns-desktop-table-label">'
                    ' Global Trade Identification Number </th>'
                    '<td class="a-size-base voyager-ns-desktop-table-value"> 04316734073996 </td></tr>'
                    '<tr><th>Ursprungsland</th><td>Vietnam</td></tr></table>')
        self.assertIn('04316734073996', self.images.labelled_codes(page))
        result = self.images.html_product(page, ean, detail=True)
        self.assertEqual(result['name'], 'Ricefield Reisbandnudeln')
        self.assertEqual(result['image'], [PHOTO])
        self.assertIsNone(self.images.html_product(page, EAN, detail=True))

    def test_amazon_card_with_labelled_upc_is_used_directly(self):
        page = html('<div data-component-type="s-search-result">'
                    '<a href="/dp/B123456789"><h2>Reisbandnudeln</h2></a>'
                    '<span>EAN: ' + EAN + '</span>'
                    '<img class="s-image" src="' + PHOTO + '"></div>')
        with patch.object(self.images, 'page', return_value=page) as load, \
                patch.object(self.images, 'download', return_value=jpeg()):
            results = list(self.images.verified_products(
                page, EAN, host='https://www.amazon.de', source='Amazon'))
        self.assertEqual(results[0]['name'], 'Reisbandnudeln')
        self.assertEqual(results[0]['image'], [PHOTO])
        self.assertEqual(results[0]['_link'], 'https://www.amazon.de/dp/B123456789')
        load.assert_not_called()

    def test_ranking_prefers_matching_code_and_product_heading(self):
        page = html('<a href="/preisvergleich/OffersOfProduct/1.html">Navigation</a>'
                    '<h2><a href="/preisvergleich/OffersOfProduct/2.html">Titel</a></h2>'
                    '<article><a href="/preisvergleich/OffersOfProduct/3.html">Treffer</a>'
                    '<span>EAN: ' + EAN + '</span></article>')
        links = self.images.ranked_links(page, EAN, 'https://www.idealo.de', 'idealo')
        self.assertTrue(links[0].endswith('/3.html'))
        self.assertTrue(links[1].endswith('/2.html'))

    def test_third_detail_page_can_supply_image(self):
        def page(url):
            if 'MainSearchProductCategory' in url:
                return html(''.join('<a href="/preisvergleich/OffersOfProduct/%d.html">Artikel</a>' % i
                                    for i in range(1, 7)))
            if url.endswith('/3.html'):
                return html('<h1>Reisbandnudeln</h1><p>EAN: ' + EAN + '</p>'
                            '<meta property="og:image" content="' + PHOTO + '">')
            return html('<h1>Anderer Artikel</h1>')
        with patch.object(self.images, 'page', side_effect=page) as load, \
                patch.object(self.images, 'download', return_value=jpeg()):
            result, saved = self.images.shop_lookup(EAN)
        self.assertTrue(saved)
        self.assertEqual(result['image_url'], PHOTO)
        self.assertEqual(load.call_count, 4)

    def test_incomplete_shop_result_schedules_retry(self):
        def shop(ean, replace_image):
            self.images.note_pause(2000)
            return {}, False
        with patch('images.time.time', return_value=1000), \
                patch.object(self.images, 'shop_lookup', side_effect=shop), \
                self.food(product_name_de='Reisbandnudeln'):
            result = self.images.lookup(EAN, replace_image=True)
        self.assertEqual(result['_lookup_retry_at'], 2005)

    def test_web_search_verifies_product_and_uses_merchant_image(self):
        images = Images(self.images.root, web_search={'enabled': True, 'api_key': 'test'})
        link = 'https://www.cocowoods.cz/de/nudeln/'
        photo = 'https://cdn.myshoptet.com/nudeln.jpg'

        def download(url, limit, **kwargs):
            if url == link:
                return ('<h1>Reisbandnudeln 400 g</h1><p>EAN: ' + EAN +
                        '</p><meta property="og:image" content="' + photo + '">').encode()
            self.assertEqual(url, photo)
            return jpeg()

        with patch.object(images, 'web_results', return_value=[link]), \
                patch.object(images, 'download', side_effect=download):
            result, saved = images.web_lookup(EAN, True)
        self.assertTrue(saved)
        self.assertEqual(result['image_source'], 'Websuche')
        self.assertEqual(result['image_source_url'], link)
        self.assertEqual(result['image_url'], photo)

    def test_web_search_rejects_unverified_and_unknown_addresses(self):
        images = Images(self.images.root, web_search={'enabled': True, 'api_key': 'test'})
        self.assertFalse(images.approved_url('https://127.0.0.1/test', images.web_hosts))
        self.assertFalse(images.approved_url('https://chao-asia.de.evil.test/', images.web_hosts))
        self.assertFalse(images.approved_url('https://chao-asia.de@evil.test/', images.web_hosts))
        with patch.object(images, 'web_results', return_value=['https://chao-asia.de/test']), \
                patch.object(images, 'download', return_value=b'<h1>Other item</h1>'):
            self.assertEqual(images.web_lookup(EAN), ({}, False))

    def test_web_search_monthly_limit_is_persistent(self):
        config = {'enabled': True, 'api_key': 'test', 'monthly_limit': 1}
        first = Images(self.images.root, web_search=config)
        self.assertTrue(first.reserve_web_query())
        second = Images(self.images.root, web_search=config)
        self.assertFalse(second.reserve_web_query())

    def test_kwery_amazon_first_and_idealo_only_after_miss(self):
        images = Images(self.images.root, kwery={'enabled': True, 'api_key': 'test'})
        content = {'gtin': EAN, 'name': 'Nori', 'url': 'https://www.idealo.de/preisvergleich/OffersOfProduct/123',
                   'manufacturer': 'Beispiel', 'specs': [{'name': 'Gewicht', 'value': '20 g'}],
                   'image_url': 'https://cdn.idealo.com/nori.jpg'}
        with patch.object(images, 'kwery_job', side_effect=[('miss', {}), ('found', {'content': content})]) as job, \
                patch.object(images, 'download', return_value=jpeg()):
            result, saved = images.kwery_lookup(EAN)
        self.assertTrue(saved)
        self.assertEqual([c.args[0] for c in job.call_args_list], ['amazon', 'idealo'])
        self.assertEqual(result['kwery_manufacturer'], 'Beispiel')
        self.assertEqual(result['kwery_specs'][0]['value'], '20 g')
        with patch.object(images, 'kwery_job', return_value=('found', {'content': content})) as job:
            images.kwery_lookup(EAN, download_image=False)
        job.assert_called_once_with('amazon', EAN)

    def test_lookup_order_kwery_between_primary_and_other_shops(self):
        images = Images(self.images.root, kwery={'enabled': True, 'api_key': 'test'},
                        web_search={'enabled': True, 'api_key': 'test'})
        calls = []

        def shop(ean, replace_image=False, *, stage='all'):
            calls.append(stage)
            if stage == 'primary':
                return {}, False
            return {'name': 'Nori', 'image_source': 'Kaufland', 'image_url': PHOTO}, True

        def kwery(ean, replace_image=False, download_image=True):
            calls.append('kwery')
            return {'name': 'Nori (Kwery)', 'kwery_manufacturer': 'Hersteller'}, False

        with patch.object(images, 'shop_lookup', side_effect=shop), \
                patch.object(images, 'kwery_lookup', side_effect=kwery), \
                patch.object(images, 'web_lookup') as web, \
                patch.object(images, 'food_lookup', return_value={}):
            result = images.lookup(EAN)
        self.assertEqual(calls, ['primary', 'kwery', 'other'])
        self.assertEqual(result['name'], 'Nori (Kwery)')
        self.assertEqual(result['image_source'], 'Kaufland')
        self.assertEqual(result['kwery_manufacturer'], 'Hersteller')
        web.assert_not_called()

    def test_kwery_idealo_after_amazon_name_without_image(self):
        images = Images(self.images.root, kwery={'enabled': True, 'api_key': 'test'})
        amazon = {'content': {'gtin': EAN, 'name': 'Nori Amazon'}}
        idealo = {'content': {'gtin': EAN, 'name': 'Nori Idealo',
                              'image_url': 'https://cdn.idealo.com/nori.jpg'}}
        with patch.object(images, 'kwery_job', side_effect=[('found', amazon), ('found', idealo)]) as job, \
                patch.object(images, 'download', return_value=jpeg()):
            result, saved = images.kwery_lookup(EAN)
        self.assertTrue(saved)
        self.assertEqual(result['image_source'], 'Kwery/idealo')
        self.assertEqual([c.args[0] for c in job.call_args_list], ['amazon', 'idealo'])

    def test_kwery_credit_limit_and_positive_cache_survive_restart(self):
        config = {'enabled': True, 'api_key': 'test', 'credit_limit': 1}
        first = Images(self.images.root, kwery=config)
        self.assertTrue(first.kwery_reserve())
        first.kwery_save('amazon', EAN, 'found', {'content': {'name': 'Nori'}})
        second = Images(self.images.root, kwery=config)
        self.assertFalse(second.kwery_reserve())
        self.assertEqual(second.kwery_cached('amazon', EAN)[0], 'found')

    def test_kwery_http_counter_separate_from_credit_reservations(self):
        config = {'enabled': True, 'api_key': 'test'}
        images = Images(self.images.root, kwery=config)
        response = Mock(status_code=200)
        with patch.object(images.session, 'post', return_value=response), \
                patch.object(images.session, 'get', return_value=response):
            self.assertTrue(images.kwery_reserve())
            images.request('https://api.kwery.co/job', method='POST')
            images.request('https://api.kwery.co/job/abc')
            images.request('https://example.org/photo')
        second = Images(self.images.root, kwery=config)
        status = read_kwery_usage(second.rate_db)
        self.assertEqual(status['data_calls'], 2)
        self.assertEqual(status['jobs'], 1)
        self.assertEqual(status['reserved'], 1)
        self.assertEqual(status['balance_calls'], 0)

    def test_kwery_balance_uses_separate_token_and_keeps_last_good_value(self):
        config = {'enabled': True, 'api_key': 'data-key',
                  'dashboard_session_jwt': 'dashboard-token', 'balance_interval_seconds': 3600}
        images = Images(self.images.root, kwery=config)
        response = Mock(status_code=200)
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.json.return_value = {'balance': 999.75, 'used': .25, 'included': 1000}
        with patch('images.time.time', return_value=1000), \
                patch.object(images.session, 'get', return_value=response) as get:
            images.kwery_balance_check()
            images.kwery_balance_check()
        get.assert_called_once()
        self.assertEqual(get.call_args.kwargs['headers']['Authorization'], 'Bearer dashboard-token')
        self.assertEqual(get.call_args.args[0], 'https://api.kwery.co/v1/account/credits')
        status = read_kwery_usage(images.rate_db)
        self.assertEqual(status['balance'], 999.75)
        self.assertEqual(status['balance_calls'], 1)
        self.assertEqual(status['data_calls'], 0)
        self.assertEqual(status['reserved'], 0)
        response.status_code = 401
        with patch('images.time.time', return_value=4600), \
                patch.object(images.session, 'get', return_value=response):
            images.kwery_balance_check()
        status = read_kwery_usage(images.rate_db)
        self.assertEqual(status['balance'], 999.75)
        self.assertEqual(status['balance_at'], 1000)
        self.assertEqual(status['balance_calls'], 2)
        self.assertTrue(images.kwery_balance_disabled)
        self.assertFalse(images.kwery_balance_due())

    def test_kwery_finished_status_downloads_existing_job(self):
        images = Images(self.images.root, kwery={'enabled': True, 'api_key': 'test'})
        images.kwery_reserve()
        images.kwery_save('idealo', EAN, 'pending', {'job_id': 'abc', 'created': 1000})
        status = {'error': False, 'job': {'_id': 'abc', 'status': 'finished', 'credits_charged': 1}}
        result = {'results': [{'query': {'source': 'idealo', 'country': 'de', 'key': 'gtin', 'value': EAN},
                               'success': True, 'content': {'gtin': EAN, 'name': 'Nori'},
                               'trust': {'components': {'identity': .7}}}]}
        responses = []
        for body in (status, result):
            r = Mock(status_code=200)
            r.__enter__ = Mock(return_value=r)
            r.__exit__ = Mock(return_value=False)
            r.json.return_value = body
            responses.append(r)
        with patch('images.time.time', return_value=1001), \
                patch.object(images, 'request', side_effect=responses) as req:
            state, data = images.kwery_job('idealo', EAN)
        self.assertEqual(state, 'found')
        self.assertEqual(data['content']['name'], 'Nori')
        self.assertTrue(req.call_args_list[1].args[0].endswith('/abc/download'))
        self.assertEqual(read_kwery_usage(images.rate_db)['jobs'], 1)

    def test_kwery_rejects_mismatched_gtin_even_with_high_identity(self):
        images = Images(self.images.root, kwery={'enabled': True, 'api_key': 'test'})
        r = Mock(status_code=200)
        r.__enter__ = Mock(return_value=r)
        r.__exit__ = Mock(return_value=False)
        r.json.return_value = {'results': [{'query': {'source': 'amazon', 'country': 'de',
            'key': 'gtin', 'value': EAN}, 'success': True, 'content': {'gtin': WRONG, 'name': 'Nori'},
            'trust': {'components': {'identity': 1}}}]}
        with patch.object(images, 'request', return_value=r):
            self.assertEqual(images.kwery_job('amazon', EAN)[0], 'miss')
        self.assertIn('GTIN weicht ab', images.kwery_cached('amazon', EAN)[1]['reason'])

    def test_http_debug_logs_json_and_masks_credentials(self):
        images = Images(self.images.root, kwery={'enabled': True, 'api_key': 'private-api-key'},
                        http_debug=True)
        response = requests.Response()
        response.status_code = 200
        response.url = 'https://api.kwery.co/job'
        response.headers['Content-Type'] = 'application/json'
        response.headers['Set-Cookie'] = 'session=secret-cookie'
        response._content = json.dumps({'results': [{'name': 'Nori', 'gtin': EAN}],
                                       'token': 'server-token', 'echo': 'private-api-key'}).encode()
        with patch.object(images.session, 'post', return_value=response), \
                self.assertLogs(level='INFO') as logs:
            images.request('https://api.kwery.co/job', method='POST',
                           headers={'Authorization': 'Bearer private-api-key'},
                           json={'key': 'gtin', 'values': [EAN]})
        output = '\n'.join(logs.output)
        self.assertIn('HTTP-DEBUG', output)
        self.assertIn('RESPONSE JSON', output)
        self.assertIn('"key":"gtin"', output)
        self.assertIn(EAN, output)
        self.assertIn('Nori', output)
        for secret in ('private-api-key', 'secret-cookie', 'server-token'):
            self.assertNotIn(secret, output)

    def test_verified_search_card(self):
        page = html('<div data-ean="' + EAN + '"><h2>Nori</h2>'
                    '<img src="' + PHOTO + '"></div>')
        self.assertEqual(list(self.images.verified_products(page, EAN))[0]['name'], 'Nori')

    def test_cached_image_does_not_skip_name_lookup(self):
        self.image.write_bytes(b'old')
        with patch.object(self.images, 'shop_lookup', return_value=(
                {'name': 'Nori', 'name_source': 'Amazon'}, False)) as shop, self.food(quantity='3.5 g'):
            result = self.images.lookup(EAN)
        shop.assert_called_once_with(EAN, False)
        self.assertEqual(result['name'], 'Nori')
        self.assertEqual(self.image.read_bytes(), b'old')
        self.assertNotIn('image_source', result)

    def test_failed_refresh_keeps_old_image_and_provenance(self):
        self.image.write_bytes(b'old')
        with patch.object(self.images, 'page', return_value=html('')), \
                patch.object(self.images, 'download', side_effect=requests.ConnectionError), \
                self.food(product_name='Nori', image_front_url=PHOTO):
            result = self.images.lookup(EAN, replace_image=True)
        self.assertEqual(self.image.read_bytes(), b'old')
        self.assertNotIn('image_source', result)

    def test_manual_image_is_never_replaced(self):
        manual = self.images.root / (EAN + '.manual.jpg')
        manual.write_bytes(b'own photo')
        with patch.object(self.images, 'page', return_value=html('')), \
                patch.object(self.images, 'download') as download, \
                self.food(product_name_en='Seaweed', image_front_url=PHOTO):
            result = self.images.lookup(EAN, replace_image=True)
        download.assert_not_called()
        self.assertEqual(result['name'], 'Seaweed')
        self.assertEqual(result['image_source'], 'Manuell')
        self.assertEqual(manual.read_bytes(), b'own photo')

    def test_food_without_name_still_supplies_metadata(self):
        with patch.object(self.images, 'shop_lookup', return_value=({}, False)), \
                self.food(quantity='3.5 g', ingredients_text_de='Seetang'):
            result = self.images.lookup(EAN)
        self.assertEqual(result['package_size'], '3.5 g')
        self.assertNotIn('name', result)

    def test_partial_refresh_does_not_change_old_name_source(self):
        store = Store(self.images.root.parent / 'test.sqlite3')
        self.addCleanup(store.db.close)
        store.save_metadata(EAN, {'name': 'Nori', 'name_source': 'Amazon', 'source': 'Amazon',
                                  'image_source': 'Kaufland', 'image_url': PHOTO})
        store.save_metadata(EAN, {'source': 'Open Food Facts', 'package_size': '3.5 g'})
        data = store.product(EAN)
        self.assertEqual(data['name_source'], 'Amazon')
        self.assertEqual(data['source'], 'Amazon')
        self.assertEqual(data['image_url'], PHOTO)


if __name__ == '__main__':
    unittest.main()
