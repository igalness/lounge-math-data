#!/usr/bin/env python3
"""Validate v1/airports.json and v1/countries.json.

Standard library only (Python 3.11+). Prints one line per violation and exits
non-zero if there is any.

Checks, in order:
  1. JSON Schema (the subset of 2020-12 that schema/*.schema.json uses).
  2. Stamp rules — a stamp is any object carrying "confidence":
       - verified/scraped with no verified_on fails (a value without a date
         renders NO DATA in the app, so it is a data bug);
       - verified/scraped with no source fails;
       - verified_on (and an airport's updated_at) must be a real calendar day,
         not in the future.
     rule and unknown stamps carry no date by design and are exempt.
  3. data_version must be greater than the value on origin/main whenever the
     file differs from origin/main. A base ref that does not resolve is an
     error; pass --base-ref '' when there is no main yet (CI does this). The
     check is skipped when the file is unchanged (a docs-only PR needs no bump, and a push to
     main compares main with itself).
  4. Terminals (contract C3) — an airport with "terminals" keeps an
     airport-level airside_access equal to its strictest terminal's, terminal
     codes are unique, and a lounge's "terminal" is one of them.
  5. Additive schema (contract C1) — against origin/main, a schema under v1
     may gain fields and enum values but not lose or retype any, because
     shipped apps keep reading v1/. A breaking change goes to v2/.

Usage: python3 scripts/validate.py [--root DIR] [--base-ref origin/main]
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import subprocess
import sys
from pathlib import Path

FILES = {
    "v1/airports.json": "schema/airports.schema.json",
    "v1/countries.json": "schema/countries.schema.json",
}
DATED = {"verified", "scraped"}


# MARK: - JSON Schema subset

def _is_type(value, name: str) -> bool:
    return {
        "object": lambda v: isinstance(v, dict),
        "array": lambda v: isinstance(v, list),
        "string": lambda v: isinstance(v, str),
        "boolean": lambda v: isinstance(v, bool),
        "null": lambda v: v is None,
        "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
        "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    }[name](value)


def _parse_date(text: str) -> dt.date | None:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return None
    try:
        return dt.date.fromisoformat(text)
    except ValueError:
        return None


def _parse_datetime(text: str) -> dt.datetime | None:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})", text):
        return None
    try:
        return dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


FORMATS = {
    "date": lambda s: _parse_date(s) is not None,
    "date-time": lambda s: _parse_datetime(s) is not None,
    "uri": lambda s: re.fullmatch(r"https?://\S+", s) is not None,
}


def _resolve(root: dict, ref: str) -> dict:
    if not ref.startswith("#/"):
        raise ValueError(f"only local $ref is supported: {ref}")
    node = root
    for part in ref[2:].split("/"):
        node = node[part]
    return node


def schema_errors(value, schema: dict, root: dict, path: str = "$") -> list[str]:
    errors: list[str] = []
    if "$ref" in schema:
        errors += schema_errors(value, _resolve(root, schema["$ref"]), root, path)
    for sub in schema.get("allOf", []):
        errors += schema_errors(value, sub, root, path)
    if "const" in schema and value != schema["const"]:
        errors.append(f"{path}: must be {json.dumps(schema['const'])}")
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: {json.dumps(value)} is not one of {json.dumps(schema['enum'])}")
    if "type" in schema:
        types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_is_type(value, t) for t in types):
            errors.append(f"{path}: expected {' or '.join(types)}, got {json.dumps(value)}")
            return errors
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            errors.append(f"{path}: must not be empty")
        if "pattern" in schema and not re.search(schema["pattern"], value):
            errors.append(f"{path}: {json.dumps(value)} does not match {schema['pattern']}")
        fmt = schema.get("format")
        if fmt in FORMATS and not FORMATS[fmt](value):
            errors.append(f"{path}: {json.dumps(value)} is not a valid {fmt}")
    if _is_type(value, "number") and "minimum" in schema and value < schema["minimum"]:
        errors.append(f"{path}: {value} is below the minimum {schema['minimum']}")
    if isinstance(value, list) and len(value) < schema.get("minItems", 0):
        errors.append(f"{path}: needs at least {schema['minItems']} items, has {len(value)}")
    if isinstance(value, list) and "items" in schema:
        for i, item in enumerate(value):
            errors += schema_errors(item, schema["items"], root, f"{path}[{i}]")
    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                errors.append(f"{path}: missing required key {json.dumps(key)}")
        props = schema.get("properties", {})
        for key, item in value.items():
            if "propertyNames" in schema:
                errors += schema_errors(key, schema["propertyNames"], root, f"{path} key {json.dumps(key)}")
            if key in props:
                errors += schema_errors(item, props[key], root, f"{path}.{key}")
            elif schema.get("additionalProperties") is False:
                errors.append(f"{path}: unexpected key {json.dumps(key)}")
            elif isinstance(schema.get("additionalProperties"), dict):
                errors += schema_errors(item, schema["additionalProperties"], root, f"{path}.{key}")
    return errors


# MARK: - Stamp rules

def _check_day(text, path: str, today: dt.date) -> list[str]:
    day = _parse_date(text) if isinstance(text, str) else None
    if day is None:
        return [f"{path}: {json.dumps(text)} is not a real date (YYYY-MM-DD)"]
    if day > today:
        return [f"{path}: {text} is in the future"]
    return []


def stamp_errors(node, today: dt.date, path: str = "$") -> list[str]:
    errors: list[str] = []
    if isinstance(node, dict):
        if "confidence" in node:
            confidence = node.get("confidence")
            if isinstance(confidence, str) and confidence in DATED:
                if not node.get("verified_on"):
                    errors.append(f"{path}: {confidence} stamp has no verified_on")
                if not node.get("source"):
                    errors.append(f"{path}: {confidence} stamp has no source")
            if "verified_on" in node:
                errors += _check_day(node["verified_on"], f"{path}.verified_on", today)
        if "updated_at" in node:
            errors += _check_day(node["updated_at"], f"{path}.updated_at", today)
        for key, value in node.items():
            errors += stamp_errors(value, today, f"{path}.{key}")
    elif isinstance(node, list):
        for i, item in enumerate(node):
            label = item.get("iata") or item.get("id") if isinstance(item, dict) else None
            errors += stamp_errors(item, today, f"{path}[{label or i}]")
    return errors


# MARK: - Terminals (C3)

# What "equal to the strictest terminal" compares. `note` is prose and may differ.
ACCESS_KEYS = ("hard_limit_hours_before", "automated_bp_gate", "confidence", "verified_on", "source")


def _known_limit(access) -> float | None:
    """The cap in hours, or None when it is missing or its stamp would render
    NO DATA (unknown confidence, or a dated kind with no date)."""
    if not isinstance(access, dict):
        return None
    limit = access.get("hard_limit_hours_before")
    confidence = access.get("confidence")
    if not _is_type(limit, "number") or not isinstance(confidence, str):
        return None
    if confidence == "rule" or (confidence in DATED and access.get("verified_on")):
        return limit
    return None


def strictest_terminal(terminals: list[dict]) -> dict | None:
    """The terminal with the smallest known cap (matrix Rule 10): that is the
    latest allowed entry. First listed wins a tie; None when no cap is known."""
    known = [t for t in terminals if _known_limit(t.get("airside_access")) is not None]
    return min(known, key=lambda t: _known_limit(t["airside_access"]), default=None)


def terminal_errors(data) -> list[str]:
    errors: list[str] = []
    airports = data.get("airports") if isinstance(data, dict) else None
    for airport in airports if isinstance(airports, list) else []:
        if not isinstance(airport, dict):
            continue
        path = f"$.airports[{airport.get('iata')}]"
        listed = airport.get("terminals")
        terminals = [t for t in listed if isinstance(t, dict)] if isinstance(listed, list) else []
        codes = [t.get("code") for t in terminals]
        for code in sorted({str(c) for c in codes if codes.count(c) > 1}):
            errors.append(f"{path}.terminals: code {code} is listed more than once")

        lounges = airport.get("lounges")
        for lounge in lounges if isinstance(lounges, list) else []:
            if isinstance(lounge, dict) and "terminal" in lounge and lounge["terminal"] not in codes:
                errors.append(f"{path}.lounges[{lounge.get('id')}].terminal: "
                              f"{json.dumps(lounge['terminal'])} is not one of the airport's terminals")

        if not terminals:
            continue
        access = airport.get("airside_access")
        access = access if isinstance(access, dict) else {}
        strictest = strictest_terminal(terminals)
        if strictest is None:
            if _known_limit(access) is not None:
                errors.append(f"{path}.airside_access: states a limit, but no terminal has a known one")
            continue
        for key in ACCESS_KEYS:
            want, have = strictest["airside_access"].get(key), access.get(key)
            if want != have:
                errors.append(f"{path}.airside_access.{key}: {json.dumps(have)} must equal the strictest "
                              f"terminal's ({strictest.get('code')}: {json.dumps(want)})")
    return errors


# MARK: - Additive schema (C1)

def _types(schema: dict) -> set[str]:
    types = schema.get("type", [])
    return set(types if isinstance(types, list) else [types])


def _expand(schema: dict, root: dict) -> dict:
    """Follow $ref, so moving a block into $defs is not read as a change."""
    while "$ref" in schema:
        schema = _resolve(root, schema["$ref"])
    return schema


def additive_errors(old: dict, new: dict, old_root: dict, new_root: dict, path: str = "$") -> list[str]:
    old, new = _expand(old, old_root), _expand(new, new_root)
    errors: list[str] = []
    if _types(old) and (not _types(new) or not _types(new) <= _types(old)):
        errors.append(f"{path}: type changed from {sorted(_types(old))} to {sorted(_types(new))}")
    for value in old.get("enum", []):
        if value not in new.get("enum", [value]):
            errors.append(f"{path}: enum value {json.dumps(value)} was removed")
    for key in old.get("required", []):
        if key not in new.get("required", []):
            errors.append(f"{path}: {json.dumps(key)} is no longer required")
    for key, sub in old.get("properties", {}).items():
        if key not in new.get("properties", {}):
            errors.append(f"{path}: field {json.dumps(key)} was removed")
        else:
            errors += additive_errors(sub, new["properties"][key], old_root, new_root, f"{path}.{key}")
    if len(new.get("allOf", [])) < len(old.get("allOf", [])):
        errors.append(f"{path}: allOf entry was removed")
    for old_part, new_part in zip(old.get("allOf", []), new.get("allOf", [])):
        errors += additive_errors(old_part, new_part, old_root, new_root, path)
    for key in ("items", "additionalProperties"):
        if isinstance(old.get(key), dict):
            if isinstance(new.get(key), dict):
                errors += additive_errors(old[key], new[key], old_root, new_root, f"{path}[]")
            else:
                errors.append(f"{path}: {key} was removed")
    return errors


# MARK: - data_version

def ref_exists(root: Path, base_ref: str) -> bool:
    result = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--verify", "--quiet", f"{base_ref}^{{commit}}"],
        capture_output=True, text=True,
    )
    return result.returncode == 0


def base_text(root: Path, base_ref: str, rel: str) -> str | None:
    """The file as it is on base_ref (which must exist), or None if the file
    is absent there — a new file has no version to beat."""
    result = subprocess.run(
        ["git", "-C", str(root), "show", f"{base_ref}:{rel}"],
        capture_output=True, text=True,
    )
    return result.stdout if result.returncode == 0 else None


def version_errors(rel: str, data: dict, current_text: str, base: str | None) -> list[str]:
    if base is None or base == current_text:
        return []
    try:
        old = json.loads(base).get("data_version")
    except json.JSONDecodeError:
        return []
    new = data.get("data_version")
    if isinstance(old, int) and isinstance(new, int) and new <= old:
        return [f"{rel}: data_version {new} must be greater than {old} on main — bump it"]
    return []


# MARK: - Main

def validate(root: Path, base_ref: str | None, today: dt.date) -> list[str]:
    errors: list[str] = []
    if base_ref and not ref_exists(root, base_ref):
        # A missing base would silently skip the data_version check, so it is
        # an error. CI passes --base-ref '' itself when the repo has no main.
        return [f"--base-ref {base_ref} does not resolve; fetch it or pass --base-ref '' to skip"]
    for rel, schema_rel in FILES.items():
        path = root / rel
        try:
            text = path.read_text(encoding="utf-8")
            data = json.loads(text)
        except FileNotFoundError:
            errors.append(f"{rel}: file is missing")
            continue
        except json.JSONDecodeError as exc:
            errors.append(f"{rel}: invalid JSON — {exc}")
            continue
        schema = json.loads((root / schema_rel).read_text(encoding="utf-8"))
        errors += [f"{rel}: {e}" for e in schema_errors(data, schema, schema)]
        errors += [f"{rel}: {e}" for e in stamp_errors(data, today)]
        errors += [f"{rel}: {e}" for e in terminal_errors(data)]
        if base_ref:
            old_schema = base_text(root, base_ref, schema_rel)
            if old_schema is not None:
                old = json.loads(old_schema)
                errors += [f"{schema_rel}: {e} — v1 only changes additively"
                           for e in additive_errors(old, schema, old, schema)]
            errors += version_errors(rel, data, text, base_text(root, base_ref, rel))
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", default=Path(__file__).resolve().parent.parent, type=Path)
    parser.add_argument("--base-ref", default="origin/main",
                        help="git ref to compare data_version against ('' to skip)")
    args = parser.parse_args(argv)

    errors = validate(args.root, args.base_ref or None, dt.datetime.now(dt.timezone.utc).date())
    for line in errors:
        print(line)
    if errors:
        print(f"{len(errors)} violation(s)", file=sys.stderr)
        return 1
    print("ok: " + ", ".join(FILES))
    return 0


if __name__ == "__main__":
    sys.exit(main())
