"""
Unit tests for orion/utils.py
"""

# pylint: disable = redefined-outer-name
# pylint: disable = missing-function-docstring
# pylint: disable = import-error
# pylint: disable = missing-class-docstring

import json
import logging
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pandas as pd
import pytest

from orion.logger import SingletonLogger
from orion.utils import (
    Utils,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _init_logger():
    """Ensure the singleton logger exists for every test."""
    SingletonLogger(debug=logging.DEBUG, name="Orion")


@pytest.fixture
def utils():
    return Utils()


@pytest.fixture
def utils_custom_fields():
    return Utils(uuid_field="run_uuid", version_field="cluster_version")


# ---------------------------------------------------------------------------
# standardize_timestamp
# ---------------------------------------------------------------------------

class TestStandardizeTimestamp:
    def test_none_returns_none(self, utils):
        assert utils.standardize_timestamp(None) is None

    def test_integer_epoch_seconds(self, utils):
        # 2024-01-01 00:00:00 UTC
        result = utils.standardize_timestamp(1704067200)
        assert result == "2024-01-01T00:00:00"

    def test_numeric_string_epoch_seconds(self, utils):
        result = utils.standardize_timestamp("1704067200")
        assert result == "2024-01-01T00:00:00"

    def test_iso_string(self, utils):
        result = utils.standardize_timestamp("2024-06-15T12:30:45Z")
        assert result == "2024-06-15T12:30:45"

    def test_iso_string_with_offset(self, utils):
        result = utils.standardize_timestamp("2024-06-15T12:30:45+00:00")
        assert result == "2024-06-15T12:30:45"

    def test_float_epoch_not_treated_as_seconds(self, utils):
        # BEHAVIOR GUARD: floats take the else branch in standardize_timestamp,
        # where pd.to_datetime interprets them as nanoseconds, NOT seconds.
        # A float like 1.7e9 (valid epoch seconds for 2024) gets interpreted
        # as ~1.7 seconds after 1970-01-01.
        #
        # If this test fails it means the float handling changed — callers
        # that rely on passing int/str for epoch-seconds may now silently
        # get wrong results from floats, or vice-versa. Either way, audit
        # all call sites before accepting the new behavior.
        ts = 1704067200.123  # 2024-01-01 as epoch seconds
        result = utils.standardize_timestamp(ts)
        assert result.startswith("1970-01-01"), (
            f"Float timestamp handling changed! Got {result} — expected 1970 "
            f"(float treated as nanoseconds). If this is intentional, update "
            f"this test and audit callers of standardize_timestamp."
        )

    def test_pandas_timestamp(self, utils):
        ts = pd.Timestamp("2024-03-15 08:00:00", tz="UTC")
        result = utils.standardize_timestamp(ts)
        assert result == "2024-03-15T08:00:00"


# ---------------------------------------------------------------------------
# Local kube-burner results injection through Utils.process_test
# ---------------------------------------------------------------------------

LOCAL_UUID = "5f036a12-71d4-4d93-8281-b37b2167e548"
ES_UUID_1 = "11111111-1111-1111-1111-111111111111"
ES_UUID_2 = "22222222-2222-2222-2222-222222222222"


def _kb_write_json(path, payload):
    path.write_text(json.dumps(payload), encoding="utf-8")


def _kb_results_folder(tmp_path, with_ci_index=True):
    """Synthetic collected-metrics-<uuid>/ folder (same style as
    test_kube_burner_results.py fixtures)."""
    folder = tmp_path / f"collected-metrics-{LOCAL_UUID}"
    folder.mkdir()
    # 10 clean values (1..10) for the avg aggregation metric.
    _kb_write_json(folder / "cpuEtcd.json", [
        {
            "uuid": LOCAL_UUID, "metricName": "cpuEtcd", "jobName": "etcd",
            "timestamp": "2026-10-28T15:55:04Z", "value": value,
        }
        for value in range(1, 11)
    ])
    # Measurement metric for the standard-metric path.
    _kb_write_json(folder / "podLatencyQuantilesMeasurement-jobA.json", [
        {
            "uuid": LOCAL_UUID, "metricName": "podLatencyQuantilesMeasurement",
            "jobName": "jobA", "quantileName": "Ready", "P99": 5000, "P50": 2000,
            "timestamp": "2026-10-28T16:00:19Z",
        },
        {
            "uuid": LOCAL_UUID, "metricName": "podLatencyQuantilesMeasurement",
            "jobName": "jobA", "quantileName": "Scheduled", "P99": 1000,
            "timestamp": "2026-10-28T16:00:19Z",
        },
    ])
    _kb_write_json(folder / "jobSummary.json", [
        {
            "uuid": LOCAL_UUID, "metricName": "jobSummary",
            "timestamp": "2026-10-28T15:55:04Z", "ocpVersion": "4.19.0-ec.1",
            "jobConfig": {"jobIterations": 100},
        },
    ])
    if with_ci_index:
        _kb_write_json(folder / "ci-index.json", {
            "uuid": LOCAL_UUID, "ocpVersion": "4.19.0-ec.1",
            "buildUrl": "https://ci.example/42", "buildTag": "job-42",
        })
    return folder


def _kb_match_mock():
    """MagicMock Matcher whose convert_to_df returns real DataFrames."""
    match = MagicMock()
    match.uuid_field = "uuid"

    def _convert_to_df(data, columns=None, timestamp_field="timestamp"):
        df = pd.json_normalize(data)
        df = df.sort_values(by=[timestamp_field])
        if columns is not None:
            df = pd.DataFrame(df, columns=columns)
        return df

    match.convert_to_df.side_effect = _convert_to_df
    return match


def _kb_wire_match(match, es_uuids, versions=None):
    """Wire metadata/version/build lookups for the given ES uuids.

    versions may deliberately omit the local uuid (unindexed-run case).
    """
    if versions is None:
        versions = {uuid: "4.18.0" for uuid in es_uuids}
    runs = [
        {
            "uuid": uuid,
            "buildUrl": f"https://ci.example/{uuid}",
            "buildTag": f"tag-{uuid}",
        }
        for uuid in es_uuids
    ]
    match.get_uuid_by_metadata.return_value = runs

    # pylint: disable-next=unused-argument
    def _get_results(_, uuids, _metric, fields=None, timestamp_field="timestamp"):
        if fields == ["ocpVersion"]:
            return [
                {"uuid": uuid, "ocpVersion": versions[uuid]}
                for uuid in uuids if uuid in versions
            ]
        if fields == ["buildUrl"]:
            return [
                {
                    "uuid": uuid,
                    "buildUrl": f"https://ci.example/{uuid}",
                    "buildTag": f"tag-{uuid}",
                }
                for uuid in uuids
            ]
        return []

    match.get_results.side_effect = _get_results
    return runs


def _kb_options(folder, **overrides):
    options = {
        "uuid": "",
        "baseline": "",
        "node_count": False,
        "benchmark_index": "perf-scale-metrics",
        "convert_tinyurl": False,
        "es_server": "http://es.example:9200",
        "metadata_index": "metadata",
        "lookback_size": 100,
        "display": [],
        "since": "",
        "save_data_path": "out.csv",
        "kube_burner_results": str(folder),
    }
    options.update(overrides)
    return options


def _kb_test_config(metrics):
    return {
        "name": "test-local-results",
        "metrics": metrics,
        "metadata": {"benchmark.keyword": "cluster-density-v2", "platform": "aws"},
    }


def _kb_agg_metric():
    return {
        "name": "avg_cpu",
        "metricName.keyword": "cpuEtcd",
        "metric_of_interest": "value",
        "labels": [],
        "direction": 1,
        "threshold": 10,
        "correlation": "",
        "context": 5,
        "agg": {"value": "value", "agg_type": "avg"},
    }


def _kb_std_metric():
    return {
        "name": "podLatency",
        "metricName.keyword": "podLatencyQuantilesMeasurement",
        "jobName.keyword": "jobA",
        "quantileName": "Ready",
        "metric_of_interest": "P99",
        "labels": [],
        "direction": -1,
        "threshold": 5,
        "correlation": "",
        "context": 3,
    }


def _kb_es_agg_rows():
    return [
        {"uuid": ES_UUID_1, "timestamp": "2024-01-01T00:00:00Z", "value_avg": 0.5},
        {"uuid": ES_UUID_2, "timestamp": "2024-01-02T00:00:00Z", "value_avg": 0.7},
    ]


def _kb_es_std_rows():
    return [
        {"uuid": ES_UUID_1, "timestamp": "2024-01-01T00:00:00Z", "P99": 100},
        {"uuid": ES_UUID_2, "timestamp": "2024-01-02T00:00:00Z", "P99": 200},
    ]


class TestProcessTestLocalResults:

    def test_periodic_flow_injects_local_row_last(self, tmp_path, utils):
        """Local uuid excluded from ES queries; its row sorts last."""
        folder = _kb_results_folder(tmp_path)
        match = _kb_match_mock()
        _kb_wire_match(match, [ES_UUID_1, ES_UUID_2])
        match.get_agg_metrics_batch.return_value = {"avg_cpu": _kb_es_agg_rows()}
        utils.sippy_pr_search = lambda version: []

        merged_df, _ = utils.process_test(
            _kb_test_config([_kb_agg_metric()]), match,
            _kb_options(folder), datetime.now(timezone.utc),
            inject_local_row=True,
        )

        batch_uuids = match.get_agg_metrics_batch.call_args[0][0]
        assert LOCAL_UUID not in batch_uuids
        assert sorted(batch_uuids) == sorted([ES_UUID_1, ES_UUID_2])
        assert list(merged_df["uuid"]) == [ES_UUID_1, ES_UUID_2, LOCAL_UUID]

    def test_agg_naming_parity_end_to_end(self, tmp_path, utils):
        """avg metric named avg_cpu yields one avg_cpu_avg column, local
        value equals the folder mean."""
        folder = _kb_results_folder(tmp_path)
        match = _kb_match_mock()
        _kb_wire_match(match, [ES_UUID_1, ES_UUID_2])
        match.get_agg_metrics_batch.return_value = {"avg_cpu": _kb_es_agg_rows()}
        utils.sippy_pr_search = lambda version: []

        merged_df, _ = utils.process_test(
            _kb_test_config([_kb_agg_metric()]), match,
            _kb_options(folder), datetime.now(timezone.utc),
            inject_local_row=True,
        )

        avg_cols = [col for col in merged_df.columns if "avg_cpu" in col]
        assert avg_cols == ["avg_cpu_avg"]
        local_row = merged_df[merged_df["uuid"] == LOCAL_UUID]
        assert len(local_row) == 1
        assert local_row["avg_cpu_avg"].iloc[0] == pytest.approx(5.5)

    def test_std_metric_end_to_end(self, tmp_path, utils):
        """Standard metric: last-by-timestamp folder value lands in the df."""
        folder = _kb_results_folder(tmp_path)
        match = _kb_match_mock()
        _kb_wire_match(match, [ES_UUID_1, ES_UUID_2])
        match.get_results_batch.return_value = {"podLatency": _kb_es_std_rows()}
        utils.sippy_pr_search = lambda version: []

        merged_df, _ = utils.process_test(
            _kb_test_config([_kb_std_metric()]), match,
            _kb_options(folder), datetime.now(timezone.utc),
            inject_local_row=True,
        )

        local_row = merged_df[merged_df["uuid"] == LOCAL_UUID]
        assert len(local_row) == 1
        assert local_row["podLatency_P99"].iloc[0] == 5000

    def test_local_uuid_unindexed_no_keyerror(self, tmp_path, utils):
        """get_build_meta/get_map_pr_versions lack the local uuid: version
        comes from the folder, buildUrl falls back to N/A."""
        folder = _kb_results_folder(tmp_path, with_ci_index=False)
        match = _kb_match_mock()
        # versions deliberately omit LOCAL_UUID (unindexed local run)
        _kb_wire_match(
            match, [ES_UUID_1, ES_UUID_2],
            versions={ES_UUID_1: "4.18.0", ES_UUID_2: "4.18.0"},
        )
        match.get_agg_metrics_batch.return_value = {"avg_cpu": _kb_es_agg_rows()}
        utils.sippy_pr_search = lambda version: []
        utils.shorten_urls_batch = lambda urls_by_uuid: urls_by_uuid

        merged_df, _ = utils.process_test(
            _kb_test_config([_kb_agg_metric()]), match,
            _kb_options(folder, convert_tinyurl=True),
            datetime.now(timezone.utc),
            inject_local_row=True,
        )

        local_row = merged_df[merged_df["uuid"] == LOCAL_UUID]
        assert len(local_row) == 1
        assert local_row["ocpVersion"].iloc[0] == "4.19.0-ec.1"
        assert local_row["buildUrl"].iloc[0] == "N/A"

    def test_pr_flow_does_not_inject_local_row(self, tmp_path, utils):
        """inject_local_row=False: local uuid stays in the ES queries and no
        local row is appended."""
        folder = _kb_results_folder(tmp_path)
        match = _kb_match_mock()
        _kb_wire_match(match, [ES_UUID_1, ES_UUID_2, LOCAL_UUID])
        # ES has no metric data for the local uuid
        match.get_agg_metrics_batch.return_value = {"avg_cpu": _kb_es_agg_rows()}
        utils.sippy_pr_search = lambda version: []

        merged_df, _ = utils.process_test(
            _kb_test_config([_kb_agg_metric()]), match,
            _kb_options(folder), datetime.now(timezone.utc),
            inject_local_row=False,
        )

        batch_uuids = match.get_agg_metrics_batch.call_args[0][0]
        assert LOCAL_UUID in batch_uuids
        assert set(merged_df["uuid"]) == {ES_UUID_1, ES_UUID_2}

    def test_only_local_uuid_after_filter(self, tmp_path, utils):
        """filter_runs keeps only the local uuid: ES metric queries get an
        empty uuid list and the df has only the local row."""
        folder = _kb_results_folder(tmp_path)
        match = _kb_match_mock()
        _kb_wire_match(match, [ES_UUID_1, LOCAL_UUID])
        match.match_kube_burner.return_value = [
            {"uuid": ES_UUID_1}, {"uuid": LOCAL_UUID},
        ]
        match.filter_runs.return_value = [LOCAL_UUID]
        utils.sippy_pr_search = lambda version: []

        merged_df, _ = utils.process_test(
            _kb_test_config([_kb_agg_metric()]), match,
            _kb_options(folder, benchmark_index="kube-burner-jobs"),
            datetime.now(timezone.utc),
            inject_local_row=True,
        )

        assert not match.get_agg_metrics_batch.called
        assert not match.get_results_batch.called
        assert list(merged_df["uuid"]) == [LOCAL_UUID]
        assert merged_df["avg_cpu_avg"].iloc[0] == pytest.approx(5.5)

    def test_local_row_last_when_older_than_history(self, tmp_path, utils):
        """The local run is the analyzed run: it stays the last point even
        when its timestamp is older than every historical run (the exact
        case of analyzing an old local folder against newer history)."""
        folder = _kb_results_folder(tmp_path)
        match = _kb_match_mock()
        _kb_wire_match(match, [ES_UUID_1, ES_UUID_2])
        # history newer than the local run (2026-10-28)
        match.get_agg_metrics_batch.return_value = {"avg_cpu": [
            {"uuid": ES_UUID_1, "timestamp": "2026-12-01T00:00:00Z", "value_avg": 0.5},
            {"uuid": ES_UUID_2, "timestamp": "2026-12-05T00:00:00Z", "value_avg": 0.7},
        ]}
        utils.sippy_pr_search = lambda version: []

        merged_df, _ = utils.process_test(
            _kb_test_config([_kb_agg_metric()]), match,
            _kb_options(folder),
            datetime.now(timezone.utc),
            inject_local_row=True,
        )

        assert list(merged_df["uuid"]) == [ES_UUID_1, ES_UUID_2, LOCAL_UUID]
        # history is fetched unbounded: no since bound on the metadata query
        assert match.get_uuid_by_metadata.call_args.kwargs["since_date"] is None

    def test_position_timestamp_places_local_row_chronologically(self, tmp_path, utils):
        """--kube-burner-position timestamp: an older local folder sorts at
        its real position (first) instead of being forced last."""
        folder = _kb_results_folder(tmp_path)
        match = _kb_match_mock()
        _kb_wire_match(match, [ES_UUID_1, ES_UUID_2])
        # history newer than the local run (2026-10-28)
        match.get_agg_metrics_batch.return_value = {"avg_cpu": [
            {"uuid": ES_UUID_1, "timestamp": "2026-12-01T00:00:00Z", "value_avg": 0.5},
            {"uuid": ES_UUID_2, "timestamp": "2026-12-05T00:00:00Z", "value_avg": 0.7},
        ]}
        utils.sippy_pr_search = lambda version: []

        merged_df, _ = utils.process_test(
            _kb_test_config([_kb_agg_metric()]), match,
            _kb_options(folder, kube_burner_position="timestamp"),
            datetime.now(timezone.utc),
            inject_local_row=True,
        )

        assert list(merged_df["uuid"]) == [LOCAL_UUID, ES_UUID_1, ES_UUID_2]

    def test_position_timestamp_interleaves_with_history(self, tmp_path, utils):
        """history straddles the local run: chronological order puts the
        local row between the older and the newer history run."""
        folder = _kb_results_folder(tmp_path)
        match = _kb_match_mock()
        _kb_wire_match(match, [ES_UUID_1, ES_UUID_2])
        match.get_agg_metrics_batch.return_value = {"avg_cpu": [
            {"uuid": ES_UUID_1, "timestamp": "2026-09-01T00:00:00Z", "value_avg": 0.5},
            {"uuid": ES_UUID_2, "timestamp": "2026-12-01T00:00:00Z", "value_avg": 0.7},
        ]}
        utils.sippy_pr_search = lambda version: []

        merged_df, _ = utils.process_test(
            _kb_test_config([_kb_agg_metric()]), match,
            _kb_options(folder, kube_burner_position="timestamp"),
            datetime.now(timezone.utc),
            inject_local_row=True,
        )

        assert list(merged_df["uuid"]) == [ES_UUID_1, LOCAL_UUID, ES_UUID_2]

    def test_uuid_flag_does_not_affect_local_results(self, tmp_path, utils):
        """Without --baseline, a foreign --uuid never enters the
        local-results flow: the local row keeps the folder's uuid."""
        folder = _kb_results_folder(tmp_path)
        match = _kb_match_mock()
        _kb_wire_match(match, [ES_UUID_1, ES_UUID_2])
        match.get_agg_metrics_batch.return_value = {"avg_cpu": _kb_es_agg_rows()}
        utils.sippy_pr_search = lambda version: []

        merged_df, _ = utils.process_test(
            _kb_test_config([_kb_agg_metric()]), match,
            _kb_options(folder, uuid="99999999-9999-9999-9999-999999999999"),
            datetime.now(timezone.utc),
            inject_local_row=True,
        )

        # local row carries the folder's uuid, not the flag's
        assert list(merged_df["uuid"]) == [ES_UUID_1, ES_UUID_2, LOCAL_UUID]
        local_row = merged_df[merged_df["uuid"] == LOCAL_UUID]
        assert local_row["avg_cpu_avg"].iloc[0] == pytest.approx(5.5)
        # no ES metadata lookup for the flag's uuid
        match.get_metadata_by_uuid.assert_not_called()

    def test_jobname_relaxation_end_to_end(self, tmp_path, utils):
        """Config filters jobName udn-density-pods but the folder's cpuEtcd
        docs are tagged jobName etcd: the jobName filter is dropped locally
        and the row is computed over all the run's docs."""
        folder = _kb_results_folder(tmp_path)
        match = _kb_match_mock()
        _kb_wire_match(match, [ES_UUID_1, ES_UUID_2])
        match.get_agg_metrics_batch.return_value = {"avg_cpu": _kb_es_agg_rows()}
        utils.sippy_pr_search = lambda version: []

        metric = _kb_agg_metric()
        metric["jobName.keyword"] = "udn-density-pods"

        merged_df, _ = utils.process_test(
            _kb_test_config([metric]), match,
            _kb_options(folder), datetime.now(timezone.utc),
            inject_local_row=True,
        )

        local_row = merged_df[merged_df["uuid"] == LOCAL_UUID]
        assert len(local_row) == 1
        assert local_row["avg_cpu_avg"].iloc[0] == pytest.approx(5.5)

    def test_local_metric_name_alias_end_to_end(self, tmp_path, utils):
        """Config names etcdCompaction but the folder only has cpuEtcd under
        that alias: the local row comes from the alias bucket and the key is
        not stripped before reaching the loader."""
        folder = _kb_results_folder(tmp_path)
        match = _kb_match_mock()
        _kb_wire_match(match, [ES_UUID_1, ES_UUID_2])
        match.get_agg_metrics_batch.return_value = {"avg_cpu": _kb_es_agg_rows()}
        utils.sippy_pr_search = lambda version: []

        metric = _kb_agg_metric()
        metric["metricName.keyword"] = "etcdCompaction"
        metric["local_metric_name"] = "cpuEtcd"

        merged_df, _ = utils.process_test(
            _kb_test_config([metric]), match,
            _kb_options(folder), datetime.now(timezone.utc),
            inject_local_row=True,
        )

        # the metric dict reached the matcher with the alias key intact
        chunk = match.get_agg_metrics_batch.call_args[0][1]
        assert chunk[0]["local_metric_name"] == "cpuEtcd"
        # local row computed from the cpuEtcd bucket: mean of 1..10
        local_row = merged_df[merged_df["uuid"] == LOCAL_UUID]
        assert len(local_row) == 1
        assert local_row["avg_cpu_avg"].iloc[0] == pytest.approx(5.5)

    def test_baseline_mode_still_injects_local_row(self, tmp_path, utils):
        """Baseline mode: local row injected, local uuid excluded from ES
        metric queries, build meta looked up for both uuids."""
        folder = _kb_results_folder(tmp_path)
        match = _kb_match_mock()
        _kb_wire_match(
            match, [ES_UUID_1, ES_UUID_2, LOCAL_UUID],
            versions={
                ES_UUID_1: "4.18.0", ES_UUID_2: "4.18.0",
                LOCAL_UUID: "4.18.0",
            },
        )
        match.get_agg_metrics_batch.return_value = {
            "avg_cpu": [_kb_es_agg_rows()[0]]
        }
        utils.sippy_pr_search = lambda version: []

        merged_df, _ = utils.process_test(
            _kb_test_config([_kb_agg_metric()]), match,
            _kb_options(folder, baseline=ES_UUID_1),
            datetime.now(timezone.utc),
            inject_local_row=True,
        )

        batch_uuids = match.get_agg_metrics_batch.call_args[0][0]
        assert LOCAL_UUID not in batch_uuids
        assert sorted(batch_uuids) == [ES_UUID_1]
        assert list(merged_df["uuid"]) == [ES_UUID_1, LOCAL_UUID]
        local_row = merged_df[merged_df["uuid"] == LOCAL_UUID]
        assert local_row["avg_cpu_avg"].iloc[0] == pytest.approx(5.5)

    def test_uuid_with_baseline_joins_comparison_series(self, tmp_path, utils):
        """--baseline + --uuid in local mode: the run --uuid names is
        fetched from OpenSearch and joins the comparison series like any
        other baseline; the local run stays the newest point."""
        folder = _kb_results_folder(tmp_path)
        match = _kb_match_mock()
        _kb_wire_match(
            match, [ES_UUID_1, ES_UUID_2, LOCAL_UUID],
            versions={
                ES_UUID_1: "4.18.0", ES_UUID_2: "4.18.0",
                LOCAL_UUID: "4.18.0",
            },
        )
        match.get_agg_metrics_batch.return_value = {"avg_cpu": _kb_es_agg_rows()}
        utils.sippy_pr_search = lambda version: []

        merged_df, _ = utils.process_test(
            _kb_test_config([_kb_agg_metric()]), match,
            _kb_options(folder, baseline=ES_UUID_1, uuid=ES_UUID_2),
            datetime.now(timezone.utc),
            inject_local_row=True,
        )

        # the --uuid run is fetched from OpenSearch alongside the baseline...
        batch_uuids = match.get_agg_metrics_batch.call_args[0][0]
        assert LOCAL_UUID not in batch_uuids
        assert sorted(batch_uuids) == sorted([ES_UUID_1, ES_UUID_2])
        # ...and the local run remains the newest point of the series
        assert list(merged_df["uuid"]) == [ES_UUID_1, ES_UUID_2, LOCAL_UUID]
        local_row = merged_df[merged_df["uuid"] == LOCAL_UUID]
        assert local_row["avg_cpu_avg"].iloc[0] == pytest.approx(5.5)

    def test_display_fields_fall_back_to_local_build_meta(self, tmp_path, utils):
        """Display columns (default buildUrl, explicitly requested buildTag)
        resolve for the unindexed local run from the folder's ci-index.json
        instead of degrading to N/A."""
        folder = _kb_results_folder(tmp_path)
        match = _kb_match_mock()
        _kb_wire_match(match, [ES_UUID_1, ES_UUID_2])  # local uuid not indexed
        match.get_agg_metrics_batch.return_value = {"avg_cpu": _kb_es_agg_rows()}
        utils.sippy_pr_search = lambda version: []

        merged_df, _ = utils.process_test(
            _kb_test_config([_kb_agg_metric()]), match,
            _kb_options(folder, display=["buildUrl", "buildTag"]),
            datetime.now(timezone.utc),
            inject_local_row=True,
        )

        local_row = merged_df[merged_df["uuid"] == LOCAL_UUID]
        assert local_row["buildUrl"].iloc[0] == "https://ci.example/42"
        assert local_row["buildTag"].iloc[0] == "job-42"

    def test_no_local_metric_rows_returns_no_data(self, tmp_path, utils):
        """No configured metric matches the folder: process_test refuses the
        history-only comparison instead of silently analyzing runs the
        operator did not ask about."""
        folder = _kb_results_folder(tmp_path)
        # strip the metric files, keep jobSummary + ci-index
        for metric_file in folder.glob("*.json"):
            if metric_file.name not in ("jobSummary.json", "ci-index.json"):
                metric_file.unlink()
        match = _kb_match_mock()
        _kb_wire_match(match, [ES_UUID_1, ES_UUID_2])
        match.get_agg_metrics_batch.return_value = {"avg_cpu": _kb_es_agg_rows()}
        utils.sippy_pr_search = lambda version: []

        merged_df, _ = utils.process_test(
            _kb_test_config([_kb_agg_metric()]), match,
            _kb_options(folder),
            datetime.now(timezone.utc),
            inject_local_row=True,
        )

        assert merged_df is None

    def test_partial_local_metrics_still_analyzed(self, tmp_path, utils):
        """One configured metric matches the folder, another does not: the
        local row is kept (NaN for the missing metric) and the analysis
        proceeds — only the all-missing case refuses."""
        folder = _kb_results_folder(tmp_path)
        (folder / "podLatencyQuantilesMeasurement-jobA.json").unlink()
        match = _kb_match_mock()
        _kb_wire_match(match, [ES_UUID_1, ES_UUID_2])
        match.get_agg_metrics_batch.return_value = {"avg_cpu": _kb_es_agg_rows()}
        match.get_results_batch.return_value = {"podLatency": _kb_es_std_rows()}
        utils.sippy_pr_search = lambda version: []

        merged_df, _ = utils.process_test(
            _kb_test_config([_kb_agg_metric(), _kb_std_metric()]), match,
            _kb_options(folder),
            datetime.now(timezone.utc),
            inject_local_row=True,
        )

        local_row = merged_df[merged_df["uuid"] == LOCAL_UUID]
        assert len(local_row) == 1
        assert local_row["avg_cpu_avg"].iloc[0] == pytest.approx(5.5)
        assert pd.isna(local_row["podLatency_P99"].iloc[0])

    def test_pr_flow_keeps_uuid_metadata_lookup(self, tmp_path, utils):
        """Pull worker with --uuid and a local folder: the loader is not
        initialized, so the PR series keeps its OpenSearch --uuid metadata
        lookup and selection rules."""
        folder = _kb_results_folder(tmp_path)
        match = _kb_match_mock()
        _kb_wire_match(match, [ES_UUID_1, ES_UUID_2])
        match.get_metadata_by_uuid.return_value = {
            "benchmark.keyword": "cluster-density-v2", "platform": "aws",
        }
        match.get_agg_metrics_batch.return_value = {"avg_cpu": _kb_es_agg_rows()}
        utils.sippy_pr_search = lambda version: []

        merged_df, _ = utils.process_test(
            _kb_test_config([_kb_agg_metric()]), match,
            _kb_options(folder, uuid=ES_UUID_1),
            datetime.now(timezone.utc),
            inject_local_row=False,
        )

        match.get_metadata_by_uuid.assert_called_once_with(ES_UUID_1)
        # no local row injected into the pull series
        assert LOCAL_UUID not in set(merged_df["uuid"])
