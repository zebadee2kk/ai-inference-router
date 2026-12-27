"""Versioned, explicit multi-endpoint configuration. No automatic discovery."""
import json
import os
from pathlib import Path
import stat

from .adapters import HTTPChatAdapter
from .core import Route, Router

_LIMIT = 256_000
_REQUIRED = {"name", "alias", "model", "endpoint"}
_OPTIONAL = {"priority", "capabilities", "key_env", "timeout",
             "input_per_million_usd", "output_per_million_usd"}


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate configuration key")
        result[key] = value
    return result


def load_router(path):
    """Load an operator-controlled JSON file, with no request or credential access."""
    path = Path(path)
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("configuration must be a regular file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("configuration must be a regular file")
        raw = stream.read(_LIMIT + 1)
    if len(raw) > _LIMIT:
        raise ValueError("configuration too large")
    return router_from_mapping(json.loads(raw, object_pairs_hook=_unique))


def router_from_mapping(config):
    if (not isinstance(config, dict) or set(config) - {"schema_version", "routes", "max_attempts"}
            or type(config.get("schema_version")) is not int or config["schema_version"] != 1):
        raise ValueError("invalid routing configuration")
    rows = config.get("routes")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 128:
        raise ValueError("invalid route list")
    routes = []
    for row in rows:
        if not isinstance(row, dict) or not _REQUIRED <= row.keys() <= _REQUIRED | _OPTIONAL:
            raise ValueError("invalid route fields")
        caps = row.get("capabilities", ["chat"])
        if (not isinstance(caps, list) or not 1 <= len(caps) <= 2
                or not all(isinstance(x, str) for x in caps) or len(set(caps)) != len(caps)):
            raise ValueError("invalid capabilities")
        adapter = HTTPChatAdapter(row["endpoint"], key_env=row.get("key_env"),
                                  timeout=row.get("timeout", 20))
        routes.append(Route(row["name"], row["alias"], row["model"], adapter,
                            priority=row.get("priority", 0), capabilities=frozenset(caps),
                            input_per_million_usd=row.get("input_per_million_usd"),
                            output_per_million_usd=row.get("output_per_million_usd")))
    return Router(tuple(routes), max_attempts=config.get("max_attempts", 3))
