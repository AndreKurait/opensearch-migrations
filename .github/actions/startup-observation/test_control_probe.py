import json
import unittest
from unittest.mock import patch
import control_probe as probe


class ControlProbe(unittest.TestCase):
    def test_order_owner_and_chain_survive_without_arbitrary_rule_text(self):
        rows = probe.ordered_rules(
            '-A OUTPUT -d 140.82.112.21/32 -p tcp --dport 443 -m owner --uid-owner 1001 -j ACCEPT\n'
            '-A OUTPUT -j MIGRATIONS_EGRESS\n'
            '-A OUTPUT -d 10.0.0.1/32 -m comment --comment secret-canary -j DROP\n'
            '-A MIGRATIONS_EGRESS -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT\n')
        self.assertEqual([r['index'] for r in rows], [0, 1, 2, 3])
        self.assertEqual(rows[0]['uid'], '1001')
        self.assertEqual(rows[1]['target'], 'MIGRATIONS_EGRESS')
        self.assertNotIn('secret-canary', json.dumps(rows))
        self.assertNotIn('10.0.0.1', json.dumps(rows))

    def test_peer_filter_preserves_order_and_untargeted_owner_rules(self):
        rows = probe.ordered_rules(
            '-A OUTPUT -d 140.82.112.21/32 -p tcp --dport 443 -j ACCEPT\n'
            '-A OUTPUT -d 1.1.1.1/32 -p tcp --dport 443 -j ACCEPT\n'
            '-A OUTPUT -m owner --uid-owner 1001 -j ACCEPT\n'
            '-A OUTPUT -j MIGRATIONS_EGRESS\n', {'140.82.112.21'})
        self.assertEqual([row['index'] for row in rows], [0, 2, 3])

    def test_only_public_numeric_ipv4_can_be_a_probe_target(self):
        self.assertEqual(probe.public_ipv4('::ffff:140.82.112.21'), '140.82.112.21')
        for value in ['127.0.0.1', '10.0.0.1', '169.254.169.254', 'secret.example', '::1']:
            self.assertIsNone(probe.public_ipv4(value))

    def test_socket_failure_has_no_raw_exception_or_credentials(self):
        with patch.object(probe.socket, 'socket', side_effect=OSError('secret-canary')):
            result = probe.connect('140.82.112.21')
        self.assertFalse(result['connected'])
        self.assertEqual(result['errorClass'], 'OSError')
        self.assertNotIn('secret-canary', json.dumps(result))


if __name__ == '__main__':
    unittest.main()
