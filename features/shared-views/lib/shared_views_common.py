# Copyright (C) 2026 EclipseSource GmbH and others.
#
# This program and the accompanying materials are made available under the
# terms of the MIT License, which is available in the project root.
#
# SPDX-License-Identifier: MIT

"""Code shared by enclave-shared-views-server, enclave-views and the host
command `enclave shared-views`.

All of them read the feature's contract.json through Contract, so ids, path
rules and limits agree on both sides of the host proxy. The view listing and
the path checks live here so the CLI's `ls` shows exactly what the server's
/api/views returns.

Stdlib only and free of side effects at import, since the host command
imports it from the feature directory.
"""

import json
import os
import re

DEFAULT_CONTRACT = "/usr/local/share/enclave-shared-views/contract.json"
META_FIELDS = ("id", "title", "description", "created", "updated")
# The longest id idPattern accepts; the CLI cuts ids derived from titles to it.
ID_MAX = 64
_EXTENSION_RE = re.compile(r"[a-z0-9]+")


class ContractError(Exception):
    pass


class Contract:
    """contract.json, checked for type and shape."""

    def __init__(self, data):
        if not isinstance(data, dict):
            raise ContractError("contract is not a JSON object")
        self.container_port = _positive_int(data, "containerPort")
        if self.container_port > 65535:
            raise ContractError("containerPort must be a TCP port")
        self.key_path = _string(data, "keyPath")
        # A container path, whatever the host's own path conventions are.
        if not self.key_path.startswith("/"):
            raise ContractError("keyPath must be absolute")
        self.id_re = _pattern(data, "idPattern")
        self.key_re = _pattern(data, "keyPattern")
        self.segment_re = _pattern(data, "segmentPattern")
        self.max_depth = _positive_int(data, "maxDepth")
        self.max_file_bytes = _positive_int(data, "maxFileBytes")
        self.max_views = _positive_int(data, "maxViews")
        self.max_title = _positive_int(data, "maxTitle")
        self.max_description = _positive_int(data, "maxDescription")
        types = data.get("contentTypes")
        if (
            not isinstance(types, dict)
            or not types
            or not all(
                isinstance(ext, str)
                and _EXTENSION_RE.fullmatch(ext)
                and isinstance(ctype, str)
                and ctype
                # Content types become response headers on the host.
                and all(32 <= ord(ch) < 127 for ch in ctype)
                for ext, ctype in types.items()
            )
        ):
            raise ContractError("contentTypes must map lowercase extensions to content types")
        # The host proxy only serves these extensions, with these types.
        self.content_types = dict(types)
        self.servable_extensions = frozenset("." + ext for ext in types)

    @classmethod
    def load(cls, path):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except OSError as e:
            raise ContractError("cannot read contract %s: %s" % (path, e.strerror or e))
        except ValueError as e:
            raise ContractError("cannot read contract %s: %s" % (path, e))
        try:
            return cls(data)
        except ContractError as e:
            raise ContractError("invalid contract %s: %s" % (path, e))

    def id_ok(self, value):
        return matches(self.id_re, value)

    def key_ok(self, value):
        return matches(self.key_re, value)

    def segments_ok(self, segments):
        """True if a relative path (as a list of names) is one the host proxy forwards."""
        return 0 < len(segments) <= self.max_depth and all(
            matches(self.segment_re, s) for s in segments
        )


def _positive_int(data, name):
    value = data.get(name)
    if type(value) is not int or value < 1:
        raise ContractError("%s must be a positive integer" % name)
    return value


def _string(data, name):
    value = data.get(name)
    if not isinstance(value, str) or not value:
        raise ContractError("%s must be a non-empty string" % name)
    return value


def _pattern(data, name):
    try:
        return re.compile(_string(data, name))
    except re.error as e:
        raise ContractError("%s is not a valid regular expression: %s" % (name, e))


def load_contract():
    """Read the installed contract.json.

    ENCLAVE_SHARED_VIEWS_CONTRACT exists for the tests, which run the sources
    against the feature's own contract.json.
    """
    return Contract.load(os.environ.get("ENCLAVE_SHARED_VIEWS_CONTRACT") or DEFAULT_CONTRACT)


class Paths:
    """Where the session's state lives: the key, the views and the logs."""

    def __init__(self, contract):
        # ENCLAVE_SHARED_VIEWS_DIR is for tests; the feature always uses the
        # directory of the contract's keyPath, where the host command looks.
        self.state_dir = os.environ.get("ENCLAVE_SHARED_VIEWS_DIR") or os.path.dirname(
            contract.key_path
        )
        self.key_file = os.path.join(self.state_dir, os.path.basename(contract.key_path))
        self.views_dir = os.path.join(self.state_dir, "views")
        self.log_dir = os.path.join(self.state_dir, "log")


def server_port(contract):
    # ENCLAVE_SHARED_VIEWS_PORT is for tests, which cannot take the fixed
    # port; the published port mapping always points at containerPort.
    return int(os.environ.get("ENCLAVE_SHARED_VIEWS_PORT") or contract.container_port)


def read_key(contract, paths):
    """The session key from the key file, or None if it is missing or malformed."""
    try:
        with open(paths.key_file, encoding="ascii") as f:
            key = f.read().strip()
    except (OSError, UnicodeDecodeError):
        return None
    return key if contract.key_ok(key) else None


def matches(regex, value):
    # fullmatch: with match(), a `$` in the contract's patterns would accept a
    # trailing newline.
    return isinstance(value, str) and regex.fullmatch(value) is not None


def is_view_dir(path):
    # A view directory that is a symlink could point anywhere in the
    # container, so it is neither listed nor served.
    return os.path.isdir(path) and not os.path.islink(path)


def resolve(contract, base, segments):
    """Map URL path segments to a regular file under base, or None.

    The resolved real path must stay under base, so a symlink planted inside
    a view cannot reach out of it.
    """
    if os.path.islink(base) or not contract.segments_ok(segments):
        return None
    base_real = os.path.realpath(base)
    path = os.path.realpath(os.path.join(base_real, *segments))
    if not path.startswith(base_real + os.sep) or not os.path.isfile(path):
        return None
    return path


def read_meta(contract, view_dir, view_id):
    """Return the validated metadata of one view, or None if it is unusable.

    Missing fields count as empty; a field that is not a string, or a title or
    description over the host's limits, drops the view, since the host
    command would drop it too.
    """
    try:
        with open(os.path.join(view_dir, "meta.json"), encoding="utf-8") as f:
            meta = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict) or meta.get("id") != view_id:
        return None
    out = {}
    for field in META_FIELDS:
        value = meta.get(field, "")
        if not isinstance(value, str):
            return None
        out[field] = value
    if len(out["title"]) > contract.max_title or len(out["description"]) > contract.max_description:
        return None
    return out


def list_views(contract, views_dir):
    """All usable views, most recently updated first (the /api/views payload)."""
    try:
        names = os.listdir(views_dir)
    except FileNotFoundError:
        return []
    views = []
    for name in names:
        # Also skips the CLI's in-progress .tmp-* and .old-* directories.
        if not contract.id_ok(name):
            continue
        view_dir = os.path.join(views_dir, name)
        if not is_view_dir(view_dir):
            continue
        meta = read_meta(contract, view_dir, name)
        if meta is not None:
            views.append(meta)
    views.sort(key=lambda v: (v["updated"], v["created"], v["id"]), reverse=True)
    return views
