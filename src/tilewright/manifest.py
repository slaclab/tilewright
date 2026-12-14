"""``tilewright manifest``: a dataset YAML -> its two Parquet manifests.

Reads the contract (``contract.py``), walks the data once, and writes
``entities.parquet`` (uid + one column per parameter) and ``artifacts.parquet`` (uid,
type, file, dataset, index, shape, dtype, ...; a ``shared:`` axis is a row with no uid).
Shape and dtype are captured here so registration never opens a file. The schema
metadata of both files carries a field dictionary (``fields``: one entry per parameter,
row parameter, artifact and shared axis) that ``register`` stamps on the dataset.

A ``batch`` source with ``entity: file`` and ``row_params`` also gets ``rows.parquet``,
the rows table: one row per row of every file (``uid`` of its file entity, ``file``,
``row``, then each row parameter under its field-dictionary name). ``register`` attaches
it to the dataset as the table ``rows``, so rows stay searchable although the entity is
the file.

Also the step that derives the catalog key: if the YAML has no ``key:``, slug(label) is
written into it. Identity follows ADR-0007: parameter-value hash by default, provenance
hash on request or when there are no parameters; duplicate uids are a hard error here,
never a silent merge at registration.

    tilewright manifest .tilewright/datasets/<KEY>.yml            # -> .tilewright/manifests/<KEY>/
    tilewright manifest <yaml> --check                             # validate only
"""

import argparse
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from collections import OrderedDict
from importlib.metadata import version
from pathlib import Path

import h5py
import hdf5plugin  # noqa: F401  registers the filters h5py lacks (LZ4, Bitshuffle, ...)
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from pydantic import ValidationError

from .contract import (
    ArtifactSpec, ContractError, DatasetConfig, Identity, ParamsSpec, Relation,
    SharedAxisSpec, load_dataset, merge_relations, render_errors, slugify_key,
    source_fingerprint,
)
from .vocabulary import check_relations, load_vocabulary, prefix_of, relation_prefixes
from .utils import ARTIFACT_STANDARD_COLS

# Column order of artifacts.parquet; any further column is metadata on the array node.
ARTIFACT_COLUMNS = ["uid", "type", "file", "dataset", "index", "file_size", "file_mtime",
                    "shape", "dtype"]

# The rows table of an ``entity: file`` dataset: its file name beside the manifests, and
# the columns it carries before the row parameters.
ROWS_TABLE = "rows.parquet"
ROWS_TABLE_COLUMNS = ("uid", "file", "row")


# ---------------------------------------------------------------------------
# YAML in, key out
# ---------------------------------------------------------------------------

def _yaml():
    y = YAML()
    y.preserve_quotes = True
    return y


def read_yaml(yaml_path):
    """Load a dataset YAML (comments preserved). Returns ``(cfg, raw, warnings)``.

    Prints nothing; raises ``ContractError`` on any contract problem.
    """
    with open(yaml_path) as f:
        raw = _yaml().load(f)
    cfg, warnings = load_dataset(raw)
    return cfg, raw, warnings


def stamp_key(yaml_path, raw, key):
    """Write ``key:`` into the YAML as one new line right after the ``label:`` line.

    Every other byte stays as the author wrote it: comments, quoting, flow lists, folded
    text, line widths. A label that spans several lines gets the key line just before
    it instead. A placement is kept only if the file then parses to its old data plus
    ``key``; when neither does (an empty ``key:``, a top-level flow mapping), the
    document is dumped whole, which keeps comments but not the layout. Returns whether
    the file was written.
    """
    if raw.get("key") == key:
        return False
    with open(yaml_path, newline="") as f:
        text = f.read()
    safe = YAML(typ="safe")

    def parses_as_before_plus_key(candidate):
        try:
            got = safe.load(candidate)
        except YAMLError:
            return False
        return isinstance(got, dict) and got.pop("key", None) == key and repr(got) == before

    try:
        before = repr(safe.load(text))
    except YAMLError:
        before = None
    if before is not None and "label" in raw and "key" not in raw:
        line, col = raw.lc.key("label")
        # Split where the YAML reader counts lines, keeping each line's own break.
        parts = re.split(r"(\r\n|[\r\n\x85\u2028\u2029])", text)
        breaks = parts[1::2]
        lines = [s + b for s, b in zip(parts[0::2], breaks + [""])]
        eol = breaks[line] if line < len(breaks) else (breaks[0] if breaks else "\n")
        stamp = " " * col + f"key: {key}"
        for at in (line + 1, line):
            head, tail = "".join(lines[:at]), "".join(lines[at:])
            candidate = head + stamp + eol + tail if at < len(lines) else head + eol + stamp
            if parses_as_before_plus_key(candidate):
                with open(yaml_path, "w", newline="") as f:
                    f.write(candidate)
                return True

    if "key" in raw:
        raw["key"] = key
    else:
        raw.insert(list(raw.keys()).index("label") + 1 if "label" in raw else 0, "key", key)
    with open(yaml_path, "w") as f:
        _yaml().dump(raw, f)
    return True


def manifest_dir(yaml_path, key):
    """Where a YAML's manifests go: ``<root>/manifests/<KEY>/`` where ``<root>`` is the
    YAML's directory, or its parent when the YAML sits in a ``datasets/`` directory (the
    ``.tilewright/datasets/<KEY>.yml`` -> ``.tilewright/manifests/<KEY>/`` layout)."""
    here = Path(yaml_path).resolve().parent
    root = here.parent if here.name == "datasets" else here
    return root / "manifests" / key


# ---------------------------------------------------------------------------
# generation
# ---------------------------------------------------------------------------

def generate_manifests(yaml_path, output_dir=None, append=False):
    """Generate the two manifests for one YAML. Returns ``(entities_path, artifacts_path)``.

    Writes ``key:`` into the YAML when absent. Raises ``ContractError`` for contract
    problems and ``ValueError``/``KeyError`` with the file and path named for data
    problems.
    """
    cfg, raw, warnings = read_yaml(yaml_path)
    for w in warnings:
        print(f"  note: {w}")
    key = cfg.catalog_key
    if stamp_key(yaml_path, raw, key):
        print(f"  key: '{key}' written into {yaml_path} (slug of label '{cfg.label}')")

    output_dir = Path(output_dir) if output_dir else manifest_dir(yaml_path, key)
    output_dir.mkdir(parents=True, exist_ok=True)

    existing_uids, old_fields = set(), {}
    ent_path, art_path = output_dir / "entities.parquet", output_dir / "artifacts.parquet"
    if append and ent_path.exists():
        existing_uids = set(pd.read_parquet(ent_path, columns=["uid"])["uid"])
        old_fields = json.loads((pq.read_schema(ent_path).metadata or {}).get(b"fields", b"{}"))
        print(f"  append: {len(existing_uids)} existing entities will be skipped")

    tag, body = cfg.source.tag, cfg.source.body
    identity = cfg.source.identity
    per_file = tag == "batch" and body.entity == "file"
    rows_path = output_dir / ROWS_TABLE
    rows_table = None
    if per_file and body.row_params is not None:
        if append and existing_uids and not rows_path.exists():
            raise ValueError(f"{output_dir} has no {ROWS_TABLE} for the entities already in "
                             f"the manifest (it was written before rows tables existed); "
                             f"run 'tilewright manifest' without --append to build it")
        rows_table = _RowsTable(rows_path, keep=rows_path if append and existing_uids else None)
    walker = _Walker(cfg, existing_uids, rows_table)
    files = []
    if tag == "table":
        ent_rows, art_rows, shared_rows = walker.table(), [], []
    else:
        files = _find_files(body.directory, body.pattern)
        print(f"  {len(files)} files match {body.pattern!r} under {body.directory}")
        ent_rows, art_rows = {"files": walker.files, "batch": walker.batch,
                              "groups": walker.groups}[tag](files)
        shared_rows = _shared_axis_rows(files, Path(body.directory), cfg.shared)

    _check_collisions(ent_rows, key, cfg.source)
    for row in ent_rows:
        row.pop("_provenance", None)

    ent_df = pd.DataFrame(ent_rows, columns=["uid"] if not ent_rows else None)
    art_df = pd.DataFrame(art_rows + shared_rows,
                          columns=ARTIFACT_COLUMNS if not (art_rows + shared_rows) else None)
    if append and existing_uids and art_path.exists():
        old_ent, old_art = pd.read_parquet(ent_path), pd.read_parquet(art_path)
        old_art = old_art[old_art["uid"].notna()]  # shared axes are re-resolved each run
        ent_df = pd.concat([old_ent, ent_df], ignore_index=True)
        art_df = pd.concat([old_art, art_df], ignore_index=True)
        print(f"  merged: {len(old_ent)} existing + {len(ent_rows)} new entities")
    # One artifacts file holds every type, so an attribute can be a list on one and a
    # scalar on another (DIMENSION_LABELS of a 1-D and of a 2-D array; #31). Arrow wants
    # one type per column: a column holding a list anywhere holds one in every row.
    for col in art_df.columns:
        listy = art_df[col].map(lambda v: isinstance(v, (list, np.ndarray)))
        if listy.any():
            art_df[col] = [v if is_list or pd.isna(v) else [v]
                           for v, is_list in zip(art_df[col], listy)]

    fields = _field_dictionary(cfg, ent_df, walker.label_keys, art_df, walker.row_fields,
                               per_row=per_file, old=old_fields)
    meta = {
        b"generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat().encode(),
        b"generator": b"tilewright",
        b"generator_version": version("tilewright").encode(),
        b"generator_commit": _generator_commit().encode(),
        b"key": key.encode(),
        b"source": tag.encode(),
        b"identity": str(identity).encode(),
        b"fingerprint": source_fingerprint(cfg).encode(),
        b"config_hash": _sha256_file(yaml_path).encode(),
        b"entity_count": str(len(ent_df)).encode(),
        b"artifact_count": str(len(art_rows)).encode(),
        b"shared_count": str(len(shared_rows)).encode(),
        b"fields": json.dumps(fields).encode(),
    }
    if cfg.relations is not None:
        relations, prefixes = _relations(cfg, files, Path(body.directory))
        meta[b"relations"] = json.dumps(relations).encode()
        meta[b"relation_prefixes"] = json.dumps(prefixes).encode()
        print(f"  relations: {len(relations)}"
              + (f" (read from @{cfg.relations.from_attr} of {len(files)} files)"
                 if cfg.relations.from_attr else ""))
    rows = ""
    if per_file:
        meta[b"rows"] = str(int(ent_df["rows"].sum())).encode()
        rows = f" rows={meta[b'rows'].decode()}"
    for df, path in ((ent_df, ent_path), (art_df, art_path)):
        table = pa.Table.from_pandas(df, preserve_index=False)
        table = table.replace_schema_metadata({**(table.schema.metadata or {}), **meta})
        pq.write_table(table, path)
    if rows_table is not None:
        written = rows_table.close(meta)
        print(f"  rows table: {written} rows x {len(walker.row_fields) + 3} columns "
              f"-> {rows_path.name}")
    elif rows_path.exists():
        rows_path.unlink()  # from an earlier run that declared row_params

    print(f"dataset={key} entities={len(ent_df)} artifacts={len(art_rows)} "
          f"shared={len(shared_rows)}{rows} -> {output_dir}")
    return str(ent_path), str(art_path)


def _relations(cfg, files, root):
    """The dataset's relations and the vocabulary prefixes they use.

    Those each file carries in its ``relations.from_attr`` root attribute (a JSON list),
    then the YAML's ``declared`` ones, merged to one link per predicate and object. A file
    whose attribute is not a list of valid relations is a data error naming the file.
    """
    spec, found = cfg.relations, []
    for h5_path in files if spec.from_attr else []:
        rel = h5_path.relative_to(root).as_posix()
        with h5py.File(h5_path, "r") as f:
            if spec.from_attr not in f.attrs:
                continue
            raw = f.attrs[spec.from_attr]
        try:
            entries = json.loads(raw.decode() if isinstance(raw, bytes) else str(raw))
            if not isinstance(entries, list):
                raise ValueError("not a list")
            found += [Relation.model_validate(e).model_dump(exclude_defaults=True)
                      for e in entries]
        except ValidationError as e:
            raise ValueError(f"{rel}: attribute '{spec.from_attr}' holds an invalid "
                             f"relation: {'; '.join(render_errors(e))}") from None
        except ValueError as e:
            raise ValueError(f"{rel}: attribute '{spec.from_attr}' must be a JSON list of "
                             f"{{predicate, object, properties}} ({e})") from None
    vocab = load_vocabulary()
    for w in check_relations(found, vocab):
        print(f"  note: {w}")
    relations = merge_relations(found + [r.model_dump(exclude_defaults=True)
                                         for r in spec.declared])
    known = relation_prefixes(vocab)
    used = {prefix_of(r["predicate"]) for r in relations}
    return relations, {p: iri for p, iri in known.items() if p in used}


def _find_files(directory, pattern):
    root = Path(directory)
    files = sorted(root.glob(pattern)) or sorted(root.rglob(pattern))
    files = [p for p in files if p.is_file()]
    if not files:
        raise FileNotFoundError(f"no files match {pattern!r} under {directory}")
    return files


def _generator_commit():
    """The git commit TileWright runs from, with ``+dirty`` when its source has
    uncommitted changes; ``""`` for an install that is not a checkout (#80).

    The version alone does not say which rules wrote a manifest while there are no
    releases. Only a work tree whose ``src/tilewright`` is this package counts: a
    PyPI install in a virtualenv inside some other repository is not that repository.
    """
    package = Path(__file__).resolve().parent
    if shutil.which("git") is None:
        return ""
    git = ["git", "-C", str(package)]
    top = subprocess.run(git + ["rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if top.returncode or Path(top.stdout.strip()).resolve() / "src" / "tilewright" != package:
        return ""
    commit = subprocess.run(git + ["rev-parse", "HEAD"], capture_output=True, text=True)
    dirty = subprocess.run(git + ["status", "--porcelain", "--", str(package)],
                           capture_output=True, text=True).stdout.strip()
    return commit.stdout.strip() + ("+dirty" if dirty else "")


def _sha256_file(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def _check_collisions(ent_rows, key, source):
    """Two entities with the same uid is a contract error, named, never a silent merge.

    For every shared uid the report says where each entity came from and lists each
    column (parameter) whose values differ between them, one value per entity in that
    order; under ``identity: params`` it also shows the parameters they share. One Fix
    line follows, chosen by the source's tag and identity.
    """
    by_uid = {}
    for row in ent_rows:
        by_uid.setdefault(row["uid"], []).append(row)
    dupes = {u: rows for u, rows in by_uid.items() if len(rows) > 1}
    if not dupes:
        return
    table = source.tag == "table"
    by_params = not table and source.identity == Identity.params
    lines = [f"{key}: {sum(len(r) for r in dupes.values())} entities share "
             f"{len(dupes)} uids; every entity must be distinct."]
    cover, some_equal = [], False  # one differing column per uid tells every group apart
    for u, rows in dupes.items():
        where = ", ".join(str(r.get("_provenance", "?")) for r in rows)
        if table:
            column = source.body.id
            where = (f"{column}={json.dumps(rows[0].get(column), default=str)} at table "
                     f"rows {where} (first data row = 0)")
        lines.append(f"  uid {u}: {where}")
        names = [k for k in dict.fromkeys(k for r in rows for k in r)
                 if k not in ("uid", "source_group") and not k.startswith("_")]
        equal, differing = {}, []
        for name in names:
            values = [json.dumps(r[name], default=str, sort_keys=True) if name in r
                      else "(absent)" for r in rows]
            if len(set(values)) == 1:
                equal[name] = rows[0][name]
                continue
            lines.append(f"    {name}: " + " | ".join(
                v if len(v) <= 60 else v[:57] + "..." for v in values))
            differing.append(name)
        if differing and not set(differing) & set(cover):
            cover.append(differing[0])
        if len(equal) == len(names):
            some_equal = True
            lines.append(f"    no {'column' if table else 'parameter'} differs")
        if by_params and equal:
            lines.append(f"    equal: {json.dumps(equal, default=str)[:160]}")
    if table and cover:
        lines.append(f"Fix: 'id' must name a column that is unique per row. Add one to the "
                     f"table that joins {source.body.id} with the columns that differ "
                     f"({', '.join(cover)}), and name it in 'id'."
                     + (" Rows equal in every column are duplicates: de-duplicate the "
                        "table." if some_equal else ""))
    elif table:
        lines.append("Fix: these rows are equal in every column; de-duplicate the table.")
    elif by_params:
        lines.append("Fix: add a field that distinguishes them (a run number, a seed) to the "
                     "parameters, or set 'identity: provenance' under the source.")
    else:
        lines.append("Fix: these entities have the same provenance; the pattern or "
                     "entity_group is matching the same thing twice.")
    raise ValueError("\n".join(lines))


# ---------------------------------------------------------------------------
# reading parameters and attributes
# ---------------------------------------------------------------------------

# HDF5's and netCDF-4's own bookkeeping attributes (dimension-scale machinery), which
# mean nothing outside the file. Never carried along. DIMENSION_LABELS is not one of
# them: it holds the axis names.
_HDF5_INTERNAL_ATTRS = frozenset(
    {"CLASS", "NAME", "REFERENCE_LIST", "DIMENSION_LIST",
     "_Netcdf4Coordinates", "_Netcdf4Dimid"}
)
# Artifact-manifest columns the broker writes; a dataset attribute of the same name would
# overwrite the column, so it is dropped with one warning per (path, attribute).
_ARTIFACT_RESERVED = ARTIFACT_STANDARD_COLS | {"file_size", "file_mtime"}
_reserved_warned = set()
# An array attribute longer than this is data, not a label: it is left out with a note.
_LABEL_MAX_ITEMS = 64
_label_noted = set()


def _to_python(val):
    if isinstance(val, h5py.Empty):  # a null dataspace (netCDF's empty attribute): no value
        return None
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    if isinstance(val, np.generic):
        return val.item()
    if isinstance(val, np.ndarray):
        # a size-1 array is a scalar; its item can be bytes (an '|S' array), so convert it too
        return _to_python(val.item()) if val.size == 1 else val.tolist()
    return val


def _attrs(obj, label_of=None, skip=()):
    """HDF5 attributes of ``obj`` as native values, sorted by name.

    ``label_of`` None: every attribute (the ``from: attrs`` parameters). ``label_of`` a
    field name: scalar attributes as ``<field>_<attr>`` labels of that field. ``label_of``
    ``""``: bare names, for an artifact's own node metadata (manifest column names are
    dropped with a warning). Labels are stored beside a value, never hashed into the uid.
    An empty attribute (``h5py.Empty``) is None: kept as a null parameter, and left out of
    labels. A label is a str, int, float or bool, or a list of them up to
    ``_LABEL_MAX_ITEMS`` long (bin edges, georeference tags, axis names; #31); anything
    else is left out with one note per (path, attribute). Names in ``skip``
    (``params.exclude``) are never read.
    """
    out = OrderedDict()
    for name in sorted(obj.attrs.keys()):
        if name in skip:
            continue
        raw = obj.attrs[name]
        val = _to_python(raw)
        if label_of is None:
            out[name] = val
        elif name in _HDF5_INTERNAL_ATTRS or val is None:
            continue
        elif label_of == "" and name in _ARTIFACT_RESERVED:
            if (obj.name, name) not in _reserved_warned:
                _reserved_warned.add((obj.name, name))
                print(f"  WARNING: {obj.name}@{name} is not carried as array metadata: "
                      f"'{name}' is a manifest column. Rename the attribute if you need it.")
        else:
            val, problem = _as_label(raw, val)
            if problem is None:
                out[f"{label_of}_{name}" if label_of else name] = val
            elif (obj.name, name) not in _label_noted:
                _label_noted.add((obj.name, name))
                print(f"  note: {obj.name}@{name} is not carried as metadata: {problem}")
    return out


def _as_label(raw, val):
    """``(value, problem)`` for one attribute as a label: ``val`` (its ``_to_python``
    form) when it can be one, else None and why not. An array attribute becomes a list;
    an object or region reference points inside one file, and no catalog can follow it."""
    if isinstance(val, (str, int, float)):  # a bool is an int
        return val, None
    if isinstance(raw, (h5py.Reference, h5py.RegionReference)) or (
            isinstance(raw, np.ndarray) and h5py.check_dtype(ref=raw.dtype) is not None):
        return None, "an HDF5 reference cannot be stored"
    if not isinstance(raw, np.ndarray):
        return None, f"a {type(val).__name__} cannot be stored"
    if raw.size > _LABEL_MAX_ITEMS:
        return None, f"{raw.size} values is data, not a label (the limit is {_LABEL_MAX_ITEMS})"
    if raw.dtype.kind == "S":
        return np.char.decode(raw, "utf-8", errors="replace").tolist(), None
    if raw.dtype.kind in "biuf" or h5py.check_string_dtype(raw.dtype) is not None:
        return val, None
    return None, f"a {raw.dtype} array cannot be stored"


def _read_params(container, spec: ParamsSpec, batch_size=None, describe=False):
    """One entity's (or one batch file's) parameters from its container.

    Returns ``(params, labels)``. ``params`` maps dotted keys (``instrument.Ei``) to values,
    or in batch mode to length-N arrays; ``labels`` are the fields' attribute labels.
    With ``describe`` (batch mode, ``entity: file``) nothing is read: each 1-D parameter
    maps to ``{"dataset": <HDF5 path>, "dtype": <numpy dtype>}`` and 0-dim datasets are
    skipped, since they are the file's own parameters, not per-row ones.
    """
    groups = spec.groups or {"": spec.group or "/"}
    exclude = {p.strip("/") for p in spec.exclude}
    if spec.from_ == "attrs":
        out = OrderedDict()
        for gname, gpath in groups.items():
            gpath = gpath.strip("/")
            target = container[gpath] if gpath else container
            # an attribute's exclude path is '<group path>/<name>': '/version' at the root
            skip = {n for n in target.attrs if f"{gpath}/{n}".strip("/") in exclude}
            for name, val in _attrs(target, skip=skip).items():
                key = f"{gname}.{name}" if gname else name
                out[key] = np.full(batch_size, val) if batch_size else val
        return out, OrderedDict()
    out, labels = OrderedDict(), OrderedDict()
    for gname, gpath in groups.items():
        gpath = gpath.strip("/")
        if gpath and not (gpath in container and isinstance(container[gpath], h5py.Group)):
            continue
        pending = [(container[gpath] if gpath else container, "")]
        while pending:
            g, prefix = pending.pop(0)
            for name in sorted(g.keys()):
                rel = f"{prefix}/{name}" if prefix else name
                if f"{gpath}/{rel}".strip("/") in exclude:
                    continue
                try:
                    obj = g[name]
                except KeyError as e:  # dangling link
                    print(f"  WARNING: {g.file.filename}:{g.name}/{name} unreadable ({e}); skipped")
                    continue
                if isinstance(obj, h5py.Group):
                    if spec.recursive:
                        pending.append((obj, rel))
                    continue
                if not isinstance(obj, h5py.Dataset):
                    continue
                key = ".".join(p for p in (gname, *rel.split("/")) if p)
                # A scalar is a 0-dim or a size-1 dataset (NeXus writes scalars as shape
                # (1,)). In 'batch' a scalar is broadcast to every row whatever N is, and a
                # 1-D dataset of length N > 1 is one value per row. With N == 1 a length-1
                # dataset is both, and both readings give the one row the same value.
                if obj.ndim == 0 or obj.size == 1:
                    if describe:
                        continue
                    val = _to_python(obj[()])
                    out[key] = np.full(batch_size, val) if batch_size else val
                elif batch_size and obj.ndim == 1 and obj.shape[0] == batch_size:
                    out[key] = ({"dataset": obj.name, "dtype": str(obj.dtype)} if describe
                                else obj[:])
                else:
                    continue
                labels.update(_attrs(obj, label_of=key))
    return out, labels


# ---------------------------------------------------------------------------
# rows
# ---------------------------------------------------------------------------

def _uid(payload):
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def _params_uid(key, params):
    # A float keeps 12 decimal places or 12 significant digits, whichever is more digits.
    # From |v| >= 0.1 that is round(v, 12), the rule before #4, so those uids (nan and inf
    # included) are unchanged. Below 0.1 it is 12 significant digits, so SI-unit values
    # (1e-13 s) stay apart: 12 decimal places turned every |v| < 5e-13 into 0.0.
    canonical = {k: (float(f"{v:.12g}") if abs(v) < 0.1 else round(v, 12))
                 if isinstance(v, float) else v
                 for k, v in sorted(params.items())}
    return _uid(json.dumps({"ns": key, "params": canonical}, sort_keys=True, default=str))


def _file_fingerprint(path):
    st = os.stat(path)
    mtime = datetime.datetime.fromtimestamp(st.st_mtime, tz=datetime.timezone.utc).isoformat()
    return st.st_size, mtime


def _artifact_row(uid, art_type, rel_path, dataset, index, fsize, fmtime, shape, dtype,
                  labels=None):
    """``shape`` is the shape *as registered* (batch rows have the leading axis dropped),
    JSON-encoded for an exact Parquet round trip."""
    row = OrderedDict(uid=uid, type=art_type, file=rel_path, dataset=dataset, index=index,
                      file_size=fsize, file_mtime=fmtime, shape=json.dumps(list(shape)),
                      dtype=dtype)
    row.update(labels or {})
    return row


def _get_artifact(f, path, art: ArtifactSpec, where):
    """The HDF5 dataset for an artifact, or None if optional and absent."""
    p = path.lstrip("/")
    if p in f and isinstance(f[p], h5py.Dataset):
        return f[p]
    if art.optional:
        return None
    raise KeyError(f"{where}: artifact type={art.type!r} dataset {path!r} not found "
                   f"(mark it 'optional: true' if some entities lack it)")


class _RowsTable:
    """``rows.parquet``: one row per row of every file entity, written a file at a time.

    Columns are ``uid`` (the file entity's), ``file`` (relative to the directory), ``row``
    (the index along the leading axis), then every row parameter under its
    field-dictionary name. One row group per file, so memory stays at one file's rows.
    With ``keep`` (``--append``), the rows of an earlier run are carried over first.
    """

    def __init__(self, path, keep=None):
        self.path, self.tmp = Path(path), Path(path).with_suffix(".parquet.tmp")
        self.keep = keep if keep is not None and Path(keep).exists() else None
        self.writer, self.count = None, 0

    def _write(self, table):
        if self.writer is None:
            self.writer = pq.ParquetWriter(self.tmp, table.schema)
            if self.keep is not None:
                old = pq.ParquetFile(self.keep)
                for i in range(old.num_row_groups):
                    self._write(self._conform(old.read_row_group(i), "the earlier manifest"))
        self.writer.write_table(table)
        self.count += table.num_rows

    def _conform(self, table, where):
        want = self.writer.schema
        if set(table.schema.names) != set(want.names):
            raise ValueError(f"rows table: {where} has columns {sorted(table.schema.names)}, "
                             f"this run {sorted(want.names)}; run 'tilewright manifest' "
                             f"without --append to rebuild it")
        return table.select(want.names).cast(want)

    def add(self, uid, rel, n, datasets):
        """The rows of one file: ``datasets`` maps a row parameter's name to its 1-D
        HDF5 dataset."""
        clash = sorted(set(datasets) & set(ROWS_TABLE_COLUMNS))
        if clash:
            raise ValueError(f"{rel}: row parameter(s) {clash} clash with the rows table's "
                             f"own columns {list(ROWS_TABLE_COLUMNS)}; exclude them under "
                             f"'row_params' or rename them in the file")
        cols = {"uid": pa.array([uid] * n, pa.string()), "file": pa.array([rel] * n, pa.string()),
                "row": pa.array(np.arange(n, dtype=np.int64))}
        for name, ds in datasets.items():
            try:
                cols[name] = pa.array(ds.asstr()[:] if h5py.check_string_dtype(ds.dtype)
                                      else ds[:])
            except (pa.ArrowException, TypeError) as e:
                raise ValueError(f"{rel}: row parameter {name!r} ({ds.name}, dtype "
                                 f"{ds.dtype}) cannot be a column of the rows table ({e}); "
                                 f"exclude it under 'row_params'") from None
        table = pa.table(cols)
        self._write(table if self.writer is None else self._conform(table, rel))

    def close(self, meta):
        """Finish the file under its final name; returns the number of rows."""
        if self.writer is None:
            if self.keep is None:           # nothing to tabulate, nothing kept
                self.path.unlink(missing_ok=True)
            return pq.read_metadata(self.path).num_rows if self.path.exists() else 0
        self.writer.add_key_value_metadata({k.decode(): v.decode() for k, v in meta.items()})
        self.writer.close()
        self.tmp.replace(self.path)
        return self.count


class _Walker:
    """The four source walkers share one way of naming an entity and resolving its uid."""

    def __init__(self, cfg: DatasetConfig, existing_uids, rows_table=None):
        self.rows_table = rows_table
        self.cfg = cfg
        self.key = cfg.catalog_key
        self.body = cfg.source.body
        self.identity = cfg.source.identity
        self.artifacts = cfg.artifacts
        self.existing = existing_uids
        self.root = Path(self.body.directory)
        # The root attribute relations are read from is not also a parameter of the file.
        # A copy: the fingerprint is taken from the spec as written.
        self.params = getattr(self.body, "params", None)
        from_attr = cfg.relations.from_attr if cfg.relations is not None else None
        if (from_attr and self.params is not None and self.params.from_ == "attrs"
                and cfg.source.tag in ("files", "batch")):
            self.params = self.params.model_copy(
                update={"exclude": [*self.params.exclude, f"/{from_attr}"]})
        self.label_keys = set()      # ``<field>_<attr>`` columns: labels, not parameters
        self.row_fields = OrderedDict()  # entity: file — the per-row parameters, described once

    def uid(self, params, provenance, where):
        if self.identity == Identity.params:
            if not params:
                raise ValueError(f"{where}: no parameters found, so no identity. Either "
                                 f"point 'params' at the right group, declare 'params: "
                                 f"null', or set 'identity: provenance'.")
            return _params_uid(self.key, params)
        return _uid(f"{self.key}:{provenance}")

    def entity(self, uid, params, labels, provenance, source_group=None, rows=None):
        row = OrderedDict(uid=uid)
        if source_group is not None:
            row["source_group"] = source_group
        if rows is not None:
            row["rows"] = rows
        row.update(params)
        row.update(labels)
        self.label_keys.update(labels)
        row["_provenance"] = provenance  # dropped before writing; used by collision report
        return row

    # -- files ---------------------------------------------------------------

    def files(self, paths):
        ent_rows, art_rows = [], []
        spec = self.params
        for i, h5_path in enumerate(paths):
            rel = h5_path.relative_to(self.root).as_posix()
            with h5py.File(h5_path, "r") as f:
                params, labels = _read_params(f, spec) if spec is not None else ({}, {})
                uid = self.uid(params, rel, str(h5_path))
                if uid in self.existing:
                    continue
                fsize, fmtime = _file_fingerprint(h5_path)
                ent_rows.append(self.entity(uid, params, labels, rel))
                for art in self.artifacts:
                    ds = _get_artifact(f, art.dataset, art, str(h5_path))
                    if ds is None:
                        continue
                    art_rows.append(_artifact_row(uid, art.type, rel, art.dataset, None,
                                                  fsize, fmtime, ds.shape, str(ds.dtype),
                                                  labels=_attrs(ds, label_of="")))
            if (i + 1) % 1000 == 0:
                print(f"  {i + 1}/{len(paths)} files")
        return ent_rows, art_rows

    # -- batch ---------------------------------------------------------------

    def batch(self, paths):
        """``entity: row``: one entity per row, artifact shapes with the leading axis
        dropped and the row in ``index``. ``entity: file``: one entity per file with its
        full-shape artifacts, the row count in ``rows``, and the per-row parameters
        described once (``row_fields``) rather than expanded."""
        ent_rows, art_rows = [], []
        spec = self.params
        per_file = self.body.entity == "file"
        for h5_path in paths:
            rel = h5_path.relative_to(self.root).as_posix()
            fsize, fmtime = _file_fingerprint(h5_path)
            with h5py.File(h5_path, "r") as f:
                first = _get_artifact(f, self.artifacts[0].dataset, self.artifacts[0], str(h5_path))
                if first is None:
                    raise KeyError(f"{h5_path}: the first artifact ({self.artifacts[0].type}) "
                                   f"sets the batch size and cannot be optional")
                n = first.shape[0]
                art_info = {}
                for art in self.artifacts:
                    ds = _get_artifact(f, art.dataset, art, str(h5_path))
                    if ds is None:
                        continue
                    if ds.shape[0] != n:
                        raise ValueError(f"{h5_path}: artifact {art.type!r} has {ds.shape[0]} "
                                         f"rows but {self.artifacts[0].type!r} has {n}; every "
                                         f"artifact's leading axis is the entity axis")
                    shape = ds.shape if per_file else ds.shape[1:]
                    art_info[art.type] = (shape, str(ds.dtype), _attrs(ds, label_of=""))
                if per_file:
                    params, labels = (_read_params(f, spec) if spec is not None
                                      else ({}, {}))
                    if "rows" in params:
                        raise ValueError(f"{h5_path}: a parameter named 'rows' clashes with "
                                         f"the row count 'entity: file' records under that "
                                         f"name; exclude it or rename it in the file")
                    if self.body.row_params is not None:
                        described, _ = _read_params(f, self.body.row_params, batch_size=n,
                                                    describe=True)
                        self._record_row_fields(rel, described)
                    uid = self.uid(params, rel, str(h5_path))
                    if uid not in self.existing:
                        ent_rows.append(self.entity(uid, params, labels, rel, rows=n))
                        if self.rows_table is not None:
                            self.rows_table.add(uid, rel, n, {
                                name: f[info["dataset"]] for name, info in described.items()})
                        for art in self.artifacts:
                            if art.type in art_info:
                                shape, dtype, alabels = art_info[art.type]
                                art_rows.append(_artifact_row(uid, art.type, rel, art.dataset,
                                                              None, fsize, fmtime, shape, dtype,
                                                              labels=alabels))
                    print(f"  {h5_path.name}: 1 entity, {n} rows")
                    continue
                columns, labels = (_read_params(f, spec, batch_size=n)
                                   if spec is not None else ({}, {}))
                for i in range(n):
                    params = {k: _to_python(v[i]) for k, v in columns.items()}
                    prov = f"{rel}:{i}"
                    uid = self.uid(params, prov, f"{h5_path} row {i}")
                    if uid in self.existing:
                        continue
                    ent_rows.append(self.entity(uid, params, labels, prov))
                    for art in self.artifacts:
                        if art.type not in art_info:
                            continue
                        shape, dtype, alabels = art_info[art.type]
                        art_rows.append(_artifact_row(uid, art.type, rel, art.dataset, i,
                                                      fsize, fmtime, shape, dtype, labels=alabels))
            print(f"  {h5_path.name}: {n} entities")
        return ent_rows, art_rows

    def _record_row_fields(self, rel, described):
        """The row parameters of one file; every file must describe the same set, since
        a loader reads them by the names the dataset announces."""
        if not self.row_fields:
            self.row_fields.update(described)
            self._row_fields_from = rel
            return
        if described == self.row_fields:
            return
        first, here = set(self.row_fields), set(described)
        diffs = [f"only in {self._row_fields_from}: {sorted(first - here)}" if first - here else "",
                 f"only in {rel}: {sorted(here - first)}" if here - first else "",
                 "same names, different dtypes" if first == here else ""]
        raise ValueError(f"row parameters differ between {self._row_fields_from} and {rel} "
                         f"({'; '.join(d for d in diffs if d)}); every file must carry the "
                         f"same row parameters. Exclude the odd ones under 'row_params', "
                         f"or split the dataset.")

    # -- groups --------------------------------------------------------------

    def groups(self, paths):
        ent_rows, art_rows = [], []
        spec = self.params
        base = (self.body.entity_group or "").strip("/")
        for h5_path in paths:
            rel = h5_path.relative_to(self.root).as_posix()
            fsize, fmtime = _file_fingerprint(h5_path)
            with h5py.File(h5_path, "r") as f:
                if base and not (base in f and isinstance(f[base], h5py.Group)):
                    raise KeyError(f"{h5_path}: entity_group '/{base}' not found")
                parent = f[base] if base else f
                names = sorted(k for k in parent.keys() if isinstance(parent[k], h5py.Group))
                if not names:
                    raise ValueError(f"{h5_path}: no groups under '/{base}' to treat as entities")
                for name in names:
                    gpath = f"{base}/{name}" if base else name
                    g = f[gpath]
                    params, labels = _read_params(g, spec) if spec is not None else ({}, {})
                    prov = f"{rel}:/{gpath}"
                    uid = self.uid(params, prov, f"{h5_path}:/{gpath}")
                    if uid in self.existing:
                        continue
                    ent_rows.append(self.entity(uid, params, labels, prov, source_group=gpath))
                    for art in self.artifacts:
                        full = f"/{gpath}/{art.dataset.lstrip('/')}"
                        ds = _get_artifact(f, full, art, f"{h5_path}:/{gpath}")
                        if ds is None:
                            continue
                        art_rows.append(_artifact_row(uid, art.type, rel, full, None, fsize,
                                                      fmtime, ds.shape, str(ds.dtype),
                                                      labels=_attrs(ds, label_of="")))
            print(f"  {h5_path.name}: {len(names)} entity groups")
        return ent_rows, art_rows

    # -- table ---------------------------------------------------------------

    def table(self):
        path = self.root / self.body.path
        if not path.exists():
            raise FileNotFoundError(f"{path}: table not found")
        df = pd.read_parquet(path) if path.suffix == ".parquet" else pd.read_csv(path)
        if self.body.id not in df.columns:
            raise KeyError(f"{path}: id column {self.body.id!r} not among {list(df.columns)}")
        if "uid" in df.columns:
            raise ValueError(f"{path}: 'uid' is a reserved column name")
        ent_rows = []
        for i, record in enumerate(df.to_dict(orient="records")):
            params = {k: _to_python(v) for k, v in record.items()}
            for name, template in self.body.locator.items():
                params[name] = template.format(**record)
            uid = _uid(f"{self.key}:{record[self.body.id]}")
            if uid in self.existing:
                continue
            ent_rows.append(self.entity(uid, params, {}, i))  # row number, for the report
        print(f"  {path.name}: {len(ent_rows)} rows")
        return ent_rows


def _dtype_name(series):
    """A column's value type for the field dictionary: numpy's name for numbers, the
    Python type of the first value otherwise (``str``, ``list``, ``bool``)."""
    values = series.dropna()
    if len(values) == 0:
        return "null"
    if series.dtype != object:
        return str(series.dtype)
    return type(values.iloc[0]).__name__


def _field_dictionary(cfg, ent_df, label_keys, art_df, row_fields, per_row=False, old=None):
    """One entry per field a consumer may ask for: ``role`` (parameter, row_parameter,
    artifact, shared), ``dtype``, and for arrays the declared HDF5 path and the shape of
    one entity's array (one row's, with ``entity: file``) when it is the same everywhere,
    else null. Written into both manifests' schema metadata; ``register`` stamps it on
    the dataset container as ``fields``. Entries of a previous run (``--append``) are kept.
    """
    fields = OrderedDict(old or {})
    skip = {"uid", "source_group", "rows"} | set(label_keys)
    for col in ent_df.columns:
        if col in skip or col in fields:
            continue
        fields[col] = {"role": "parameter", "dtype": _dtype_name(ent_df[col])}
    for name, info in row_fields.items():
        fields[name] = {"role": "row_parameter", **info}
    for specs, role in ((cfg.artifacts, "artifact"), (cfg.shared, "shared")):
        for spec in specs:
            rows = art_df[(art_df["type"] == spec.type)
                          & (art_df["uid"].isna() if role == "shared" else art_df["uid"].notna())]
            shapes = {tuple(json.loads(s)[1:] if per_row and role == "artifact" else json.loads(s))
                      for s in rows["shape"]}
            dtypes = set(rows["dtype"])
            fields[spec.type] = {"role": role, "dataset": spec.dataset,
                                 "shape": list(shapes.pop()) if len(shapes) == 1 else None,
                                 "dtype": dtypes.pop() if len(dtypes) == 1 else None}
    return fields


def _shared_axis_rows(paths, root, shared: list[SharedAxisSpec]):
    """One artifact row per ``shared:`` axis, uid None: an artifact of the dataset.

    Recorded from the first file that holds it; every other file that holds it must agree
    (a differing axis varies per entity, so it belongs under ``artifacts:``).
    """
    rows, seen = [], {}
    if not shared:
        return rows
    for h5_path in paths:
        rel = h5_path.relative_to(root).as_posix()
        with h5py.File(h5_path, "r") as f:
            for ax in shared:
                p = ax.dataset.lstrip("/")
                if p not in f or not isinstance(f[p], h5py.Dataset):
                    continue
                ds = f[p]
                if ax.type in seen:
                    ref_file, ref = seen[ax.type]
                    equal_nan = bool(np.issubdtype(ref.dtype, np.floating))
                    if ds.shape != ref.shape or not np.array_equal(ds[()], ref, equal_nan=equal_nan):
                        raise ValueError(f"shared axis {ax.type!r} ({ax.dataset}) differs between "
                                         f"{ref_file} and {rel}; a shared axis must be identical "
                                         f"in every file. If it varies per entity, list it under "
                                         f"'artifacts:'.")
                    continue
                seen[ax.type] = (rel, ds[()])
                fsize, fmtime = _file_fingerprint(h5_path)
                rows.append(_artifact_row(None, ax.type, rel, ax.dataset, None, fsize, fmtime,
                                          ds.shape, str(ds.dtype), labels=_attrs(ds, label_of="")))
    missing = [ax for ax in shared if ax.type not in seen]
    if missing:
        raise KeyError(f"shared axis {missing[0].type!r}: dataset {missing[0].dataset!r} not "
                       f"found in any of the {len(paths)} files under {root}")
    return rows


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="tilewright manifest",
        description="Validate a dataset YAML and generate its Parquet manifests.")
    parser.add_argument("yaml_path", help="the dataset YAML")
    parser.add_argument("-o", "--output-dir", help="where to write the manifests "
                        "(default: <root>/manifests/<KEY>/ next to the YAML)")
    parser.add_argument("--append", action="store_true",
                        help="keep existing manifests and add only new entities")
    parser.add_argument("--check", action="store_true",
                        help="validate the contract and stop; writes nothing")
    args = parser.parse_args(argv)

    try:
        if args.check:
            cfg, raw, warnings = read_yaml(args.yaml_path)
            for w in warnings:
                print(f"  note: {w}")
            key = cfg.catalog_key
            print(f"contract OK: key={key} source={cfg.source.tag} identity={cfg.source.identity} "
                  f"artifacts={len(cfg.artifacts)} shared={len(cfg.shared)}"
                  + ("" if raw.get("key") else f"  (key will be written by 'tilewright manifest')"))
            return 0
        generate_manifests(args.yaml_path, args.output_dir, append=args.append)
        return 0
    except ContractError as e:
        print(str(e), file=sys.stderr)
        return 1
    except (FileNotFoundError, KeyError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
