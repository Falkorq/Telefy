"""Audio analysis, acquisition and transcoding."""

from .providers import (
    AudioProvider,
    LocalProvider,
    StreamripProvider,
    YtDlpProvider,
    build_providers,
)
from .service import AcquiredAudio, AudioAcquirer
from .transcode import (
    AudioTooLarge,
    AudioTranscodeError,
    ensure_playable_audio,
    quality_label,
    run_command,
    tag_audio,
)

__all__ = [
    "AcquiredAudio",
    "AudioAcquirer",
    "AudioProvider",
    "AudioTooLarge",
    "AudioTranscodeError",
    "LocalProvider",
    "StreamripProvider",
    "YtDlpProvider",
    "build_providers",
    "ensure_playable_audio",
    "quality_label",
    "run_command",
    "tag_audio",
]
