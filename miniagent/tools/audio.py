"""Model-invoked audio observations; only the selected clip is archived."""
from .. import audio, images
from ..tool_errors import ToolError, tool_failure


def _too_large(error):
    limit = error.details.get('max_clip_seconds', 0)
    action = (f'Retry with duration_seconds between 0.1 and {limit}.' if limit >= 0.1 else
              'Use a smaller PCM WAV or whole MP3 within 4 MiB and 20 minutes.')
    return tool_failure('MEDIA_TOO_LARGE', str(error), next_action=action, **error.details)


class AudioTools:
    @property
    def audio_enabled(self):
        return (self.session is not None and images.audio_route(self.vision_config, self.vision_mode) == 'Responses'
                and not images.active_video(self.session))

    def _listen_audio(self, path, start_seconds=0, duration_seconds=None):
        target = self._path(path, read_only=True)
        if not target.exists():
            raise ToolError('Audio file does not exist.', 'NOT_FOUND')
        if not target.is_file() or target.is_symlink():
            return tool_failure('UNSUPPORTED_FILE', 'Audio path must be a regular file.',
                                next_action='Select a regular PCM WAV or MP3 file.')
        try:
            with target.open('rb') as stream:
                data, info = audio.clip(stream, start_seconds, duration_seconds)
            ref = images.snapshot_one(self.session, self.vision_config, data, kind='audio')
        except audio.TooLarge as error:
            return _too_large(error)
        except ValueError as error:
            return tool_failure('UNSUPPORTED_FILE', str(error),
                                next_action='Check the PCM WAV time range or select a whole MP3.')
        kind = images.mime(data)
        return {'ok': True, 'path': self._relative(target), 'mime': kind, 'bytes': len(data), **info,
                'tool_audio': {**ref, 'mime': kind, 'estimated_tokens': info['estimated_tokens']}}
