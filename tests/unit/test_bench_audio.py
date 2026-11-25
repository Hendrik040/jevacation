"""Tests of director/bench/audio.py: reading, resampling and writing WAV recordings."""

from __future__ import annotations

import gc
import math
import struct
import sys
import wave
from array import array
from pathlib import Path

import pytest

from director.bench.audio import (
    CONVERT_HINT,
    Audio,
    AudioError,
    pcm16_bytes,
    read_wav,
    resample,
    wav_info,
    write_wav,
)


def sine(rate: int, seconds: float, freq: float, amplitude: float = 0.5) -> list[float]:
    """A sine wave as floats between -1 and 1."""
    return [amplitude * math.sin(2 * math.pi * freq * i / rate) for i in range(int(rate * seconds))]


def encode(values: list[float], bits: int) -> bytes:
    """Encode floats between -1 and 1 as little-endian PCM of the given width."""
    out = bytearray()
    for value in values:
        if bits == 8:
            out.append(max(0, min(255, round(value * 127) + 128)))
        else:
            top = (1 << (bits - 1)) - 1
            out += max(-top - 1, min(top, round(value * top))).to_bytes(bits // 8, "little", signed=True)
    return bytes(out)


def write_raw(path: Path, rate: int, channels: int, bits: int, frames: bytes) -> Path:
    """Write a WAV file with the standard library from already encoded frames."""
    with wave.open(str(path), "wb") as writer:
        writer.setnchannels(channels)
        writer.setsampwidth(bits // 8)
        writer.setframerate(rate)
        writer.writeframes(frames)
    return path


def interleave(*channels: bytes, width: int) -> bytes:
    """Interleave the samples of several encoded channels."""
    out = bytearray()
    count = len(channels[0]) // width
    for i in range(count):
        for channel in channels:
            out += channel[i * width : (i + 1) * width]
    return bytes(out)


def zero_crossings(samples: array) -> int:
    """How often the signal crosses zero going up, which counts the periods of a sine."""
    return sum(1 for a, b in zip(samples, samples[1:]) if a < 0 <= b)


def peak(samples: array, skip: int = 0) -> int:
    """The largest absolute sample, ignoring `skip` samples at each end."""
    part = samples[skip : len(samples) - skip] if skip else samples
    return max(abs(v) for v in part)


# ----------------------------------------------------------------------- reading


@pytest.mark.parametrize("bits", [8, 16, 24, 32])
def test_every_bit_depth_reads_to_the_same_16_bit_values(tmp_path: Path, bits: int) -> None:
    values = sine(8000, 0.05, 440, 0.5)
    path = write_raw(tmp_path / f"b{bits}.wav", 8000, 1, bits, encode(values, bits))
    audio = read_wav(path)
    assert audio.rate == 8000
    assert len(audio.samples) == len(values)
    expected = [round(v * 32767) for v in values]
    # 8-bit audio only has 256 steps, so its tolerance is one step of 256.
    tolerance = 260 if bits == 8 else 2
    assert max(abs(a - b) for a, b in zip(audio.samples, expected)) <= tolerance


def test_eight_bit_silence_is_zero(tmp_path: Path) -> None:
    path = write_raw(tmp_path / "s.wav", 8000, 1, 8, bytes([128]) * 100)
    assert set(read_wav(path).samples) == {0}


def test_extreme_values_of_each_depth_keep_their_sign(tmp_path: Path) -> None:
    for bits in (16, 24, 32):
        top = (1 << (bits - 1)) - 1
        frames = top.to_bytes(bits // 8, "little", signed=True) + (-top - 1).to_bytes(bits // 8, "little", signed=True)
        audio = read_wav(write_raw(tmp_path / f"x{bits}.wav", 8000, 1, bits, frames))
        assert list(audio.samples) == [32767, -32768]


def test_stereo_channels_are_averaged(tmp_path: Path) -> None:
    left = encode([0.5] * 10, 16)
    right = encode([-0.25] * 10, 16)
    path = write_raw(tmp_path / "st.wav", 16000, 2, 16, interleave(left, right, width=2))
    audio = read_wav(path)
    assert len(audio.samples) == 10
    assert all(abs(v - round((0.5 - 0.25) / 2 * 32767)) <= 1 for v in audio.samples)


def test_one_silent_channel_halves_the_level(tmp_path: Path) -> None:
    left = encode(sine(16000, 0.1, 300, 0.8), 16)
    right = encode([0.0] * 1600, 16)
    audio = read_wav(write_raw(tmp_path / "h.wav", 16000, 2, 16, interleave(left, right, width=2)))
    assert abs(peak(audio.samples) - 0.4 * 32767) < 200


def test_three_channels_are_averaged(tmp_path: Path) -> None:
    chans = [encode([v] * 5, 16) for v in (0.3, 0.3, 0.6)]
    audio = read_wav(write_raw(tmp_path / "c3.wav", 8000, 3, 16, interleave(*chans, width=2)))
    assert all(abs(v - 0.4 * 32767) <= 2 for v in audio.samples)


def test_wav_info_reports_the_header(tmp_path: Path) -> None:
    path = write_raw(tmp_path / "i.wav", 44100, 2, 24, bytes(6 * 44100 * 2))
    info = wav_info(path)
    assert (info.rate, info.channels, info.bits, info.frames) == (44100, 2, 24, 88200)
    assert info.duration == pytest.approx(2.0)


def test_duration_of_audio(tmp_path: Path) -> None:
    assert Audio(16000, array("h", bytes(2 * 24000))).duration == pytest.approx(1.5)


# ----------------------------------------------------------------------- errors


def test_missing_file_is_named(tmp_path: Path) -> None:
    with pytest.raises(AudioError, match="does not exist"):
        read_wav(tmp_path / "nothing.wav")


def test_folder_is_refused(tmp_path: Path) -> None:
    with pytest.raises(AudioError, match="is a folder"):
        read_wav(tmp_path)


def test_another_format_gets_the_ffmpeg_hint(tmp_path: Path) -> None:
    path = tmp_path / "talk.m4a"
    path.write_bytes(b"\x00\x00\x00\x20ftypM4A " + bytes(200))
    with pytest.raises(AudioError) as caught:
        read_wav(path)
    assert "is not a WAV file" in str(caught.value)
    assert str(caught.value).endswith(CONVERT_HINT)


FLOAT_FMT = struct.pack("<HHIIHH", 3, 1, 16000, 64000, 4, 32)
"""The header of 32-bit floating-point audio (format number 3)."""
PCM16_FMT = struct.pack("<HHIIHH", 1, 1, 16000, 32000, 2, 16)
"""The header of plain 16-bit audio (format number 1)."""


def raw_wav(path: Path, fmt: bytes, data: bytes, *, before: bytes = b"") -> Path:
    """A WAV file put together by hand: any header, optional chunks before it, then the samples."""
    body = b"WAVE" + before + b"fmt " + struct.pack("<I", len(fmt)) + fmt
    body += b"data" + struct.pack("<I", len(data)) + data
    path.write_bytes(b"RIFF" + struct.pack("<I", len(body)) + body)
    return path


def extended_fmt(number: int, bits: int, rate: int = 16000) -> bytes:
    """An extended header (format number 0xFFFE): the real format number starts the id at its end."""
    width = bits // 8
    sub_format = struct.pack("<H", number) + bytes.fromhex("000000001000800000aa00389b71")
    base = struct.pack("<HHIIHH", 0xFFFE, 1, rate, rate * width, width, bits)
    return base + struct.pack("<HHI", 22, bits, 4) + sub_format


def float_wav(path: Path) -> Path:
    """A WAV file with 32-bit floating-point samples. Python up to 3.14 refuses to open it, 3.15 opens it."""
    return raw_wav(path, FLOAT_FMT, struct.pack("<4f", 0.0, 0.5, -0.5, 0.0))


def test_floating_point_wav_is_refused_with_the_hint(tmp_path: Path) -> None:
    with pytest.raises(AudioError) as caught:
        read_wav(float_wav(tmp_path / "f.wav"))
    assert "compressed or floating-point" in str(caught.value)
    assert CONVERT_HINT in str(caught.value)


@pytest.mark.parametrize(
    "fmt",
    [FLOAT_FMT, struct.pack("<HHIIHH", 7, 1, 8000, 8000, 1, 8), extended_fmt(3, 32)],
    ids=["floating point", "mu-law", "floating point in an extended header"],
)
def test_audio_that_is_not_plain_pcm_is_refused_without_asking_the_wave_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fmt: bytes
) -> None:
    """Python 3.15 opens floating-point files, so the refusal must not wait for the wave module to complain."""

    def opened(*args: object, **kwargs: object) -> None:
        raise AssertionError("the wave module was asked to open audio that is not plain PCM")

    path = raw_wav(tmp_path / "x.wav", fmt, bytes(16))
    monkeypatch.setattr(wave, "open", opened)
    for read in (read_wav, wav_info):
        with pytest.raises(AudioError) as caught:
            read(path)
        assert "compressed or floating-point" in str(caught.value)
        assert str(caught.value).endswith(CONVERT_HINT)


@pytest.mark.skipif(sys.version_info < (3, 12), reason="the wave module reads extended headers from Python 3.12 on")
def test_plain_pcm_in_an_extended_header_is_still_read(tmp_path: Path) -> None:
    values = [0.25, -0.25, 0.5]
    audio = read_wav(raw_wav(tmp_path / "ext.wav", extended_fmt(1, 16), encode(values, 16)))
    assert audio.rate == 16000
    assert list(audio.samples) == [round(v * 32767) for v in values]


def test_the_format_is_found_behind_other_chunks(tmp_path: Path) -> None:
    """Some recorders write notes before the header. A chunk with an odd length is followed by a padding byte."""
    notes = b"LIST" + struct.pack("<I", 5) + b"notes" + b"\x00"
    with pytest.raises(AudioError, match="compressed or floating-point"):
        read_wav(raw_wav(tmp_path / "f.wav", FLOAT_FMT, bytes(16), before=notes))
    plain = raw_wav(tmp_path / "p.wav", PCM16_FMT, encode([0.5, -0.5], 16), before=notes)
    assert list(read_wav(plain).samples) == [round(0.5 * 32767), round(-0.5 * 32767)]


def test_empty_file_and_truncated_header(tmp_path: Path) -> None:
    empty = tmp_path / "e.wav"
    empty.write_bytes(b"")
    with pytest.raises(AudioError, match=r"ffmpeg"):
        read_wav(empty)
    cut = tmp_path / "cut.wav"
    cut.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")
    with pytest.raises(AudioError, match=r"ffmpeg"):
        read_wav(cut)


def test_a_file_without_audio_says_so(tmp_path: Path) -> None:
    path = write_raw(tmp_path / "n.wav", 16000, 1, 16, b"")
    with pytest.raises(AudioError, match="holds no audio"):
        read_wav(path)


def test_a_file_cut_in_the_middle_of_a_frame_keeps_the_whole_frames(tmp_path: Path) -> None:
    path = write_raw(tmp_path / "t.wav", 8000, 2, 16, bytes(4 * 10))
    raw = path.read_bytes()
    path.write_bytes(raw[:-3])
    audio = read_wav(path)
    assert len(audio.samples) == 9


# ----------------------------------------------------------------------- resampling


@pytest.mark.parametrize(("source", "target"), [(48000, 16000), (44100, 16000), (16000, 48000), (22050, 48000)])
def test_resampling_a_sine_keeps_its_frequency_and_amplitude(source: int, target: int) -> None:
    freq = 440.0
    samples = array("h", [round(v * 32767) for v in sine(source, 1.0, freq, 0.5)])
    out = resample(Audio(source, samples), target)
    assert out.rate == target
    assert abs(len(out.samples) - target) <= 1
    assert abs(zero_crossings(out.samples) - freq) <= 1
    # Averaging over one output span damps a 440 Hz tone by far less than one per cent.
    assert abs(peak(out.samples, skip=10) - 0.5 * 32767) < 0.02 * 32767


def test_a_tone_above_the_new_range_is_damped() -> None:
    samples = array("h", [round(v * 32767) for v in sine(48000, 0.5, 15000, 0.5)])
    out = resample(Audio(48000, samples), 16000)
    assert peak(out.samples, skip=10) < 0.25 * 0.5 * 32767


def test_constant_signal_stays_constant_both_ways() -> None:
    flat = Audio(44100, array("h", [1234] * 4410))
    assert set(resample(flat, 16000).samples) == {1234}
    assert set(resample(flat, 48000).samples) == {1234}


def test_same_rate_returns_the_recording_unchanged() -> None:
    audio = Audio(16000, array("h", [1, 2, 3]))
    assert resample(audio, 16000) is audio


def test_resampling_keeps_the_length_in_seconds_without_drift() -> None:
    audio = Audio(44100, array("h", bytes(2 * 44100 * 30)))
    out = resample(audio, 16000)
    assert len(out.samples) == 16000 * 30


def test_upsampling_interpolates_between_neighbours() -> None:
    out = resample(Audio(8000, array("h", [0, 1000, 0])), 16000)
    assert list(out.samples) == [0, 500, 1000, 500, 0, 0]


def test_downsampling_by_a_whole_factor_averages() -> None:
    out = resample(Audio(48000, array("h", [0, 300, 600, 30, 30, 30])), 16000)
    assert list(out.samples) == [300, 30]


@pytest.mark.parametrize("rate", [0, -1, 1.5, True, "16000"])
def test_a_bad_rate_is_refused(rate: object) -> None:
    with pytest.raises(AudioError, match="whole number above zero"):
        resample(Audio(16000, array("h", [0])), rate)  # type: ignore[arg-type]


def test_empty_audio_resamples_to_empty() -> None:
    assert len(resample(Audio(48000, array("h")), 16000).samples) == 0
    assert len(resample(Audio(16000, array("h")), 48000).samples) == 0


def test_loud_input_never_wraps_around() -> None:
    out = resample(Audio(16000, array("h", [32767, -32768] * 100)), 44100)
    assert max(out.samples) <= 32767 and min(out.samples) >= -32768
    assert max(out.samples) > 30000


# ----------------------------------------------------------------------- writing


def test_write_and_read_round_trip(tmp_path: Path) -> None:
    samples = array("h", [round(v * 32767) for v in sine(16000, 0.2, 250, 0.7)])
    path = tmp_path / "out.wav"
    write_wav(path, Audio(16000, samples))
    info = wav_info(path)
    assert (info.rate, info.channels, info.bits) == (16000, 1, 16)
    assert read_wav(path).samples == samples


def test_writing_replaces_a_file_and_bad_folder_is_plain(tmp_path: Path) -> None:
    path = tmp_path / "r.wav"
    path.write_bytes(b"old")
    write_wav(path, Audio(8000, array("h", [5])))
    assert list(read_wav(path).samples) == [5]
    with pytest.raises(AudioError, match="could not be written"):
        write_wav(tmp_path / "missing" / "x.wav", Audio(8000, array("h", [5])))


def test_a_recording_that_cannot_be_written_leaves_only_the_plain_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On Python 3.11 and 3.12 a `wave` writer that cannot open its file prints an "Exception ignored" traceback
    when it is thrown away. `write_wav` opens the file itself, so no such writer is ever made."""
    ignored: list[object] = []
    monkeypatch.setattr(sys, "unraisablehook", ignored.append)
    with pytest.raises(AudioError, match="could not be written"):
        write_wav(tmp_path / "missing" / "x.wav", Audio(8000, array("h", [5])))
    gc.collect()
    assert ignored == []


def test_pcm16_bytes_are_little_endian() -> None:
    assert pcm16_bytes(Audio(16000, array("h", [1, -2, 0x1234]))) == b"\x01\x00\xfe\xff\x34\x12"
