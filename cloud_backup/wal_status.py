"""Postgres WAL archive checks, added to the backup status check when ``BACKUP_WAL`` is set.

Dumps are one half of a Postgres backup. The other is continuous WAL archiving
(``archive_mode=on`` with an ``archive_command`` such as pgBackRest, WAL-G or Barman), which
allows point-in-time recovery. If archiving stops, nothing errors where anyone looks:
Postgres keeps the files it could not send in pg_wal and retries, so the window of data a
lost server would lose grows silently until the disk fills. These rows make it visible
next to the dump checks, in ``backup_status``, ``backup/status/`` and ``get_backup_status()``:

- what Postgres itself says, for any archiver: files waiting to upload, and whether
  ``archive_command`` is failing now (``pg_stat_archiver``, ``pg_ls_archive_statusdir()`` -
  the database user needs to be a superuser, or have been granted ``pg_monitor`` plus
  EXECUTE on ``pg_ls_archive_statusdir``);
- what the repository holds, for pgBackRest: the last full backup, the last backup of
  any type and how far back a point-in-time restore can go. The repository is normally
  readable (and decryptable) only where pgBackRest runs, so this reads a file that side
  writes: ``pgbackrest --stanza=<name> info --output=json > <status_file>`` every few
  minutes and after each backup. A status file that stops changing means whatever writes
  it has stopped.

Settings (all optional except that ``BACKUP_WAL`` must be set for any row to appear)::

    BACKUP_WAL = {
        'status_file': '/pgbackrest-status/info.json',  # omit: archiver rows only
        'repository': 'my-wal-bucket',    # shown as the destination, informational
        'database': 'default',            # connection alias of the archived cluster
        'waiting_minutes': 10,            # a file waiting longer than this is STALE
        'full_max_days': 8,               # weekly fulls
        'backup_max_hours': 30,           # a full or differential every day
        'status_file_max_minutes': 30,    # the writer runs every 10 minutes
    }

Nothing is reported where the cluster's ``archive_mode`` is ``off`` (so one settings file
can serve servers that archive and servers that do not), unless the WAL rows were asked for
by name: then that is a MISSING row, as a monitor of only these rows would otherwise pass
with nothing checked. The rows are read fresh on every call - two small queries and a small
file - and are not part of ``collect()``'s cache.
"""
import datetime
import json
import os

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import connections, transaction
from django.utils import timezone

from .config import config_names
from .status import FAILED, MISSING, OK, STALE, check, fmt, fmt_age, fmt_size, now_local, unknown

CONFIG_NAME = 'wal'
DEFAULTS = {
    'status_file': None,
    'repository': '',
    'database': 'default',
    # archive_timeout bounds how long a WAL file stays open while anything changes, so
    # one still waiting after this long means uploads have stopped
    'waiting_minutes': 10,
    'full_max_days': 8,
    'backup_max_hours': 30,
    'status_file_max_minutes': 30,
}

ARCHIVER_SQL = """
    select (select count(*) from pg_ls_archive_statusdir() where name like '%%.ready'),
           (select min(modification) from pg_ls_archive_statusdir() where name like '%%.ready'),
           last_archived_wal, last_archived_time, failed_count, last_failed_wal, last_failed_time
    from pg_stat_archiver
"""


def wal_options():
    """BACKUP_WAL over the defaults, or None when WAL checks are not configured."""
    configured = getattr(settings, 'BACKUP_WAL', None)
    if configured is None or configured is False:
        return None
    if CONFIG_NAME in config_names():
        raise ImproperlyConfigured(f"BACKUP_CONFIGS has a destination named '{CONFIG_NAME}', which is the name of the "
                                   'WAL archive rows when BACKUP_WAL is set - rename the destination')
    return dict(DEFAULTS, **(configured if isinstance(configured, dict) else {}))


def clock(when):
    """An aware datetime on the same clock as now_local(): Django's current zone with
    USE_TZ, else naive in the operating system's zone (which on Windows need not be
    TIME_ZONE)."""
    if when is None:
        return None
    return timezone.localtime(when) if settings.USE_TZ else when.astimezone().replace(tzinfo=None)


def from_timestamp(seconds):
    return clock(datetime.datetime.fromtimestamp(seconds, tz=datetime.timezone.utc))


def read_archiver(database='default'):
    """pg_stat_archiver plus the files Postgres has not been able to hand over yet, or
    None where archiving is off.

    The mode is read first because the other query needs privileges that a server which
    does not archive has no reason to grant. The atomic block is a savepoint when the caller
    is in a transaction, so a refused query does not abort the caller's work."""
    with transaction.atomic(using=database), connections[database].cursor() as cursor:
        cursor.execute("select current_setting('archive_mode')")
        if cursor.fetchone()[0] == 'off':       # 'on' or 'always' archive
            return None
        cursor.execute(ARCHIVER_SQL)
        (waiting, oldest_waiting, last_wal, last_time,
         failed_count, failed_wal, failed_time) = cursor.fetchone()
    return {'waiting': waiting, 'oldest_waiting': clock(oldest_waiting),
            'last_wal': last_wal, 'last_time': clock(last_time),
            'failed_count': failed_count, 'failed_wal': failed_wal, 'failed_time': clock(failed_time)}


def read_info(path):
    """The stanza from a ``pgbackrest info --output=json`` file and when it was written,
    or (None, None) if there is no file."""
    try:
        with open(path) as f:
            mtime = os.fstat(f.fileno()).st_mtime
            info = json.load(f)
    except FileNotFoundError:
        return None, None
    written = from_timestamp(mtime)
    stanza = info[0] if isinstance(info, list) and info else None
    return stanza, written


def archiver_checks(now, archiver, options=DEFAULTS):
    waiting_minutes = options['waiting_minutes']
    waiting = archiver['waiting']
    oldest = archiver['oldest_waiting']
    sent = (f'last WAL sent {fmt(archiver["last_time"])} ({fmt_age(now, archiver["last_time"])})'
            if archiver['last_time'] else 'no WAL sent yet')
    if waiting:
        late = oldest and now - oldest > datetime.timedelta(minutes=waiting_minutes)
        upload = check('WAL archive: waiting to upload',
                       f'{waiting} file{"s" if waiting != 1 else ""}, oldest {fmt_age(now, oldest)}; {sent}',
                       f'oldest waiting > {waiting_minutes} min', STALE if late else OK,
                       waiting=waiting)
    else:
        upload = check('WAL archive: waiting to upload', f'none; {sent}',
                       f'oldest waiting > {waiting_minutes} min', OK, waiting=0)

    failed_time = archiver['failed_time']
    failing = failed_time and (archiver['last_time'] is None or failed_time > archiver['last_time'])
    if failing:
        command = check('WAL archive: archive_command',
                        f'failing, last attempt {fmt(failed_time)} ({fmt_age(now, failed_time)}) on {archiver["failed_wal"]}',
                        'last attempt failed', FAILED, failed_count=archiver['failed_count'])
    else:
        command = check('WAL archive: archive_command',
                        f'succeeding ({archiver["failed_count"]} failures since the statistics were reset)',
                        'last attempt failed', OK, failed_count=archiver['failed_count'])
    return [upload, command]


def backup_time(backup, edge):
    return from_timestamp(backup['timestamp'][edge])


def backup_desc(now, backup):
    stop = backup_time(backup, 'stop')
    return f'{backup["label"]} {fmt(stop)} ({fmt_age(now, stop)}), {fmt_size(backup["info"]["size"])}'


def repository_checks(now, stanza, written, options=DEFAULTS):
    """Rows from pgBackRest's own view of the repository (its ``info`` json)."""
    max_minutes = options['status_file_max_minutes']
    full_days = options['full_max_days']
    backup_hours = options['backup_max_hours']
    if stanza is None:
        return [check('WAL archive: repository', 'no status from pgBackRest (no status file)',
                      'missing', MISSING)]
    if now - written > datetime.timedelta(minutes=max_minutes):
        return [check('WAL archive: repository',
                      f'pgBackRest status last written {fmt(written)} ({fmt_age(now, written)})',
                      f'no report for {max_minutes} min', STALE)]

    rows = []
    backups = [b for b in stanza.get('backup', []) if not b.get('error')]
    fulls = [b for b in backups if b['type'] == 'full']
    if fulls:
        newest = max(fulls, key=lambda b: b['timestamp']['stop'])
        late = now - backup_time(newest, 'stop') > datetime.timedelta(days=full_days)
        rows.append(check('WAL archive: last full backup', backup_desc(now, newest),
                          f'older than {full_days} days', STALE if late else OK))
    else:
        rows.append(check('WAL archive: last full backup', 'none', 'missing', MISSING))
    if backups:
        newest = max(backups, key=lambda b: b['timestamp']['stop'])
        late = now - backup_time(newest, 'stop') > datetime.timedelta(hours=backup_hours)
        rows.append(check('WAL archive: last backup', f'{newest["type"]} {backup_desc(now, newest)}',
                          f'older than {backup_hours} h', STALE if late else OK))

    status = stanza.get('status', {})
    newest_wal = (stanza.get('archive') or [{}])[-1].get('max')
    if status.get('code', 0) == 0 and backups and not newest_wal:
        rows.append(check('WAL archive: recovery window', 'no archived WAL in the repository',
                          'repository not ok or no WAL', MISSING))
    elif status.get('code', 0) == 0 and backups:
        oldest = backup_time(min(backups, key=lambda b: b['timestamp']['start']), 'stop')
        rows.append(check('WAL archive: recovery window',
                          f'any time since {fmt(oldest)} ({fmt_age(now, oldest)}); WAL up to {newest_wal}',
                          'repository not ok or no WAL', OK))
    else:
        rows.append(check('WAL archive: recovery window',
                          f'repository status {status.get("code")}: {status.get("message", "unknown")}',
                          'repository not ok or no WAL', FAILED if backups else MISSING))
    return rows


def wal_checks(now=None, options=None, required=False):
    """The WAL archive rows, in status.check()'s shape; [] where BACKUP_WAL is unset or
    archiving is off - or, if the rows are `required`, a MISSING row for the latter."""
    options = options or wal_options()
    if options is None:
        return []
    now = now or now_local()
    try:
        archiver = read_archiver(options['database'])
    except Exception as e:  # noqa: BLE001 - a check that cannot run is a row, not a crash
        return [unknown('WAL archive', e)]
    if archiver is None:
        return [check('WAL archive: archive_mode', 'off - nothing is being archived', 'off', MISSING)] if required else []
    rows = archiver_checks(now, archiver, options)
    if options['status_file']:
        try:
            rows += repository_checks(now, *read_info(options['status_file']), options)
        except Exception as e:  # noqa: BLE001
            rows.append(unknown('WAL archive: repository', e))
    return rows


def with_wal_checks(status, now=None, required=False):
    """A collect() status with the WAL archive rows added, as a new dict (the one passed
    in may be the cached copy). They sit under configs['wal']; metric names are not
    prefixed, they already say 'WAL archive'."""
    options = wal_options()
    rows = wal_checks(now, options, required) if options else []
    if not rows:
        return status
    checks = list(status['checks']) + rows
    problems = [c['metric'] for c in checks if not c['ok']]
    configs = dict(status.get('configs', {}))
    configs[CONFIG_NAME] = {'destination': options['repository'], 'checks': rows,
                            'ok': all(r['ok'] for r in rows)}
    return dict(status, checks=checks, problems=problems, ok=not problems, configs=configs,
                buckets=dict(status.get('buckets', {}), **{CONFIG_NAME: options['repository']}))
