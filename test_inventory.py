import json
import queue
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from app import App
from images import Images
from interfaces import Interfaces
from store import Store
from uart import Frames, decode_scan


EAN = '4006381333931'


class InventoryUpgradeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.images = Images(self.path / 'images', shops=False)
        self.images.lookup = Mock(return_value={})

    def setup_store(self):
        store = Store(self.path / 'stock.sqlite3')
        self.addCleanup(store.db.close)
        return store

    def test_migration_and_category_deletion_preserve_dates(self):
        with sqlite3.connect(self.path / 'stock.sqlite3') as db:
            db.execute('CREATE TABLE inventory(ean TEXT PRIMARY KEY, quantity INTEGER)')
            db.execute('INSERT INTO inventory VALUES (?, 2)', (EAN,))
        store = self.setup_store()
        self.assertEqual(store.items(), [(EAN, 2)])
        store.save_category('Keller')
        category = store.categories()[1]['id']
        store.change(EAN, 'in', category, '2027-01-15')
        store.change(EAN, 'in', category, '2027-02-15')
        self.assertEqual(store.change(EAN, 'out', category, '2027-02-15'), (1, True))
        store.delete_category(category)
        self.assertEqual(store.lots(EAN, 1), [
            {'best_before': '2027-01-15', 'quantity': 1},
            {'best_before': None, 'quantity': 2},
        ])
        store.set_best_before(EAN, 1, None, '2027-01-15')
        self.assertEqual(store.lots(EAN, 1)[0]['quantity'], 2)
        self.assertEqual(self.setup_store().items(), [(EAN, 3)])

    def test_category_touch_workflow(self):
        store = self.setup_store()
        store.save_metadata(EAN, {'source': 'Test', 'name': 'Testprodukt'})
        app = App(store, self.images, queue.Queue())
        self.addCleanup(app.pool.shutdown)
        app.tap(160, 440)   # Einstellungen
        app.tap(160, 110)   # Kategorien
        app.tap(160, 82)    # Neue Kategorie
        app.tap(23, 195)    # Q
        app.tap(235, 447)   # Speichern
        self.assertEqual(store.categories()[1]['name'], 'Q')
        app.tap(160, 440)   # Einstellungen
        app.tap(160, 440)   # Hauptmenü
        app.tap(160, 108)   # Check-in
        app.tap(160, 102)   # Kategorie wählen
        app.tap(160, 200)   # Q
        app.handle('scan', (']d2010' + EAN + '15270214', app.since))
        self.assertEqual(store.inventory()[0]['category'], 'Q')
        self.assertEqual(store.inventory()[0]['lots'][0]['best_before'], '2027-02-14')
        app.tap(160, 440)   # Hauptmenü
        app.tap(160, 350)   # Verwaltung
        app.tap(280, 160)   # +
        self.assertEqual(store.items(), [(EAN, 2)])
        app.tap(231, 160)   # -
        app.tap(120, 160)   # Produkt
        app.tap(240, 339)   # MHD
        self.assertEqual(app.screen, 'lots')
        self.assertEqual(store.lots(EAN, app.selected[1]), [{'best_before': None, 'quantity': 1}])

    def test_default_category_persists_and_session_switch_is_temporary(self):
        store = self.setup_store()
        store.save_category('Keller')
        store.save_metadata(EAN, {'source': 'Test', 'name': 'Testprodukt'})
        category = store.categories()[1]['id']
        app = App(store, self.images, queue.Queue())
        self.addCleanup(app.pool.shutdown)

        app.tap(160, 440)  # Einstellungen
        app.tap(160, 190)  # Standardkategorie
        app.tap(160, 200)  # Keller
        self.assertEqual(app.screen, 'settings')
        self.assertEqual(self.setup_store().default_category(), category)

        app.tap(160, 440)
        app.tap(160, 108)  # Check-in
        self.assertEqual(app.scan_category, category)
        app.handle('scan', (EAN, app.since))
        self.assertEqual(store.inventory()[0]['category_id'], category)
        app.tap(160, 103)  # Kategorie für diese Sitzung wechseln
        app.tap(160, 148)  # Ohne Kategorie
        self.assertEqual(app.scan_category, 1)
        app.tap(160, 440)
        app.tap(160, 212)  # Check-out beginnt wieder in Keller
        self.assertEqual(app.scan_category, category)
        app.handle('scan', (EAN, app.since))
        self.assertEqual(store.items(), [])

        store.save_category('Speisekammer', category)
        self.assertEqual(store.default_category(), category)
        store.delete_category(category)
        self.assertEqual(self.setup_store().default_category(), 1)

    def test_uart_frames_and_gs1(self):
        frames = Frames()
        self.assertEqual(frames.feed(b'40063813', 1), [])
        results = frames.feed(b'33931\r\n]d2010' + EAN.encode() + b'10LOT\x1d15270200\r', 2)
        self.assertEqual(results[0], (EAN, 1))
        self.assertEqual(decode_scan(results[1][0]), ('0' + EAN, '2027-02-28'))
        self.assertEqual(decode_scan(']d2010' + EAN + '17270214'), ('0' + EAN, None))

    def test_product_source_order_and_verified_fallback(self):
        images = Images(self.path / 'images')
        response = Mock(status_code=200)
        response.json.return_value = {'product': {'code': EAN, 'product_name_de': 'Penne', 'shelf_life_days': 365}}
        with patch.object(images.session, 'get', return_value=response), patch.object(images, 'shop_lookup', return_value=({}, False)) as shop:
            data = images.lookup(EAN)
            self.assertEqual((data['name'], data['source'], data['shelf_life_days']),
                             ('Penne', 'Open Food Facts', 365))
            shop.assert_called_once_with(EAN, False)
        response.status_code = 404
        response.json.return_value = {}
        page = ('<script type="application/ld+json">'
                '[{"@type":"Product","name":"Falsches Produkt","gtin13":"3017620422003"},'
                '{"@type":"Product","name":"Passender Treffer","gtin13":"' + EAN + '"}]</script>')
        with patch.object(images.session, 'get', return_value=response), patch.object(
                images, 'download', return_value=page.encode()):
            data = images.lookup(EAN)
            self.assertEqual((data['name'], data['source']), ('Passender Treffer', 'Amazon'))

    def test_cached_shop_image_is_not_replaced_by_food_facts(self):
        images = Images(self.path / 'images')
        def shop(ean, replace_image=False):
            (images.root / (ean + '.jpg')).write_bytes(b'shop image')
            return {'name': 'Penne', 'image_source': 'idealo'}, True
        response = Mock(status_code=200)
        response.json.return_value = {'product': {'image_front_url': 'https://example.org/photo.jpg'}}
        with patch.object(images, 'shop_lookup', side_effect=shop), patch.object(
                images.session, 'get', return_value=response), patch.object(images, 'download') as download:
            self.assertEqual(images.lookup(EAN)['name'], 'Penne')
            download.assert_not_called()

    def test_rest_uses_committed_stock_and_bearer_auth(self):
        store = self.setup_store()
        interfaces = Interfaces({'rest': {'enabled': True, 'port': 0, 'token': 'test-token'}},
                                store, self.images.root)
        self.addCleanup(interfaces.close)
        port = interfaces.rest.server.server_port
        url = f'http://127.0.0.1:{port}/api/v1/inventory'
        with self.assertRaises(HTTPError) as error:
            urlopen(url, timeout=2)
        self.assertEqual(error.exception.code, 401)
        req = Request(url, headers={'Authorization': 'Bearer test-token'})
        store.change(EAN, 'in')
        interfaces.refresh()
        with urlopen(req, timeout=2) as response:
            data = json.load(response)
        self.assertEqual(data['total_quantity'], 1)
        self.assertEqual(data['items'][0]['ean'], EAN)


if __name__ == '__main__':
    unittest.main()
