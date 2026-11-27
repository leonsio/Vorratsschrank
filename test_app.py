import queue
import tempfile
import unittest
from unittest.mock import Mock, patch
from pathlib import Path
from app import App
from store import Store
from images import Images

EAN = '4006381333931'

class InventoryTests(unittest.TestCase):
    def test_stock_lifecycle_and_restart(self):
        with tempfile.TemporaryDirectory() as t:
            db = Path(t)/'inventory.sqlite3'
            s = Store(db)
            self.assertEqual(s.change(EAN, 'in'), (1, True))
            self.assertEqual(s.change(EAN, 'in'), (2, True))
            s.db.close()
            s = Store(db)
            self.assertEqual(s.items(), [(EAN, 2)])
            self.assertEqual(s.change(EAN, 'out'), (1, True))
            self.assertEqual(s.change(EAN, 'out'), (0, True))
            self.assertEqual(s.items(), [])
            self.assertEqual(s.change(EAN, 'out'), (0, False))
            with self.assertRaises(ValueError):
                s.change('4006381333932', 'in')
            s.db.close()

    def test_mode_cancel_and_old_scans(self):
        with tempfile.TemporaryDirectory() as t:
            app = App(Store(Path(t)/'db'), Images(Path(t)/'images'), queue.Queue())
            app.handle('scan', (EAN, 1e20))
            self.assertEqual(app.store.items(), [])
            app.tap(160, 108)
            app.handle('scan', (EAN, 0))
            self.assertEqual(app.store.items(), [])
            app.store.save_metadata(EAN, {'source': 'Test', 'name': 'Testprodukt'})
            # Seed cache to keep this test entirely offline.
            from PIL import Image
            Image.new('RGB', (20,20), 'red').save(app.images.root/(EAN+'.jpg'))
            app.handle('scan', (EAN, 1e20))
            app.handle('scan', (EAN, 1e20))
            self.assertEqual(app.store.items(), [(EAN, 2)])
            self.assertEqual(app.render().size, (320,480))
            app.tap(160, 440)
            app.handle('scan', (EAN, 1e20))
            self.assertEqual(app.store.items(), [(EAN, 2)])
            app.pool.shutdown()
            app.store.db.close()

    def test_trigger_released_on_back_and_after_one_minute(self):
        with tempfile.TemporaryDirectory() as t:
            trigger = Mock()
            app = App(Store(Path(t)/'db'), Images(Path(t)/'images'), queue.Queue(), trigger)
            self.addCleanup(app.store.db.close)
            self.addCleanup(app.pool.shutdown)
            with patch('app.time.monotonic', return_value=100):
                app.tap(160, 108)
                trigger.assert_called_once_with(True)
                app.tap(160, 440)
                trigger.assert_called_with(False)
                app.tap(160, 212)
                trigger.assert_called_with(True)
            with patch('app.time.monotonic', return_value=159.99):
                self.assertFalse(app.expire_scan())
                self.assertEqual(app.mode, 'out')
            with patch('app.time.monotonic', return_value=160):
                self.assertTrue(app.expire_scan())
                self.assertFalse(app.expire_scan())
                self.assertIsNone(app.mode)
                trigger.assert_called_with(False)

    def test_retrigger_after_scan_and_cancel_pending_retrigger(self):
        with tempfile.TemporaryDirectory() as t:
            trigger = Mock()
            app = App(Store(Path(t)/'db'), Images(Path(t)/'images'), queue.Queue(), trigger)
            self.addCleanup(app.store.db.close)
            self.addCleanup(app.pool.shutdown)
            with patch('app.time.monotonic', return_value=100):
                app.tap(160, 108)
                app.handle('scan', ('invalid', 100))
                trigger.assert_called_with(False)
            with patch('app.time.monotonic', return_value=100.75):
                app.expire_scan()
                trigger.assert_called_with(True)
                app.handle('scan', ('invalid', 100.75))
                app.tap(160, 440)
            with patch('app.time.monotonic', return_value=102):
                app.expire_scan()
                trigger.assert_called_with(False)

    def test_last_scan_extends_both_timers_and_touch_only_wakes(self):
        with tempfile.TemporaryDirectory() as t:
            trigger = Mock()
            with patch('app.time.monotonic', return_value=100):
                app = App(Store(Path(t)/'db'), Images(Path(t)/'images'), queue.Queue(), trigger)
                app.tap(160, 108)
            self.addCleanup(app.store.db.close)
            self.addCleanup(app.pool.shutdown)
            with patch('app.time.monotonic', return_value=150):
                app.handle('scan', ('invalid', 149))
            with patch('app.time.monotonic', return_value=160):
                self.assertFalse(app.expire_scan())
                self.assertFalse(app.expire_display())
            with patch('app.time.monotonic', return_value=210):
                self.assertTrue(app.expire_scan())
                self.assertTrue(app.expire_display())
                app.tap(160, 108)
                self.assertFalse(app.display_sleeping)
                self.assertIsNone(app.mode)
                trigger.assert_called_with(False)
            with patch('app.time.monotonic', return_value=270):
                app.handle('status', 'Scanner bereit')
                self.assertTrue(app.expire_display())

if __name__ == '__main__':
    unittest.main()
