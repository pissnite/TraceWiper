"""TraceWiper processing core."""

from .constants import (
    IMAGE_EXTENSIONS,
    RAW_EXTENSIONS,
    VIDEO_EXTENSIONS,
    detect_kind,
    friendly_size,
    image_file_filter,
    is_supported,
    media_file_filter,
    unique_output_path,
    video_file_filter,
)
from .image_ops import clean_image, inspect_image_metadata, verify_image
from .inspection import (
    DiffRow,
    GeoPoint,
    InspectionError,
    MetadataComparison,
    MetadataField,
    MetadataReport,
    compare_metadata,
    inspect_metadata,
)
from .models import Action, BatchSummary, MediaKind, ProcessResult, VerificationReport
from .pipeline import process_file, summarize_results
from .video_ops import (
    clean_video,
    convert_video,
    inspect_video_metadata,
    stream_has_sei,
    verify_video,
)

__all__ = [
    "Action",
    "BatchSummary",
    "DiffRow",
    "GeoPoint",
    "IMAGE_EXTENSIONS",
    "InspectionError",
    "MediaKind",
    "MetadataComparison",
    "MetadataField",
    "MetadataReport",
    "ProcessResult",
    "RAW_EXTENSIONS",
    "VIDEO_EXTENSIONS",
    "VerificationReport",
    "clean_image",
    "clean_video",
    "compare_metadata",
    "convert_video",
    "detect_kind",
    "friendly_size",
    "image_file_filter",
    "inspect_image_metadata",
    "inspect_metadata",
    "inspect_video_metadata",
    "is_supported",
    "media_file_filter",
    "process_file",
    "stream_has_sei",
    "summarize_results",
    "unique_output_path",
    "verify_image",
    "verify_video",
    "video_file_filter",
]
