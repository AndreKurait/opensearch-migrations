import os
from pathlib import Path
import runpy
import sys
from datetime import datetime, timedelta, timezone
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch


boto3 = ModuleType('boto3')
config = ModuleType('botocore.config')
config.Config = Mock()
with patch.dict(sys.modules, {'boto3': boto3, 'botocore.config': config}):
    provider = runpy.run_path(str(Path(__file__).with_name('tag-events.py')))


class TagOracleRoleTests(unittest.TestCase):
    def setUp(self):
        self.account = '123456789012'
        self.region = 'us-west-2'
        self.stage = 'ci-a123'
        self.prefix = f'arn:aws:iam::{self.account}:role/{self.stage}-'
        self.cluster = f'migration-eks-cluster-{self.stage}-{self.region}'
        self.context = SimpleNamespace(
            invoked_function_arn=f'arn:aws:lambda:{self.region}:{self.account}:function:tag-events'
        )
        now = datetime.now(timezone.utc)
        self.event = {
            'cluster': self.cluster,
            'start_time': (now - timedelta(minutes=10)).isoformat(),
            'end_time': now.isoformat(),
        }

    def project(self, role):
        eks = Mock()
        eks.describe_cluster.return_value = {'cluster': {'roleArn': role}}
        trail = Mock()
        trail.lookup_events.return_value = {'Events': []}
        with patch.dict(os.environ, AWS_REGION=self.region), \
                patch.object(boto3, 'client', side_effect=[eks, trail], create=True):
            result = provider['handler'](self.event, self.context)
        eks.describe_cluster.assert_called_once_with(name=self.cluster)
        return result, trail

    def test_accepts_shortened_and_legacy_control_plane_roles_for_the_requested_cluster(self):
        for suffix in ('ma-eks-control', 'build-eks-control',
                       'ma-EKSInfraMigrationsEKSClusterRole243C21EF-legacy'):
            with self.subTest(suffix=suffix):
                result, trail = self.project(self.prefix + suffix)
                self.assertEqual(result, {'Events': [], 'ScannedCount': 0})
                trail.lookup_events.assert_called_once()

    def test_rejects_unrelated_roles_before_reading_cloudtrail(self):
        roles = (
            self.prefix + 'ma-eks-control-extra',
            self.prefix + 'worker',
            f'arn:aws:iam::{self.account}:role/ci-other-ma-eks-control',
            f'arn:aws:iam::999999999999:role/{self.stage}-ma-eks-control',
        )
        for role in roles:
            with self.subTest(role=role), self.assertRaisesRegex(ValueError, 'bounded CI control-plane role'):
                self.project(role)
