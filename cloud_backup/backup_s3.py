import io
import boto3
import hashlib
from .base_backup import BaseBackup, CHANGED_HISTORY, CHANGED_PROTECT
from .encryption import EncryptingReader, encrypted_size

VERIFY_BLOCK = 8 * 1024 * 1024


class S3ReadError(Exception):
    """What S3 sent is not the file it has stored."""


class IncompleteCopyError(Exception):
    """The copy at the destination is not the size it should be."""


class S3File(io.RawIOBase):
    """
    Binary stream to access S3 files. Provides seek and read a variable number of bytes.

    A file read from start to end is checked against its ETag before the last block is
    handed over, so an upload of the wrong bytes fails rather than completing: once a
    copy is stored with the file's ETag, later runs take it as already backed up.
    """

    def __init__(self, s3_object):
        self.s3_object = s3_object
        self.position = 0
        self.hashed = 0  # how much of the file is in md5
        self.md5 = hashlib.md5()
        self.error = None

    def __repr__(self):
        return "<%s s3_object=%r>" % (type(self).__name__, self.s3_object)

    @property
    def size(self):
        return self.s3_object.content_length

    def tell(self):
        return self.position

    def seek(self, offset, whence=io.SEEK_SET):
        if whence == io.SEEK_SET:
            self.position = offset
        elif whence == io.SEEK_CUR:
            self.position += offset
        elif whence == io.SEEK_END:
            self.position = self.size + offset
        else:
            raise ValueError("invalid whence (%r, should be %d, %d, %d)" % (
                whence, io.SEEK_SET, io.SEEK_CUR, io.SEEK_END
            ))
        return self.position

    def seekable(self):
        return True

    def read(self, size=-1):
        # googleapiclient reads 0 bytes at the end of each chunk it uploads, and there is no
        # such thing as an empty range
        if size == 0 or self.position >= self.size:
            return b''
        start = self.position
        end = self.size if size is None or size < 0 else min(start + size, self.size)
        # both ends are always given: S3 ignores a range it cannot parse, such as one with
        # no dash, and sends the whole file
        data = self.s3_object.get(Range=f'bytes={start}-{end - 1}')["Body"].read()
        if len(data) != end - start:
            self.fail(f'asked for {end - start:,} bytes from {start:,} and got {len(data):,}')
        self.check(start, data)
        self.position = end
        return data

    def check(self, start, data):
        """Hash the file as it is read, starting again when an upload rewinds."""
        if start == 0:
            self.hashed = 0
            self.md5 = hashlib.md5()
            self.error = None
        if start != self.hashed:
            return
        self.md5.update(data)
        self.hashed += len(data)
        expected = self.expected_md5()
        if self.hashed == self.size and expected and self.md5.hexdigest() != expected:
            self.fail('the contents do not match its checksum')

    def verify(self):
        """Read the whole file, raising S3ReadError if it is not what S3 has stored."""
        self.seek(0)
        while self.read(VERIFY_BLOCK):
            pass
        self.seek(0)

    def expected_md5(self):
        """The ETag, or None when it is not an md5: multipart uploads, and files encrypted
        with a KMS or customer key."""
        etag = (self.s3_object.e_tag or '').strip('"')
        if (len(etag) != 32 or self.s3_object.server_side_encryption not in (None, 'AES256')
                or self.s3_object.sse_customer_algorithm):
            return None
        return etag

    def fail(self, reason):
        # kept as well as raised, because botocore wraps an error raised while it is sending
        self.error = S3ReadError(f'{self.s3_object.key} was not read correctly: {reason}')
        raise self.error

    def readable(self):
        return True


class BackupFolders:
    """
    Keeps a dictionary of destination folder handles along with the files already
    backed up into them (whose metadata holds the source S3 ETag)
    """

    def __init__(self, backup, base_folder):
        self.base_folder = base_folder
        self.backup = backup
        self.folders = \
            {'/': {'files': backup.get_files_by_name(base_folder, include_metadata=True),
                   'folder': backup.storage.ensure_folder(base_folder, parent=backup.base_backup_dir)}
             }

    def add_folder(self, folder):
        return {
            'files': self.backup.get_files_by_name(self.base_folder + '/' + folder, include_metadata=True),
            'folder': self.backup.storage.ensure_folder(folder, parent=self.folders['/']['folder']),
        }

    def file_status(self, folder, file, file_hash, size):
        """'match' - already backed up, 'new' - not in the backup, 'changed' - backed
        up with different contents, 'incomplete' - backed up, but the copy is the wrong
        size and could not be deleted at the time"""
        if file == '':
            return 'match'
        if folder not in self.folders:
            self.folders[folder] = self.add_folder(folder)
        existing = self.folders[folder]['files'].get(file)
        if not existing:
            return 'new'
        copies = [f for f in existing if BackupS3.get_etag(f) == file_hash]
        if not copies:
            return 'changed'
        return 'match' if any(f['size'] == BackupS3.stored_size(f, size) for f in copies) else 'incomplete'

    def existing_file(self, folder, file):
        return self.folders[folder]['files'][file][0]

    def parent(self, folder):
        return self.folders[folder]['folder']


class BackupS3(BaseBackup):
    """
    Copies files from a folder and sub folders in an S3 bucket to the backup storage.
    Will skip files where the S3 ETag matches the value stored in the file's metadata.
    """

    def __init__(self, access_key_id, access_key, storage, backup_dir, logger, config=None):
        super().__init__(storage, backup_dir, logger, config=config)
        self.s3 = boto3.resource('s3',  aws_access_key_id=access_key_id,  aws_secret_access_key=access_key)
        self.changed_files = []
        self.failed_files = []

    @staticmethod
    def get_etag(f):
        metadata = f.get('metadata', {})
        # S3-compatible destinations return metadata keys lower-cased
        return metadata.get('ETag', metadata.get('etag'))

    @staticmethod
    def stored_size(f, source_size):
        """The size a copy of a source file should be, by whether that copy is encrypted"""
        return encrypted_size(source_size) if f.get('metadata', {}).get('encrypted') == '1' else source_size

    def backup(self, bucket_name, prefix, destination):
        """ Backup from a S3 prefix (folder) to the backup storage
        :param bucket_name:
        :param prefix:  consider like a folder with no trailing /
        :param destination:
        :return:
        """

        mode = self.config.changed_files
        lock_days = self.storage.lock_days('file')
        folders = BackupFolders(self, destination)
        bucket = self.s3.Bucket(name=bucket_name)
        for f in bucket.objects.filter(Prefix=prefix):
            filename = f.key.split('/')[-1]
            path = f.key[len(prefix) + 1:-1*(len(filename) + 1)]
            if path == '':
                path = '/'
            status = folders.file_status(path, filename, f.e_tag, f.size)
            if status == 'match':
                self.logger.info(f'found {f.key}')
                continue
            if status == 'changed' and mode == CHANGED_PROTECT:
                self.changed_files.append(f.key)
                self.logger.warning(f'NOT backing up {f.key} - it no longer matches its existing backup')
                continue
            if status == 'incomplete':
                # replaced in every mode: it is not a backup of anything
                self.logger.warning(f'The copy of {f.key} is incomplete - replacing it')
            self.logger.info(f'Backing up {f.key}')
            source = s3_file = S3File(self.s3.Object(bucket_name, f.key))
            stored_size = source.size
            # dedup compares the source ETag stored in metadata, so it is unaffected
            # by the stored bytes being encrypted
            metadata = {'ETag': f.e_tag}
            if self.encryption_key is not None:
                s3_file = EncryptingReader(source, source.size, self.encryption_key, logger=self.logger)
                stored_size = s3_file.total_size
                metadata['encrypted'] = '1'
            try:
                if status == 'changed' and mode == CHANGED_HISTORY:
                    # read it through first: a source that can't be read would otherwise
                    # have another version of the same old copy kept on every run
                    source.verify()
                    self.changed_files.append(f.key)
                    self.logger.warning(f'{f.key} changed - keeping the previous backup version')
                    self.storage.keep_version(folders.existing_file(path, filename), lock_days=lock_days)
                stored_file = self.storage.upload(folders.parent(path), filename, s3_file,
                                                  metadata=metadata, lock_days=lock_days)
                self.check_size(stored_file, stored_size)
            except Exception as e:
                error = e if isinstance(e, IncompleteCopyError) else source.error
                if error is None:
                    raise
                # one bad file does not stop the others - Backup fails the run at the end
                self.failed_files.append(f.key)
                self.logger.error(f'NOT backed up: {f.key} - {error}')

    def check_size(self, stored_file, size):
        if int(stored_file['size']) == size:
            return
        try:
            # if this is refused, the next run sees the size is wrong and replaces it
            self.storage.delete(stored_file['id'])
        except Exception as e:  # noqa: BLE001 - the credentials may not be allowed to delete
            self.logger.warning(f"Could not remove the incomplete copy {stored_file['name']}: {e}")
        raise IncompleteCopyError(f"the copy is {int(stored_file['size']):,} bytes and should be {size:,}")
