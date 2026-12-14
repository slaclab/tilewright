# The data model

A registered dataset has three levels of nested Tiled containers:

<figure class="tw-diagram">
--8<-- "diagrams/hierarchy.svg"
<figcaption>Three levels. Facets on the dataset, physics parameters on the entity, arrays on the artifact, and a shared axis stored once beside the entities.</figcaption>
</figure>

Datasets hold entities; entities hold artifacts. Every parameter on an entity is queryable
metadata, served by SQL, so searches stay fast as a dataset grows.

## The entity is the middle level

An entity is one simulation run, one sample, or one measurement: the parameters you search
on, plus one or more arrays. Two things look like they could do that job instead:

- **A file.** In one dataset a file is a run; in the next, a file holds ten thousand runs.
  See [sources](sources.md).
- **An array.** An entity often has several. A spectrum and a magnetization curve share one
  set of parameters, and you want them back together.

With the entity in the middle, the file layout can change without changing what a query
returns.

The shape follows [ArrayLake](https://docs.earthmover.io/concepts/data-model)'s
Organization → Repo → Group → Array, except ArrayLake's groups are mostly storage
namespaces, whereas here the middle level holds the science.

## Parameters are a free-form dict

Each entity's parameters are stored as a free-form metadata dict, not typed database
columns. Typed columns would perform about as well; the problem is that every dataset
shares one table. Two producers with unrelated physics:

| Producer | Its parameters |
|---|---|
| a spin-wave code | `Ja_meV`, `spin_s`, `g_factor` |
| an atomic-multiplet code | `Udd`, `Delta`, `crystal_10Dq` |

They overlap in nothing. A typed table would have to hold every column any producer ever
needed, each dataset filling in a few and leaving the rest null, and a new producer would
mean a schema migration before its data could be registered at all. Across the fifteen
real datasets on one test server there were 141 distinct parameter names and zero shared
across producers. A free-form dict holds `{Ja_meV, spin_s}` beside
`{Udd, Delta, crystal_10Dq}` with no shared schema and no nulls.

What you give up: nothing checks that two datasets using `sigma` mean the same quantity,
or stops a third from calling it `sig`. The [soft vocabulary](vocabulary.md) covers only
the few facets used for cross-dataset discovery, such as `material` and `method`, not the
physics parameters.

## Dataset metadata is the human record

The dataset container carries the facets (`method`, `material`, `producer`, ...), a
`contact`, and a `description`. The description is the abstract a person reads to decide
whether to open the dataset, and the thing full-text search finds when nobody knows the
key names. Repeating a defining number in it is fine; the rule is that every number in
the prose also exists as a key, and the key is authoritative. Anything a reader should
know before trusting the data (a masked region, a trust ceiling) belongs there too, as
prose plus the keys the author names.

## An entity is a slice

A `batch` dataset keeps ten thousand entities in one HDF5 file, arranged like a table
whose rows are arrays:

```
spectra: shape (10000, 151, 40)
         ─────  ───────────────
         rows   each row is a 151x40 image
```

Slicing on axis 0 is the HDF5 equivalent of a `WHERE` clause, and the catalog takes that
literally. Registration never copies a batch array apart. Each entity's artifact is a
pointer naming the file, the dataset inside it, and one row; a reader asks for
`client[DATASET][ENTITY][ARTIFACT][0:5]`, gets a `(5, 40)` array, and sees no sign it
came from row 42 of a file holding 9,999 others. So a batch dataset costs about what its
manifest costs: ten thousand entities register over HTTP, the catalog database lands
around 5 MB, and the gigabytes of arrays are never read. The same property lets a server
that cannot see your files be handed pointers to them anyway.

Tiled's stock HDF5 adapter would defeat this: it materializes the whole
`(10000, 151, 40)` dataset through dask before applying the user's slice. So arrays are
registered against `LazyHDF5ArrayAdapter` (`src/tilewright/adapter.py`), which hands
h5py the row and the user's slice as one index, `h5py.Dataset[base_index, *user_slice]`,
so HDF5 reads only the chunks that slice touches. Indexing the row first and slicing it
in memory would read the whole row. `tilewright.client.load` reads the same way. Cheap slicing is not an optimization bolted on afterwards; it is what makes the
entity level possible for batch data. A server has to be told about the adapter
([How to host a server](../host-a-server.md)).

## An entity is a slice, or a file

The slice is the right entity when a query selects rows: a sweep of ten thousand runs,
each asked for by its parameters. It is the wrong one for a prior-sampled training set.
The MAIQMag challenge set is 183 batch files of 50,000 simulations each, 9.1 million rows
in 870 GB of gzip-compressed HDF5. Nobody asks the catalog for the row whose `J1A` is
0.02: the rows are draws from a prior, the parameters are the training targets, and the
loader reads each file front to back in slabs aligned to its HDF5 chunks. A row per entity
would mean 9 million containers and 46 million array nodes, about two and a half days of
registration at the 40 entities per second measured on the shared server
([tilewright#63](https://github.com/slaclab/tilewright/issues/63)), and a catalog that
answers a question nobody asks. A read of one row through the server would decompress every
chunk it touches, and each chunk spans 1,563 rows.

So a `batch` source can say `entity: file`. Each file is then one entity: its parameters
are the file's own (0-dim datasets, or attributes), its artifacts are the full stacked
arrays, and its metadata carries `rows`, the length of the leading axis. The per-row
parameters are not expanded. `row_params` says where they are, and the dataset's field
dictionary (below) lists each one's HDF5 path and dtype. A loader asks the catalog for the
files, their row counts and the fields, then reads the arrays itself, through the server a
slab at a time or straight from the files. The entity is still the unit a query selects,
by `source_run` or any other per-file parameter; the row is the unit the loader selects.

What is given up: no row is a catalog node, so the catalog's own search stops at the file.
The rows stay findable another way. When the YAML declares `row_params`, `tilewright
manifest` writes the dataset's **rows table**, one Parquet row per row of every file (the
file entity's `uid`, the `file`, the `row` index, then each row parameter), and `register`
attaches it to the dataset as the table `rows`. Nine million rows are one columnar file
instead of nine million containers: a query over it by parameter, status or seed answers
with the files and row indices to read, without opening an array. The producer writes
nothing extra; the table is derived from what `row_params` already names, so it cannot
disagree with the field dictionary.

## The field dictionary

A consumer of a dataset, a loader or an agent, needs to know what is in it before opening a
file: which parameters an entity carries, which arrays, at what shape and dtype, and for
file entities which per-row parameters sit inside. Each of those is the same for every
entity, so it is recorded once. `tilewright manifest` builds a dictionary with one entry per
parameter, row parameter, artifact and shared axis, and `register` stamps it on the dataset
container as `fields` ([the Parquet manifest](../reference/manifest.md#the-field-dictionary)).
It describes the dataset's shape, not its meaning: units, descriptions and axes are a later
addition, and attribute labels stay on the entities for now.

## Two ways in

Serving slices over HTTP is enough for interactive work, not for a training loop pulling
thousands of arrays where the per-request hop dominates. So the catalog records enough
for both: every entity carries locator metadata naming its file, dataset, and row, and
anyone on the same filesystem reads with h5py at full speed. Neither path needs the other;
both come out of the same registration, and an uploaded dataset has only the first.
Both are shown in [How to read a registered catalog](../using-the-catalog.md).

## Readable keys

No level of `client[DATASET][ENTITY][ARTIFACT]` uses an opaque UUID. A key like
`EDRIXS_636ce3e41ea05` can be pasted into a message and still resolve tomorrow, because
each level derives from something the producer declared: the dataset key from the
label, the entity key from its identity, the artifact key from its `type`
([identity and keys](identity.md)).

## What TileWright does

Tiled stores the containers, answers the metadata queries, and slices the arrays.
TileWright decides what shape to register, and writes it the same way every time:
`register.py` builds each entity's metadata from all the manifest's columns, so no
parameter name appears anywhere in its code. That is what makes it dataset-agnostic.

See also [the Parquet manifest](../reference/manifest.md), where those columns come from,
and [sources](sources.md) for where the entity boundary falls in each kind of data.
