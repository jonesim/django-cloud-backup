from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from cloud_backup.backup_local_files import BackupLocal
from cloud_backup.storages.gdrive import FOLDER_MIME_TYPE, GDriveStorage


class RestoreFolderTests(SimpleTestCase):
    def test_drive_paths_are_not_repeated_when_restoring_media(self):
        with patch('cloud_backup.storages.gdrive.GoogleDrive') as client:
            storage = GDriveStorage(credentials=None)
        drive = client.return_value
        drive.find_create_folder.return_value = {'id': 'root'}
        drive.get_folder.return_value = {'id': 'media'}
        storage._list_raw = Mock(side_effect=[
            [{'id': 'photos', 'name': 'photos', 'mimeType': FOLDER_MIME_TYPE}],
            [{'id': 'first', 'name': 'media/photos/cat.jpg'},
             {'id': 'second', 'name': '/srv/media/photos/cat.jpg'},
             {'id': 'newer', 'name': 'cat.jpg'},
             {'id': 'third', 'name': r'C:\media\photos\dog.jpg'},
             {'id': 'upper', 'name': 'DOG.JPG'},
             {'id': 'current', 'name': 'bird.jpg'}],
        ])

        def download(file_id, file_name, local_folder):
            self.assertNotIn('/', file_name)
            self.assertNotIn('\\', file_name)
            Path(local_folder, file_name).write_text(file_id)
            return file_name

        drive.get_file_contents.side_effect = download
        backup = BackupLocal(storage, 'root', Mock(), config=Mock(encryption_key=None))
        with TemporaryDirectory() as destination:
            Path(destination, 'probe').touch()
            upper = 'DOG (2).JPG' if Path(destination, 'PROBE').exists() else 'DOG.JPG'
            backup.restore_folder('media', destination)
            photos = Path(destination, 'media', 'photos')
            self.assertEqual({p.name: p.read_text() for p in photos.iterdir()}, {
                'cat.jpg': 'first', 'cat (2).jpg': 'second', 'cat (3).jpg': 'newer',
                'dog.jpg': 'third', upper: 'upper', 'bird.jpg': 'current',
            })
