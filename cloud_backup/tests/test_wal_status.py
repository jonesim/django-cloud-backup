"""The WAL archive rows of the backup status check (wal_status): how Postgres's archiver
state and pgBackRest's status file are graded, and when the rows are included. Only
ReadArchiverTest needs the database; elsewhere the archiver query is patched out."""
import datetime
import json
import os
import tempfile
from unittest.mock import patch

from django.core.exceptions import ImproperlyConfigured
from django.db import ProgrammingError, connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from cloud_backup import status as st
from cloud_backup import wal_status

NOW = datetime.datetime(2026, 12, 15, 14, 0)


def archiver(**kw):
    row = {'waiting': 0, 'oldest_waiting': None, 'last_wal': '00000001000000000000005A',
           'last_time': NOW - datetime.timedelta(minutes=2), 'failed_count': 0, 'failed_wal': None,
           'failed_time': None}
    return dict(row, **kw)


def backup(label, kind, stop, size=1_655_671_858, error=False):
    ts = int(stop.timestamp())
    return {'label': label, 'type': kind, 'error': error, 'info': {'size': size},
            'timestamp': {'start': ts - 60, 'stop': ts}}


def stanza(*backups, code=0, newest_wal='00000001000000000000005D'):
    return {'name': 'unity', 'backup': list(backups), 'archive': [{'max': newest_wal}],
            'status': {'code': code, 'message': 'ok' if code == 0 else 'other'}}


def by_metric(rows):
    return {r['metric']: r for r in rows}


class ArchiverChecksTest(SimpleTestCase):

    def test_healthy(self):
        rows = by_metric(wal_status.archiver_checks(NOW, archiver()))
        self.assertTrue(all(r['ok'] for r in rows.values()))
        self.assertIn('none; last WAL sent', rows['WAL archive: waiting to upload']['now'])

    def test_a_few_files_waiting_briefly_is_fine(self):
        rows = by_metric(wal_status.archiver_checks(
            NOW, archiver(waiting=2, oldest_waiting=NOW - datetime.timedelta(minutes=3))))
        self.assertTrue(rows['WAL archive: waiting to upload']['ok'])

    def test_files_stuck_is_stale(self):
        rows = by_metric(wal_status.archiver_checks(
            NOW, archiver(waiting=14, oldest_waiting=NOW - datetime.timedelta(minutes=25))))
        row = rows['WAL archive: waiting to upload']
        self.assertEqual(row['status'], 'STALE')
        self.assertIn('14 files', row['now'])

    def test_failing_now(self):
        rows = by_metric(wal_status.archiver_checks(NOW, archiver(
            failed_count=3, failed_wal='00000001000000000000005B', failed_time=NOW - datetime.timedelta(minutes=1))))
        self.assertEqual(rows['WAL archive: archive_command']['status'], 'FAILED')

    def test_failure_before_the_last_success_is_history(self):
        rows = by_metric(wal_status.archiver_checks(NOW, archiver(
            failed_count=3, failed_time=NOW - datetime.timedelta(hours=2))))
        self.assertTrue(rows['WAL archive: archive_command']['ok'])


@override_settings(USE_TZ=False)
class RepositoryChecksTest(SimpleTestCase):

    def rows(self, stanza_, written=NOW - datetime.timedelta(minutes=4)):
        return by_metric(wal_status.repository_checks(NOW, stanza_, written))

    def test_healthy(self):
        rows = self.rows(stanza(backup('F', 'full', NOW - datetime.timedelta(days=2)),
                                backup('D', 'diff', NOW - datetime.timedelta(hours=12))))
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(r['ok'] for r in rows.values()), rows)
        self.assertTrue(rows['WAL archive: last backup']['now'].startswith('diff D'))

    def test_no_status_file(self):
        rows = self.rows(None, None)
        self.assertEqual(rows['WAL archive: repository']['status'], 'MISSING')

    def test_service_stopped_reporting(self):
        rows = self.rows(stanza(backup('F', 'full', NOW - datetime.timedelta(days=1))),
                         written=NOW - datetime.timedelta(hours=2))
        self.assertEqual(rows['WAL archive: repository']['status'], 'STALE')

    def test_old_full_and_old_backup(self):
        rows = self.rows(stanza(backup('F', 'full', NOW - datetime.timedelta(days=9))))
        self.assertEqual(rows['WAL archive: last full backup']['status'], 'STALE')
        self.assertEqual(rows['WAL archive: last backup']['status'], 'STALE')

    def test_errored_backups_do_not_count(self):
        rows = self.rows(stanza(backup('F', 'full', NOW - datetime.timedelta(hours=1), error=True)))
        self.assertEqual(rows['WAL archive: last full backup']['status'], 'MISSING')

    def test_repository_error(self):
        rows = self.rows(stanza(backup('F', 'full', NOW - datetime.timedelta(days=1)), code=99))
        self.assertEqual(rows['WAL archive: recovery window']['status'], 'FAILED')

    def test_no_archived_wal_is_no_recovery_window(self):
        full = backup('F', 'full', NOW - datetime.timedelta(days=1))
        for info in (stanza(full, newest_wal=None), dict(stanza(full), archive=[])):
            row = self.rows(info)['WAL archive: recovery window']
            self.assertEqual(row['status'], 'MISSING')


class ClockTest(SimpleTestCase):
    """Timestamps must land on now_local()'s clock whichever zone is active, or a stopped
    writer looks fresh."""

    def assert_now(self):
        seconds = datetime.datetime.now().timestamp()
        for zone in ('America/New_York', 'Asia/Tokyo'):
            with timezone.override(zone):
                age = st.now_local() - wal_status.from_timestamp(seconds)
            self.assertLess(abs(age), datetime.timedelta(minutes=1), zone)

    @override_settings(USE_TZ=True)
    def test_use_tz(self):
        self.assert_now()

    @override_settings(USE_TZ=False)
    def test_naive(self):
        self.assert_now()


class ReadArchiverTest(TestCase):
    """The queries themselves, with archive_mode faked: it cannot be changed without
    restarting Postgres."""

    def read(self, mode, sql=wal_status.ARCHIVER_SQL):
        def fake_mode(execute, query, params, many, context):
            if 'archive_mode' in query:
                query = f"select '{mode}'"
            return execute(query, params, many, context)
        with patch.object(wal_status, 'ARCHIVER_SQL', sql), connection.execute_wrapper(fake_mode):
            return wal_status.read_archiver()

    def test_archiving(self):
        for mode in ('on', 'always'):
            self.assertIn('waiting', self.read(mode))

    def test_off_never_runs_the_privileged_query(self):
        self.assertIsNone(self.read('off', sql='select no_such_function()'))

    def test_failed_query_leaves_the_callers_transaction_usable(self):
        with self.assertRaises(ProgrammingError):
            self.read('on', sql='select no_such_function()')
        with connection.cursor() as cursor:
            cursor.execute('select 1')
            self.assertEqual(cursor.fetchone(), (1,))


class ReadInfoTest(SimpleTestCase):

    def test_reads_stanza_and_time(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'info.json')
            with open(path, 'w') as f:
                json.dump([stanza()], f)
            info, written = wal_status.read_info(path)
        self.assertEqual(info['name'], 'unity')
        self.assertIsNotNone(written)

    def test_missing_file(self):
        self.assertEqual(wal_status.read_info('/nonexistent/info.json'), (None, None))


WAL = {'status_file': '/nonexistent/info.json', 'repository': 'unity-wal'}


@override_settings(BACKUP_WAL=WAL)
class WithWalChecksTest(SimpleTestCase):

    base = {'generated': '2026-12-15T14:00:00', 'ok': True, 'problems': [], 'buckets': {'database': 'unity-backup-db'},
            'configs': {}, 'checks': [{'metric': 'database: Latest database dump', 'ok': True, 'status': 'OK',
                                       'now': '', 'alert_at': ''}]}

    def test_archiving_off_adds_nothing(self):
        with patch.object(wal_status, 'read_archiver', return_value=None):
            self.assertIs(wal_status.with_wal_checks(self.base, NOW), self.base)

    def test_archiving_off_is_missing_when_asked_for_by_name(self):
        with patch.object(wal_status, 'read_archiver', return_value=None):
            status = st.full_status(['wal'])
            self.assertTrue(st.full_status(None, lambda names: self.base)['ok'])
        self.assertFalse(status['ok'])
        self.assertEqual([c['status'] for c in status['checks']], ['MISSING'])

    @override_settings(BACKUP_CONFIGS={'default': {}, 'wal': {}})
    def test_destination_named_wal_is_refused(self):
        with self.assertRaises(ImproperlyConfigured):
            st.full_status(None, lambda names: self.base)

    def test_problem_turns_status_red_without_touching_the_cached_dict(self):
        with patch.object(wal_status, 'read_archiver', return_value=archiver(
                failed_count=1, failed_wal='X', failed_time=NOW)), \
                patch.object(wal_status, 'read_info', return_value=(None, None)):
            status = wal_status.with_wal_checks(self.base, NOW)
        self.assertFalse(status['ok'])
        self.assertIn('WAL archive: archive_command', status['problems'])
        self.assertIn('WAL archive: repository', status['problems'])
        self.assertEqual(status['buckets']['wal'], 'unity-wal')
        self.assertTrue(self.base['ok'])
        self.assertEqual(len(self.base['checks']), 1)

    def test_query_error_is_a_row(self):
        with patch.object(wal_status, 'read_archiver', side_effect=RuntimeError('boom')), \
                self.assertLogs('cloud_backup.status', 'ERROR'):
            rows = wal_status.wal_checks(NOW)
        self.assertEqual(rows[0]['status'], 'UNKNOWN')

    @override_settings(BACKUP_WAL=None)
    def test_not_configured_adds_nothing(self):
        with patch.object(wal_status, 'read_archiver') as read:
            self.assertIs(wal_status.with_wal_checks(self.base, NOW), self.base)
        read.assert_not_called()

    @override_settings(BACKUP_WAL={})
    def test_without_status_file_only_archiver_rows(self):
        with patch.object(wal_status, 'read_archiver', return_value=archiver()), \
                patch.object(wal_status, 'read_info') as read_info:
            rows = wal_status.wal_checks(NOW)
        read_info.assert_not_called()
        self.assertEqual([r['metric'] for r in rows],
                         ['WAL archive: waiting to upload', 'WAL archive: archive_command'])

    @override_settings(BACKUP_WAL={'waiting_minutes': 30, 'database': 'other'})
    def test_options_override_defaults(self):
        with patch.object(wal_status, 'read_archiver', return_value=archiver(
                waiting=3, oldest_waiting=NOW - datetime.timedelta(minutes=25))) as read:
            rows = by_metric(wal_status.wal_checks(NOW))
        read.assert_called_once_with('other')
        self.assertTrue(rows['WAL archive: waiting to upload']['ok'])


@override_settings(BACKUP_WAL=WAL)
class FullStatusTest(SimpleTestCase):
    """Which rows full_status() returns for a given ?config= / --config selection."""

    def setUp(self):
        self.asked = []
        patcher = patch.object(wal_status, 'wal_checks', return_value=[
            {'metric': 'WAL archive: archive_command', 'ok': True, 'status': 'OK', 'now': '', 'alert_at': ''}])
        patcher.start()
        self.addCleanup(patcher.stop)

    def collector(self, names):
        self.asked.append(names)
        return dict(WithWalChecksTest.base)

    def metrics(self, names):
        return [c['metric'] for c in st.full_status(names, self.collector)['checks']]

    def test_everything(self):
        self.assertEqual(self.metrics(None), ['database: Latest database dump', 'WAL archive: archive_command'])
        self.assertEqual(self.asked, [None])

    def test_config_without_wal(self):
        self.assertEqual(self.metrics(['database']), ['database: Latest database dump'])
        self.assertEqual(self.asked, [['database']])

    def test_wal_alone_lists_no_destination(self):
        self.assertEqual(self.metrics(['wal']), ['WAL archive: archive_command'])
        self.assertEqual(self.asked, [])

    def test_wal_and_a_config(self):
        self.assertEqual(len(self.metrics(['database', 'wal'])), 2)
        self.assertEqual(self.asked, [['database']])

    @override_settings(BACKUP_WAL=None)
    def test_wal_unset_passes_names_through(self):
        self.metrics(['wal'])
        self.assertEqual(self.asked, [['wal']])
