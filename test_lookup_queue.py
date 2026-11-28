"""Offline regression tests for shared lookup scheduling and provider limits."""
import queue
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from app import App
from images import Images, LookupCancelled, ProviderPaused
from store import Store

EAN = '4006381333931'
OTHER = '8801047221432'
THIRD = '084909011725'


class SharedQueueTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.scanner = Store(self.root / 'inventory.sqlite3')
        self.addCleanup(self.scanner.db.close)
        self.web = Store(self.root / 'inventory.sqlite3')
        self.addCleanup(self.web.db.close)

    def test_priority_and_cross_connection_deduplication(self):
        self.scanner.request_lookup(EAN, 0)
        self.scanner.request_lookup(OTHER, 2)
        self.web.request_lookup(EAN, 3)
        self.web.request_lookup(EAN, 3)
        job = self.scanner.claim_lookup()
        self.assertEqual((job['ean'], job['priority']), (EAN, 3))
        self.assertEqual(self.web.lookup_state(EAN), 'Produktsuche läuft …')
        self.scanner.finish_lookup(EAN, job['requested'], 'Fertig')
        self.assertEqual(self.web.lookup_state(EAN), 'Fertig')
        self.assertEqual(self.scanner.claim_lookup()['ean'], OTHER)

    def test_priority_promotion_during_active_request(self):
        self.scanner.request_lookup(EAN, 0)
        first = self.scanner.claim_lookup()
        self.web.request_lookup(EAN, 3)
        self.assertTrue(self.web.lookup_running())
        self.scanner.finish_lookup(EAN, first['requested'], 'Fertig')
        second = self.scanner.claim_lookup()
        self.assertEqual((second['ean'], second['priority']), (EAN, 3))
        self.assertNotEqual(first['requested'], second['requested'])

    def test_restart_discards_old_automatic_jobs(self):
        self.web.request_lookup(EAN, 0)
        self.web.request_lookup(OTHER, 3)
        self.scanner.reset_lookup_queue()
        self.assertFalse(self.web.lookup_queued(EAN))
        self.assertEqual(self.scanner.claim_lookup()['ean'], OTHER)

    def test_first_checkin_only_and_manual_bulk(self):
        self.scanner.change(EAN, 'in', index_new=True)
        first = self.scanner.claim_lookup()
        self.assertEqual(first['priority'], 1)
        self.scanner.finish_lookup(EAN, first['requested'], 'Teilweise')
        self.web.change(EAN, 'in', index_new=True)
        self.web.change(EAN, 'out', index_new=True)
        self.assertIsNone(self.scanner.claim_lookup())
        self.web.change(OTHER, 'in', index_new=True)
        second = self.scanner.claim_lookup()
        self.scanner.finish_lookup(OTHER, second['requested'], 'Fertig')
        self.assertEqual(self.web.request_all_lookups(), 2)
        self.assertEqual(self.scanner.lookup_queue_count(bulk=True), 2)
        self.assertEqual(self.scanner.claim_lookup()['priority'], 2)

    def test_no_periodic_lookup_for_incomplete_product(self):
        self.scanner.change(EAN, 'in')
        images = Images(self.root / 'images', shops=False)
        images.lookup = Mock(return_value={})
        app = App(self.scanner, images, queue.Queue())
        self.addCleanup(app.pool.shutdown)
        app.refresh_stock()
        images.lookup.assert_not_called()
        self.assertFalse(app.queue_lookup(EAN))
        self.assertIsNone(self.scanner.claim_lookup())

    def test_restart_recovers_running_job_and_history(self):
        self.scanner.request_lookup(EAN, 3)
        job = self.scanner.claim_lookup()
        self.scanner.finish_lookup(EAN, job['requested'], 'Fertig')
        self.web.request_lookup(OTHER, 1)
        self.scanner.claim_lookup()
        restarted = Store(self.root / 'inventory.sqlite3')
        self.addCleanup(restarted.db.close)
        restarted.reset_lookup_queue()
        self.assertIn(EAN, restarted.lookup_history())
        self.assertEqual(restarted.claim_lookup()['ean'], OTHER)

    def test_app_prefers_web_request_and_respects_persistent_cache(self):
        images = Images(self.root / 'images', shops=False)
        images.lookup = Mock(return_value={})
        self.scanner.change(EAN, 'in')
        self.scanner.save_metadata(EAN, {'name': 'Nori', 'name_source': 'idealo',
                                        'image_source': 'idealo'})
        (images.root / (EAN + '.jpg')).write_bytes(b'cached')
        self.scanner.request_lookup(EAN, 0)
        job = self.scanner.claim_lookup()
        self.scanner.finish_lookup(EAN, job['requested'], 'Fertig')
        app = App(self.scanner, images, queue.Queue())
        self.addCleanup(app.pool.shutdown)
        app.refresh_stock()
        images.lookup.assert_not_called()
        self.web.request_lookup(EAN, 3)
        app.next_queue_poll = 0
        app.refresh_stock()
        kind, data = app.events.get(timeout=2)
        app.handle(kind, data)
        images.lookup.assert_called_once_with(EAN, replace_image=True, preserve_shop_image=True)
        self.assertFalse(self.web.lookup_queued(EAN))


class ProviderLimitTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / 'images'
        self.images = Images(self.root, throttle=True)

    def test_five_second_spacing_shared_by_instances(self):
        second = Images(self.root, throttle=True)
        clock = [1000.0]
        with patch('images.time.time', side_effect=lambda: clock[0]), \
                patch('images.time.sleep', side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds)) as sleep:
            self.images.before_request('idealo.de')
            second.before_request('idealo.de')
        sleep.assert_called_once_with(5)
        self.assertEqual(clock[0], 1005.0)

    def test_http_pause_persists_and_respects_retry_after(self):
        for status in (403, 429, 503):
            with self.subTest(status=status):
                url = 'https://shop' + str(status) + '.example.org/product'
                response = requests.Response()
                response.status_code = status
                response.headers['Retry-After'] = '1200'
                with patch('images.time.time', return_value=1000), \
                        patch.object(self.images.session, 'get', return_value=response):
                    self.images.request(url)
                second = Images(self.root, throttle=True)
                with patch('images.time.time', return_value=2199), \
                        patch.object(second.session, 'get') as get:
                    with self.assertRaises(ProviderPaused):
                        second.request(url)
                    get.assert_not_called()
                with patch('images.time.time', return_value=2200):
                    second.before_request(second.provider(url))

    def test_stop_interrupts_wait(self):
        stop = threading.Event()
        images = Images(self.root, throttle=True, stop=stop)
        stop.set()
        with self.assertRaises(LookupCancelled):
            images.before_request('idealo.de')


if __name__ == '__main__':
    unittest.main()
