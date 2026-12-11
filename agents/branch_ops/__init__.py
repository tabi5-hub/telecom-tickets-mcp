"""Branch-operations agent for Northwind Bank, over the Contoso Telecom tickets MCP server.

`adk web agents` imports `branch_ops.agent` and reads `root_agent`. The names are provided
lazily, so importing the package (tests) does not build the agent or need TT_MODEL.
"""

import importlib


def __getattr__(name: str):
    if name == "agent":
        return importlib.import_module(".agent", __name__)
    if name == "root_agent":
        return importlib.import_module(".agent", __name__).root_agent
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
