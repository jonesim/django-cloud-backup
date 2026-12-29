import datetime
import unittest

from cloud_backup.prune_backups import PruneBackups


class MultiMonthRetentionTest(unittest.TestCase):

    def test_periods_use_consecutive_calendar_months(self):
        backups = {
            datetime.datetime(2025, 10, 15): {'id': 'october'},
            datetime.datetime(2025, 11, 15): {'id': 'november'},
            datetime.datetime(2025, 12, 15): {'id': 'december'},
            datetime.datetime(2026, 1, 15): {'id': 'january'},
        }

        removal = PruneBackups(backups).backups_to_remove([{'months': 2, 'number': 3}])

        # Keep the newest dump from Jan-Feb 2026, Nov-Dec 2025 and Sep-Oct 2025.
        self.assertEqual([entry['id'] for entry in removal.values()], ['november'])
