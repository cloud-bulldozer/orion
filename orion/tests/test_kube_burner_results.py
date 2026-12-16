"""
Unit tests for orion/kube_burner_results.py
"""

# pylint: disable = redefined-outer-name
# pylint: disable = missing-function-docstring
# pylint: disable = import-error
# pylint: disable = missing-class-docstring
# pylint: disable = protected-access

import json

import numpy as np
import pytest

from orion.kube_burner_results import KubeBurnerResults

UUID = "5f036a12-71d4-4d93-8281-b37b2167e548"
OTHER_UUID = "11111111-2222-3333-4444-555555555555"


def _write_json(path, payload):
    path.write_text(json.dumps(payload), encoding="utf-8")


@pytest.fixture
def results_dir(tmp_path):
    """Synthetic collected-metrics folder: regular + measurement metrics,
    jobSummary (older doc first), ci-index, one metric deliberately absent."""
    folder = tmp_path / f"collected-metrics-{UUID}"
    folder.mkdir()
    _write_json(folder / "nodeCPU-Masters.json", [
        {
            "uuid": UUID, "metricName": "nodeCPU-Masters", "jobName": "jobA",
            "timestamp": "2026-10-28T15:55:04Z", "value": 10,
            "labels": {"mode": "idle", "namespace": "ns-a"},
        },
        {
            "uuid": UUID, "metricName": "nodeCPU-Masters", "jobName": "jobA",
            "timestamp": "2026-10-28T15:56:04Z", "value": 30,
            "labels": {"mode": "idle", "namespace": "ns-a"},
        },
        {
            "uuid": UUID, "metricName": "nodeCPU-Masters", "jobName": "jobB",
            "timestamp": "2026-10-28T15:57:04Z", "value": 50,
            "labels": {"mode": "iowait", "namespace": "ns-b"},
        },
        {
            "uuid": OTHER_UUID, "metricName": "nodeCPU-Masters", "jobName": "jobA",
            "timestamp": "2026-10-28T15:58:04Z", "value": 999,
        },
    ])
    # Measurement metric: the file name carries the job suffix, the docs carry
    # the bare metricName prefix.
    _write_json(folder / "podLatencyQuantilesMeasurement-jobA.json", [
        {
            "uuid": UUID, "metricName": "podLatencyQuantilesMeasurement",
            "jobName": "jobA", "quantileName": "Ready", "P99": 5000, "P50": 2000,
            "timestamp": "2026-10-28T16:00:19Z",
            "metadata": {"ocpVersion": "4.19.0-ec.1"},
        },
        {
            "uuid": OTHER_UUID, "metricName": "podLatencyQuantilesMeasurement",
            "jobName": "jobA", "quantileName": "Ready", "P99": 9999,
            "timestamp": "2026-10-28T16:00:19Z",
        },
        {
            "uuid": UUID, "metricName": "podLatencyQuantilesMeasurement",
            "jobName": "jobA", "quantileName": "Scheduled", "P99": 1000,
            "timestamp": "2026-10-28T16:00:19Z",
        },
    ])
    # Ten clean values for percentile assertions.
    _write_json(folder / "cpuEtcd.json", [
        {
            "uuid": UUID, "metricName": "cpuEtcd", "jobName": "etcd",
            "timestamp": "2026-10-28T15:55:04Z", "value": value,
        }
        for value in range(1, 11)
    ])
    # jobSummary with the older doc first (loader must sort desc itself).
    _write_json(folder / "jobSummary.json", [
        {
            "uuid": UUID, "metricName": "jobSummary",
            "timestamp": "2026-10-28T15:55:04Z", "ocpVersion": "4.19.0-ec.1",
            "jobConfig": {"jobIterations": 100},
        },
        {
            "uuid": UUID, "metricName": "jobSummary",
            "timestamp": "2026-10-28T15:56:22Z", "ocpVersion": "4.19.0-ec.1",
            "jobConfig": {"jobIterations": 200},
        },
    ])
    _write_json(folder / "ci-index.json", {
        "uuid": UUID, "ocpVersion": "4.19.0-ec.1",
        "buildUrl": "https://ci.example/42", "buildTag": "job-42",
    })
    # containerCPU.json deliberately absent (missing-metric case).
    return folder


def _metric(**filters):
    """Metric config dict: reserved keys plus arbitrary filter fields."""
    metric = {"name": "m", "metric_of_interest": "value"}
    metric.update(filters)
    return metric


def _agg_metric(agg_type, **filters):
    metric = _metric(**filters)
    metric["agg"] = {"value": "value", "agg_type": agg_type}
    return metric


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

class TestLoading:

    def test_missing_dir_raises(self, tmp_path):
        with pytest.raises(NotADirectoryError):
            KubeBurnerResults(str(tmp_path / "nope"))

    def test_foreign_uuid_docs_dropped(self, results_dir):
        kb = KubeBurnerResults(str(results_dir))
        docs = kb.filtered_datapoints(
            _metric(**{"metricName.keyword": "nodeCPU-Masters"})
        )
        assert len(docs) == 3
        assert all(doc["uuid"] == UUID for doc in docs)

    def test_measurement_prefix_bucketing(self, results_dir):
        kb = KubeBurnerResults(str(results_dir))
        docs = kb.filtered_datapoints(_metric(
            **{"metricName.keyword": "podLatencyQuantilesMeasurement"}
        ))
        # 3 local docs in the file: Ready, Scheduled (+ foreign uuid dropped)
        assert len(docs) == 2
        assert {doc["quantileName"] for doc in docs} == {"Ready", "Scheduled"}

    def test_unparsable_file_skipped(self, results_dir):
        (results_dir / "garbage.json").write_text("{not json", encoding="utf-8")
        kb = KubeBurnerResults(str(results_dir))
        docs = kb.filtered_datapoints(
            _metric(**{"metricName.keyword": "nodeCPU-Masters"})
        )
        assert len(docs) == 3

    def test_non_list_file_skipped(self, results_dir):
        # ci-index.json (a dict) is already in the fixture and must not break
        # loading; assert the metric lookup still works.
        kb = KubeBurnerResults(str(results_dir))
        assert kb.filtered_datapoints(_metric(**{"metricName.keyword": "cpuEtcd"}))


# ---------------------------------------------------------------------------
# Uuid derivation (folder is the source of truth, no external uuid)
# ---------------------------------------------------------------------------

class TestUuidDerivation:

    def test_uuid_from_folder_name(self, results_dir):
        kb = KubeBurnerResults(str(results_dir))
        assert kb.uuid == UUID

    def test_uuid_from_datapoints_when_folder_renamed(self, results_dir):
        renamed = results_dir.parent / "renamed-folder"
        results_dir.rename(renamed)
        kb = KubeBurnerResults(str(renamed))
        assert kb.uuid == UUID
        # rows still resolve with the derived uuid
        row = kb.local_std_row(_metric(**{"metricName.keyword": "cpuEtcd"}), "value")
        assert row["uuid"] == UUID

    def test_uuid_undeterminable_raises(self, tmp_path):
        folder = tmp_path / "plain"
        folder.mkdir()
        _write_json(folder / "m.json", [
            {"metricName": "m", "timestamp": "2026-01-01T00:00:00Z", "value": 1}
        ])
        kb = KubeBurnerResults(str(folder))
        with pytest.raises(ValueError):
            _ = kb.uuid


# ---------------------------------------------------------------------------
# Filter translation
# ---------------------------------------------------------------------------

class TestFilterTranslation:

    def test_metric_name_and_job_name(self, results_dir):
        kb = KubeBurnerResults(str(results_dir))
        docs = kb.filtered_datapoints(_metric(
            **{"metricName.keyword": "nodeCPU-Masters", "jobName.keyword": "jobA"}
        ))
        assert len(docs) == 2
        assert all(doc["jobName"] == "jobA" for doc in docs)

    def test_nested_labels(self, results_dir):
        kb = KubeBurnerResults(str(results_dir))
        docs = kb.filtered_datapoints(_metric(
            **{
                "metricName.keyword": "nodeCPU-Masters",
                "labels.namespace.keyword": "ns-a",
            }
        ))
        assert len(docs) == 2
        docs = kb.filtered_datapoints(_metric(
            **{
                "metricName.keyword": "nodeCPU-Masters",
                "labels.namespace.keyword": "ns-b",
            }
        ))
        assert len(docs) == 1

    def test_not_exclusion(self, results_dir):
        kb = KubeBurnerResults(str(results_dir))
        docs = kb.filtered_datapoints(_metric(
            **{
                "metricName.keyword": "nodeCPU-Masters",
                "not": {"jobName.keyword": "jobB"},
            }
        ))
        assert len(docs) == 2
        assert all(doc["jobName"] == "jobA" for doc in docs)

    def test_reserved_keys_ignored(self, results_dir):
        metric = _metric(**{"metricName.keyword": "nodeCPU-Masters"})
        # A raw config-style metric carrying every Orion-interpreted key
        # (RESERVED_METRIC_CONFIG_KEYS): none may become a datapoint filter.
        metric.update({
            "agg": {"value": "value", "agg_type": "avg"},
            "type": "metadata",
            "group_by": "labels.mode",
            "labels": [],
            "direction": 1,
            "threshold": 10,
            "correlation": "",
            "context": 5,
            "dry_run": False,
            "acceptable_range": None,
            "timestamp": "timestamp",
            "fan_out": [],
            "local_metric_name": "someAlias",
        })
        kb = KubeBurnerResults(str(results_dir))
        assert len(kb.filtered_datapoints(metric)) == 3

    def test_no_metric_name_filter_scans_all_buckets(self, results_dir):
        kb = KubeBurnerResults(str(results_dir))
        docs = kb.filtered_datapoints(_metric(**{"jobName.keyword": "jobB"}))
        assert len(docs) == 1
        assert docs[0]["metricName"] == "nodeCPU-Masters"


# ---------------------------------------------------------------------------
# Standard (non-agg) rows
# ---------------------------------------------------------------------------

class TestLocalStdRow:

    def test_last_by_timestamp(self, results_dir):
        kb = KubeBurnerResults(str(results_dir))
        row = kb.local_std_row(
            _metric(**{
                "metricName.keyword": "nodeCPU-Masters", "jobName.keyword": "jobA"
            }),
            "value",
        )
        assert row == {
            "uuid": UUID,
            "timestamp": "2026-10-28T15:56:04Z",
            "value": 30,
        }

    def test_custom_uuid_and_timestamp_fields(self, results_dir):
        kb = KubeBurnerResults(str(results_dir), uuid_field="run_uuid")
        row = kb.local_std_row(
            _metric(**{
                "metricName.keyword": "nodeCPU-Masters", "jobName.keyword": "jobA"
            }),
            "value",
            timestamp_field="ts",
        )
        assert row == {
            "run_uuid": UUID,
            "ts": "2026-10-28T15:56:04Z",
            "value": 30,
        }

    def test_missing_value_field_is_none(self, results_dir):
        kb = KubeBurnerResults(str(results_dir))
        row = kb.local_std_row(
            _metric(**{
                "metricName.keyword": "nodeCPU-Masters", "jobName.keyword": "jobA"
            }),
            "missingField",
        )
        assert row is not None
        assert row["missingField"] is None

    def test_no_matching_docs_returns_none(self, results_dir):
        kb = KubeBurnerResults(str(results_dir))
        row = kb.local_std_row(
            _metric(**{"metricName.keyword": "containerCPU"}), "value"
        )
        assert row is None

    def test_quantile_filter(self, results_dir):
        kb = KubeBurnerResults(str(results_dir))
        row = kb.local_std_row(
            _metric(
                **{
                    "metricName.keyword": "podLatencyQuantilesMeasurement",
                    "quantileName": "Ready",
                }
            ),
            "P99",
        )
        assert row == {
            "uuid": UUID,
            "timestamp": "2026-10-28T16:00:19Z",
            "P99": 5000,
        }


# ---------------------------------------------------------------------------
# Aggregation rows
# ---------------------------------------------------------------------------

class TestLocalAggRow:

    def test_avg(self, results_dir):
        kb = KubeBurnerResults(str(results_dir))
        row = kb.local_agg_row(_agg_metric(
            "avg",
            **{"metricName.keyword": "nodeCPU-Masters", "jobName.keyword": "jobA"}
        ))
        # mean of the two matching timestamps 15:55:04 and 15:56:04
        assert row == {
            "uuid": UUID,
            "timestamp": "2026-10-28T15:55:34Z",
            "value_avg": 20.0,
        }

    @pytest.mark.parametrize(
        "agg_type,expected",
        [("sum", 40.0), ("max", 30.0), ("min", 10.0), ("count", 2)],
    )
    def test_single_value_aggs(self, results_dir, agg_type, expected):
        kb = KubeBurnerResults(str(results_dir))
        row = kb.local_agg_row(_agg_metric(
            agg_type,
            **{"metricName.keyword": "nodeCPU-Masters", "jobName.keyword": "jobA"}
        ))
        assert row[f"value_{agg_type}"] == expected

    def test_percentiles_multi_column_naming(self, results_dir):
        kb = KubeBurnerResults(str(results_dir))
        metric = _agg_metric(
            "percentiles", **{"metricName.keyword": "cpuEtcd"}
        )
        metric["agg"]["percents"] = [50, 99]
        row = kb.local_agg_row(metric)
        # keys must match parse_batch_agg_results: str(float(percent)), e.g. "50.0"
        assert set(row) == {
            "uuid", "timestamp", "value_percentiles_50.0", "value_percentiles_99.0",
        }
        assert row["value_percentiles_50.0"] == pytest.approx(5.5)
        assert row["value_percentiles_99.0"] == pytest.approx(
            float(np.percentile(list(range(1, 11)), 99))
        )

    def test_percentiles_target_naming(self, results_dir):
        kb = KubeBurnerResults(str(results_dir))
        metric = _agg_metric(
            "percentiles", **{"metricName.keyword": "cpuEtcd"}
        )
        metric["agg"]["percents"] = [99]
        metric["agg"]["target_percentile"] = 99
        row = kb.local_agg_row(metric)
        assert set(row) == {"uuid", "timestamp", "value_percentiles_99.0"}
        assert row["value_percentiles_99.0"] == pytest.approx(
            float(np.percentile(list(range(1, 11)), 99))
        )

    def test_percentiles_target_not_in_percents_is_none(self, results_dir):
        kb = KubeBurnerResults(str(results_dir))
        metric = _agg_metric(
            "percentiles", **{"metricName.keyword": "cpuEtcd"}
        )
        metric["agg"]["percents"] = [99]
        metric["agg"]["target_percentile"] = 95
        row = kb.local_agg_row(metric)
        assert row["value_percentiles_95.0"] is None

    def test_match_but_no_field_value_is_none(self, results_dir):
        metric = _agg_metric(
            "avg", **{"metricName.keyword": "nodeCPU-Masters"}
        )
        metric["metric_of_interest"] = "nofield"
        metric["agg"]["value"] = "nofield"
        kb = KubeBurnerResults(str(results_dir))
        row = kb.local_agg_row(metric)
        assert row is not None
        assert row["nofield_avg"] is None
        assert row["uuid"] == UUID

    def test_no_matching_docs_returns_none(self, results_dir):
        kb = KubeBurnerResults(str(results_dir))
        assert kb.local_agg_row(
            _agg_metric("avg", **{"metricName.keyword": "containerCPU"})
        ) is None

    def test_percentiles_without_percents_returns_none(self, results_dir):
        kb = KubeBurnerResults(str(results_dir))
        assert kb.local_agg_row(
            _agg_metric("percentiles", **{"metricName.keyword": "cpuEtcd"})
        ) is None

    def test_unsupported_agg_type_returns_none(self, results_dir):
        kb = KubeBurnerResults(str(results_dir))
        assert kb.local_agg_row(
            _agg_metric("median", **{"metricName.keyword": "cpuEtcd"})
        ) is None


# ---------------------------------------------------------------------------
# local_metric_name alias (cross-profile name fallback)
# ---------------------------------------------------------------------------

class TestLocalNameFallback:

    def test_alias_used_when_primary_absent(self, results_dir):
        metric = _agg_metric("avg", **{"metricName.keyword": "etcdCompaction"})
        metric["local_metric_name"] = "cpuEtcd"
        kb = KubeBurnerResults(str(results_dir))
        row = kb.local_agg_row(metric)
        # avg over cpuEtcd's 10 values (1..10) even though no etcdCompaction
        # datapoint exists
        assert row is not None
        assert row["value_avg"] == pytest.approx(5.5)

    def test_alias_used_with_remaining_filters(self, results_dir):
        metric = _metric(
            **{
                "metricName.keyword": "etcdCompaction",
                "quantileName": "Ready",
            }
        )
        metric["local_metric_name"] = "podLatencyQuantilesMeasurement"
        kb = KubeBurnerResults(str(results_dir))
        row = kb.local_std_row(metric, "P99")
        assert row == {
            "uuid": UUID,
            "timestamp": "2026-10-28T16:00:19Z",
            "P99": 5000,
        }

    def test_primary_wins_when_present(self, results_dir):
        metric = _agg_metric("avg", **{"metricName.keyword": "cpuEtcd"})
        metric["local_metric_name"] = "nodeCPU-Masters"
        kb = KubeBurnerResults(str(results_dir))
        docs = kb.filtered_datapoints(metric)
        # cpuEtcd's 10 docs, not nodeCPU-Masters' 3
        assert len(docs) == 10
        assert all(doc["metricName"] == "cpuEtcd" for doc in docs)

    def test_alias_same_as_primary_ignored(self, results_dir):
        metric = _agg_metric("avg", **{"metricName.keyword": "cpuEtcd"})
        metric["local_metric_name"] = "cpuEtcd"
        kb = KubeBurnerResults(str(results_dir))
        assert len(kb.filtered_datapoints(metric)) == 10

    def test_alias_missing_too_returns_none(self, results_dir):
        metric = _agg_metric("avg", **{"metricName.keyword": "etcdCompaction"})
        metric["local_metric_name"] = "alsoAbsent"
        kb = KubeBurnerResults(str(results_dir))
        assert kb.filtered_datapoints(metric) == []
        assert kb.local_agg_row(metric) is None

    def test_alias_key_not_treated_as_filter(self, results_dir):
        metric = _metric(**{"jobName.keyword": "jobA"})
        metric["local_metric_name"] = "whatever"
        kb = KubeBurnerResults(str(results_dir))
        docs = kb.filtered_datapoints(metric)
        # all jobA docs across buckets (nodeCPU-Masters 2 +
        # podLatencyQuantilesMeasurement 2), unconstrained by the alias key
        assert len(docs) == 4


# ---------------------------------------------------------------------------
# jobName relaxation (local run's jobs named differently)
# ---------------------------------------------------------------------------

class TestJobNameRelaxation:

    def test_relax_when_jobname_matches_nothing(self, results_dir):
        metric = _metric(**{
            "metricName.keyword": "nodeCPU-Masters",
            "jobName.keyword": "udn-density-pods",
        })
        kb = KubeBurnerResults(str(results_dir))
        # all 3 nodeCPU-Masters docs instead of 0
        assert len(kb.filtered_datapoints(metric)) == 3

    def test_no_relax_when_jobname_matches(self, results_dir):
        metric = _metric(**{
            "metricName.keyword": "nodeCPU-Masters",
            "jobName.keyword": "jobA",
        })
        kb = KubeBurnerResults(str(results_dir))
        assert len(kb.filtered_datapoints(metric)) == 2

    def test_no_relax_when_job_exists_but_other_filters_exclude(self, results_dir):
        """jobA exists (its docs carry ns-a): combining jobName=jobA with
        labels.namespace=ns-b matches nothing and must stay empty — the ES
        path yields a missing metric, not jobB's data."""
        metric = _metric(**{
            "metricName.keyword": "nodeCPU-Masters",
            "jobName.keyword": "jobA",
            "labels.namespace.keyword": "ns-b",
        })
        kb = KubeBurnerResults(str(results_dir))
        assert kb.filtered_datapoints(metric) == []

    def test_std_row_missing_when_job_exists_but_filters_exclude(self, results_dir):
        """Same combined-filter case at the row level: no local row is
        injected, so the metric becomes a NaN column instead of silently
        carrying jobB's value."""
        metric = _metric(**{
            "metricName.keyword": "nodeCPU-Masters",
            "jobName.keyword": "jobA",
            "labels.namespace.keyword": "ns-b",
        })
        kb = KubeBurnerResults(str(results_dir))
        assert kb.local_std_row(metric, "value") is None

    def test_relax_keeps_other_filters(self, results_dir):
        metric = _metric(**{
            "metricName.keyword": "nodeCPU-Masters",
            "jobName.keyword": "udn-density-pods",
            "labels.namespace.keyword": "ns-a",
        })
        kb = KubeBurnerResults(str(results_dir))
        docs = kb.filtered_datapoints(metric)
        assert len(docs) == 2
        assert all(doc["labels"]["namespace"] == "ns-a" for doc in docs)

    def test_relax_keeps_not_filters(self, results_dir):
        metric = _metric(**{
            "metricName.keyword": "nodeCPU-Masters",
            "jobName.keyword": "udn-density-pods",
            "not": {"jobName.keyword": "jobB"},
        })
        kb = KubeBurnerResults(str(results_dir))
        docs = kb.filtered_datapoints(metric)
        assert len(docs) == 2
        assert all(doc["jobName"] == "jobA" for doc in docs)

    def test_no_relax_when_still_empty(self, results_dir):
        metric = _metric(**{
            "metricName.keyword": "containerCPU",
            "jobName.keyword": "whatever",
        })
        kb = KubeBurnerResults(str(results_dir))
        assert kb.filtered_datapoints(metric) == []

    def test_relax_agg_value(self, results_dir):
        metric = _agg_metric(
            "avg",
            **{
                "metricName.keyword": "nodeCPU-Masters",
                "jobName.keyword": "udn-density-pods",
            }
        )
        kb = KubeBurnerResults(str(results_dir))
        row = kb.local_agg_row(metric)
        # avg over all jobs' docs: (10 + 30 + 50) / 3
        assert row["value_avg"] == pytest.approx(30.0)

    def test_relax_std_row_last_by_timestamp(self, results_dir):
        metric = _metric(**{
            "metricName.keyword": "nodeCPU-Masters",
            "jobName.keyword": "nope",
            "labels.mode.keyword": "idle",
        })
        kb = KubeBurnerResults(str(results_dir))
        row = kb.local_std_row(metric, "value")
        assert row == {
            "uuid": UUID,
            "timestamp": "2026-10-28T15:56:04Z",
            "value": 30,
        }


# ---------------------------------------------------------------------------
# jobSummary / version / build metadata
# ---------------------------------------------------------------------------

class TestJobSummaryAndMeta:

    def test_job_summary_sorted_desc(self, results_dir):
        kb = KubeBurnerResults(str(results_dir))
        docs = kb.job_summary_docs()
        assert len(docs) == 2
        assert docs[0]["timestamp"] == "2026-10-28T15:56:22Z"
        assert docs[0]["jobConfig"]["jobIterations"] == 200

    def test_job_summary_missing_returns_empty(self, results_dir):
        (results_dir / "jobSummary.json").unlink()
        kb = KubeBurnerResults(str(results_dir))
        assert kb.job_summary_docs() == []

    def test_local_version_from_job_summary(self, results_dir):
        kb = KubeBurnerResults(str(results_dir))
        assert kb.local_version() == "4.19.0-ec.1"

    def test_local_version_datapoint_fallback(self, results_dir):
        (results_dir / "jobSummary.json").unlink()
        kb = KubeBurnerResults(str(results_dir))
        assert kb.local_version() == "4.19.0-ec.1"

    def test_local_version_none(self, tmp_path):
        folder = tmp_path / "cm"
        folder.mkdir()
        _write_json(folder / "m.json", [
            {
                "uuid": "u", "metricName": "m",
                "timestamp": "2026-01-01T00:00:00Z", "value": 1,
            }
        ])
        kb = KubeBurnerResults(str(folder))
        assert kb.local_version() is None

    def test_local_build_meta_from_ci_index(self, results_dir):
        kb = KubeBurnerResults(str(results_dir))
        assert kb.local_build_meta() == {
            "buildUrl": "https://ci.example/42", "buildTag": "job-42",
        }

    def test_local_build_meta_missing_file(self, results_dir):
        (results_dir / "ci-index.json").unlink()
        kb = KubeBurnerResults(str(results_dir))
        assert kb.local_build_meta() == {"buildUrl": "N/A", "buildTag": "N/A"}
