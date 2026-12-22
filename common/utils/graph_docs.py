"""Document files kept for a graph, and their state against the graph.

Files are kept under ``configs/graph_docs/<source>/<graph>/``. The sources
``uploads`` and ``downloads`` hold the files an admin uploads or downloads
from cloud storage; any other folder under ``configs/graph_docs/`` (for
example ``server``) is a source an admin fills on the server. A source folder
can have subfolders. Converted JSONL files are kept under
``configs/graph_docs/<source>/ingestion_temp/<graph>/``, in the same
subfolders. The configs folder is mounted in every deployment, so the files
stay when the container is recreated.

A file's name is its path under the graph's folder, such as ``q1.pdf`` or
``reports/2023/q1.pdf``. Its document id is that path with the folders joined
by ``__`` (``reports__2023__q1.pdf``), in lowercase, the same value the
loading job stores. A file at the top of the folder has its file name as id.
TigerGraph's REST API cannot look up an id that contains ``/``, so the path
separator is not used in ids.

Each Document records the SHA-256 of its source (``source_checksum``): the
original file's bytes, or the record's content for a record of a .jsonl
file. The conversion writes it into each converted record, and the loading
job stores it on the Document. A file's state compares the checksum of the
file on disk with the Document's, so it is known without converting the
file, and a file changed on disk is converted again before it is loaded.

New content for a document already in the graph loads as a new version: a
Document whose id is the document id with ``@`` and the first 8 characters
of the new checksum (``q1.pdf@3f9a1c2b``). The earlier version stays, marked
``outdated``, with a ``SUPERSEDED_BY`` edge to the new one. A rebuild removes
the chunks of earlier versions once the new version has chunks of its own.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Iterable, Optional

logger = logging.getLogger(__name__)

DOCS_ROOT = os.path.join("configs", "graph_docs")
UPLOADS = "uploads"
DOWNLOADS = "downloads"
SOURCES = (UPLOADS, DOWNLOADS)
CONVERTED_DIR = "ingestion_temp"
_SOURCE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
# Name prefixes of files and folders that are never listed: hidden files,
# editor and Office lock files, and schema-extraction samples.
_SKIP_PREFIXES = (".", "~", "$", "_schema_")

# Checksum of a document's source: the SHA-256 of the original file's bytes,
# or of the record's content for a .jsonl record. Graphs set up before the
# rename may still have an unused ``content_checksum`` attribute.
CHECKSUM_ATTR = "source_checksum"
OUTDATED_ATTR = "outdated"
SUPERSEDED_BY = "SUPERSEDED_BY"

# File states, in the order the Stored Files tab lists them.
NOT_INGESTED = "not_ingested"
INGESTED = "ingested"
CHANGED = "changed"
NOT_VERIFIED = "not_verified"
OLDER_VERSION = "older_version"
CONFLICT = "conflict"
STATES = (NOT_INGESTED, CHANGED, NOT_VERIFIED, OLDER_VERSION, INGESTED, CONFLICT)
# States that load only when the user overrides the document in the graph.
OVERRIDE_STATES = (CHANGED, NOT_VERIFIED, OLDER_VERSION)


# --------------------------------------------------------------------------
# Paths
# --------------------------------------------------------------------------

def _check_source(source: str) -> str:
    if not isinstance(source, str) or not _SOURCE_NAME.match(source) or source == CONVERTED_DIR:
        raise ValueError(f"unknown document source: {source!r}")
    return source


def all_sources() -> list[str]:
    """``uploads``, ``downloads`` and every other source folder under
    ``configs/graph_docs/``."""
    extra = []
    if os.path.isdir(DOCS_ROOT):
        for name in sorted(os.listdir(DOCS_ROOT)):
            if (name not in SOURCES and _SOURCE_NAME.match(name) and name != CONVERTED_DIR
                    and os.path.isdir(os.path.join(DOCS_ROOT, name))):
                extra.append(name)
    return list(SOURCES) + extra


def source_dir(graphname: str, source: str) -> str:
    """Folder of the kept files of a graph from one source."""
    return os.path.join(DOCS_ROOT, _check_source(source), graphname)


def converted_dir(graphname: str, source: str) -> str:
    """Folder of the converted JSONL files of a graph from one source."""
    return os.path.join(DOCS_ROOT, _check_source(source), CONVERTED_DIR, graphname)


def in_docs_root(path: str) -> bool:
    """Whether ``path`` is a folder below ``configs/graph_docs/``, after
    links and ``..`` are resolved. Server ingest reads only such folders."""
    root = os.path.realpath(DOCS_ROOT)
    return bool(path) and os.path.realpath(path).startswith(root + os.sep)


def safe_file_name(name: str) -> str:
    """The base name of ``name``; refuses names that are empty or hidden."""
    base = os.path.basename(str(name or "").replace("\\", "/"))
    if not base or base in (".", "..") or base.startswith("."):
        raise ValueError(f"invalid file name: {name!r}")
    return base


def safe_rel_path(name: str) -> str:
    """``name`` as a relative path with ``/`` separators, such as
    ``reports/2023/q1.pdf``; refuses absolute paths, ``..`` and hidden parts."""
    text = str(name or "").replace("\\", "/")
    parts = [p for p in text.split("/") if p not in ("", ".")]
    if text.startswith("/") or not parts or any(p == ".." or p.startswith(".") for p in parts):
        raise ValueError(f"invalid file name: {name!r}")
    return "/".join(parts)


def cloud_rel_path(key: str, prefix: str = "") -> Optional[str]:
    """Where a cloud object is kept, relative to the graph's downloads folder:
    its key below the folder part of ``prefix`` (``eval/reports/q1.pdf``
    with prefix ``eval/`` is ``reports/q1.pdf``). ``None`` for a key that is
    not a safe relative path, such as one with ``..`` or a hidden part."""
    prefix = str(prefix or "")
    folder = prefix[: prefix.rfind("/") + 1] if "/" in prefix else ""
    rel = key[len(folder):] if folder and key.startswith(folder) else key
    try:
        return safe_rel_path(rel)
    except ValueError:
        return None


def kept_file_path(graphname: str, source: str, name: str) -> str:
    folder = source_dir(graphname, source)
    path = os.path.join(folder, *safe_rel_path(name).split("/"))
    if not is_within(path, folder):
        raise ValueError(f"invalid file name: {name!r}")
    return path


def is_within(path: str, folder: str) -> bool:
    """True if ``path`` is ``folder`` or inside it, after resolving links."""
    path, folder = os.path.realpath(path), os.path.realpath(folder)
    return path == folder or path.startswith(folder + os.sep)


def is_graph_docs_folder(graphname: str, path: str) -> bool:
    """True if ``path`` is one of the graph's own kept-file folders."""
    return any(
        os.path.realpath(path) == os.path.realpath(source_dir(graphname, s))
        for s in all_sources()
    )


# --------------------------------------------------------------------------
# Ids and checksums
# --------------------------------------------------------------------------

def _base(file_name: str) -> str:
    return os.path.basename(str(file_name).replace("\\", "/"))


ID_SEPARATOR = "__"


def doc_id_text(file_name: str) -> str:
    """Document id of a kept file as written in its converted file: its path
    under the graph's folder, with the folders joined by ``__``, keeping the
    letter case (the loading job lowercases it)."""
    parts = [p for p in str(file_name).replace("\\", "/").split("/") if p]
    return ID_SEPARATOR.join(parts)


def doc_id(file_name: str) -> str:
    """Document id of a kept file, as stored in the graph: ``doc_id_text``
    in lowercase. A file at the top of the graph's folder has its file name
    with the extension as id."""
    return doc_id_text(file_name).lower()


VERSION_SEP = "@"
_VERSION_SUFFIX = re.compile(r"@[0-9a-f]{8}$")


def version_id(base_id: str, checksum: str) -> str:
    """Id of a later version of the document ``base_id``, from the checksum
    of its new content. The same content always gets the same id."""
    return f"{str(base_id).lower()}{VERSION_SEP}{str(checksum).lower()[:8]}"


def base_doc_id(did: str) -> str:
    """The document id a version id belongs to: ``did`` without its version
    suffix, or ``did`` itself for a first version."""
    did = str(did).lower()
    return _VERSION_SUFFIX.sub("", did)


def replaced_attrs(now: int) -> dict:
    """Document attributes that mark a version replaced, for upsertVertex.
    A version that was never processed is marked processed, so a rebuild
    does not extract text that a newer version already replaces."""
    return {OUTDATED_ATTR: True, "epoch_processed": (now, "max")}


def current_versions(graph_docs: dict) -> dict:
    """``{document id: id of its current version}`` for the documents of the
    graph that have one. The current version is the version not marked
    outdated; a later version wins over the first if both are not outdated."""
    out: dict = {}
    for did in sorted(graph_docs):
        if graph_docs[did].get(OUTDATED_ATTR):
            continue
        base = base_doc_id(did)
        if base not in out or out[base] == base:
            out[base] = did
    return out


def plan_versions(documents: dict, graph_docs: dict) -> dict:
    """How to load ``documents`` (``{doc_id: checksum}``) into a graph whose
    Documents are ``graph_docs`` (see assign_states).

    Returns ``{doc_id: (id to load as, id of the version it replaces or
    None)}``. A document with no version in the graph loads under its own
    id. Content the current version already has loads onto that version.
    Other content loads as a new version that replaces the current one.
    """
    current = current_versions(graph_docs)
    known = {base_doc_id(d) for d in graph_docs}
    out: dict = {}
    for did, checksum in documents.items():
        did = str(did).lower()
        cur = current.get(did)
        if cur is not None:
            stored = graph_docs[cur].get(CHECKSUM_ATTR) or ""
            if stored and stored == checksum:
                out[did] = (cur, None)
            else:
                out[did] = (version_id(did, checksum), cur)
        elif did in known:
            # Only outdated versions are left: load a new version beside them.
            out[did] = (version_id(did, checksum), None)
        else:
            out[did] = (did, None)
    return out


def rewrite_record(rec: dict, id_map: dict) -> dict:
    """``rec``, a record of a converted file, with its document id changed
    by ``id_map`` (``{doc_id: new id}``, lowercase ids). The images of a
    document and the references to them in its text follow the new id."""
    rec = dict(rec)
    did = str(rec.get("doc_id") or "").lower()
    parent = str(rec.get("parent_doc") or "").lower()
    if did in id_map:
        rec["doc_id"] = id_map[did]
    elif parent in id_map and did.startswith(parent + "_image_"):
        rec["doc_id"] = id_map[parent] + did[len(parent):]
    if parent in id_map:
        rec["parent_doc"] = id_map[parent]
    content = rec.get("content")
    if isinstance(content, str) and did in id_map and "tg://" in content:
        rec["content"] = re.sub(
            r"tg://" + re.escape(did) + r"_image_",
            lambda _m: f"tg://{id_map[did]}_image_",
            content, flags=re.IGNORECASE,
        )
    return rec


def legacy_doc_id(file_name: str) -> Optional[str]:
    """Document id that releases before 2.1.0 gave the file: its name without
    the extension, in lowercase. ``None`` for a file in a subfolder: those
    releases added files at the top of the folder only."""
    if "/" in str(file_name).replace("\\", "/").strip("/"):
        return None
    return os.path.splitext(_base(file_name))[0].lower()


def converted_name(file_name: str) -> str:
    """Path of the converted JSONL file of a kept file, relative to the
    converted folder. A ``.jsonl`` source is already in the loading format
    and keeps its name."""
    name = str(file_name).replace("\\", "/")
    return name if name.lower().endswith(".jsonl") else f"{name}.jsonl"


def converted_path(graphname: str, source: str, name: str) -> str:
    rel = converted_name(safe_rel_path(name))
    return os.path.join(converted_dir(graphname, source), *rel.split("/"))


def content_checksum(content) -> str:
    """SHA-256 of a text, for a document that has no file of its own (a
    record of a .jsonl file, a document from a connector)."""
    return hashlib.sha256(str(content or "").encode("utf-8")).hexdigest()


# path -> (size, mtime_ns, checksum); a file is read again only when its size
# or modification time changes.
_FILE_CHECKSUMS: dict = {}


def file_checksum(path: str) -> str:
    """SHA-256 of a file's bytes."""
    st = os.stat(path)
    key = os.path.realpath(path)
    cached = _FILE_CHECKSUMS.get(key)
    if cached and cached[0] == st.st_size and cached[1] == st.st_mtime_ns:
        return cached[2]
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    _FILE_CHECKSUMS[key] = (st.st_size, st.st_mtime_ns, h.hexdigest())
    return h.hexdigest()


def add_checksums(records: Iterable[dict], source: Optional[str] = None) -> list[dict]:
    """Set ``source_checksum`` on each converted record: ``source`` (the
    checksum of the file the records were converted from) when given, else
    the checksum of the record's own content. A record without content (an
    image entry) gets an empty checksum, so every line has the field the
    loading job reads."""
    out = []
    for rec in records:
        rec = dict(rec)
        content = rec.get("content")
        if not content:
            rec[CHECKSUM_ATTR] = ""
        elif source:
            rec[CHECKSUM_ATTR] = source
        else:
            rec[CHECKSUM_ATTR] = rec.get(CHECKSUM_ATTR) or content_checksum(content)
        out.append(rec)
    return out


def converted_documents(path: str) -> Optional[dict]:
    """``{doc_id: checksum}`` of the documents in a JSONL file (a converted
    file, or a .jsonl source), or ``None`` when the file does not exist.
    Image entries are left out."""
    docs: dict = {}
    try:
        f = open(path, encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        # Missing, or deleted since the folder was listed.
        return None
    with f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            content = rec.get("content")
            did = str(rec.get("doc_id") or "").lower()
            if not did or not content:
                continue
            docs[did] = rec.get(CHECKSUM_ATTR) or content_checksum(content)
    return docs


def source_documents(graphname: str, source: str, name: str) -> dict:
    """``{doc_id: checksum}`` of a kept file, read from the file itself: one
    document with the file's checksum, or for a .jsonl file one per record
    with the record's checksum."""
    path = kept_file_path(graphname, source, name)
    if name.lower().endswith(".jsonl"):
        return converted_documents(path) or {}
    return {doc_id(name): file_checksum(path)}


def conversion_is_current(graphname: str, source: str, name: str, documents: Optional[dict] = None) -> bool:
    """True if the kept file has a converted file made from its current
    bytes: the converted file records the same documents and checksums."""
    converted = converted_documents(converted_path(graphname, source, name))
    if converted is None:
        return False
    documents = source_documents(graphname, source, name) if documents is None else documents
    return converted == documents


# --------------------------------------------------------------------------
# Kept files
# --------------------------------------------------------------------------

@dataclass
class KeptFile:
    name: str
    source: str
    size: int
    modified: float
    # ``{doc_id: checksum}`` read from the file itself (see source_documents).
    documents: Optional[dict] = None
    # A converted file made from the file's current bytes exists.
    converted: bool = False
    state: str = NOT_INGESTED
    conflict_with: list = field(default_factory=list)
    legacy_id: Optional[str] = None

    @property
    def doc_ids(self) -> list[str]:
        if self.documents:
            return sorted(self.documents)
        return [doc_id(self.name)]

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "source": self.source,
            "size": self.size,
            "modified": self.modified,
            "doc_ids": self.doc_ids,
            "converted": self.converted,
            "state": self.state,
            "conflict_with": self.conflict_with,
            "legacy_id": self.legacy_id,
        }


def remove_file(path: str, top: str) -> None:
    """Delete ``path`` if it exists, then the folders above it that became
    empty, up to (not including) ``top``."""
    if os.path.isfile(path):
        os.remove(path)
    top = os.path.realpath(top)
    folder = os.path.dirname(os.path.realpath(path))
    while folder.startswith(top + os.sep) and os.path.isdir(folder) and not os.listdir(folder):
        os.rmdir(folder)
        folder = os.path.dirname(folder)


def walk_files(folder: str) -> list[str]:
    """Relative paths of the files under ``folder``, subfolders included,
    without hidden, temporary and schema-sample entries."""
    out = []
    for root, dirs, names in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if not d.startswith(_SKIP_PREFIXES))
        for name in sorted(names):
            if name.startswith(_SKIP_PREFIXES):
                continue
            rel = os.path.relpath(os.path.join(root, name), folder).replace(os.sep, "/")
            out.append(rel)
    return out


def list_kept_files(graphname: str, sources: Optional[Iterable[str]] = None) -> list[KeptFile]:
    """The kept files of a graph, with the documents of their converted files."""
    files = []
    for source in (all_sources() if sources is None else sources):
        folder = source_dir(graphname, source)
        if not os.path.isdir(folder):
            continue
        for name in walk_files(folder):
            st = os.stat(os.path.join(folder, *name.split("/")))
            documents = source_documents(graphname, source, name)
            files.append(KeptFile(
                name=name, source=source, size=st.st_size, modified=st.st_mtime,
                documents=documents,
                converted=conversion_is_current(graphname, source, name, documents),
            ))
    return files


def id_conflicts(files: Iterable[KeptFile]) -> dict:
    """``{(source, name): [names of the other files]}`` for kept files that
    share a document id with another kept file."""
    by_id: dict = {}
    for f in files:
        for did in f.doc_ids:
            by_id.setdefault(did, []).append(f)
    out: dict = {}
    for group in by_id.values():
        if len(group) < 2:
            continue
        for f in group:
            others = [g.name for g in group if g is not f]
            out.setdefault((f.source, f.name), [])
            out[(f.source, f.name)].extend(o for o in others if o not in out[(f.source, f.name)])
    return out


def assign_states(files: list[KeptFile], graph_docs: dict, has_checksum: bool) -> list[KeptFile]:
    """Set the state of each kept file.

    ``graph_docs`` is ``{doc_id: {"source_checksum": str, "outdated": bool}}``
    for the Documents of the graph, outdated ones included. ``has_checksum``
    says whether the graph's Document type has the checksum attribute.
    """
    conflicts = id_conflicts(files)
    current_ids = current_versions(graph_docs)
    for f in files:
        f.conflict_with = conflicts.get((f.source, f.name), [])
        f.legacy_id = None
        if f.conflict_with:
            f.state = CONFLICT
            continue
        states = []
        for did in f.doc_ids:
            # A document whose versions are all outdated counts as not
            # ingested: none of its content is searched.
            cur = current_ids.get(did)
            doc = graph_docs.get(cur) if cur is not None else None
            if doc is None:
                legacy = legacy_doc_id(f.name)
                old = (graph_docs.get(legacy) if legacy is not None
                       and (f.documents is None or did == doc_id(f.name)) else None)
                if old is not None and legacy != did and not old.get(OUTDATED_ATTR):
                    f.legacy_id = legacy
                    states.append(OLDER_VERSION)
                else:
                    states.append(NOT_INGESTED)
                continue
            stored = doc.get(CHECKSUM_ATTR) or ""
            current = (f.documents or {}).get(did)
            if not has_checksum or not stored or not current:
                states.append(NOT_VERIFIED)
            elif stored == current:
                states.append(INGESTED)
            else:
                states.append(CHANGED)
        f.state = _file_state(states)
    return files


def _file_state(states: list[str]) -> str:
    """One state for a file whose converted file holds several documents."""
    for s in (CHANGED, NOT_VERIFIED, OLDER_VERSION):
        if s in states:
            return s
    if states and all(s == INGESTED for s in states):
        return INGESTED
    return NOT_INGESTED


def state_counts(files: Iterable[KeptFile]) -> dict:
    counts = {s: 0 for s in STATES}
    for f in files:
        counts[f.state] = counts.get(f.state, 0) + 1
    return counts


def upload_id_conflicts(graphname: str, names: Iterable[str]) -> dict:
    """``{name: [names of kept files]}`` for planned uploads whose document id
    is the id of a different kept file. ``names`` are paths under the graph's
    uploads folder. A kept upload with the same path is not a conflict: the
    upload replaces it."""
    kept = list_kept_files(graphname)
    planned = []
    for name in names:
        try:
            planned.append(safe_rel_path(name))
        except ValueError:
            continue
    out: dict = {}
    for rel in planned:
        did = doc_id(rel)
        # Two files whose converted files have the same path ("x.txt" and
        # "x.txt.jsonl") would overwrite each other's converted file, and one
        # of them would never reach the graph.
        conv = converted_name(rel).lower()
        others = [
            f.name for f in kept
            if not (f.source == UPLOADS and f.name == rel)
            and (did in f.doc_ids
                 or (f.source == UPLOADS and converted_name(f.name).lower() == conv))
        ]
        # Within the upload, only the ".jsonl" clash; names that differ in
        # letter case only are the document-id check's.
        others += [o for o in planned
                   if o.lower() != rel.lower() and converted_name(o).lower() == conv
                   and o not in others]
        if others:
            out[rel] = others
    return out


# --------------------------------------------------------------------------
# Rename
# --------------------------------------------------------------------------

class RenameError(ValueError):
    """A rename the user asked for that cannot be done; the message is shown
    to the user."""


def _renamed_records(records: list[dict], old_name: str, new_name: str) -> list[dict]:
    """Converted records of the file ``old_name`` with the document ids of
    ``new_name`` (paths under the graph's folder). Image ids, their parent id
    and the image references in the content follow the new id; the checksum
    is made again for the new content."""
    old_id, new_id, new_text = doc_id(old_name), doc_id(new_name), doc_id_text(new_name)
    old_img, new_img = f"{old_id}_image_", f"{new_id}_image_"
    out = []
    for rec in records:
        rec = dict(rec)
        did = str(rec.get("doc_id") or "")
        if did.lower() == old_id:
            rec["doc_id"] = new_text
        elif did.lower().startswith(old_img):
            rec["doc_id"] = new_img + did[len(old_img):]
        if str(rec.get("parent_doc") or "").lower() == old_id:
            rec["parent_doc"] = new_text
        if isinstance(rec.get("content"), str):
            rec["content"] = rec["content"].replace(f"tg://{old_img}", f"tg://{new_img}")
        out.append(rec)
    return add_checksums(out)


def rename_kept_file(graphname: str, source: str, name: str, new_name: str) -> str:
    """Rename a kept file inside its folder, and its converted file with it.

    ``name`` is the file's path under the graph's folder; ``new_name`` is a
    file name, and the file stays in its subfolder. The extension stays the
    same. The new document id must not be the id of another kept file.
    Returns the new path.
    """
    old = safe_rel_path(name)
    folder, old_base = os.path.split(old)
    raw_new = str(new_name or "").strip()
    try:
        if "/" in raw_new.replace("\\", "/"):
            raise ValueError(raw_new)
        new_base = safe_file_name(raw_new)
    except ValueError:
        raise RenameError("Enter a valid file name.")
    new = f"{folder}/{new_base}" if folder else new_base
    if os.path.splitext(new_base)[1].lower() != os.path.splitext(old_base)[1].lower():
        raise RenameError("The new name must keep the file extension.")
    if old_base.lower().endswith(".jsonl"):
        raise RenameError("A JSONL file keeps the document ids inside it. Renaming it does not change them.")
    if doc_id(new) == doc_id(old):
        raise RenameError("The new name must differ by more than letter case.")
    src = kept_file_path(graphname, source, old)
    if not os.path.isfile(src):
        raise FileNotFoundError(old)
    dst = kept_file_path(graphname, source, new)
    if os.path.exists(dst):
        raise RenameError(f"A file named {new_base} is already stored in this folder.")
    others = [
        f.name for f in list_kept_files(graphname)
        if doc_id(new) in f.doc_ids and not (f.source == source and f.name == old)
    ]
    if others:
        raise RenameError(f"{new_base} has the same name as {', '.join(sorted(set(others)))} when letter case is ignored.")

    old_conv, new_conv = converted_path(graphname, source, old), converted_path(graphname, source, new)
    records = None
    if os.path.isfile(old_conv):
        with open(old_conv, encoding="utf-8") as f:
            records = [json.loads(line) for line in f if line.strip()]
    os.rename(src, dst)
    if records is not None:
        with open(new_conv, "w", encoding="utf-8") as f:
            for rec in _renamed_records(records, old, new):
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        os.remove(old_conv)
    return new
