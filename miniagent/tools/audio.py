"""Model-invoked audio observations; only the selected clip is archived."""
from .. import audio, images
from ..tool_errors import ToolError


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
            raise ToolError('Audio path must be a regular file.', 'UNSUPPORTED_FILE')
        try:
            with target.open('rb') as stream:
                data, info = audio.clip(stream, start_seconds, duration_seconds)
            ref = images.snapshot_one(self.session, self.vision_config, data, kind='audio')
        except ValueError as error:
            raise ToolError(str(error), 'UNSUPPORTED_FILE') from error
        kind = images.mime(data)
        return {'ok': True, 'path': self._relative(target), 'mime': kind, 'bytes': len(data), **info,
                'tool_audio': {**ref, 'mime': kind, 'estimated_tokens': info['estimated_tokens']}}
