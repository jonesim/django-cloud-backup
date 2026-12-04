"""Transient network failures: the S3 client's retry budget, and the scheduled backup task
running again when an upload fails anyway."""
import socket
import unittest
from unittest.mock import patch

from django.test import SimpleTestCase

from cloud_backup import tasks

try:
    from botocore.exceptions import ConnectionClosedError, EndpointConnectionError

    from cloud_backup.storages.s3 import S3Storage
except ImportError:  # pragma: no cover - a Google Drive-only host project
    S3Storage = None


@unittest.skipIf(S3Storage is None, 'boto3 is not installed')
class S3RetryConfigTest(SimpleTestCase):

    def config(self, client):
        config = client.meta.config
        return (config.retries['mode'], config.retries['total_max_attempts'],
                config.connect_timeout, config.read_timeout)

    def test_each_client_has_its_own_budget(self):
        # an explicit endpoint, so no B2 authorisation call is made
        storage = S3Storage('b', 'key', 'secret', endpoint_url='https://s3.example.com', region='x')
        self.assertNotIn('copy_s3', vars(storage), 'built on first use')
        self.assertEqual(self.config(storage.s3), ('standard', S3Storage.max_attempts,
                                                   S3Storage.connect_timeout, S3Storage.read_timeout))
        self.assertEqual(self.config(storage.transfer_s3), ('standard', S3Storage.transfer_max_attempts,
                                                            S3Storage.connect_timeout, S3Storage.read_timeout))
        self.assertEqual(self.config(storage.copy_s3), ('standard', S3Storage.copy_max_attempts,
                                                        S3Storage.connect_timeout, S3Storage.copy_read_timeout))

    def test_listing_client_gives_up_within_minutes(self):
        """What the web UI and status check wait on - attempts x timeout, plus at most
        20 s of backoff between attempts."""
        worst = S3Storage.max_attempts * S3Storage.read_timeout + (S3Storage.max_attempts - 1) * 20
        self.assertLessEqual(worst, 5 * 60)


class BuiltinNetworkErrorRetryTest(SimpleTestCase):
    """Google Drive's client (httplib2) raises the builtin socket errors - no boto3 needed."""

    def test_connection_reset_is_retried(self):
        with patch.object(tasks, 'Backup') as backup:
            backup.return_value.backup_db_and_folders.side_effect = [ConnectionResetError(104, 'reset'), None]
            result = tasks.backup.apply(kwargs={'config': 'database'})
        self.assertEqual(backup.return_value.backup_db_and_folders.call_count, 2)
        self.assertTrue(result.successful())

    def test_socket_timeout_is_transient(self):
        self.assertTrue(issubclass(socket.timeout, tasks.TRANSIENT_ERRORS))


@unittest.skipIf(S3Storage is None, 'boto3 is not installed')
class BackupTaskRetryTest(SimpleTestCase):

    def run_task(self, task, error):
        """Eager apply runs each retry straight away, ignoring the delay."""
        with patch.object(tasks, 'Backup') as backup:
            backup.return_value.backup_db_and_folders.side_effect = error
            result = task.apply(kwargs={'config': 'database'})
        return result, backup.return_value.backup_db_and_folders.call_count

    def test_connection_reset_is_retried_then_raised(self):
        error = ConnectionClosedError(endpoint_url='https://s3.example.com/b/k?partNumber=35')
        result, calls = self.run_task(tasks.backup, error)
        self.assertEqual(calls, 1 + tasks.TRANSIENT_RETRY['max_retries'])
        self.assertIsInstance(result.result, ConnectionClosedError)

    def test_retry_that_succeeds(self):
        error = EndpointConnectionError(endpoint_url='https://s3.example.com')
        result, calls = self.run_task(tasks.backup_all_schemas, [error, None])
        self.assertEqual(calls, 2)
        self.assertTrue(result.successful())

    def test_other_errors_are_not_retried(self):
        result, calls = self.run_task(tasks.backup, ValueError('pg_dump failed'))
        self.assertEqual(calls, 1)
        self.assertIsInstance(result.result, ValueError)
