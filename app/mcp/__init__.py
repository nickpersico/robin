"""
Robin's MCP server, which lets connected AI apps use Robin for a person.

- ``endpoint.py`` checks who is calling and hands the request to the MCP SDK.
- ``runner.py`` runs each tool: permissions, limits, errors and the call record.
- ``read_tools.py`` holds the tools that only look things up.
"""
