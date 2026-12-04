"""Cache route helper failure classes remain safe and fail closed."""
import os
import socket
import subprocess
import unittest
from unittest.mock import patch

import darwin_cache_route as route


class CacheRoute(unittest.TestCase):
    def test_exit_codes_identify_stages_without_raw_error_output(self):
        for error, expected in [(socket.gaierror(socket.EAI_NONAME, 'secret-canary'), 71),
                                (socket.gaierror(socket.EAI_AGAIN, 'secret-canary'), 75),
                                (subprocess.CalledProcessError(1, ['secret-canary']), 72),
                                (ValueError('secret-canary'), 73), (OSError('secret-canary'), 74)]:
            with self.subTest(expected=expected), patch.object(route, 'authorize', side_effect=error), \
                    patch('builtins.print') as output:
                self.assertEqual(route.main(['metadata', 'results-receiver.actions.githubusercontent.com']), expected)
                output.assert_not_called()

    def test_rejected_host_never_queries_dns_or_invokes_firewall(self):
        with patch.object(route.sys, 'platform', 'darwin'), \
                patch.dict(os.environ, {'RUNNER_ENVIRONMENT': 'github-hosted'}), \
                patch.object(route.socket, 'getaddrinfo') as dns, patch.object(route.subprocess, 'run') as firewall:
            self.assertEqual(route.main(['metadata', 'secret-canary.invalid']), 73)
            dns.assert_not_called()
            firewall.assert_not_called()


if __name__ == '__main__':
    unittest.main()
