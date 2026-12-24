"""The base of every part of a connector definition: a setting it does not
know is an error that names the ones it does, so a misspelled setting is
found when the definition is read and not by data missing from the graph."""

from __future__ import annotations

import difflib
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError, model_validator


class Spec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def known_settings(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        allowed = [field.alias or name for name, field in cls.model_fields.items()]
        accepted = {*allowed, *cls.model_fields}
        problems = []
        for key in data:
            if key in accepted:
                continue
            close = difflib.get_close_matches(str(key), allowed, n=1)
            hint = f"did you mean {close[0]!r}?" if close else f"use one of: {', '.join(allowed)}"
            problems.append(f"unknown setting {key!r}; {hint}")
        if problems:
            raise ValueError("; ".join(problems))
        return data


def explain(exc: ValidationError, raw: Any = None, limit: int = 5) -> str:
    """The errors of a definition, one per line, each with where it is.
    List entries are named (``records.WikiPage``) when they have a name."""
    lines = []
    for error in exc.errors():
        here, where = raw, []
        for part in error["loc"]:
            here = here[part] if isinstance(here, dict) and part in here or isinstance(here, list) and isinstance(part, int) and part < len(here) else None
            name = (here.get("name") or here.get("use")) if isinstance(here, dict) and isinstance(part, int) else None
            where.append(str(name or part))
        message = error["msg"].removeprefix("Value error, ")
        lines.append(f"{'.'.join(where)}: {message}" if where else message)
    lines = list(dict.fromkeys(lines))
    more = [f"... and {len(lines) - limit} more"] if len(lines) > limit else []
    return "\n".join(lines[:limit] + more)
