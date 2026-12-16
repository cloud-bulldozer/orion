"""
Load a local kube-burner ``collected-metrics-<uuid>/`` folder as a row source.

Kube-burner writes one JSON file per metric inside the folder. Regular metrics
live in ``<metricName>.json``; measurement metrics are split per job in
``<metricName>-<jobName>.json`` with the bare ``metricName`` inside each
datapoint. This loader buckets datapoints by their own ``metricName`` field in
a single pass and builds, for the configured metrics, rows shaped exactly like
the ones the OpenSearch query paths produce — so the local run can be injected
as the newest point of the historical runs series.
"""

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from orion.config import RESERVED_METRIC_CONFIG_KEYS
from orion.logger import SingletonLogger
from orion.matcher import Matcher

# kube-burner's local indexing writes results into a folder named after the
# run: collected-metrics-<uuid>.
COLLECTED_METRICS_PREFIX = "collected-metrics-"


class KubeBurnerResults:
    """Read a kube-burner ``collected-metrics-<uuid>/`` folder for a single run.

    All row builders emit OpenSearch-doc-shaped rows: the uuid key is the
    configured ``uuid_field`` and value columns follow the exact naming the
    ES parsers produce, so injected rows are indistinguishable from fetched
    ones downstream.
    """

    def __init__(
        self,
        results_dir: str,
        uuid_field: str = "uuid",
        logger=None,
    ):
        """
        Args:
            results_dir: path to the ``collected-metrics-<uuid>/`` folder.
            uuid_field: uuid field name used by the test config.
            logger: logger instance; defaults to the "Orion" logger.
        """
        self.results_dir = Path(results_dir)
        if not self.results_dir.is_dir():
            raise NotADirectoryError(
                f"kube-burner results folder not found: {results_dir}"
            )
        self.uuid_field = uuid_field
        self.logger = logger or SingletonLogger.get_or_create_logger("Orion")
        self._uuid: Optional[str] = None
        self._all_buckets: Optional[Dict[str, List[Dict[str, Any]]]] = None
        self._local_buckets: Optional[Dict[str, List[Dict[str, Any]]]] = None
        self._job_summary: Optional[List[Dict[str, Any]]] = None

    # ------------------------------------------------------------------
    # Run identity
    # ------------------------------------------------------------------

    @property
    def uuid(self) -> str:
        """The local run's uuid, derived from the folder itself.

        Resolution order: the ``collected-metrics-<uuid>`` folder name, then
        the first datapoint carrying a ``uuid`` field. Raises ValueError when
        neither is available.
        """
        if self._uuid is None:
            self._uuid = self._derive_uuid()
        return self._uuid

    def _derive_uuid(self) -> str:
        name = self.results_dir.name
        if name.startswith(COLLECTED_METRICS_PREFIX) and len(name) > len(
            COLLECTED_METRICS_PREFIX
        ):
            return name[len(COLLECTED_METRICS_PREFIX):]
        for docs in self._all_docs_by_metric().values():
            for doc in docs:
                doc_uuid = doc.get("uuid")
                if doc_uuid:
                    return doc_uuid
        raise ValueError(
            f"could not determine the run uuid from {self.results_dir}: "
            "folder is not named collected-metrics-<uuid> and no datapoint "
            "carries a uuid"
        )

    # ------------------------------------------------------------------
    # Loading
    # ------------------------------------------------------------------

    def _all_docs_by_metric(self) -> Dict[str, List[Dict[str, Any]]]:
        """Bucket every JSON doc in the folder by its ``metricName`` field.

        One pass over ``*.json``; list files are bucketed per doc, anything
        else (e.g. ``ci-index.json``) is skipped. Unreadable files are
        skipped with a warning. No uuid filtering — callers that need only
        this run's docs use ``_datapoints_by_metric``.
        """
        if self._all_buckets is not None:
            return self._all_buckets
        buckets: Dict[str, List[Dict[str, Any]]] = {}
        for path in sorted(self.results_dir.glob("*.json")):
            try:
                with open(path, encoding="utf-8") as file:
                    docs = json.load(file)
            except (json.JSONDecodeError, OSError) as exc:
                self.logger.warning(
                    "Skipping unreadable kube-burner results file %s: %s", path, exc
                )
                continue
            if not isinstance(docs, list):
                continue
            for doc in docs:
                if not isinstance(doc, dict):
                    continue
                metric_name = doc.get("metricName")
                if not metric_name:
                    continue
                buckets.setdefault(metric_name, []).append(doc)
        self._all_buckets = buckets
        return buckets

    def _datapoints_by_metric(self) -> Dict[str, List[Dict[str, Any]]]:
        """Return this run's datapoints, bucketed by ``metricName``.

        UUID-filtered view of ``_all_docs_by_metric``: docs from other runs
        (e.g. a merged folder) are dropped.
        """
        if self._local_buckets is None:
            self._local_buckets = {
                name: [doc for doc in docs if doc.get("uuid") == self.uuid]
                for name, docs in self._all_docs_by_metric().items()
            }
        return self._local_buckets

    # ------------------------------------------------------------------
    # Accessors
    # ------------------------------------------------------------------

    def job_summary_docs(self) -> List[Dict[str, Any]]:
        """Return this run's jobSummary docs, most recent first."""
        if self._job_summary is None:
            docs = list(self._datapoints_by_metric().get("jobSummary", []))
            docs.sort(key=self._timestamp_key, reverse=True)
            self._job_summary = docs
        return self._job_summary

    def local_version(self, version_field: str = "ocpVersion") -> Optional[str]:
        """Return the run's version, or None if the folder has none.

        Mirrors the ES path: ``Utils.get_version`` reads the version field off
        jobSummary docs. Falls back to the first datapoint carrying
        ``metadata.ocpVersion`` (only meaningful for the default field name).
        """
        docs = self.job_summary_docs()
        if docs:
            value = Matcher.get_nested(docs[0], version_field)
            if value not in (None, ""):
                return str(value)
        if version_field == "ocpVersion":
            for datapoints in self._datapoints_by_metric().values():
                for doc in datapoints:
                    value = Matcher.get_nested(doc, "metadata.ocpVersion")
                    if value not in (None, ""):
                        return str(value)
        return None

    def local_build_meta(self) -> Dict[str, str]:
        """Return ``{"buildUrl": ..., "buildTag": ...}`` for the local run.

        Opportunistically read from ``ci-index.json`` when present; local runs
        often have no build metadata, so missing values fall back to "N/A"
        (same convention as ``Utils.get_build_meta``).
        """
        meta = {"buildUrl": "N/A", "buildTag": "N/A"}
        try:
            with open(self.results_dir / "ci-index.json", encoding="utf-8") as file:
                doc = json.load(file)
        except (json.JSONDecodeError, OSError):
            return meta
        if isinstance(doc, dict):
            meta["buildUrl"] = doc.get("buildUrl") or doc.get("build_url") or "N/A"
            meta["buildTag"] = doc.get("buildTag") or doc.get("build_tag") or "N/A"
        return meta

    # ------------------------------------------------------------------
    # Filtering
    # ------------------------------------------------------------------

    def filtered_datapoints(self, metric: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Return this run's datapoints matching a metric config's ES filters.

        Config filters (``metricName.keyword``, ``jobName.keyword``,
        ``labels.namespace.keyword``, ``quantileName``, ``not`` ...) are
        translated to dot-notation lookups on each datapoint, mirroring
        ``Matcher.get_results_batch``'s local re-filter. Orion-interpreted
        metric settings (RESERVED_METRIC_CONFIG_KEYS, e.g. ``agg``,
        ``direction``, ``local_metric_name``) are never treated as filters.

        Two local-only fallbacks apply:

        - When the config sets ``local_metric_name`` and the primary
          ``metricName`` has no datapoints in the folder (the local run used a
          different metrics profile), the alias bucket is used instead.
        - When the ``jobName`` filter names a job that does not exist in the
          folder (the local run's jobs are named differently), it is dropped
          and all jobs of the run are included, with a warning. The folder is
          a single run, so ``jobName`` cannot disambiguate anything locally
          the way it selects the main job's window in OpenSearch. When the
          job does exist but the combined filters match nothing, the empty
          result is kept — same as the ES path, which yields a missing
          metric.

        All other filters still apply on top of either fallback.
        """
        positive = {
            key.replace(".keyword", ""): value
            for key, value in metric.items()
            if key not in RESERVED_METRIC_CONFIG_KEYS
        }
        negative = {
            key.replace(".keyword", ""): value
            for key, value in metric.get("not", {}).items()
        }
        metric_name = positive.pop("metricName", None)
        if metric_name is not None:
            buckets = self._datapoints_by_metric()
            docs = buckets.get(metric_name, [])
            if not docs:
                alias = metric.get("local_metric_name")
                if alias and alias != metric_name and buckets.get(alias):
                    self.logger.info(
                        "Metric '%s': no local datapoints for '%s'; "
                        "using local_metric_name '%s'",
                        metric.get("name", "<unnamed>"), metric_name, alias,
                    )
                    docs = buckets[alias]
        else:
            docs = [
                doc
                for datapoints in self._datapoints_by_metric().values()
                for doc in datapoints
            ]

        def _matching(filters: Dict[str, Any]) -> List[Dict[str, Any]]:
            return [
                doc
                for doc in docs
                if all(Matcher.get_nested(doc, k) == v for k, v in filters.items())
                and all(Matcher.get_nested(doc, k) != v for k, v in negative.items())
            ]

        matched = _matching(positive)
        if not matched and "jobName" in positive:
            # Relax jobName only when the requested job genuinely does not
            # exist in the folder (the local run's jobs are named
            # differently). When the job exists but the combined filters
            # match nothing, keep the empty result: the ES path yields a
            # missing metric there, not another job's data.
            job_exists = any(
                Matcher.get_nested(doc, "jobName") == positive["jobName"]
                for doc in docs
            )
            if not job_exists:
                relaxed = _matching(
                    {k: v for k, v in positive.items() if k != "jobName"}
                )
                if relaxed:
                    self.logger.warning(
                        "Metric '%s': jobName '%s' matches no datapoints in %s; "
                        "including all jobs of the local run",
                        metric.get("name", "<unnamed>"), positive["jobName"],
                        self.results_dir,
                    )
                    return relaxed
        return matched

    # ------------------------------------------------------------------
    # Timestamp helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_timestamp(timestamp: Any) -> Optional[float]:
        """Parse a datapoint timestamp to epoch seconds; None if unparseable."""
        if timestamp is None or isinstance(timestamp, bool):
            return None
        if isinstance(timestamp, (int, float)):
            return float(timestamp)
        try:
            return pd.Timestamp(timestamp).timestamp()
        except (ValueError, TypeError):
            return None

    @classmethod
    def _timestamp_key(cls, doc: Dict[str, Any]) -> float:
        """Sort key for a datapoint; unparseable timestamps sort oldest."""
        return cls._parse_timestamp(doc.get("timestamp")) or 0.0

    @staticmethod
    def _iso_from_epoch(epoch_seconds: float) -> str:
        """Format epoch seconds as an ISO string (ES ``value_as_string`` shape)."""
        return datetime.fromtimestamp(epoch_seconds, tz=timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )

    # ------------------------------------------------------------------
    # Row builders
    # ------------------------------------------------------------------

    def local_std_row(
        self,
        metric: Dict[str, Any],
        metric_value_field: str,
        timestamp_field: str = "timestamp",
    ) -> Optional[Dict[str, Any]]:
        """Build the ES-doc-shaped row for a standard (non-agg) metric.

        Last matching datapoint by timestamp; the value is None when the
        datapoint lacks the field (the ES path yields NaN there too).
        Returns None when no datapoint matches the filters.
        """
        docs = self.filtered_datapoints(metric)
        if not docs:
            self.logger.warning(
                "Metric '%s': no matching datapoints in %s; column will be NaN",
                metric.get("name", "<unnamed>"), self.results_dir,
            )
            return None
        ordered = [
            (ts, doc)
            for ts, doc in (
                (self._parse_timestamp(d.get("timestamp")), d) for d in docs
            )
            if ts is not None
        ]
        if not ordered:
            self.logger.warning(
                "Metric '%s': no parseable timestamps in %s; column will be NaN",
                metric.get("name", "<unnamed>"), self.results_dir,
            )
            return None
        last = max(ordered, key=lambda pair: pair[0])[1]
        return {
            self.uuid_field: self.uuid,
            timestamp_field: last.get("timestamp"),
            metric_value_field: Matcher.get_nested(last, metric_value_field),
        }

    def local_agg_row(
        self,
        metric: Dict[str, Any],
        timestamp_field: str = "timestamp",
    ) -> Optional[Dict[str, Any]]:
        """Build the ES-doc-shaped row for an aggregation metric.

        Replicates the OpenSearch aggregation over all matching datapoints
        (avg/sum/max/min/count/percentiles) with the exact column naming
        ``Matcher.parse_batch_agg_results`` produces. Returns None when no
        datapoint matches the filters (or the agg config is unusable).
        """
        docs = self.filtered_datapoints(metric)
        if not docs:
            self.logger.warning(
                "Metric '%s': no matching datapoints in %s; column will be NaN",
                metric.get("name", "<unnamed>"), self.results_dir,
            )
            return None
        agg_cfg = metric["agg"]
        agg_type = agg_cfg["agg_type"]
        field = metric["metric_of_interest"]

        row: Dict[str, Any] = {self.uuid_field: self.uuid}
        timestamps = [
            ts
            for ts in (self._parse_timestamp(doc.get("timestamp")) for doc in docs)
            if ts is not None
        ]
        if timestamps:
            row[timestamp_field] = self._iso_from_epoch(
                sum(timestamps) / len(timestamps)
            )

        values = [
            value
            for doc in docs
            if (value := Matcher.get_nested(doc, field)) is not None
        ]

        if agg_type == "percentiles":
            percents = agg_cfg.get("percents") or []
            if not percents:
                self.logger.error(
                    "Metric '%s' has agg_type 'percentiles' but no 'percents' "
                    "list — skipping",
                    metric.get("name", "<unnamed>"),
                )
                return None
            if "target_percentile" in agg_cfg:
                target = float(agg_cfg["target_percentile"])
                key = f"{field}_{agg_type}_{str(target)}"
                if any(float(percent) == target for percent in percents):
                    row[key] = self._percentile(values, target)
                else:
                    row[key] = None
            else:
                for percent in percents:
                    key = f"{field}_{agg_type}_{str(float(percent))}"
                    row[key] = self._percentile(values, float(percent))
        elif agg_type == "count":
            row[f"{field}_{agg_type}"] = len(values)
        elif not values:
            row[f"{field}_{agg_type}"] = None
        elif agg_type == "avg":
            row[f"{field}_{agg_type}"] = float(sum(values) / len(values))
        elif agg_type == "sum":
            row[f"{field}_{agg_type}"] = float(sum(values))
        elif agg_type == "max":
            row[f"{field}_{agg_type}"] = float(max(values))
        elif agg_type == "min":
            row[f"{field}_{agg_type}"] = float(min(values))
        else:
            self.logger.error(
                "Metric '%s': unsupported local agg_type '%s'; column will be NaN",
                metric.get("name", "<unnamed>"), agg_type,
            )
            return None
        return row

    @staticmethod
    def _percentile(values: List[Any], percent: float) -> Optional[float]:
        """Linear-interpolation percentile (numpy); None for no values."""
        if not values:
            return None
        return float(np.percentile(values, percent))
