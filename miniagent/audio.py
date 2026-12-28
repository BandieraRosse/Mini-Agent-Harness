"""Bounded local audio inspection. No decoder, network or external process."""
import io
import math
import struct
import wave

MAX_SECONDS = 20 * 60
MAX_BYTES = 4 * 1024 * 1024
TOKENS_PER_SECOND = 10
MAX_TOKENS = MAX_SECONDS * TOKENS_PER_SECOND


def _info(frames, rate, channels, start=0):
    if not 0 < frames <= rate * MAX_SECONDS:
        raise ValueError('音频为空或超过 20 分钟，请选择更短的片段。')
    return {'sample_rate': rate, 'channels': channels, 'start_seconds': start / rate,
            'duration_seconds': frames / rate, 'estimated_tokens': math.ceil(frames * TOKENS_PER_SECOND / rate)}


def _read_pcm(reader, start, duration):
    channels, width, rate, total = reader.getparams()[:4]
    offset = math.floor(start * rate)
    if offset >= total:
        raise ValueError('音频起点超出文件时长。')
    count = total - offset
    if duration is not None:
        count = min(count, math.floor(duration * rate))
    info = _info(count, rate, channels, offset)
    size = count * channels * width
    if size + 44 > MAX_BYTES:
        raise ValueError('WAV 片段超过 4 MiB，请缩短 duration_seconds。')
    reader.setpos(offset)
    pcm = reader.readframes(count)
    if len(pcm) != size:
        raise ValueError('WAV 数据不完整。')
    out = io.BytesIO()
    with wave.open(out, 'wb') as writer:
        writer.setparams((channels, width, rate, count, 'NONE', ''))
        writer.writeframes(pcm)
    return out.getvalue(), info


def _wav(stream, start, duration):
    try:
        with wave.open(stream, 'rb') as reader:
            return _read_pcm(reader, start, duration)
    except (EOFError, wave.Error, struct.error, RuntimeError, OverflowError, OSError) as error:
        raise ValueError('无法读取 WAV，请使用完整的 PCM WAV 文件。') from error


# MPEG Layer III: each frame can use a different bit rate. Do not estimate
# elapsed time from file size or include ID3 bytes in a tool observation.
_BITRATES = ((0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0),
             (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0))


def _frame(header):
    sync, flags, spec, mode = header
    version = (flags >> 3) & 3
    index = (spec >> 2) & 3
    v1 = version == 3
    bitrate = _BITRATES[v1][spec >> 4]
    if sync != 255 or flags & 0xe6 != 0xe2 or version == 1 or index == 3 or not bitrate:
        raise ValueError('无效的 MP3 帧。')
    divisor = {3: 1, 2: 2, 0: 4}[version]
    rate = (44100, 48000, 32000)[index] // divisor
    samples = 1152 if v1 else 576
    size = samples * 125 * bitrate // rate + ((spec >> 1) & 1)
    return size, samples, rate, 1 if mode >> 6 == 3 else 2


def _mp3_bounds(data):
    start, end = 0, len(data)
    if data.startswith(b'ID3'):
        if len(data) < 10 or max(data[6:10]) >= 128:
            raise ValueError('无效的 MP3 标签。')
        start = 10 + sum(n << shift for n, shift in zip(data[6:10], (21, 14, 7, 0)))
        if data[3] == 4 and data[5] & 16:
            start += 10
    if data[-128:-125] == b'TAG':
        end -= 128
    return start, end


def _mp3(data):
    first, end = _mp3_bounds(data)
    pos, samples, rate, channels = first, 0, 0, 0
    while pos + 4 <= end:
        size, count, current, channels = _frame(data[pos:pos + 4])
        if rate and current != rate:
            raise ValueError('MP3 采样率不一致。')
        rate = current
        samples += count
        pos += size
    if pos != end or not rate:
        raise ValueError('MP3 数据不完整。')
    return data[first:end], _info(samples, rate, channels)


def clip(stream, start=0, duration=None):
    header = stream.read(12)
    stream.seek(0)
    if header.startswith(b'RIFF') and header[8:] == b'WAVE':
        return _wav(stream, start, duration)
    if start or duration is not None:
        raise ValueError('仅 PCM WAV 支持按时间截取；MP3 请整段读取。')
    data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError('MP3 超过 4 MiB。')
    return _mp3(data)
