# The Parquet manifest

`tilewright manifest` writes two Parquet files per dataset, and a third for file entities
with row parameters; `tilewright register` reads them and nothing else. They are the
contract between the two halves of the pipeline.

```
<data root>/.tilewright/manifests/<KEY>/
├── entities.parquet
├── artifacts.parquet
└── rows.parquet          # only with entity: file and row_params
```

## `entities.parquet`

One row per entity.

| Column | Required | Description |
|---|---|---|
| `uid` | **yes** | Entity identity: 16 hex characters, a hash of the parameter values or of the provenance ([identity and keys](../explanation/identity.md)). The Tiled key is `{DATASET_KEY}_{uid[:13]}` |
| `source_group` | `groups` only | The entity's HDF5 group |
| `rows` | `batch` with `entity: file` only | Rows in the file: the length of the leading axis |
| *(any others)* | no | Become the entity container's queryable metadata. A dotted column (`instrument.Ei`) is nested on registration; a `<field>_<attr>` column is that field's attribute label |

Every extra column is carried through verbatim, which is what makes TileWright
dataset-agnostic: no parameter name is known to it.

## `artifacts.parquet`

One row per entity artifact, plus one row per shared axis.

| Column | Required | Description |
|---|---|---|
| `uid` | conditional | Parent entity id. Null for a shared axis, whose parent is the dataset container |
| `type` | **yes** | The artifact's key under the entity, e.g. `rixs_spectrum` |
| `file` | **yes** | Path to the HDF5 file, relative to the source's `directory` |
| `dataset` | **yes** | HDF5 path to the array inside that file |
| `index` | no | Row on axis 0, for `batch` sources with `entity: row`; empty under `entity: file` |
| `file_size`, `file_mtime` | no | Size and modification time of the source file when scanned |
| `shape` | **yes** | JSON-encoded shape **as registered**: for `batch` with `entity: row`, the leading axis is already dropped; under `entity: file` it is the full stacked shape |
| `dtype` | **yes** | numpy dtype string, e.g. `float32` |
| *(any others)* | no | The array's own HDF5 attributes (`units`, `long_name`, `DIMENSION_LABELS`, ...); become the artifact node's metadata. An array attribute of up to 64 values is a list, and an attribute that is a list on one artifact type is a list on every type; HDF5's and netCDF's dimension bookkeeping (`CLASS`, `NAME`, `REFERENCE_LIST`, `DIMENSION_LIST`, `_Netcdf4Coordinates`, `_Netcdf4Dimid`) is left out |

## Schema metadata

Both files carry the same keys in their Parquet schema metadata: `generated_at`,
`generator`, `generator_version`, `generator_commit`, `key`, `source`, `identity`,
`fingerprint`, `config_hash`, `entity_count`, `artifact_count`, `shared_count`, `fields`
(below) and, for `batch` with `entity: file`, `rows` (the sum of every file's leading
axis). `generator_commit` is the git commit TileWright ran from, suffixed `+dirty` when
its source had uncommitted changes, and empty for an install that is not a checkout.
`register` compares `fingerprint` with the
YAML's before it connects, so a manifest generated from a source block the YAML no longer
has is refused.

## The field dictionary

`fields` is a JSON mapping with one entry per name a consumer may ask for
([why](../explanation/data-model.md#the-field-dictionary)). `--append` keeps the entries of
the previous run.

| Entry | One per | Keys |
|---|---|---|
| `{"role": "parameter", "dtype"}` | entity-manifest column that is a parameter (`<field>_<attr>` labels, `uid`, `source_group` and `rows` excluded) | `dtype`: the numpy name for numbers (`float64`), else the Python type (`str`, `list`) |
| `{"role": "row_parameter", "dataset", "dtype"}` | 1-D dataset `row_params` finds, `entity: file` only | the HDF5 path and the numpy dtype; the name is dotted like a parameter (`params.J1A`) |
| `{"role": "artifact", "dataset", "shape", "dtype"}` | `artifacts` entry | the declared path; the shape and dtype of one entity's array (of one row's, under `entity: file`) when they are the same everywhere, else `null` |
| `{"role": "shared", "dataset", "shape", "dtype"}` | `shared` entry | as for an artifact |

## Snapshot semantics

`shape` and `dtype` are recorded at scan time, so registration never opens an HDF5 file.
The manifest is therefore a snapshot, and registration trusts it.

- A manifest that no longer matches the data is not detected at registration. The read
  adapter re-checks both against the file and raises on a mismatch, so the discrepancy
  surfaces as HTTP 500 on read rather than as silently wrong data. `tilewright manifest`
  rebuilds the snapshot; it is idempotent.
- A manifest with no `shape`/`dtype` columns is rejected at registration.

## Entity metadata written at registration

Registration stamps locator keys onto each entity's metadata, one set per artifact `type`:

| Key | Value |
|---|---|
| `path_<type>` | the manifest's `file`, relative to the source's `directory` |
| `dataset_<type>` | the manifest's `dataset` |
| `index_<type>` | the manifest's `index`; absent for non-batch sources |

## `rows.parquet`

The rows table, written for a `batch` source with `entity: file` and `row_params`: one row
per row of every file, one row group per file.

| Column | Description |
|---|---|
| `uid` | The uid of the file entity the row belongs to (the same value as in `entities.parquet`) |
| `file` | The file, relative to the source's `directory` |
| `row` | The row's index along the leading axis of the file's arrays |
| *(one per row parameter)* | The values of each 1-D dataset `row_params` finds, under the name the field dictionary gives it (`params.J1A`); strings are decoded |

`register` attaches it to the dataset as the table node `rows` and stamps
`rows_table: rows` on the dataset container. With pointer transport the Parquet file is
registered where it is, so it must sit where the server can read it: a manifest directory
under the source's `directory` is named through `server_base_dir` like the arrays.
`--upload` writes the table through the server. A rows table that changed since it was
registered (`--append`, a rebuilt manifest) replaces the node; an unchanged one is left
alone. `--append` needs the earlier `rows.parquet`; a manifest from before rows tables
existed is rebuilt without `--append`. The file's footer carries the same keys as the
other two manifests' schema metadata.

They make provenance searchable and are what `tilewright.client.locate` reads
([How to read a registered catalog](../using-the-catalog.md#read-the-files-directly)).
A YAML with `relations` adds two keys to that schema metadata: `relations`, the merged
list of `{predicate, object, properties}` read from the files and the YAML, and
`relation_prefixes`, the vocabulary prefixes those predicates use
([relations](../explanation/relations.md)). `register` stamps both on the dataset
container, and `--update` refreshes them.

The dataset container is stamped with `storage`, `fingerprint`, `registered_at`, `label`,
the manifest's `generator_version` and `generator_commit` (when it carries them),
one `shared_dataset_<type>` per shared axis, `fields`, `rows` when the manifest carries
it, and `rows_table` when a rows table is attached. `--update` refreshes `fields` and `rows` from the manifest along with the YAML's
metadata.
