"""
creators.py - Creator Registry and Filename Parser for ShortsUploader

Features:
- Configurable creator registry with canonical display names, aliases, and channel info.
- SQLite-backed persistence in uploads.db with pre-seeded popular gaming creators.
- Intelligent filename parsing that recognizes creators from filenames (e.g. IShowSpeed_01.mp4, CarryMinati_02.mp4).
- Safe unknown creator handling: never invents, hallucinates, or falsely asserts creators.
- Generic filename exclusion: 'clip', 'video', 'short', 'stream' are never parsed as creator names.
"""

import json
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# Generic prefixes that should never be mistaken for creator names
GENERIC_PREFIXES = {
    "clip",
    "clips",
    "video",
    "videos",
    "short",
    "shorts",
    "stream",
    "streams",
    "gameplay",
    "recording",
    "highlight",
    "highlights",
    "output",
    "test",
    "sample",
    "vlog",
    "part",
    "ep",
    "episode",
}

# Pre-seeded default creator registry
DEFAULT_CREATORS = [
    {
        "canonical_name": "IShowSpeed",
        "aliases": ["speed", "ishowspeed", "i show speed", "darren watkins"],
        "channel_info": "https://www.youtube.com/@IShowSpeed",
    },
    {
        "canonical_name": "CarryMinati",
        "aliases": ["carry", "carryminati", "carryislive", "ajey nagar"],
        "channel_info": "https://www.youtube.com/@CarryMinati",
    },
    {
        "canonical_name": "Kai Cenat",
        "aliases": ["kai", "kaicenat", "kai cenat"],
        "channel_info": "https://www.youtube.com/@KaiCenat",
    },
    {
        "canonical_name": "Technoblade",
        "aliases": ["techno", "technoblade", "alex technoblade"],
        "channel_info": "https://www.youtube.com/@Technoblade",
    },
    {
        "canonical_name": "Shroud",
        "aliases": ["shroud", "michael grzesiek"],
        "channel_info": "https://www.youtube.com/@shroud",
    },
    {
        "canonical_name": "Tarik",
        "aliases": ["tarik", "tarik celik"],
        "channel_info": "https://www.youtube.com/@tarik",
    },
    {
        "canonical_name": "Pokimane",
        "aliases": ["poki", "pokimane", "imane anys"],
        "channel_info": "https://www.youtube.com/@pokimane",
    },
    {
        "canonical_name": "xQc",
        "aliases": ["xqc", "xqcow", "felix lengyel"],
        "channel_info": "https://www.youtube.com/@xQcOW",
    },
    {
        "canonical_name": "Mortal",
        "aliases": ["mortal", "naman mathur", "iglmortal"],
        "channel_info": "https://www.youtube.com/@Mortalyt",
    },
    {
        "canonical_name": "Scout",
        "aliases": ["scout", "scoutop", "tanmay singh"],
        "channel_info": "https://www.youtube.com/@scoutop",
    },
    {
        "canonical_name": "Jonathan Gaming",
        "aliases": ["jonathan", "jonathangaming", "jonathan amaral"],
        "channel_info": "https://www.youtube.com/@JONATHANGAMINGYT",
    },
    {
        "canonical_name": "Dynamo Gaming",
        "aliases": ["dynamo", "dynamogaming", "aadii sawant"],
        "channel_info": "https://www.youtube.com/@DynamoGaming",
    },
    {
        "canonical_name": "Total Gaming",
        "aliases": ["totalgaming", "total gaming", "ajjubhai"],
        "channel_info": "https://www.youtube.com/@TotalGaming093",
    },
    {
        "canonical_name": "GamerFleet",
        "aliases": ["gamerfleet", "fleet", "anshu bisht"],
        "channel_info": "https://www.youtube.com/@GamerFleet",
    },
    {
        "canonical_name": "Myth",
        "aliases": ["myth", "ali kabbani"],
        "channel_info": "https://www.youtube.com/@Myth",
    },
]


def normalize_lookup_token(token: str) -> str:
    """Normalizes string for comparison by removing spaces, underscores, hyphens, and casing."""
    return re.sub(r"[^a-z0-9]", "", token.lower())


def init_creators_table(conn: sqlite3.Connection) -> None:
    """Initializes creators table and populates with default seed registry if empty."""
    with conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS creators (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                canonical_name TEXT UNIQUE NOT NULL,
                aliases TEXT NOT NULL,
                channel_info TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        cursor = conn.execute("SELECT COUNT(*) FROM creators")
        count = cursor.fetchone()[0]
        if count == 0:
            for c in DEFAULT_CREATORS:
                conn.execute(
                    """
                    INSERT INTO creators (canonical_name, aliases, channel_info)
                    VALUES (?, ?, ?)
                    """,
                    (c["canonical_name"], json.dumps(c["aliases"]), c.get("channel_info", "")),
                )


def list_creators_from_db(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    """Retrieves all registered creators from the database."""
    init_creators_table(conn)
    cursor = conn.execute("SELECT id, canonical_name, aliases, channel_info FROM creators ORDER BY canonical_name ASC")
    rows = cursor.fetchall()
    creators = []
    for r in rows:
        try:
            aliases_list = json.loads(r[2]) if r[2] else []
        except Exception:
            aliases_list = [a.strip() for a in str(r[2]).split(",") if a.strip()]
        creators.append({
            "id": r[0],
            "canonical_name": r[1],
            "aliases": aliases_list,
            "channel_info": r[3] or "",
        })
    return creators


def register_or_update_creator(
    conn: sqlite3.Connection,
    canonical_name: str,
    aliases: List[str],
    channel_info: str = "",
) -> Dict[str, Any]:
    """Adds a new creator or updates aliases and channel info for an existing creator (case-insensitive dedup)."""
    clean_name = " ".join(str(canonical_name or "").strip().split())
    if not clean_name:
        raise ValueError("Canonical creator name cannot be empty.")
    if len(clean_name) > 80 or any(ord(ch) < 32 for ch in clean_name):
        raise ValueError("Invalid creator name.")
    if clean_name.lower() in {"unknown", "auto", "__auto__", "__mixed__", "__custom__", "auto-detect"}:
        raise ValueError(f"'{clean_name}' is a reserved name and cannot be added.")

    init_creators_table(conn)
    clean_aliases = list(dict.fromkeys([a.strip() for a in aliases if a.strip()]))
    existing = conn.execute(
        "SELECT id, canonical_name FROM creators WHERE LOWER(canonical_name) = LOWER(?)",
        (clean_name,),
    ).fetchone()
    if existing:
        target_name = existing[1]
        with conn:
            conn.execute(
                "UPDATE creators SET aliases = ?, channel_info = ? WHERE id = ?",
                (json.dumps(clean_aliases), channel_info.strip(), existing[0]),
            )
        return {
            "canonical_name": target_name,
            "aliases": clean_aliases,
            "channel_info": channel_info.strip(),
            "created": False,
        }

    with conn:
        conn.execute(
            """
            INSERT INTO creators (canonical_name, aliases, channel_info)
            VALUES (?, ?, ?)
            """,
            (clean_name, json.dumps(clean_aliases), channel_info.strip()),
        )
    return {
        "canonical_name": clean_name,
        "aliases": clean_aliases,
        "channel_info": channel_info.strip(),
        "created": True,
    }


def find_creator_match(candidate_str: str, creators_list: List[Dict[str, Any]]) -> Optional[str]:
    """
    Matches a candidate token against canonical names and aliases.
    Uses exact normalized comparison so 'speed' matches 'IShowSpeed'
    without false-matching random words.
    """
    norm_candidate = normalize_lookup_token(candidate_str)
    if not norm_candidate or norm_candidate in GENERIC_PREFIXES:
        return None

    for creator in creators_list:
        # Check canonical name
        if normalize_lookup_token(creator["canonical_name"]) == norm_candidate:
            return creator["canonical_name"]
        # Check aliases
        for alias in creator.get("aliases", []):
            if normalize_lookup_token(alias) == norm_candidate:
                return creator["canonical_name"]

    return None


def parse_creator_from_filename(
    filename_or_path: str,
    creators_registry: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[Optional[str], str]:
    """
    Extracts creator name from filename.
    Returns: (creator_name_or_None, source)
    Source is 'filename' if verified match, or 'unknown' if no creator detected.

    Supported patterns:
    - IShowSpeed_01.mp4 -> ("IShowSpeed", "filename")
    - CarryMinati_02.mp4 -> ("CarryMinati", "filename")
    - KaiCenat_03.mp4 -> ("Kai Cenat", "filename")
    - speed_epic_win.mp4 -> ("IShowSpeed", "filename")
    - [Shroud] Ace Clutch.mp4 -> ("Shroud", "filename")
    - clip_10.mp4 -> (None, "unknown")
    """
    stem = Path(filename_or_path).stem.strip()
    registry = creators_registry if creators_registry is not None else DEFAULT_CREATORS

    # Strip bracket prefixes: [Creator] title -> Creator
    bracket_match = re.match(r"^\[([^\]]+)\]", stem)
    if bracket_match:
        bracket_content = bracket_match.group(1).strip()
        matched = find_creator_match(bracket_content, registry)
        if matched:
            return (matched, "filename")

    # Split filename into segments by delimiters: underscore, hyphen, space, dot
    segments = re.split(r"[_\-\s\.]+", stem)
    segments = [s for s in segments if s]

    if not segments:
        return (None, "unknown")

    # Check 1: First segment alone (e.g. 'IShowSpeed' from 'IShowSpeed_01')
    first_seg = segments[0]
    matched = find_creator_match(first_seg, registry)
    if matched:
        return (matched, "filename")

    # Check 2: First two segments combined (e.g. 'Kai' and 'Cenat' from 'Kai_Cenat_03')
    if len(segments) >= 2:
        combo_two = f"{segments[0]} {segments[1]}"
        matched = find_creator_match(combo_two, registry)
        if matched:
            return (matched, "filename")

    # Check 3: Check each segment against known creator aliases (e.g. 'Apex_Clutch_Shroud')
    for seg in segments:
        norm = normalize_lookup_token(seg)
        # Skip pure digits, numbers, or short words (<3 chars unless specific alias)
        if norm.isdigit() or len(norm) < 3:
            continue
        matched = find_creator_match(seg, registry)
        if matched:
            return (matched, "filename")

    # Strict fallback: Never hallucinate or invent creator identities
    return (None, "unknown")
