# Relations are part of the contract, read from the files

**Status:** proposed, 2026-12-14.

## Decision

The dataset YAML gains one top-level key, `relations`, with two fields: `from_attr`, the
name of a root attribute of each data file holding a JSON list of
`{predicate, object, properties}`, and `declared`, the same entries written in the YAML.
`tilewright manifest` validates and merges them (one link per predicate and object) into
the manifest's schema metadata; `tilewright register` stamps them on the dataset container
as `relations`, with the prefixes they use as `relation_prefixes`.

A predicate is a prefixed name or a full IRI. The prefixes (`prov`, `dcterms`) are a
`prefixes` map in `vocabulary.yml` and are soft like the facets (ADR-0003): an unknown
prefix warns and registers as written.

## Why

A proof of concept on Perlmutter (maiq-datagen, sbi_maq, 2026-12) linked simulation runs
to the priors they were drawn from, to the commits that made them and to the models trained
on them. It carried the links as free-form `metadata.relations`, which the contract
already allows, and the same shape and the same prefix table were then written by hand in
five places: the converter, the YAML writer, the model registration, sbi_maq's provenance
module and the registration tools. Nothing validated them, and each project would have
invented its own convention.

Relations are read from the files because the producer is the one who knows them: the
converter knows which prior a run was drawn from and which commits made its rows; whoever
writes the YAML later does not. `declared` covers legacy files and links the producer
could not know.

They are a top-level key rather than a `metadata` facet because they are not a value to
search on but links to other things, with their own shape and vocabulary, and because
`from_attr` is an instruction to `manifest`, which `metadata` has no place for.

## Consequences

- The concept budget grows by one top-level key.
- `metadata.relations` beside a top-level `relations` is an error; on its own it still
  passes through as any extra metadata key does, unvalidated, so datasets registered
  before this keep working.
- Relations are per dataset. An entity's own links (its file) are its locators.
- What this does not decide: minting identifiers for datasets (#71), versions and
  revisions between them, mirroring relations into Tiled's graph, and JSON-LD or Croissant
  export (#68). Each can build on `relations` and `relation_prefixes` as stamped here.
