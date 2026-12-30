"""Compare emitted manifests with the served schema, including missing test coverage."""

import csv
import os
import tarfile
from collections import defaultdict
from pathlib import Path

import pytest

from chaos_sdk import SUPPORTED_KINDS
from chaos_sdk.models.enums import CHAOS_KINDS


def _reject_pruned_fields(schema):
    # Kubernetes can silently drop unknown fields. Leave dynamic maps (labels, headers) open.
    if schema.get("properties"):
        schema.setdefault("additionalProperties", False)
        for child in schema["properties"].values():
            _reject_pruned_fields(child)
    if "items" in schema:
        _reject_pruned_fields(schema["items"])


@pytest.fixture(scope="module")
def chart_path():
    path = os.environ.get("CHAOS_MESH_CHART")
    if not path:
        pytest.skip("Set CHAOS_MESH_CHART to a local Chaos Mesh .tgz chart")
    return path


def _schema(chart, name):
    import yaml

    member = chart.getmember(f"chaos-mesh/crds/chaos-mesh.org_{name}.yaml")
    assert member.isfile()
    with chart.extractfile(member) as stream:
        document = yaml.load(stream, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))
    versions = document["spec"]["versions"]
    served = next(v for v in versions if v["name"] == "v1alpha1" and v["served"])
    return served["schema"]["openAPIV3Schema"]


@pytest.fixture(scope="module")
def schemas(chart_path):
    result = {}
    with tarfile.open(chart_path, "r:gz") as chart:
        for kind in SUPPORTED_KINDS:
            schema = _schema(chart, kind.lower())
            _reject_pruned_fields(schema)
            result[kind] = schema
    return result


@pytest.fixture(scope="module")
def manifests(experiment_examples):
    by_kind = defaultdict(list)
    for model in experiment_examples("test-ns"):
        by_kind[model.kind].append(model.to_crd())
    return by_kind


@pytest.mark.parametrize("kind", SUPPORTED_KINDS)
def test_chaos_mesh_crd_schema(kind, schemas, manifests):
    from jsonschema import Draft4Validator

    validator = Draft4Validator(schemas[kind])
    assert manifests[kind]
    for manifest in manifests[kind]:
        errors = list(validator.iter_errors(manifest))
        assert not errors, (manifest["metadata"]["name"], [e.message for e in errors])


def field_paths(schema, objects=None, prefix=""):
    """Walk schema keys, optionally restricting to fields actually present in the corpus.

    Enumerate typed array elements too. User-defined map keys (e.g. labels) are data.
    """
    for name, field in schema["properties"].items():
        values = None if objects is None else [item[name] for item in objects if name in item]
        if values == []:
            continue
        path = prefix + name
        if field.get("properties"):
            yield from field_paths(field, values, path + ".")
        elif field.get("items", {}).get("properties"):
            items = (
                None if values is None else [item for collection in values for item in collection]
            )
            yield from field_paths(field["items"], items, path + "[].")
        else:
            yield path


@pytest.mark.parametrize("kind", SUPPORTED_KINDS)
def test_every_spec_field_has_an_example(kind, schemas, manifests):
    schema = schemas[kind]["properties"]["spec"]
    required = set(field_paths(schema))
    covered = set(field_paths(schema, [doc["spec"] for doc in manifests[kind]]))
    assert required
    assert not required - covered, f"Untested {kind} fields: {sorted(required - covered)}"


def test_catalog_matches_upstream_experiments_and_actions(chart_path):
    import yaml
    from packaging.version import Version

    catalog = Path(__file__).resolve().parents[1] / "docs" / "faults-2.8.csv"
    with catalog.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    names = {row["kind"] for row in rows}
    assert len(names) == len(rows)
    assert {row["kind"] for row in rows if row["typed"] == "yes"} == set(SUPPORTED_KINDS)
    with tarfile.open(chart_path, "r:gz") as chart:
        with chart.extractfile("chaos-mesh/Chart.yaml") as metadata:
            version = Version(yaml.safe_load(metadata)["appVersion"])
        schedule = _schema(chart, "schedules")["properties"]["spec"]["properties"]
        kinds = {name.lower() for name in schedule if name.lower().endswith("chaos")}
        assert kinds == {name.lower() for name in names}
        for row in rows:
            kind = row["kind"]
            fields = _schema(chart, kind.lower())["properties"]["spec"]["properties"]
            members = row["members"].split()
            if version >= Version("2.8.6"):
                members.extend(row["added_2_8_6"].split())
            assert len(set(members)) == len(members)
            if row["dimension"] == "action":
                assert set(members) == set(fields["action"]["enum"]), kind
            elif row["dimension"] == "failKernRequest.failtype":
                limits = fields["failKernRequest"]["properties"]["failtype"]
                assert list(map(int, members)) == list(
                    range(limits["minimum"], limits["maximum"] + 1)
                )
            else:
                assert row["dimension"] == "fields" and "action" not in fields
                for member in members:
                    entry = {"properties": fields}
                    for key in member.split("."):
                        entry = entry["properties"][key]
    assert set(CHAOS_KINDS) == names
