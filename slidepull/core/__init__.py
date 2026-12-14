"""Pure library: probe, convert, detect, export. No web, queue or user code here."""

from .convert import ConvertResult, convert_to_mp4
from .errors import (
    AccessDeniedError,
    ConversionError,
    DRMProtectedError,
    InvalidInputError,
    NoSlidesFoundError,
    SlidePullError,
)
from .export import ExportResult, export_slides
from .pipeline import edit_slides, redetect, run
from .probe import PlaylistInfo, Variant, probe_playlist
from .slides import Slide, SlideOptions, detect_slides

__all__ = [
    "AccessDeniedError", "ConversionError", "DRMProtectedError", "InvalidInputError",
    "NoSlidesFoundError", "SlidePullError", "PlaylistInfo", "Variant", "probe_playlist",
    "ConvertResult", "convert_to_mp4", "Slide", "SlideOptions", "detect_slides",
    "ExportResult", "export_slides", "run", "redetect", "edit_slides",
]
