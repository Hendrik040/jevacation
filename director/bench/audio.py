"""Reading, resampling and writing WAV recordings for the speech-to-text benchmark.

The benchmark plays one recording of the presenter to several engines. Each engine wants its
own format: WhisperLiveKit takes 16 kHz mono 16-bit samples, and Chrome's fake microphone
takes a 48 kHz mono WAV file. This module brings any uncompressed PCM WAV file into either form.

Everything is done with the standard library (`wave` and `array`), in plain Python, because
the `audioop` module no longer exists in Python 3.13. Inside the program a recording is always
mono with 16-bit samples (`Audio`).
"""

from __future__ import annotations

import struct
import sys
import wave
from array import array
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "Audio",
    "AudioError",
    "CONVERT_HINT",
    "WavInfo",
    "pcm16_bytes",
    "read_wav",
    "resample",
    "wav_info",
    "write_wav",
]

CONVERT_HINT = "Convert it first: ffmpeg -i in.m4a -ar 16000 -ac 1 out.wav"
"""The fix that every message about an unreadable recording ends with."""

_SUPPORTED_BITS = (8, 16, 24, 32)

_PCM = 0x0001
"""The format number of plain, uncompressed samples in the header of a WAV file. Only this kind is read."""
_EXTENSIBLE = 0xFFFE
"""The format number of a header whose real format number is in its extension."""


class AudioError(ValueError):
    """A recording could not be read or converted. The message is written for a person and says what to do."""


@dataclass(frozen=True)
class WavInfo:
    """What the header of a WAV file says about it."""

    rate: int
    """Samples per second."""
    channels: int
    bits: int
    """Bits per sample: 8, 16, 24 or 32."""
    frames: int
    """Number of sample frames (one frame holds one sample for every channel)."""

    @property
    def duration(self) -> float:
        """Length of the recording in seconds."""
        return self.frames / self.rate


@dataclass(frozen=True)
class Audio:
    """A mono recording with 16-bit samples, as the benchmark works with it."""

    rate: int
    """Samples per second."""
    samples: array
    """The samples as an `array('h')`: whole numbers from -32768 to 32767."""

    @property
    def duration(self) -> float:
        """Length of the recording in seconds."""
        return len(self.samples) / self.rate


def _format_number(path: Path) -> int | None:
    """The format number in the header of a WAV file, or None when the file has no header that can be read.

    1 is plain PCM. 3 is floating point, and other numbers are compressed kinds. The header is read
    here, and not left to the `wave` module, because what that module accepts differs between
    versions of Python: 3.15 opens floating-point files that 3.14 refused, and their samples would
    then be taken for whole numbers and come out as noise.
    """
    try:
        with open(path, "rb") as file:
            head = file.read(12)
            if len(head) < 12 or head[:4] != b"RIFF" or head[8:] != b"WAVE":
                return None
            while True:
                chunk = file.read(8)
                if len(chunk) < 8:
                    return None
                size = struct.unpack("<I", chunk[4:])[0]
                if chunk[:4] != b"fmt ":
                    # A chunk with an odd length is followed by one padding byte.
                    file.seek(size + (size & 1), 1)
                    continue
                body = file.read(min(size, 40))
                if len(body) < 2:
                    return None
                number = struct.unpack("<H", body[:2])[0]
                if number == _EXTENSIBLE and len(body) >= 26:
                    # The extension ends in a 16-byte id whose first two bytes are the real format number.
                    number = struct.unpack("<H", body[24:26])[0]
                return number
    except OSError:
        return None


def _not_pcm(path: Path) -> AudioError:
    return AudioError(
        f"{path} is a WAV file with compressed or floating-point audio, which cannot be read here. {CONVERT_HINT}"
    )


def _open(path: Path) -> wave.Wave_read:
    """Open a WAV file for reading, turning every failure into an `AudioError` that says what to do."""
    if not path.exists():
        raise AudioError(f"The recording {path} does not exist.")
    if path.is_dir():
        raise AudioError(f"{path} is a folder, not a recording. Give the path of a WAV file.")
    if _format_number(path) not in (None, _PCM):
        raise _not_pcm(path)
    try:
        return wave.open(str(path), "rb")
    except wave.Error as error:
        reason = str(error)
        if "unknown format" in reason or "unknown extended format" in reason:
            raise _not_pcm(path) from None
        raise AudioError(f"{path} is not a WAV file. {CONVERT_HINT}") from None
    except EOFError:
        raise AudioError(f"{path} is not a complete WAV file. {CONVERT_HINT}") from None
    except OSError as error:
        raise AudioError(f"The recording {path} could not be opened: {error.strerror or error}.") from None


def _info(path: Path, reader: wave.Wave_read) -> WavInfo:
    """Read and check the header of an open WAV file."""
    info = WavInfo(
        rate=reader.getframerate(),
        channels=reader.getnchannels(),
        bits=reader.getsampwidth() * 8,
        frames=reader.getnframes(),
    )
    if info.bits not in _SUPPORTED_BITS:
        raise AudioError(f"{path} has {info.bits} bits per sample. Only 8, 16, 24 and 32 are read. {CONVERT_HINT}")
    if info.channels < 1 or info.rate < 1:
        raise AudioError(f"{path} has a broken header (no channels or no sample rate). {CONVERT_HINT}")
    return info


def wav_info(path: str | Path) -> WavInfo:
    """Read only the header of a WAV file: rate, channels, bits per sample and length."""
    path = Path(path)
    reader = _open(path)
    try:
        return _info(path, reader)
    finally:
        reader.close()


def _to_16_bit(raw: bytes, bits: int) -> array:
    """Turn the sample bytes of a WAV file (little-endian) into 16-bit samples, channels still interleaved."""
    if bits == 8:
        # 8-bit WAV audio is unsigned, with silence at 128.
        return array("h", [(value - 128) << 8 for value in raw])
    if bits == 16:
        samples = array("h")
        samples.frombytes(raw)
        if sys.byteorder == "big":
            samples.byteswap()
        return samples
    if bits == 24:
        # The two upper bytes of every sample are its 16-bit value; the lowest byte is dropped.
        packed = bytearray(len(raw) // 3 * 2)
        packed[0::2] = raw[1::3]
        packed[1::2] = raw[2::3]
    else:
        packed = bytearray(len(raw) // 4 * 2)
        packed[0::2] = raw[2::4]
        packed[1::2] = raw[3::4]
    samples = array("h")
    samples.frombytes(bytes(packed))
    if sys.byteorder == "big":
        samples.byteswap()
    return samples


def _mix_down(samples: array, channels: int) -> array:
    """Average the channels of interleaved samples into one channel."""
    if channels == 1:
        return samples
    columns = [samples[channel::channels] for channel in range(channels)]
    if channels == 2:
        # Floor division by two keeps the result inside 16 bits without a clipping step.
        return array("h", [(left + right) // 2 for left, right in zip(columns[0], columns[1])])
    return array("h", [sum(frame) // channels for frame in zip(*columns)])


def read_wav(path: str | Path) -> Audio:
    """Read an uncompressed PCM WAV file as mono 16-bit audio at the file's own sample rate.

    8, 16, 24 and 32 bits per sample are read (24 and 32 bit samples lose their lowest bits), with
    any number of channels, which are averaged. A compressed WAV file, a file in another format, a
    missing file and a file without audio raise `AudioError` with a sentence that says what to do.
    """
    path = Path(path)
    reader = _open(path)
    try:
        info = _info(path, reader)
        try:
            raw = reader.readframes(info.frames)
        except (wave.Error, EOFError, OSError):
            raise AudioError(f"{path} is damaged and could not be read to its end. {CONVERT_HINT}") from None
    finally:
        reader.close()
    frame_bytes = info.channels * info.bits // 8
    # A file that was cut off can end in the middle of a frame. The incomplete frame is dropped.
    raw = raw[: len(raw) // frame_bytes * frame_bytes]
    if not raw:
        raise AudioError(f"{path} holds no audio. Record the passage again, or give another file.")
    return Audio(rate=info.rate, samples=_mix_down(_to_16_bit(raw, info.bits), info.channels))


def _clip(value: float) -> int:
    """Round to the nearest 16-bit sample value, clipping what does not fit instead of wrapping around."""
    whole = int(round(value))
    return 32767 if whole > 32767 else -32768 if whole < -32768 else whole


def _average_down(samples: array, from_rate: int, to_rate: int) -> array:
    """Lower the sample rate: every output sample is the average of the input over its own span of time.

    This is the method of the resampler in stage/stt/core.js. Averaging is a simple low-pass
    filter, so the high tones above the new rate's range are damped instead of folding into the
    speech band. Positions are whole numbers (one input sample is `to_rate` units wide, one output
    sample needs `from_rate` units), so nothing drifts over a long recording.
    """
    if from_rate % to_rate == 0:
        step = from_rate // to_rate
        usable = len(samples) // step * step
        columns = [samples[offset:usable:step] for offset in range(step)]
        return array("h", [_clip(sum(group) / step) for group in zip(*columns)])
    out = array("h")
    total = 0
    filled = 0
    for sample in samples:
        left = to_rate
        while filled + left >= from_rate:
            take = from_rate - filled
            out.append(_clip((total + sample * take) / from_rate))
            total = 0
            filled = 0
            left -= take
        total += sample * left
        filled += left
    return out


def _interpolate_up(samples: array, from_rate: int, to_rate: int) -> array:
    """Raise the sample rate: every output sample lies on the straight line between its two neighbours."""
    size = len(samples)
    count = size * to_rate // from_rate
    last = size - 1
    out = array("h", bytes(2 * count))
    for index in range(count):
        # Output sample `index` sits at input position index * from_rate / to_rate, kept as a whole
        # number and a remainder so that no rounding error builds up.
        at, rest = divmod(index * from_rate, to_rate)
        here = samples[at]
        if rest and at < last:
            out[index] = _clip(here + (samples[at + 1] - here) * rest / to_rate)
        else:
            out[index] = here
    return out


def resample(audio: Audio, rate: int) -> Audio:
    """Bring a recording to another sample rate. The length in seconds stays the same.

    Going up, the new samples are found by linear interpolation between their two neighbours.
    Going down, every new sample is the average of the old samples in its span of time, which is
    linear interpolation with the smoothing a lower rate needs (plain interpolation would let high
    tones fold into the speech band). The same rate returns the recording unchanged.
    """
    if not isinstance(rate, int) or isinstance(rate, bool) or rate <= 0:
        raise AudioError(f"A sample rate must be a whole number above zero. It was given {rate!r}.")
    if rate == audio.rate:
        return audio
    if rate < audio.rate:
        return Audio(rate=rate, samples=_average_down(audio.samples, audio.rate, rate))
    return Audio(rate=rate, samples=_interpolate_up(audio.samples, audio.rate, rate))


def pcm16_bytes(audio: Audio) -> bytes:
    """The samples as raw 16-bit little-endian bytes, which is what WhisperLiveKit and WAV files hold."""
    if sys.byteorder == "big":
        swapped = array("h", audio.samples)
        swapped.byteswap()
        return swapped.tobytes()
    return audio.samples.tobytes()


def write_wav(path: str | Path, audio: Audio) -> None:
    """Write a recording as a mono 16-bit PCM WAV file. An existing file is replaced."""
    path = Path(path)
    try:
        # The file is opened here and not by `wave`: on Python 3.11 and 3.12 a `wave` writer that
        # cannot open its file leaves a stray "Exception ignored" traceback behind our own message.
        with open(path, "wb") as file, wave.open(file, "wb") as writer:
            writer.setnchannels(1)
            writer.setsampwidth(2)
            writer.setframerate(audio.rate)
            writer.writeframes(pcm16_bytes(audio))
    except OSError as error:
        raise AudioError(f"The recording {path} could not be written: {error.strerror or error}.") from None
