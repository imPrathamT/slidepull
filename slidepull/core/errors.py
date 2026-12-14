"""Error types for SlidePull.

Every error carries a plain-language ``message`` that tells a non-technical
user what happened and what to do next. Technical detail (ffmpeg output,
HTTP status, ...) goes in ``detail`` and is never the headline.
"""

from __future__ import annotations


class SlidePullError(Exception):
    """Base class for all SlidePull errors."""

    #: Process exit code used by the CLI.
    exit_code: int = 1
    #: Message used when the error is raised without one.
    default_message: str = "Something went wrong while processing your recording."

    def __init__(self, message: str | None = None, detail: str | None = None):
        self.message = message or self.default_message
        self.detail = detail
        super().__init__(self.message)

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.message

    def to_dict(self) -> dict:
        return {
            "error": self.message,
            "error_type": type(self).__name__,
            "detail": self.detail,
        }


class InvalidInputError(SlidePullError):
    """Not a playlist / not a video / file missing / bad URL."""

    exit_code = 2
    default_message = (
        "That doesn't look like a video or a stream link we can read. "
        "Check the link or file and try again."
    )


class DRMProtectedError(SlidePullError):
    """The stream is DRM-protected (SAMPLE-AES, Widevine, FairPlay, PlayReady...)."""

    exit_code = 3
    default_message = (
        "This recording is copy-protected (DRM), so it can't be saved. Export or download "
        "it from your webinar platform instead (look for a \"Download recording\" option), "
        "then drop that file here."
    )


class AccessDeniedError(SlidePullError):
    """HTTP 401/403/410 on the playlist, a segment or a key."""

    exit_code = 4
    default_message = (
        "This link has expired or needs your login. Copy a fresh link from the recording "
        "page and paste it again (links often stop working after a few minutes). If you "
        "have to sign in to watch it, open More options and tick \"This link needs my login\"."
    )


class ConversionError(SlidePullError):
    """ffmpeg failed for any other reason. ``detail`` holds the last ffmpeg lines."""

    exit_code = 5
    default_message = (
        "We couldn't save this recording as a video. Try again in a moment; if it keeps "
        "failing, download the recording from your webinar platform and drop the file here."
    )


class NoSlidesFoundError(SlidePullError):
    """Only raised when ``require_slides=True`` and no slide was found."""

    exit_code = 6
    default_message = (
        "We didn't find any slides in this video. Check that slides are visible in the "
        "recording, or raise the sensitivity under Advanced and run it again."
    )


__all__ = [
    "SlidePullError",
    "InvalidInputError",
    "DRMProtectedError",
    "AccessDeniedError",
    "ConversionError",
    "NoSlidesFoundError",
]
