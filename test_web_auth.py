import unittest
from unittest.mock import patch

from admin import trusted_networks, trusted_client, trusted_host


class TrustedNetworkTests(unittest.TestCase):
    def test_default_and_boundaries(self):
        networks = trusted_networks({})
        for ip in ('192.168.0.1', '192.168.255.254', '::ffff:192.168.1.1'):
            self.assertTrue(trusted_client(ip, networks))
        for ip in ('192.167.255.254', '192.169.0.1', '10.0.0.1', '127.0.0.1', 'invalid'):
            self.assertFalse(trusted_client(ip, networks))

    def test_empty_and_invalid_config_fail_closed(self):
        for value in ([], None, '192.168.0.0/16', ['192.168.0.0/16', 'invalid'], ['192.168.1.2/24']):
            self.assertEqual(trusted_networks({'web_trusted_networks': value}), ())

    def test_custom_networks(self):
        networks = trusted_networks({'web_trusted_networks': ['10.0.0.0/24', 'fd00::/64']})
        self.assertTrue(trusted_client('10.0.0.10', networks))
        self.assertTrue(trusted_client('fd00::1', networks))
        self.assertFalse(trusted_client('192.168.0.1', networks))

    @patch('admin.socket.gethostname', return_value='rpiZero')
    def test_hosts(self, _hostname):
        for host in ('192.168.1.10:8080', 'rpiZero:8080', 'rpizero.local:8080', 'inventory.home:8080'):
            self.assertTrue(trusted_host(host, '192.168.1.10', ('inventory.home',)))
        for host in ('', 'evil.example:8080', '192.168.1.11:8080', 'user@rpizero.local', 'rpizero.local/path'):
            self.assertFalse(trusted_host(host, '192.168.1.10'))


if __name__ == '__main__':
    unittest.main()
