"""Touch decoding checks without GPIO, Pillow or Raspberry Pi hardware."""
import ast
import errno
import logging
from pathlib import Path
import unittest

# Load only Hardware; its hardware imports stay inside __init__.
tree = ast.parse(Path(__file__).with_name('app.py').read_text())
node = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'Hardware')
namespace = {"errno": errno, "logging": logging}
exec(compile(ast.Module(body=[node], type_ignores=[]), 'app.py', 'exec'), namespace)
Hardware = namespace['Hardware']

class TouchTests(unittest.TestCase):
    def device(self, x, y, **config):
        h = Hardware.__new__(Hardware)
        h.config, h.address, h.down = config, 0x38, False
        h.touch_configured = True
        h.touch_error = False
        class Bus:
            def read_i2c_block_data(self, address, register, length):
                assert (address, register, length) == (0x38, 2, 5)
                return [1, x >> 8, x & 255, y >> 8, y & 255]
        h.bus = Bus()
        return h

    def test_bottom_right_and_hold(self):
        h = self.device(319, 479)
        self.assertEqual(h.tap(), (319, 479))
        self.assertIsNone(h.tap())

    def test_flip_and_swap(self):
        self.assertEqual(self.device(0, 0, touch_flip_x=True, touch_flip_y=True).tap(), (319, 479))
        self.assertEqual(self.device(440, 160, touch_swap_xy=True).tap(), (160, 440))

    def test_reject_outside_panel(self):
        self.assertIsNone(self.device(320, 480).tap())

    def test_recovers_after_i2c_error(self):
        h = self.device(160, 170)
        read = h.bus.read_i2c_block_data

        def fail(*args):
            raise OSError(errno.EIO, 'Input/output error')

        h.bus.read_i2c_block_data = fail
        with self.assertLogs(level='WARNING'):
            self.assertIsNone(h.tap())
        self.assertTrue(h.touch_error)
        h.bus.read_i2c_block_data = read
        self.assertEqual(h.tap(), (160, 170))
        self.assertFalse(h.touch_error)

if __name__ == '__main__':
    unittest.main()
