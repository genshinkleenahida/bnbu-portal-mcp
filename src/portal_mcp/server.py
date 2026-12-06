"""FastMCP stdio server: iSpace tools and school-mail tools on one server."""
import logging

from mcp.server.fastmcp import FastMCP

from . import tools
from .mail import tools as mail


def build() -> FastMCP:
    mcp = FastMCP("ispace")
    for fn in tools.READ + tools.WRITE + mail.TOOLS:
        mcp.tool()(fn)
    return mcp


def run() -> None:
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    build().run(transport="stdio")
