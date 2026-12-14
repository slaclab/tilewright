# How to read a registered catalog

Someone has registered a dataset and given you the server's `<URL>` and an `<API_KEY>`.
Getting it to that point is [How to publish a dataset](ONBOARDING.md).

There are two ways to get at an array, and the catalog records enough for both:

| | How | Use when |
|---|---|---|
| [**Through the server**](#read-an-array) | Arrays over HTTP through the Tiled client | Anywhere the server is reachable, and you want a slice rather than the whole file |
| [**Straight from the files**](#read-the-files-directly) | Ask the catalog where the bytes live, then open the HDF5 with h5py | You are on the same filesystem as the data and want bulk reads at full speed |

Start with the server: it needs only the Tiled client (`pip install 'tiled[client]'`),
imports none of this package, and works the same either way a dataset was registered.

## Connect and list

```python
from tiled.client import from_uri
from tiled.queries import Key

c = from_uri("<URL>", api_key="<API_KEY>")

list(c)                                   # dataset keys: ['BROAD_SIGMA', 'LCLS_RIXS_STATIC', ...]
ds = c["BROAD_SIGMA"]                     # a dataset container
dict(ds.metadata)                         # facets: method, material, contact, description, ...
len(list(ds))                             # entity count (+ one child per shared axis)
```

Count the keys rather than calling `len(ds)`: right after a container is iterated or its
keys listed, `len()` can return a cached lower bound for a moment (101 for a dataset of
1,862 entities, on Tiled 0.2.18).

Dataset containers sit at the root and everything else is beneath one, so always index
the dataset first. Datasets are searchable by their facets too:
`c.search(Key("material") == "NiPS3")`.

## Shared axes

Arrays identical for every entity (an energy grid, a field axis) sit beside the entities
as array children of the dataset, keyed by their `type` and listed in its metadata as
`shared_dataset_<type>`. Iterating children is not iterating entities, so separate them:

```python
shared = {k.removeprefix("shared_dataset_") for k in ds.metadata if k.startswith("shared_dataset_")}
eloss = ds["eloss"][:]                    # (151,), one read, not one per entity
entities = [k for k in ds if k not in shared]
```

## Search

Search on any parameter the entities carry, and chain as many as you like:

```python
hits = ds.search(Key("sigma") >= 0.04).search(Key("sigma") <= 0.05)
hits = hits.search(Key("gamma") == 0.1)
len(hits)

ent = hits.values().first()
dict(ent.metadata)                        # physics parameters, plus locators
list(ent)                                 # artifact keys under this entity
```

> Only `Key` comparisons (`==`, `>=`, `<=`, ...) are SQL-served. **Never use `Regex`**: it
> is not SQL-backed and silently degrades to filtering every entity client-side.

Nested parameters, the ones a dataset declared with
[`params.groups`](reference/dataset-yaml.md#params), are queried with a dotted key:

```python
hot = ds.search(Key("instrument.Ei") > 50)
nips3 = ds.search(Key("sample.chemical_formula") == "NiPS3")
```

Each entity also carries `path_<type>`, `dataset_<type>`, and (batch only)
`index_<type>`: which file and row it came from. So provenance is searchable
(`Key("path_rixs_spectrum") == "sim_00042.h5"`), and it is what
[reading the files directly](#read-the-files-directly) uses.

## Read an array

Slice an artifact and only those bytes cross the wire:

```python
arr = ent["rixs_spectrum"]
arr.shape                                 # (151, 40)
arr[0:5, :]                               # numpy array
```

The server does the slice, so five rows of a ten-thousand-entity batch file reads five
rows ([sliced reads](explanation/data-model.md#an-entity-is-a-slice)).

Whole entity in one round trip:

```python
import io
buf = io.BytesIO()
ent.export(buf, format="application/x-hdf5")
open("entity.h5", "wb").write(buf.getvalue())
```

## Explore in a notebook

`examples/notebook.py` is a marimo notebook that walks a dataset from its container down
to a plotted array, both read paths side by side. It needs only the server URL, a key,
and a dataset key:

```bash
export TILEWRIGHT_DEMO_DATASET=<KEY>       # and TILED_URL / TILED_API_KEY
uv run --with marimo --with matplotlib marimo run examples/notebook.py    # read it
uv run --with marimo --with matplotlib marimo edit examples/notebook.py   # change it
```

Over SSH, add `--headless` and forward the port it prints.

---

## Read the files directly

HTTP is enough for interactive work, not for a training loop pulling thousands of arrays
where the per-request hop dominates. If you are already on the filesystem that holds the
data, the locator metadata tells you where the bytes are, and `tilewright.client` reads
them:

```python
from tilewright.client import locate, load

locate(ent)          # {'rixs_spectrum': {'file': 'batch_0/sim.h5', 'dataset': '/spectra', 'index': 42}}
load(ent, "rixs_spectrum", base_dir="/mnt/shared/rixs/data/my_dataset")   # the (151, 40) array
```

`base_dir` is the dataset's `directory` as *you* see it; ask whoever onboarded it. The
row index is applied before any slice you pass, which is the one detail that is easy to
get wrong when writing this by hand.

`tilewright.client` imports [`hdf5plugin`](https://pypi.org/project/hdf5plugin/), so
arrays compressed with the filters it ships (LZ4, Bitshuffle, Blosc, Zstd, ...) read like
gzip ones. If you open the files with h5py yourself, `import hdf5plugin` first.

For query-then-bulk-load:

```python
from tilewright.client import query_catalog, load_artifacts

manifest = query_catalog(hits, artifact_type="rixs_spectrum")   # DataFrame: params + locators
arrays = load_artifacts(manifest, artifact_type="rixs_spectrum", base_dir="/mnt/.../my_dataset")
X = np.stack(arrays)
Theta = manifest[["sigma", "gamma"]].to_numpy()
```

None of this works for a dataset registered with `--upload`: the server holds the bytes
and there is no external file to open. Read through the server instead; same array.

## Stream file entities

A dataset registered with `entity: file` has one entity per batch file, each holding `rows`
samples, and its `fields` say what every file contains
([why](explanation/data-model.md#an-entity-is-a-slice-or-a-file)). A loader that reads
files front to back needs nothing else from the catalog:

```python
ds = c["MAIQMAG_CHALLENGE_YBBI2IO4"]
ds.metadata["rows"]                       # samples over all files
fields = ds.metadata["fields"]
fields["cef"]                             # {'role': 'artifact', 'dataset': '/cef', 'shape': [264, 101], 'dtype': 'float32'}
theta = [k for k, f in fields.items() if f["role"] == "row_parameter"]   # the per-row parameters

from tilewright.client import locate
files = [(locate(ent)["cef"]["file"], ent.metadata["rows"])
         for ent in ds.search(Key("source_run") == "ybbio_broad_v2").values()]
```

`shape` is one row's; the artifact under the entity has the leading axis back
(`ent["cef"].shape` is `(rows, 264, 101)`). Through the server, a slab is one read:
`ent["cef"][0:1563]`. On the filesystem, open the file the locator names and read the
same slab with h5py, together with the row parameters it belongs to:

```python
with h5py.File(os.path.join(base_dir, file), "r") as f:
    x = f[fields["cef"]["dataset"]][0:1563]
    y = np.stack([f[fields[k]["dataset"]][0:1563] for k in theta], axis=1)
```

To find rows rather than stream them, read the dataset's rows table. It is there when
`ds.metadata.get("rows_table")` is set, with one row per row of every file:

```python
rows = ds["rows"].read()                  # uid, file, row, then one column per row parameter
hit = rows[(rows["params.J1A"] > 0.5) & (rows["status.cef"] == 0)]
for file, idx in hit.groupby("file")["row"]:
    ...                                   # read those rows of that file, as above
```

`ds["rows"].read(columns=[...])` fetches only the columns a query needs. Iterating the
dataset's children visits `rows` (a table) and any shared axes (arrays) as well as the
entities; `ds.search(...)` on an entity parameter returns entities only.

Read slabs that match the file's HDF5 chunks and each compressed chunk is decompressed
once per epoch; `h5py.Dataset.chunks` says what they are.
