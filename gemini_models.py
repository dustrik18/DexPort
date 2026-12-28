"""
gemini_models.py - Lightweight Gemini model defaults (zero SDK imports).
Decouples settings_service and startup paths from google-genai SDK import overhead.
"""

DEFAULT_PRIMARY_MODEL = "gemini-3.5-flash-lite"
DEFAULT_FALLBACK_MODELS = ["gemini-3.8-flash", "gemini-3.7-flash", "gemini-3.1-flash-lite"]
