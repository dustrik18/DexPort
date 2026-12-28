"""
media_metadata.py - Native, lightweight MP4 metadata and duration parser for ShortsUploader.
Extracts video duration directly from ISO base media file format (moov -> mvhd atom).
Requires zero external video decoding dependencies (ffmpeg, cv2, etc.).
"""

import os
import struct
from pathlib import Path
from typing import Dict, Optional, Tuple, Union

# In-memory cache: path -> (mtime, size, duration_sec, formatted_str)
_DURATION_CACHE: Dict[str, Tuple[float, int, Optional[float], str]] = {}


def parse_mp4_duration(file_path: Union[str, Path]) -> Optional[float]:
    """
    Parses the MP4 container header to extract duration in seconds from the mvhd atom.
    Does not load the video stream or whole file into RAM.
    Supports both mvhd version 0 (32-bit duration) and version 1 (64-bit duration).
    Returns duration in seconds as a float, or None if unavailable/malformed.
    """
    path = Path(file_path)
    if not path.is_file():
        return None

    try:
        file_size = path.stat().st_size
        if file_size < 16:
            return None

        with open(path, "rb") as f:
            offset = 0
            # Scan top-level boxes until moov is found or EOF
            while offset < file_size:
                header = f.read(8)
                if len(header) < 8:
                    break

                box_size, box_type = struct.unpack(">I4s", header)

                # Handle 64-bit extended box size (box_size == 1)
                if box_size == 1:
                    ext_header = f.read(8)
                    if len(ext_header) < 8:
                        break
                    box_size = struct.unpack(">Q", ext_header)[0]
                    box_data_size = box_size - 16
                elif box_size == 0:
                    # Box extends to EOF
                    box_data_size = file_size - offset - 8
                else:
                    box_data_size = box_size - 8

                if box_data_size < 0 or (offset + box_size > file_size and box_size != 0):
                    # Corrupted or malformed atom size
                    break

                if box_type == b"moov":
                    # moov atom found: search for mvhd inside
                    # Read moov payload (typically a few KB, rarely > 1 MB)
                    # Limit read to at most 10 MB to prevent memory exhaustion on corrupted files
                    read_limit = min(box_data_size, 10 * 1024 * 1024)
                    moov_data = f.read(read_limit)

                    mvhd_idx = moov_data.find(b"mvhd")
                    if mvhd_idx != -1 and mvhd_idx + 24 <= len(moov_data):
                        # mvhd box starts at mvhd_idx - 4 (size is 4 bytes before type)
                        # The payload after 'mvhd' starts at mvhd_idx + 4
                        payload = moov_data[mvhd_idx + 4:]
                        if len(payload) >= 20:
                            version = payload[0]
                            # Version 0: 1 byte ver, 3 bytes flags, 4B creation, 4B mod, 4B timescale, 4B duration
                            if version == 0 and len(payload) >= 20:
                                timescale, duration = struct.unpack(">II", payload[12:20])
                                if timescale > 0 and duration > 0:
                                    return round(float(duration) / float(timescale), 2)
                            # Version 1: 1 byte ver, 3 bytes flags, 8B creation, 8B mod, 4B timescale, 8B duration
                            elif version == 1 and len(payload) >= 32:
                                timescale, duration = struct.unpack(">IQ", payload[20:32])
                                if timescale > 0 and duration > 0:
                                    return round(float(duration) / float(timescale), 2)
                    return None
                else:
                    # Skip to next atom without reading payload into memory
                    f.seek(box_data_size, os.SEEK_CUR)
                    offset += (box_size if box_size > 0 else file_size)

    except (OSError, struct.error, ValueError):
        return None

    return None


def format_duration(seconds: Optional[float]) -> str:
    """
    Formats a duration in seconds into 'M:SS' or 'H:MM:SS'.
    Returns '' if seconds is None or <= 0.
    """
    if seconds is None or seconds <= 0:
        return ""

    total_secs = int(round(seconds))
    hours = total_secs // 3600
    minutes = (total_secs % 3600) // 60
    secs = total_secs % 60

    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def get_video_duration_info(file_path: Union[str, Path]) -> Tuple[Optional[float], str]:
    """
    Retrieves video duration with automatic in-memory caching keyed by (path, mtime, size).
    Returns (duration_seconds, formatted_string).
    """
    path = Path(file_path)
    path_str = str(path.resolve()) if path.exists() else str(path)

    try:
        if not path.is_file():
            return None, ""
        stat = path.stat()
        mtime, size = stat.st_mtime, stat.st_size
    except OSError:
        return None, ""

    cached = _DURATION_CACHE.get(path_str)
    if cached and cached[0] == mtime and cached[1] == size:
        return cached[2], cached[3]

    dur = parse_mp4_duration(path)
    fmt = format_duration(dur)
    _DURATION_CACHE[path_str] = (mtime, size, dur, fmt)
    return dur, fmt
