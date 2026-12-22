"""Opt-in synthetic receiver composition; original execution routes are unchanged."""
from .mock import app
from .mcp_bridge import receipt_router

app.include_router(receipt_router)
