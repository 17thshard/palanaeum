import abc
import importlib
import os
import pathlib

from django.conf import settings

from palanaeum.cloud.exceptions import FileNotStored, InvalidSourceError, UploadFailed
from palanaeum.configuration import CONFIG_ENTRIES, get_config
from palanaeum.models import AudioSource, ConfigEntry, ImageSource, RelatedSite

CLOUD_BACKENDS = {
    'none': None,
    'b2': 'palanaeum.cloud.b2.B2'
}

MAX_PART_FILE_SIZE = 20*1024*1024  # 20 Mb per part, to not clog memory


class CloudBackend(abc.ABC):
    """
    An abstract class defining interface required by Palanaeum
    to use a cloud backend to store files.
    """
    def __init__(self, cloud_login, cloud_passwd):
        self.cloud_login = cloud_login
        self.cloud_passwd = cloud_passwd

    @abc.abstractclassmethod
    def test_configuration(cls):
        """
        Test if the configuration stored in database is correct.
        Raise ConfigurationError if it's not.
        """
        raise NotImplementedError

    @abc.abstractmethod
    def get_file_info(self, source):
        """
        Returns data about the file stored in the cloud.
        """
        raise NotImplementedError

    @staticmethod
    def _normalize_remote_name(file_name: str) -> str:
        return str(file_name).replace('\\', '/').lstrip('/')

    @staticmethod
    def _get_config_entry_local_path(config_entry: ConfigEntry) -> str:
        if not config_entry.value or config_entry.value == 'None':
            return ''
        media_root = pathlib.Path(settings.MEDIA_ROOT).resolve()
        candidate = (media_root / config_entry.value).resolve()
        if not candidate.is_relative_to(media_root):
            raise InvalidSourceError(
                f"ConfigEntry {config_entry.key!r} path {config_entry.value!r} escapes MEDIA_ROOT."
            )
        return str(candidate)

    @classmethod
    def _get_artifact_remote_name(cls, artifact) -> str:
        if isinstance(artifact, AudioSource):
            if not artifact.raw_file:
                raise FileNotStored(f"AudioSource {artifact.pk} has no raw file.")
            return cls._normalize_remote_name(artifact.raw_file.name)
        if isinstance(artifact, ImageSource):
            if not artifact.file:
                raise FileNotStored(f"ImageSource {artifact.pk} has no file.")
            return cls._normalize_remote_name(artifact.file.name)
        if isinstance(artifact, RelatedSite):
            if not artifact.image:
                raise FileNotStored(f"RelatedSite {artifact.pk} has no image.")
            return cls._normalize_remote_name(artifact.image.name)
        if isinstance(artifact, ConfigEntry):
            if CONFIG_ENTRIES.get(artifact.key, (None,))[0] != 'file':
                raise InvalidSourceError(f"ConfigEntry {artifact.key!r} is not a file config entry.")
            if not cls._get_config_entry_local_path(artifact):
                raise FileNotStored(f"ConfigEntry {artifact.key!r} has no file.")
            return cls._normalize_remote_name(artifact.value)
        raise InvalidSourceError(f"Unsupported cloud artifact type: {type(artifact).__name__}")

    def _upload_audio_source(self, audio_source: AudioSource, **kwargs):
        if audio_source.status == AudioSource.STORED_IN_CLOUD:
            return

        if not audio_source.raw_file or not os.path.isfile(audio_source.raw_file.path):
            raise FileNotFoundError

        if audio_source.status != AudioSource.READY:
            raise InvalidSourceError

        file_path = audio_source.raw_file.path
        headers = {
            'Event-Id': str(audio_source.event_id),
            'Event-Name': audio_source.event.name,
            'Title': audio_source.title,
        }

        cloud_status = self.upload_file(
            file_path, headers, self._normalize_remote_name(audio_source.raw_file.name)
        )
        if not cloud_status:
            raise UploadFailed(f"Cloud upload returned empty response for {audio_source}.")

        audio_source.cloud_status = cloud_status
        audio_source.status = AudioSource.STORED_IN_CLOUD
        audio_source.save()

    def _upload_and_persist(
        self,
        artifact,
        *,
        local_path: str,
        remote_name: str,
        headers: dict,
        match_field: str,
        match_value,
    ):
        if artifact.cloud_status:
            return

        if not local_path or not os.path.isfile(local_path):
            raise FileNotFoundError

        cloud_status = self.upload_file(local_path, headers, self._normalize_remote_name(remote_name))
        if not cloud_status:
            raise UploadFailed(f"Cloud upload returned empty response for {artifact}.")

        artifact.cloud_status = cloud_status
        type(artifact).objects.filter(pk=artifact.pk, **{match_field: match_value}).update(
            cloud_status=cloud_status
        )

    def _download_to_path(self, remote_name: str, dest_path: str):
        parent = os.path.dirname(dest_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self.download_file(remote_name, dest_path)

    def _upload_image_source(self, image_source: ImageSource, **kwargs):
        self._upload_and_persist(
            image_source,
            local_path=image_source.file.path if image_source.file else '',
            remote_name=image_source.file.name if image_source.file else '',
            headers={
                'Event-Id': str(image_source.event_id),
                'Event-Name': image_source.event.name,
                'Title': image_source.title,
            },
            match_field='file',
            match_value=image_source.file.name,
        )

    def _upload_related_site(self, related_site: RelatedSite, **kwargs):
        self._upload_and_persist(
            related_site,
            local_path=related_site.image.path if related_site.image else '',
            remote_name=related_site.image.name if related_site.image else '',
            headers={
                'Artifact-Type': 'related_site',
                'Site-Id': str(related_site.pk),
                'Site-Name': related_site.name,
            },
            match_field='image',
            match_value=related_site.image.name,
        )

    def _upload_config_entry(self, config_entry: ConfigEntry, **kwargs):
        if CONFIG_ENTRIES.get(config_entry.key, (None,))[0] != 'file':
            raise InvalidSourceError(f"ConfigEntry {config_entry.key!r} is not a file config entry.")

        if config_entry.cloud_status:
            return

        self._upload_and_persist(
            config_entry,
            local_path=self._get_config_entry_local_path(config_entry),
            remote_name=config_entry.value,
            headers={
                'Artifact-Type': 'config',
                'Config-Key': config_entry.key,
            },
            match_field='value',
            match_value=config_entry.value,
        )

    def upload_source(self, source, **kwargs):
        """
        Upload specified AudioSource or ImageSource to the cloud.
        Update the source metadata field with associated information.
        """
        if isinstance(source, AudioSource):
            self._upload_audio_source(source, **kwargs)
            return
        if isinstance(source, ImageSource):
            self._upload_image_source(source, **kwargs)
            return
        raise InvalidSourceError(f"Unsupported source type: {type(source).__name__}")

    def upload_artifact(self, artifact, **kwargs):
        """
        Upload any supported primary artifact (AudioSource, ImageSource,
        RelatedSite, or file-type ConfigEntry) to the cloud.
        """
        if isinstance(artifact, (AudioSource, ImageSource)):
            self.upload_source(artifact, **kwargs)
            return
        if isinstance(artifact, RelatedSite):
            self._upload_related_site(artifact, **kwargs)
            return
        if isinstance(artifact, ConfigEntry):
            self._upload_config_entry(artifact, **kwargs)
            return
        raise InvalidSourceError(f"Unsupported cloud artifact type: {type(artifact).__name__}")

    def download_source(self, source, **kwargs):
        """
        Download given AudioSource or ImageSource original file from cloud storage.
        """
        if isinstance(source, AudioSource):
            remote_name = self._get_artifact_remote_name(source)
            dest_path = source.raw_file.path
        elif isinstance(source, ImageSource):
            remote_name = self._get_artifact_remote_name(source)
            dest_path = source.file.path
        else:
            raise InvalidSourceError(f"Unsupported source type: {type(source).__name__}")

        self._download_to_path(remote_name, dest_path)

    def download_artifact(self, artifact, **kwargs):
        """
        Download any supported primary artifact from cloud storage back to its local path.
        """
        if isinstance(artifact, (AudioSource, ImageSource)):
            self.download_source(artifact, **kwargs)
            return
        if isinstance(artifact, RelatedSite):
            remote_name = self._get_artifact_remote_name(artifact)
            dest_path = artifact.image.path
        elif isinstance(artifact, ConfigEntry):
            remote_name = self._get_artifact_remote_name(artifact)
            dest_path = self._get_config_entry_local_path(artifact)
        else:
            raise InvalidSourceError(f"Unsupported cloud artifact type: {type(artifact).__name__}")

        self._download_to_path(remote_name, dest_path)

    @abc.abstractmethod
    def upload_file(self, file_path, extra_params=None, file_name=""):
        """
        Use this function to store a file in the cloud.
        """
        raise NotImplementedError

    @abc.abstractmethod
    def download_file(self, file_name, dest_path: str):
        """
        Download a file by it's name.
        """
        raise NotImplementedError

    @abc.abstractmethod
    def get_download_url(self, source):
        """
        Return an URL that will allow anyone to download the original file.
        The URL may expire after some time.
        """
        raise NotImplementedError


def get_cloud_backend() -> CloudBackend:
    """
    Returns an instance of CloudBackend subclass configured and ready for action.
    If there is no cloud backend configured, None is returned.
    """
    backend_name = get_config('cloud_backend')
    if not backend_name or CLOUD_BACKENDS[backend_name] is None:
        return None
    package, class_name = CLOUD_BACKENDS[backend_name].rsplit('.', maxsplit=1)
    backend_class = getattr(importlib.import_module(package), class_name)
    assert(issubclass(backend_class, CloudBackend))
    cloud_login = get_config('cloud_login')
    cloud_passwd = get_config('cloud_passwd')
    return backend_class(cloud_login, cloud_passwd)