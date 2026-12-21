"""HAF AI: an MCP server over the APIs a HAF API node already serves."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("haf-ai")
except PackageNotFoundError:  # running from a source tree that was not installed
    __version__ = "0.0.0-dev"
