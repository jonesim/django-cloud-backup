import hashlib
import io
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import PropertyMock, patch

from django.test import SimpleTestCase, override_settings

from ..backup import Backup, ChangedFilesError, FailedFilesError
from ..config import BackupConfig
from ..encryption import CHUNK_SIZE, EncryptingReader, decrypt_in_place, encrypted_size

try:
    from .. import backup_s3
except ImportError:
    backup_s3 = None

try:
    from googleapiclient.http import _StreamSlice
except ImportError:
    _StreamSlice = None

KEY = b'k' * 32


class FakeS3Object:
    """An S3 object that treats Range as S3 does: 'bytes=N' with no dash is not a valid range, so it is
    ignored and the whole object comes back."""

    def __init__(self, data, key='photos/a.jpg', served=None, e_tag=None, encryption=None):
        self.data = data
        self.served = data if served is None else served    # what S3 sends, when it isn't what it stored
        self.key = key
        self.content_length = self.size = len(data)
        self.e_tag = e_tag or f'"{hashlib.md5(data).hexdigest()}"'
        self.server_side_encryption = encryption
        self.sse_customer_algorithm = None

    def get(self, Range=None):  # noqa: N803 - boto3's name
        start, dash, end = (Range or '').replace('bytes=', '').partition('-')
        data = self.served
        if dash and start:
            data = data[int(start):int(end) + 1 if end else None]
        return {'Body': io.BytesIO(data)}


def read_in_blocks(stream, size):
    return b''.join(iter(lambda: stream.read(size), b''))


class FakeStorage:
    """Keeps uploads in memory, reading them in blocks as boto3 and googleapiclient do."""

    def __init__(self, lose=0):
        self.files = {}
        self.kept = []
        self.lose = lose

    def ensure_folder(self, path, parent=None):
        return {'id': f"{parent['id']}/{path}" if parent else path}

    def list_files(self, folder, include_metadata=False):
        return [dict(f, name=key.rsplit('/', 1)[1]) for key, f in self.files.items()
                if key.rsplit('/', 1)[0] == folder['id'].rstrip('/')]

    def lock_days(self, kind):
        return None

    def upload(self, folder, name, stream, metadata=None, lock_days=None):
        stream.seek(0, io.SEEK_END)
        stream.seek(0)
        data = read_in_blocks(stream, 8192)
        data = data[:len(data) - self.lose]
        key = f"{folder['id'].rstrip('/')}/{name}"
        self.files[key] = {'id': key, 'name': name, 'size': len(data), 'hash': hashlib.md5(data).hexdigest(),
                           'metadata': metadata, 'data': data}
        return self.files[key]

    def keep_version(self, stored_file, lock_days=None):
        self.kept.append(stored_file['data'])

    def delete(self, file_id):
        del self.files[file_id]


class Log:
    def __init__(self):
        self.errors = []

    def info(self, text):
        pass

    warning = info

    def error(self, text):
        self.errors.append(text)


@unittest.skipIf(backup_s3 is None, 'boto3 is not installed')
class S3FileTest(SimpleTestCase):

    def test_every_block_size_gives_the_file_back(self):
        for size in (0, 1, 8191, 8192, 8193, 20000, CHUNK_SIZE + 1):
            data = os.urandom(size)
            for block in (1000, 8192, CHUNK_SIZE, -1):
                if size > CHUNK_SIZE and block == 1000:
                    continue
                with self.subTest(size=size, block=block):
                    self.assertEqual(read_in_blocks(backup_s3.S3File(FakeS3Object(data)), block), data)

    def test_encrypted_files_can_be_decrypted(self):
        # over CHUNK_SIZE the source is read in more than one piece
        for size in (0, 500, CHUNK_SIZE, CHUNK_SIZE + 1, 3 * CHUNK_SIZE - 5):
            with self.subTest(size=size):
                data = os.urandom(size)
                stored = read_in_blocks(EncryptingReader(backup_s3.S3File(FakeS3Object(data)), size, KEY), 262144)
                self.assertEqual(len(stored), encrypted_size(size))
                with tempfile.TemporaryDirectory() as folder:
                    filename = os.path.join(folder, 'f')
                    with open(filename, 'wb') as f:
                        f.write(stored)
                    decrypt_in_place(filename, KEY)
                    with open(filename, 'rb') as f:
                        self.assertEqual(f.read(), data)

    @unittest.skipIf(_StreamSlice is None, 'googleapiclient is not installed')
    def test_google_drive_upload_in_chunks(self):
        # each chunk but the last ends with a read of 0 bytes
        data = os.urandom(50000)
        stream, chunk = backup_s3.S3File(FakeS3Object(data)), 20000
        sent = [read_in_blocks(_StreamSlice(stream, start, chunk), 8192) for start in range(0, len(data), chunk)]
        self.assertEqual(b''.join(sent), data)

    def test_a_retried_upload_is_checked_from_the_start_again(self):
        data = os.urandom(20000)
        stream = backup_s3.S3File(FakeS3Object(data))
        stream.read(8192)
        stream.seek(0)
        self.assertEqual(read_in_blocks(stream, 8192), data)

    def test_the_wrong_number_of_bytes_is_an_error(self):
        data = os.urandom(20000)
        with self.assertRaises(backup_s3.S3ReadError):
            read_in_blocks(backup_s3.S3File(FakeS3Object(data, served=data[:-1])), 8192)

    def test_the_wrong_bytes_are_an_error_before_the_last_block_is_handed_over(self):
        data = os.urandom(20000)
        stream = backup_s3.S3File(FakeS3Object(data, served=data[:-1] + bytes([data[-1] ^ 1])))
        stream.read(8192)
        stream.read(8192)
        with self.assertRaises(backup_s3.S3ReadError):
            stream.read(8192)

    def test_an_etag_that_is_not_an_md5_is_not_compared(self):
        data = os.urandom(20000)
        for kwargs in ({'e_tag': '"0123-4"'}, {'e_tag': f'"{"0" * 32}"', 'encryption': 'aws:kms'}):
            with self.subTest(**kwargs):
                self.assertEqual(read_in_blocks(backup_s3.S3File(FakeS3Object(data, **kwargs)), 8192), data)


@unittest.skipIf(backup_s3 is None, 'boto3 is not installed')
@override_settings(BACKUP_CONFIGS={}, BACKUP_ENCRYPTION=None, BACKUP_STORAGE=None, BACKUP_DB_TIERS=False)
class BackupS3Test(SimpleTestCase):

    def backup(self, objects, storage=None, key=None, mode='overwrite'):
        config = BackupConfig(config={'storage': {'backend': 'gdrive', 'root': 'root'}, 'changed_files': mode})
        backup = backup_s3.BackupS3.__new__(backup_s3.BackupS3)
        super(backup_s3.BackupS3, backup).__init__(storage or FakeStorage(), 'root', Log(), config=config)
        backup.encryption_key = key
        backup.changed_files, backup.failed_files = [], []
        backup.s3 = SimpleNamespace(
            Bucket=lambda name: SimpleNamespace(objects=SimpleNamespace(filter=lambda Prefix: list(objects))),
            Object=lambda bucket, name: next(o for o in objects if o.key == name))
        backup.backup('bucket', 'photos', 'media')
        return backup

    def test_files_are_stored_whole(self):
        data = os.urandom(CHUNK_SIZE + 5)
        backup = self.backup([FakeS3Object(data)])
        self.assertEqual([f['data'] for f in backup.storage.files.values()], [data])
        self.assertEqual(backup.failed_files, [])
        backup = self.backup([FakeS3Object(data)], key=KEY)
        self.assertEqual([f['size'] for f in backup.storage.files.values()], [encrypted_size(len(data))])
        self.assertEqual(backup.failed_files, [])

    def test_a_damaged_read_is_not_stored_and_the_rest_carries_on(self):
        good, bad = os.urandom(20000), os.urandom(20000)
        for key in (None, KEY):
            with self.subTest(encrypted=bool(key)):
                backup = self.backup([FakeS3Object(bad, key='photos/bad.jpg', served=bad[::-1]),
                                      FakeS3Object(good, key='photos/good.jpg')], key=key)
                self.assertEqual([k.rsplit('/', 1)[1] for k in backup.storage.files], ['good.jpg'])
                self.assertEqual(backup.failed_files, ['photos/bad.jpg'])
                self.assertEqual(len(backup.logger.errors), 1)

    def test_an_incomplete_copy_is_removed_so_the_next_run_tries_again(self):
        for key in (None, KEY):
            with self.subTest(encrypted=bool(key)):
                backup = self.backup([FakeS3Object(os.urandom(20000))], storage=FakeStorage(lose=1), key=key)
                self.assertEqual(backup.storage.files, {})
                self.assertEqual(backup.failed_files, ['photos/a.jpg'])

    def test_an_incomplete_copy_that_cannot_be_deleted_is_replaced(self):
        data = os.urandom(20000)
        for key in (None, KEY):
            for mode in ('overwrite', 'protect', 'history'):
                with self.subTest(encrypted=bool(key), mode=mode):
                    storage = FakeStorage(lose=1)
                    with patch.object(storage, 'delete', side_effect=PermissionError):
                        first = self.backup([FakeS3Object(data)], storage=storage, key=key, mode=mode)
                    self.assertEqual((first.failed_files, len(storage.files)), (['photos/a.jpg'], 1))
                    storage.lose = 0
                    second = self.backup([FakeS3Object(data)], storage=storage, key=key, mode=mode)
                    self.assertEqual((second.failed_files, second.changed_files), ([], []))
                    size = encrypted_size(len(data)) if key else len(data)
                    self.assertEqual([f['size'] for f in storage.files.values()], [size])

    def test_a_good_copy_is_not_uploaded_again(self):
        # whichever way it was stored: turning encryption on does not re-send everything
        data = os.urandom(CHUNK_SIZE + 5)
        for stored_key, key in ((None, None), (KEY, KEY), (None, KEY), (KEY, None)):
            with self.subTest(stored=bool(stored_key), now=bool(key)):
                storage = self.backup([FakeS3Object(data)], key=stored_key).storage
                with patch.object(storage, 'upload') as upload:
                    self.backup([FakeS3Object(data)], storage=storage, key=key)
                upload.assert_not_called()

    def test_history_keeps_a_version_only_once_the_new_file_can_be_read(self):
        new = os.urandom(20000)
        storage = self.backup([FakeS3Object(b'old')]).storage
        for _ in range(3):
            backup = self.backup([FakeS3Object(new, served=new[::-1])], storage=storage, mode='history')
            self.assertEqual((backup.failed_files, storage.kept), (['photos/a.jpg'], []))
        backup = self.backup([FakeS3Object(new)], storage=storage, mode='history')
        self.assertEqual((backup.failed_files, backup.changed_files), ([], ['photos/a.jpg']))
        self.assertEqual(storage.kept, [b'old'])
        self.assertEqual([f['data'] for f in storage.files.values()], [new])

    def test_an_error_that_is_not_about_the_file_stops_the_run(self):
        storage = FakeStorage()

        def upload(*args, **kwargs):
            raise ConnectionResetError
        storage.upload = upload
        with self.assertRaises(ConnectionResetError):
            self.backup([FakeS3Object(b'abc')], storage=storage)


@unittest.skipIf(backup_s3 is None, 'boto3 is not installed')
@override_settings(BACKUP_CONFIGS={}, BACKUP_ENCRYPTION=None, BACKUP_STORAGE=None, BACKUP_DB_TIERS=False,
                   AWS_ACCESS_KEY_ID='', AWS_SECRET_ACCESS_KEY='', AWS_PRIVATE_STORAGE_BUCKET_NAME='bucket')
class RunErrorTest(SimpleTestCase):
    """Which error a run ends with."""

    def run_backup(self, changed, failed, mode='protect'):
        backup = Backup.__new__(Backup)
        backup.logger = Log()
        backup.config = SimpleNamespace(name='default', root='root', include_db=False, file_sources=[],
                                        s3_dirs=[('photos', 'media')], changed_files=mode)
        s3 = SimpleNamespace(backup=lambda *args: None, changed_files=changed, failed_files=failed)
        with patch('cloud_backup.backup.BackupS3', return_value=s3), \
                patch.object(Backup, 'storage', new_callable=PropertyMock):
            backup._backup_db_and_folders({}, 'public', None, False, False, False, True, None, None)

    def test_failed_files_are_not_hidden_by_changed_ones(self):
        with self.assertRaises(FailedFilesError) as e:
            self.run_backup(['changed.jpg'], ['failed.jpg'])
        self.assertIn('failed.jpg', str(e.exception))
        self.assertIn('changed.jpg', str(e.exception))

    def test_one_or_the_other(self):
        with self.assertRaises(ChangedFilesError):
            self.run_backup(['changed.jpg'], [])
        with self.assertRaises(FailedFilesError) as e:
            self.run_backup(['changed.jpg'], ['failed.jpg'], mode='history')
        self.assertNotIn('changed.jpg', str(e.exception))
        self.run_backup(['changed.jpg'], [], mode='history')
