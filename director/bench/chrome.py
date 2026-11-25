"""Finding and launching Google Chrome for the repeatable benchmark run, and cleaning up after it.

The chrome command plays a recording into the benchmark page through Chrome's fake microphone:
Chrome is started with a fresh, temporary profile folder and the flags

    --use-fake-device-for-media-stream     a fake microphone instead of the real one
    --use-fake-ui-for-media-stream         the microphone prompt is answered with "allow"
    --use-file-for-fake-audio-capture=<wav>%noloop
                                           the fake microphone plays this file once (without
                                           %noloop it would start again from the beginning)

Reports from people who automate Chrome say the file must be a WAV file with one channel at
48 kHz, so the recording is always converted into such a file first (see `prepare_wav`).

THIS PATH COULD NOT BE TESTED AGAINST A REAL CHROME. The cloud workspace it was written in has
no Chrome and no access to Google's speech service, so it was tested only with a fake "Chrome" (a
small script that checks the flags and posts a result as the page would). Whether Chrome's
speech recognition accepts the fake microphone, and whether it needs a visible window, has to be
checked on the presenter's laptop. Every failure here ends in one plain sentence that says what
to check.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable, Mapping, Sequence

from .audio import Audio, read_wav, resample, write_wav

__all__ = [
    "CHROME_RATE",
    "ChromeError",
    "candidates",
    "chrome_flags",
    "find_chrome",
    "launch",
    "make_workspace",
    "prepare_wav",
    "remove_workspace",
    "stop",
]

CHROME_RATE = 48000
"""The sample rate of the WAV file Chrome's fake microphone gets."""

MAC_CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"


class ChromeError(Exception):
    """Chrome could not be found, started or cleaned up. The message is plain and says what to check."""


def candidates(platform: str = sys.platform, env: Mapping[str, str] | None = None) -> list[str]:
    """The places where Chrome usually lives on this kind of computer, most likely first."""
    env = os.environ if env is None else env
    if platform == "darwin":
        home = env.get("HOME", "")
        return [
            MAC_CHROME,
            f"{home}/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" if home else "",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        ]
    if platform.startswith("win"):
        found = []
        for root in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = env.get(root)
            if base:
                found.append(str(Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"))
        return found
    found = []
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        path = shutil.which(name, path=env.get("PATH"))
        if path:
            found.append(path)
    found += ["/usr/bin/google-chrome", "/usr/bin/google-chrome-stable", "/opt/google/chrome/chrome"]
    return found


def find_chrome(
    explicit: str | None = None,
    *,
    platform: str = sys.platform,
    env: Mapping[str, str] | None = None,
    is_file: Callable[[str], bool] = os.path.isfile,
) -> str:
    """The path of Chrome: `explicit` when given (and present), otherwise the first usual place that exists."""
    if explicit:
        if not is_file(explicit):
            raise ChromeError(f"No program was found at {explicit}. Check the path given with --chrome.")
        return explicit
    for path in candidates(platform, env):
        if path and is_file(path):
            return path
    raise ChromeError(
        "Google Chrome was not found in its usual places. Install it, or give the path of the program with --chrome "
        f'(on a Mac: --chrome "{MAC_CHROME}").'
    )


def make_workspace() -> Path:
    """A new temporary folder for the Chrome profile and the converted recording."""
    return Path(tempfile.mkdtemp(prefix="jevacation-bench-"))


def prepare_wav(source: str | Path, folder: Path) -> tuple[Path, float]:
    """Convert a recording into the mono 16-bit 48 kHz WAV file Chrome's fake microphone takes.

    Returns the new file and the length of the recording in seconds. Raises AudioError (from
    director.bench.audio) for a file that cannot be read, with the fix in the message.
    """
    audio: Audio = read_wav(source)
    converted = resample(audio, CHROME_RATE)
    target = folder / "speech-48k.wav"
    write_wav(target, converted)
    return target, audio.duration


def chrome_flags(wav: Path, profile: Path, url: str) -> list[str]:
    """The command-line flags for one run: a fresh profile, the fake microphone playing `wav` once, the page."""
    return [
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-sync",
        "--use-fake-device-for-media-stream",
        "--use-fake-ui-for-media-stream",
        f"--use-file-for-fake-audio-capture={wav}%noloop",
        "--autoplay-policy=no-user-gesture-required",
        # A window in the background must not slow the page's clock down.
        "--disable-background-timer-throttling",
        "--disable-renderer-backgrounding",
        "--new-window",
        url,
    ]


def launch(chrome: str, flags: Sequence[str]) -> subprocess.Popen:
    """Start Chrome with `flags`. Its own output is discarded: Chrome writes a lot that means nothing here."""
    try:
        return subprocess.Popen(
            [chrome, *flags],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            # Its own process group, so that its helper processes can be ended together with it.
            start_new_session=os.name == "posix",
        )
    except PermissionError:
        raise ChromeError(
            f"{chrome} could not be started, because it is not a program this user may run. "
            "Check the path given with --chrome."
        ) from None
    except OSError as error:
        raise ChromeError(
            f"{chrome} could not be started ({error.strerror or error}). Check the path given with --chrome."
        ) from None


def stop(process: subprocess.Popen, timeout: float = 5.0) -> None:
    """End Chrome and its helper processes: first politely, then by force."""
    if process.poll() is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGTERM)
        else:
            process.terminate()
        process.wait(timeout)
    except (ProcessLookupError, PermissionError):
        pass
    except subprocess.TimeoutExpired:
        try:
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
            process.wait(timeout)
        except (ProcessLookupError, PermissionError, subprocess.TimeoutExpired):
            pass


def remove_workspace(folder: Path, attempts: int = 5) -> bool:
    """Remove the temporary folder. Chrome can still be writing for a moment after it ended, so try a few times.

    Returns True when the folder is gone.
    """
    for attempt in range(attempts):
        shutil.rmtree(folder, ignore_errors=True)
        if not folder.exists():
            return True
        time.sleep(0.2 * (attempt + 1))
    return not folder.exists()
