"""The contract surface: what validates, what does not, and how errors read.

Every rejection must name the field and say what to do; every accepted YAML must round
trip into a DatasetConfig. The concept budget at the bottom pins the contract's shape so
that growth fails a test, not a review.
"""

from pathlib import Path

import pytest
from ruamel.yaml import YAML

from tilewright.contract import (
    SOURCE_TAGS, TOP_LEVEL_KEYS, ContractError, DatasetConfig, Identity, load_dataset,
    slugify_key, source_fingerprint,
)
from tilewright.vocabulary import FACETS, check, load_vocabulary, resolve_aliases

META = {"method": ["RIXS"], "data_type": "simulation", "material": "NiPS3"}
EXAMPLES = Path(__file__).parent.parent / "examples" / "datasets"


def files_cfg(**over):
    cfg = {"label": "Test Files", "metadata": dict(META),
           "source": {"files": {"directory": "/data/runs", "pattern": "*.h5"}},
           "artifacts": [{"type": "spectrum", "dataset": "/spectrum"}]}
    cfg.update(over)
    return cfg


def errors_of(raw):
    with pytest.raises(ContractError) as exc:
        load_dataset(raw)
    return exc.value.errors


# ---------------------------------------------------------------------------
# accepted shapes
# ---------------------------------------------------------------------------

class TestAccepted:

    def test_files_defaults(self):
        cfg, warnings = load_dataset(files_cfg())
        assert warnings == []
        assert cfg.source.tag == "files"
        assert cfg.source.body.params.group is None and cfg.source.body.params.from_ == "datasets"
        assert cfg.source.identity == Identity.params
        assert cfg.catalog_key == "TEST_FILES"

    def test_key_present_and_matching(self):
        cfg, _ = load_dataset(files_cfg(key="TEST_FILES"))
        assert cfg.key == "TEST_FILES"

    def test_params_null_forces_provenance(self):
        raw = files_cfg()
        raw["source"]["files"]["params"] = None
        cfg, _ = load_dataset(raw)
        assert cfg.source.body.params is None
        assert cfg.source.identity == Identity.provenance

    def test_identity_override(self):
        raw = files_cfg()
        raw["source"]["files"]["identity"] = "provenance"
        cfg, _ = load_dataset(raw)
        assert cfg.source.identity == Identity.provenance

    def test_params_from_attrs_and_groups(self):
        raw = files_cfg()
        raw["source"]["files"]["params"] = {"groups": {"inst": "/entry/instrument"},
                                            "from": "attrs", "recursive": True,
                                            "exclude": ["/entry/instrument/blob"]}
        cfg, _ = load_dataset(raw)
        p = cfg.source.body.params
        assert p.groups == {"inst": "/entry/instrument"} and p.from_ == "attrs" and p.recursive

    def test_batch_groups_table(self):
        batch = files_cfg(source={"batch": {"directory": "/d", "pattern": "*.h5",
                                            "params": {"group": "/params"}}})
        groups = files_cfg(source={"groups": {"directory": "/d", "entity_group": "/samples",
                                              "params": {"group": "params"}}})
        table = files_cfg(source={"table": {"directory": "/d", "path": "runs.parquet",
                                            "id": "run"}}, artifacts=[])
        assert load_dataset(batch)[0].source.tag == "batch"
        assert load_dataset(groups)[0].source.tag == "groups"
        t = load_dataset(table)[0]
        assert t.source.tag == "table" and t.source.identity == Identity.provenance

    def test_batch_entity_file(self):
        raw = files_cfg(source={"batch": {"directory": "/d", "pattern": "*.h5", "entity": "file",
                                          "params": {"from": "attrs"},
                                          "row_params": {"group": "/params"}}})
        cfg, _ = load_dataset(raw)
        assert cfg.source.body.entity == "file" and cfg.source.body.row_params.group == "/params"
        default, _ = load_dataset(files_cfg(source={"batch": {"directory": "/d"}}))
        assert default.source.body.entity == "row" and default.source.body.row_params is None

    def test_batch_params_null_forces_provenance(self):
        raw = files_cfg(source={"batch": {"directory": "/d", "params": None}})
        cfg, warnings = load_dataset(raw)
        assert warnings == [] and cfg.source.body.params is None
        assert cfg.source.identity == Identity.provenance

    def test_metadata_extras_kept(self):
        raw = files_cfg()
        raw["metadata"]["prior_distribution"] = "uniform"
        raw["metadata"]["trusted_q_max"] = 2.85
        cfg, _ = load_dataset(raw)
        md = cfg.metadata.model_dump()
        assert md["prior_distribution"] == "uniform" and md["trusted_q_max"] == 2.85

    def test_optional_artifact_and_shared(self):
        raw = files_cfg(artifacts=[{"type": "a", "dataset": "/a"},
                                   {"type": "b", "dataset": "/b", "optional": True}],
                        shared=[{"type": "energy", "dataset": "/energy"}])
        cfg, _ = load_dataset(raw)
        assert [a.optional for a in cfg.artifacts] == [False, True]
        assert cfg.shared[0].type == "energy"


# ---------------------------------------------------------------------------
# rejected shapes: one sentence per problem, all problems at once
# ---------------------------------------------------------------------------

class TestRejected:

    def test_all_errors_reported_together(self):
        raw = files_cfg()
        del raw["source"]["files"]["directory"]
        raw["source"]["files"]["directoy"] = "/d"
        raw["metadata"].pop("material")
        errs = errors_of(raw)
        assert "source.files.directory is required" in errs
        assert "source.files.directoy is not a contract key" in errs
        assert "metadata.material is required" in errs

    def test_two_tags(self):
        raw = files_cfg()
        raw["source"]["batch"] = {"directory": "/d"}
        assert any("exactly one of files | batch | groups | table" in e for e in errors_of(raw))

    def test_no_tag(self):
        assert any("exactly one of" in e for e in errors_of(files_cfg(source={})))

    def test_relative_directory(self):
        raw = files_cfg()
        raw["source"]["files"]["directory"] = "data/runs"
        assert any("directory must be an absolute path" in e for e in errors_of(raw))

    def test_group_and_groups_exclusive(self):
        raw = files_cfg()
        raw["source"]["files"]["params"] = {"group": "/p", "groups": {"a": "/a"}}
        assert any("mutually exclusive" in e for e in errors_of(raw))

    def test_table_has_no_identity(self):
        raw = files_cfg(source={"table": {"directory": "/d", "path": "t.csv", "id": "run",
                                          "identity": "provenance"}}, artifacts=[])
        assert errors_of(raw) == ["source.table.identity is not a contract key"]

    def test_row_params_need_file_entities(self):
        raw = files_cfg(source={"batch": {"directory": "/d", "row_params": {"group": "/p"}}})
        assert any("'row_params' applies only with 'entity: file'" in e for e in errors_of(raw))
        raw = files_cfg(source={"batch": {"directory": "/d", "entity": "file",
                                          "row_params": {"group": "/", "from": "attrs"}}})
        assert any("'row_params' reads 1-D datasets" in e for e in errors_of(raw))
        raw = files_cfg(source={"batch": {"directory": "/d", "entity": "sample"}})
        assert any(e.startswith("source.batch.entity must be one of") for e in errors_of(raw))

    def test_drifted_key(self):
        errs = errors_of(files_cfg(key="OLD_NAME"))
        assert any("does not match slug(label) 'TEST_FILES'" in e for e in errs)

    def test_table_forbids_artifacts(self):
        raw = files_cfg(source={"table": {"directory": "/d", "path": "t.csv", "id": "run"}})
        assert any("'table' source has no readable arrays" in e for e in errors_of(raw))

    def test_duplicate_types_across_artifacts_and_shared(self):
        raw = files_cfg(shared=[{"type": "spectrum", "dataset": "/s"}])
        assert any("artifact types must be unique" in e for e in errors_of(raw))

    def test_required_metadata(self):
        raw = files_cfg(metadata={"method": []})
        errs = errors_of(raw)
        assert "metadata.method needs at least one entry" in errs
        assert "metadata.data_type is required" in errs
        assert "metadata.material is required" in errs

    def test_unknown_identity(self):
        raw = files_cfg()
        raw["source"]["files"]["identity"] = "content"
        assert any(e.startswith("source.files.identity must be one of") for e in errors_of(raw))

    @pytest.mark.parametrize("old", ["data", "parameters", "provenance", "extra_metadata"])
    def test_old_shape_gets_a_migration_hint(self, old):
        raw = files_cfg()
        raw[old] = {}
        errs = errors_of(raw)
        assert len(errs) == 1 and old in errs[0] or "contract changed" in errs[0]

    def test_not_a_mapping(self):
        assert errors_of(["x"]) == ["the YAML must be a mapping at the top level"]


# ---------------------------------------------------------------------------
# key and fingerprint
# ---------------------------------------------------------------------------

class TestKeyAndFingerprint:

    def test_slug(self):
        assert slugify_key("Broad Sigma") == "BROAD_SIGMA"
        assert slugify_key("SUNNY NiPS3 10K") == "SUNNY_NIPS3_10K"
        assert slugify_key("  Okafor: NiPS3 powder! ") == "OKAFOR_NIPS3_POWDER"
        with pytest.raises(ValueError):
            slugify_key("---")

    def test_fingerprint_ignores_label_and_metadata(self):
        a, _ = load_dataset(files_cfg())
        b, _ = load_dataset(files_cfg(label="Another Name", metadata={**META, "description": "x"}))
        assert source_fingerprint(a) == source_fingerprint(b)

    def test_fingerprint_follows_the_data(self):
        a, _ = load_dataset(files_cfg())
        raw = files_cfg()
        raw["source"]["files"]["directory"] = "/data/other"
        b, _ = load_dataset(raw)
        assert source_fingerprint(a) != source_fingerprint(b)

    def test_fingerprint_sees_file_entities_but_not_the_default(self):
        base = {"directory": "/d", "pattern": "*.h5"}
        row, _ = load_dataset(files_cfg(source={"batch": base}))
        explicit, _ = load_dataset(files_cfg(source={"batch": {**base, "entity": "row"}}))
        per_file, _ = load_dataset(files_cfg(source={"batch": {**base, "entity": "file"}}))
        assert source_fingerprint(row) == source_fingerprint(explicit)  # existing batches keep theirs
        assert source_fingerprint(row) != source_fingerprint(per_file)

    # Computed on b268731. A contract change must not re-fingerprint an existing YAML: a
    # changed value here means registered datasets would be refused.
    GOLDEN = {"batch": "2577590f34841be2", "batch_file_entities": "d4d2bb72d87895dc",
              "files": "5dd61ef0e916076d", "files_nexus": "05ba87a48b5c5ce7",
              "groups": "983ce13fccafbc8e", "table": "fb36ed8c86a417f5"}

    def test_fingerprint_of_every_example_is_pinned(self):
        found = {}
        for path in sorted(EXAMPLES.glob("*.yml")):
            cfg, _ = load_dataset(YAML().load(path.read_text()))
            found[path.stem] = source_fingerprint(cfg)
        assert found == self.GOLDEN

    def test_fingerprint_uses_the_server_view(self):
        raw = files_cfg()
        raw["source"]["files"]["server_base_dir"] = "/mnt/runs"
        a, _ = load_dataset(raw)
        raw["source"]["files"]["directory"] = "/elsewhere/runs"
        b, _ = load_dataset(raw)
        assert source_fingerprint(a) == source_fingerprint(b)


# ---------------------------------------------------------------------------
# vocabulary: aliases rewrite, unknown values warn
# ---------------------------------------------------------------------------

class TestVocabulary:

    def test_every_facet_list_exists(self):
        vocab = load_vocabulary()
        for facet in FACETS.values():
            assert facet in vocab, facet

    def test_alias_rewrites_spelling_only(self):
        raw = files_cfg(metadata={"method": ["EDRIXS"], "material": "NIPS", "data_type": "simulation"})
        cfg, notes = load_dataset(raw)
        assert cfg.metadata.method == ["RIXS"]
        assert cfg.metadata.material == "NiPS3"
        assert [n for n in notes if "alias" in n] == [
            "metadata.method: alias 'EDRIXS' -> 'RIXS'", "metadata.material: alias 'NIPS' -> 'NiPS3'"]
        raw["metadata"].pop("data_type")
        assert "metadata.data_type is required" in errors_of(raw)

    def test_unknown_value_warns_not_errors(self):
        raw = files_cfg(metadata={**META, "material": "Unobtainium", "method": ["HRSTEM"]})
        cfg, warnings = load_dataset(raw)
        assert cfg.metadata.material == "Unobtainium"
        assert cfg.metadata.method == ["STEM"]  # alias resolved
        offlist = [w for w in warnings if "not in the vocabulary" in w]
        assert len(offlist) == 1 and "Unobtainium" in offlist[0]

    def test_check_on_plain_dict(self):
        vocab = load_vocabulary()
        assert check({"proposal": "IPTS-99999"}, vocab)
        assert check({"proposal": "IPTS-37598"}, vocab) == []
        md = {"producer": "Mantid"}
        resolve_aliases(md, vocab)
        assert md["producer"] == "mantid"

    def test_aliases_are_resolved_in_place_so_a_flow_list_keeps_its_style(self):
        """A list facet is the same list afterwards, changed only where an alias was
        (#14): a YAML flow list written back stays a flow list."""
        import io

        from ruamel.yaml import YAML

        yaml = YAML()
        raw = yaml.load("metadata:\n  method: [RIXS, EDRIXS]\n  material: NiPS3\n"
                        "  producer: [Mantid]\n")
        md = raw["metadata"]
        method, producer = md["method"], md["producer"]
        notes = resolve_aliases(md, load_vocabulary())
        assert notes == ["metadata.method: alias 'EDRIXS' -> 'RIXS'",
                         "metadata.producer: alias 'Mantid' -> 'mantid'"]
        assert md["method"] is method and md["producer"] is producer
        out = io.StringIO()
        yaml.dump(raw, out)
        assert out.getvalue() == ("metadata:\n  method: [RIXS, RIXS]\n  material: NiPS3\n"
                                  "  producer: [mantid]\n")

    def test_a_list_without_aliases_is_left_alone(self):
        from ruamel.yaml import YAML

        raw = YAML().load("metadata:\n  method: [RIXS]\n  data_type: simulation\n"
                          "  material: NiPS3\n")
        method = raw["metadata"]["method"]
        load_dataset({**files_cfg(), "metadata": raw["metadata"]})
        assert raw["metadata"]["method"] is method and method.fa.flow_style()


def test_rows_is_not_a_shared_axis_name_beside_a_rows_table():
    cfg = files_cfg()
    cfg["source"] = {"batch": {"directory": "/data", "entity": "file",
                               "row_params": {"group": "/params"}}}
    cfg["shared"] = [{"type": "rows", "dataset": "/rows"}]
    with pytest.raises(ContractError, match="a shared axis cannot be named 'rows'"):
        load_dataset(cfg)
    del cfg["source"]["batch"]["row_params"]
    load_dataset(cfg)


# ---------------------------------------------------------------------------
# relations
# ---------------------------------------------------------------------------

class TestRelations:
    NI = "ni:///sha-256;hjwcCSZqU_SQSitsG56tXHwhPn62Kz9BfPdn_WLj-eY"

    def test_declared_and_from_attr_are_accepted(self):
        cfg, warnings = load_dataset(files_cfg(relations={
            "from_attr": "relations",
            "declared": [{"predicate": "prov:wasDerivedFrom", "object": self.NI,
                          "properties": {"role": "prior"}},
                         {"predicate": "http://purl.org/dc/terms/isPartOf",
                          "object": "https://doi.org/10.1234/abc"}]}))
        assert warnings == []
        assert cfg.relations.from_attr == "relations"
        assert cfg.relations.declared[0].properties == {"role": "prior"}

    def test_an_unknown_prefix_warns_and_registers(self):
        _, warnings = load_dataset(files_cfg(relations={"declared": [
            {"predicate": "foaf:maker", "object": "https://orcid.org/0000-0002-1825-0097"}]}))
        assert warnings == ["relations: prefix 'foaf:' is not in the vocabulary; predicates "
                            "using it are registered as written (known: dcterms, prov)"]

    @pytest.mark.parametrize("relations, message", [
        ({}, "relations: needs 'from_attr', 'declared' or both"),
        ({"declared": [{"predicate": "derived from", "object": NI}]},
         "must be a prefixed name ('prov:used') or an IRI, with no spaces"),
        ({"declared": [{"predicate": "prov:used", "object": "the prior"}]},
         "object 'the prior' must be a prefixed name"),
        ({"declared": [{"predicate": "prov:used"}]}, "relations.declared[0].object is required"),
        ({"declared": [{"predicate": "prov:used", "object": NI, "note": "x"}]},
         "relations.declared[0].note is not a contract key"),
    ])
    def test_malformed_relations_are_contract_errors(self, relations, message):
        assert any(message in e for e in errors_of(files_cfg(relations=relations)))

    def test_from_attr_needs_hdf5_files(self):
        raw = {"label": "T", "metadata": dict(META),
               "source": {"table": {"directory": "/d", "path": "t.csv", "id": "i"}},
               "relations": {"from_attr": "relations"}}
        assert any("a 'table' source has none" in e for e in errors_of(raw))
        raw["relations"] = {"declared": [{"predicate": "prov:used", "object": self.NI}]}
        load_dataset(raw)

    def test_one_home_for_relations(self):
        raw = files_cfg(relations={"from_attr": "relations"})
        raw["metadata"]["relations"] = []
        assert any("keep the top-level block" in e for e in errors_of(raw))

    def test_merge_is_one_link_per_predicate_and_object(self):
        from tilewright.contract import merge_relations
        a = {"predicate": "prov:wasGeneratedBy", "object": "https://x/commit/1"}
        merged = merge_relations([
            {**a, "properties": {"dirty": False, "by": "first"}},
            {"predicate": "prov:used", "object": self.NI},
            {**a, "properties": {"dirty": True, "by": "second", "n": 2}}])
        assert merged == [{**a, "properties": {"dirty": True, "by": "first", "n": 2}},
                          {"predicate": "prov:used", "object": self.NI}]


# ---------------------------------------------------------------------------
# concept budget: growing the contract is a deliberate act
# ---------------------------------------------------------------------------

def test_concept_budget():
    assert set(DatasetConfig.model_fields) == TOP_LEVEL_KEYS == {
        "label", "key", "metadata", "source", "artifacts", "shared", "relations"}
    assert SOURCE_TAGS == ("files", "batch", "groups", "table")
