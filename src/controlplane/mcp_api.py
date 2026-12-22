"""Opt-in API composition for the MCP acceptance deployment.

The original role-separated API, handlers and historical runtime bytes are unchanged.
"""
from .api import app
from .mcp_bridge import api_router

app.include_router(api_router)
