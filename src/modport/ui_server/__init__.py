"""Unified dual-mode FastAPI + Uvicorn + SSE service for ModPort Desktop & Web."""

from .app import UvicornServerHandle, create_app, export_unified_openapi_schema
from .projection import DESKTOP_CAPABILITIES, WEB_CAPABILITIES

__all__ = [
    "DESKTOP_CAPABILITIES",
    "WEB_CAPABILITIES",
    "UvicornServerHandle",
    "create_app",
    "export_unified_openapi_schema",
]
