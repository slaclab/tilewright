# Relations

A dataset rarely stands alone. A simulation run is drawn from a prior, the prior was built
from earlier models, and the next models are trained on the run. A reduced measurement
comes from a raw one. None of that is visible in a catalog that lists datasets side by
side, so a dataset can say what it is related to, and the statement is registered with it.

## What a relation is

A relation is one link from the dataset to something else:

```yaml
{predicate: prov:wasDerivedFrom, object: "ni:///sha-256;hjwcCSZq...", properties: {role: prior}}
```

- `predicate` says how they relate. It is a prefixed name from a shared vocabulary
  ([PROV-O](https://www.w3.org/TR/prov-o/) `prov:wasDerivedFrom`, `prov:wasGeneratedBy`,
  `prov:used`; [Dublin Core](https://www.dublincore.org/specifications/dublin-core/dcmi-terms/)
  `dcterms:isPartOf`), or a full IRI.
- `object` names the other thing, as an IRI: a commit URL, a DOI, another dataset's
  identifier, or a name made from the thing's content (below).
- `properties` qualify the link and are kept as written.

The prefixes live in the [vocabulary](vocabulary.md), under `prefixes`, not in each
dataset. Like the facets they are soft: a prefix that is not listed registers as written
and warns.

## Written where the data are made

The code that makes a file knows what went into it; a person writing a YAML a week later
does not. So relations are read from the files. The producer writes them as a JSON list in
an attribute at the root of each file, and the YAML names the attribute:

```yaml
relations:
  from_attr: relations
```

`tilewright manifest` reads the attribute from every file and merges what it finds, one
link per predicate and object. Files of one dataset need not agree: a run whose files were
made by three commits carries three `prov:wasGeneratedBy` links. When two files give the
same link different properties, a flag that is true anywhere is true and any other
disagreement keeps the first value. The attribute is not also read as a parameter of the
file, so it does not enter an entity's identity.

For files that carry none, or to add a link the producer could not know, write them in the
YAML:

```yaml
relations:
  declared:
    - {predicate: dcterms:isPartOf, object: "https://doi.org/10.1234/collection"}
```

Both can be given; the declared ones are merged in after the files'.

## Naming an input by its content

A producer cannot cite the catalog identifier of an input that is not registered yet, and
two producers should not have to agree on names. An object can instead be the input's
content: `ni:///sha-256;<base64url digest>`
([RFC 6920](https://www.rfc-editor.org/rfc/rfc6920)), the hash of the file that was read.
Two datasets that name the same hash are linked without either knowing the other, and
nothing has to be typed.

## Where they end up

`tilewright register` stamps the merged list on the dataset container as `relations`, and
the prefixes it uses as `relation_prefixes`, so a reader expands a predicate to its IRI
with the dataset's own metadata. `--update` refreshes both from a rebuilt manifest.

```python
ds = c["RESTRICTED_PRIOR_V2"]
[r["object"] for r in ds.metadata["relations"] if r["predicate"] == "prov:wasDerivedFrom"]
```

Relations describe the dataset, not its entities: an entity's file is in its locators.
