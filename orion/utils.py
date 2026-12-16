# pylint: disable=cyclic-import
# pylint: disable = line-too-long, too-many-arguments, consider-using-enumerate, broad-exception-caught, too-many-lines
"""
module for all utility functions orion uses
"""
# pylint: disable = import-error

import json
import math
import re
import urllib.parse
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from functools import reduce
from typing import List, Any, Dict, Tuple
import pandas as pd
import requests
from tabulate import tabulate

from orion.config import expand_group_by
from orion.kube_burner_results import KubeBurnerResults
from orion.matcher import Matcher
from orion.logger import SingletonLogger
from orion.constants import BATCH_METRIC_CHUNK_SIZE


class Utils:
    """
    Helper utils class
    """

    def __init__(self, uuid_field: str ="uuid", version_field: str ="ocpVersion"):
        """Instanciates utils class with uuid and version fields

        Args:
            uuid_field (str): key to find the uuid
            version_field (str): key to find the version
        """
        self.uuid_field = uuid_field
        self.version_field = version_field
        self.logger = SingletonLogger.get_logger("Orion")
        self._kube_burner_cache = {}

    def _get_kube_burner_loader(
        self, results_dir: str, uuid_field: str
    ) -> KubeBurnerResults:
        """Get (and cache) a KubeBurnerResults loader for a results folder.

        Cached per (dir, uuid_field) so the window-expansion re-run reuses
        the already-parsed folder. The run's uuid is derived from the folder
        itself (folder name, then datapoints).
        """
        key = (results_dir, uuid_field)
        if key not in self._kube_burner_cache:
            self._kube_burner_cache[key] = KubeBurnerResults(
                results_dir, uuid_field=uuid_field, logger=self.logger
            )
        return self._kube_burner_cache[key]

    # pylint: disable=too-many-locals
    def get_metric_data(
        self, uuids: List[str], metrics: Dict[str, Any], match: Matcher,
        test_threshold: int, timestamp_field: str="timestamp",
        kube_burner: KubeBurnerResults = None
    ) -> Tuple[List[pd.DataFrame], Dict[str, Any], List[str]]:
        """Gets details metrics based on metric yaml list

        Args:
            uuids (list): list of all uuids
            metrics (dict): metrics to gather data on
            match (Matcher): current matcher instance
            test_threshold (int): default threshold for metrics
            timestamp_field (str): field name for timestamps

        Returns:
            tuple: (dataframe_list, metrics_config, metadata_columns)
        """
        dataframe_list = []
        metrics_config = {}
        metadata_columns = []
        global_timestamp_field = timestamp_field

        agg_metrics = []
        std_metrics = []
        meta_by_name = {}
        config_errors = []

        seen_names = set()
        for metric in metrics:
            name = metric["name"]
            if name in seen_names:
                self.logger.warning(
                    "Duplicate metric name '%s' — skipping. "
                    "Each metric must have a unique name to avoid "
                    "column collisions in the merged dataframe.",
                    name,
                )
                continue
            seen_names.add(name)

            # Every key popped below is a member of RESERVED_METRIC_CONFIG_KEYS
            # (orion/config.py). Popping them keeps analysis settings out of the
            # metric dicts sent to OpenSearch and to the local kube-burner
            # loader, both of which treat every non-reserved key as a filter.
            # New analysis settings must be added to that constant (and here).
            labels = metric.pop("labels", None)
            direction = int(metric.pop("direction", 1))
            threshold = abs(int(metric.pop("threshold", test_threshold)))
            acceptable_range = metric.pop("acceptable_range", None)
            if acceptable_range is not None:
                acceptable_range = self._parse_acceptable_range(acceptable_range)
            ts = metric.pop("timestamp", global_timestamp_field)
            correlation = metric.pop("correlation", "")
            context = metric.pop("context", 5)
            dry_run = metric.pop("dry_run", False)
            if not isinstance(dry_run, bool):
                config_errors.append(
                    f"Metric '{name}' has dry_run={dry_run!r} "
                    f"(type {type(dry_run).__name__}), expected a boolean."
                )
                dry_run = False
            metric.pop("group_by", None)
            metric_type = metric.get("type")

            meta_by_name[metric["name"]] = {
                "labels": labels, "direction": direction, "threshold": threshold,
                "correlation": correlation, "context": context, "timestamp": ts,
                "type": metric_type, "acceptable_range": acceptable_range,
                "dry_run": dry_run,
            }

            if "agg" in metric:
                agg_metrics.append(metric)
            else:
                std_metrics.append(metric)

        for name, meta in meta_by_name.items():
            target = meta["correlation"]
            if target and target in meta_by_name and meta_by_name[target].get("dry_run", False):
                config_errors.append(
                    f"Metric '{name}' uses correlation '{target}', "
                    f"but '{target}' has dry_run enabled. "
                    f"Dry-run metrics cannot be used as correlation targets."
                )
        if config_errors:
            raise ValueError(
                "Metric configuration errors:\n  - " + "\n  - ".join(config_errors)
            )

        if agg_metrics:
            for ts_field, group in self._group_by_timestamp(agg_metrics, meta_by_name):
                self._process_agg_batch(
                    uuids, group, match, meta_by_name,
                    dataframe_list, metrics_config, ts_field,
                    metadata_columns, kube_burner
                )

        if std_metrics:
            for ts_field, group in self._group_by_timestamp(std_metrics, meta_by_name):
                self._process_std_batch(
                    uuids, group, match, meta_by_name,
                    dataframe_list, metrics_config, ts_field,
                    metadata_columns, kube_burner
                )

        return dataframe_list, metrics_config, metadata_columns

    def _restore_meta(self, metric, meta):
        """Re-attach popped metadata fields to metric dict."""
        metric["labels"] = meta["labels"]
        metric["direction"] = meta["direction"]
        metric["threshold"] = meta["threshold"]
        metric["acceptable_range"] = meta["acceptable_range"]
        metric["timestamp"] = meta["timestamp"]
        metric["correlation"] = meta["correlation"]
        metric["context"] = meta["context"]
        metric["dry_run"] = meta["dry_run"]

    @staticmethod
    def _parse_acceptable_range(value):
        """Normalize an acceptable range to an inclusive (minimum, maximum) tuple."""
        if isinstance(value, dict):
            if set(value) != {"min", "max"}:
                raise ValueError("acceptable_range must contain exactly 'min' and 'max'")
            bounds = (value["min"], value["max"])
        elif isinstance(value, (list, tuple)) and len(value) == 2:
            bounds = tuple(value)
        else:
            raise ValueError("acceptable_range must be [min, max] or {min: ..., max: ...}")

        try:
            minimum, maximum = (float(bound) for bound in bounds)
        except (TypeError, ValueError) as exc:
            raise ValueError("acceptable_range bounds must be numeric") from exc
        if not math.isfinite(minimum) or not math.isfinite(maximum):
            raise ValueError("acceptable_range bounds must be finite")
        if minimum > maximum:
            raise ValueError("acceptable_range minimum must not exceed maximum")
        return minimum, maximum

    @staticmethod
    def _group_by_timestamp(metrics, meta_by_name):
        """Group metrics by their timestamp field for correct batch queries."""
        groups = {}
        for metric in metrics:
            ts = meta_by_name[metric["name"]]["timestamp"]
            groups.setdefault(ts, []).append(metric)
        return groups.items()

    def _register_columns(self, col_names, metric, meta, metrics_config, metadata_columns):
        """Route column names to metrics_config or metadata_columns based on type."""
        if meta.get("type") == "metadata" and metadata_columns is not None:
            metadata_columns.extend(col_names)
        else:
            for col_name in col_names:
                metrics_config[col_name] = metric

    def _process_agg_batch(self, uuids, agg_metrics, match, meta_by_name,
                           dataframe_list, metrics_config, timestamp_field,
                           metadata_columns=None, kube_burner=None):
        """Batch aggregation metrics into chunked ES queries with fallback."""
        for i in range(0, len(agg_metrics), BATCH_METRIC_CHUNK_SIZE):
            chunk = agg_metrics[i:i + BATCH_METRIC_CHUNK_SIZE]
            try:
                self.logger.info(
                    "Batching aggregation metrics chunk %d-%d of %d",
                    i + 1, i + len(chunk), len(agg_metrics),
                )
                batch_results = (
                    match.get_agg_metrics_batch(uuids, chunk, timestamp_field)
                    if uuids
                    else {m["name"]: [] for m in chunk}
                )
                for metric in chunk:
                    name = metric["name"]
                    data = batch_results.get(name, [])
                    meta = meta_by_name[name]
                    try:
                        metric_df, col_names = self._build_agg_dataframe(
                            data, metric, match, meta["timestamp"],
                            kube_burner=kube_burner
                        )
                        dataframe_list.append(metric_df)
                        self._restore_meta(metric, meta)
                        self._register_columns(col_names, metric, meta, metrics_config, metadata_columns)
                    except Exception as e:
                        self.logger.error(
                            "Couldn't process batched agg metric %s", name, exc_info=e
                        )
                        self._restore_meta(metric, meta)
            except Exception as e:
                self.logger.warning(
                    "Batch aggregation chunk failed, falling back to single queries",
                    exc_info=e,
                )
                for metric in chunk:
                    name = metric["name"]
                    meta = meta_by_name[name]
                    try:
                        metric_df, col_names = self.process_aggregation_metric(
                            uuids, metric, match, meta["timestamp"],
                            kube_burner=kube_burner
                        )
                        dataframe_list.append(metric_df)
                        self._restore_meta(metric, meta)
                        self._register_columns(col_names, metric, meta, metrics_config, metadata_columns)
                    except Exception as e2:
                        self.logger.error("Couldn't get metric %s: %s", name, e2)
                        self._restore_meta(metric, meta)

    def _process_std_batch(self, uuids, std_metrics, match, meta_by_name,
                           dataframe_list, metrics_config, timestamp_field,
                           metadata_columns=None, kube_burner=None):
        """Batch standard metrics into chunked ES queries with fallback."""
        for i in range(0, len(std_metrics), BATCH_METRIC_CHUNK_SIZE):
            chunk = std_metrics[i:i + BATCH_METRIC_CHUNK_SIZE]
            try:
                self.logger.info(
                    "Batching standard metrics chunk %d-%d of %d",
                    i + 1, i + len(chunk), len(std_metrics),
                )
                batch_results = (
                    match.get_results_batch(uuids, chunk, timestamp_field)
                    if uuids
                    else {m["name"]: [] for m in chunk}
                )
                for metric in chunk:
                    name = metric["name"]
                    data = batch_results.get(name, [])
                    meta = meta_by_name[name]
                    try:
                        metric_df, single_name = self.process_standard_metric(
                            uuids, metric, match, metric["metric_of_interest"],
                            meta["timestamp"], preloaded_data=data,
                            kube_burner=kube_burner,
                        )
                        dataframe_list.append(metric_df)
                        self._restore_meta(metric, meta)
                        self._register_columns([single_name], metric, meta, metrics_config, metadata_columns)
                    except Exception as e:
                        self.logger.error(
                            "Couldn't process batched standard metric %s", name,
                            exc_info=e,
                        )
                        self._restore_meta(metric, meta)
            except Exception as e:
                self.logger.warning(
                    "Batch standard chunk failed, falling back to single queries",
                    exc_info=e,
                )
                for metric in chunk:
                    name = metric["name"]
                    meta = meta_by_name[name]
                    try:
                        metric_df, single_name = self.process_standard_metric(
                            uuids, metric, match, metric["metric_of_interest"],
                            meta["timestamp"],
                            kube_burner=kube_burner,
                        )
                        dataframe_list.append(metric_df)
                        self._restore_meta(metric, meta)
                        self._register_columns([single_name], metric, meta, metrics_config, metadata_columns)
                    except Exception as e2:
                        self.logger.error("Couldn't get metric %s: %s", name, e2)
                        self._restore_meta(metric, meta)

    @staticmethod
    def _get_agg_columns(data: List[Dict[str, Any]], aggregation_value: str, aggregation_type: str) -> List[str]:
        """Get aggregation column names from data, handling percentile multi-column case."""
        if aggregation_type == "percentiles":
            prefix = f"{aggregation_value}_{aggregation_type}_"
            return [k for k in data[0].keys() if k.startswith(prefix)] if data else []
        return [f"{aggregation_value}_{aggregation_type}"]

    @staticmethod
    def _build_agg_rename_map(
        agg_columns: List[str], metric_name: str, aggregation_value: str, aggregation_type: str
    ) -> Tuple[Dict[str, str], List[str]]:
        """Build rename mapping from raw agg columns to display names."""
        rename_map = {}
        names = []
        prefix = f"{aggregation_value}_{aggregation_type}_"
        for col in agg_columns:
            if aggregation_type == "percentiles":
                new_name = f"{metric_name}_{aggregation_type}_{col[len(prefix):]}"
            else:
                new_name = f"{metric_name}_{aggregation_type}"
            rename_map[col] = new_name
            names.append(new_name)
        return rename_map, names

    def _build_agg_dataframe(self, data, metric, match, timestamp_field="timestamp",
                             kube_burner=None):
        """Build a DataFrame from pre-fetched aggregation data.

        When a kube_burner loader is given, the local run's row (computed from
        the results folder) is appended so it becomes part of the series.
        """
        if kube_burner is not None:
            local_row = kube_burner.local_agg_row(metric, timestamp_field)
            if local_row is not None:
                data.append(local_row)
        aggregation_value = metric["metric_of_interest"]
        aggregation_type = metric["agg"]["agg_type"]

        agg_columns = self._get_agg_columns(data, aggregation_value, aggregation_type)
        all_columns = [self.uuid_field, timestamp_field] + agg_columns

        if not data:
            aggregated_df = pd.DataFrame(columns=all_columns)
        else:
            aggregated_df = match.convert_to_df(
                data, columns=all_columns, timestamp_field=timestamp_field
            )
            aggregated_df.loc[:, timestamp_field] = aggregated_df[timestamp_field].apply(
                self.standardize_timestamp
            )

        aggregated_df = aggregated_df.drop_duplicates(subset=[self.uuid_field], keep="first")

        rename_map, names = self._build_agg_rename_map(
            agg_columns, metric["name"], aggregation_value, aggregation_type
        )
        aggregated_df = aggregated_df.rename(columns=rename_map)
        if timestamp_field != "timestamp":
            aggregated_df = aggregated_df.rename(columns={timestamp_field: "timestamp"})

        return aggregated_df, names


    def process_aggregation_metric(
        self, uuids: List[str],  metric: Dict[str, Any], match: Matcher, timestamp_field: str="timestamp",
        kube_burner: KubeBurnerResults = None
    ) -> pd.DataFrame:
        """
        Method to get an aggregated dataframe for a given metric.

        Args:
            uuids (List[str]): List of UUIDs to include in the aggregation.
            metric (Dict[str, Any]): Metric configuration dictionary.
            match (Matcher): Matcher instance for query operations.
            timestamp_field (str, optional): Timestamp field to use. Defaults to "timestamp".
            kube_burner (KubeBurnerResults, optional): Local results loader; its
                row for this metric is appended to the fetched data.

        Returns:
            pd.DataFrame: Aggregated metric dataframe and list of metric column names.
        """
        self.logger.info("process_aggregation_metric")
        aggregated_metric_data = match.get_agg_metric_query(uuids, metric, timestamp_field)
        self.logger.debug("aggregated_metric_data %s", aggregated_metric_data)
        return self._build_agg_dataframe(
            aggregated_metric_data, metric, match, timestamp_field, kube_burner
        )

    def standardize_timestamp(self, timestamp: Any) -> str:
        """Method to standardize timestamp formats

        Args:
            timestamp Any: timestamp object with various formats

        Returns:
            str: standard timestamp in format %Y-%m-%dT%H:%M:%S
        """
        if timestamp is None:
            return timestamp
        # Handle int timestamps and numeric strings in seconds
        if isinstance(timestamp, int) or \
            (isinstance(timestamp, str) and timestamp.isnumeric()):
            dt = pd.to_datetime(int(timestamp), unit='s', utc=True)
        # Default to pd for float (millisec precision), ISO/RFC etc.
        else:
            dt = pd.to_datetime(timestamp, utc=True)
        return dt.replace(tzinfo=None).isoformat(timespec="seconds")

    def process_standard_metric(
        self,
        uuids: List[str],
        metric: Dict[str, Any],
        match: Matcher,
        metric_value_field: str,
        timestamp_field: str="timestamp",
        preloaded_data: List[Dict[Any, Any]] = None,
        kube_burner: KubeBurnerResults = None
    ) -> pd.DataFrame:
        """Method to get dataframe of standard metric

        Args:
            uuids (List[str]): _description_
            metric (Dict[str, Any]): _description_
            match (Matcher): _description_
            metric_value_field (str): _description_
            preloaded_data (list, optional): Pre-fetched data from batch query.

        Returns:
            pd.DataFrame: _description_
        """
        if preloaded_data is not None:
            standard_metric_data = preloaded_data
        else:
            standard_metric_data = match.get_results("", uuids, metric, timestamp_field=timestamp_field)
        if kube_burner is not None:
            local_row = kube_burner.local_std_row(
                metric, metric_value_field, timestamp_field
            )
            if local_row is not None:
                standard_metric_data.append(local_row)
        if len(standard_metric_data) == 0:
            standard_metric_df = pd.DataFrame(columns=[self.uuid_field, timestamp_field, metric_value_field])
        else:
            standard_metric_df = match.convert_to_df(
                standard_metric_data, columns=[self.uuid_field, timestamp_field, metric_value_field],
                timestamp_field=timestamp_field
            )
            standard_metric_df[timestamp_field] = standard_metric_df[timestamp_field].apply(self.standardize_timestamp)
        standard_metric_name = f"{metric['name']}_{metric_value_field}"
        standard_metric_df = standard_metric_df.rename(
            columns={metric_value_field: standard_metric_name}
        )
        if timestamp_field != "timestamp":
            standard_metric_df = standard_metric_df.rename(
                columns={timestamp_field: "timestamp"}
            )

        standard_metric_df = standard_metric_df.drop_duplicates()
        return standard_metric_df, standard_metric_name


    def extract_metadata_from_test(self, test: Dict[str, Any]) -> Dict[Any, Any]:
        """Gets metadata of the run from each test

        Args:
            test (dict): test dictionary

        Returns:
            dict: dictionary of the metadata
        """
        metadata = test["metadata"]
        if self.version_field in metadata:
            metadata[self.version_field] = str(metadata.get(self.version_field,""))
        self.logger.debug("metadata" + str(metadata))
        if "organization" in metadata and not metadata.get("organization"):
            del metadata["organization"]
            self.logger.info("organization is empty removed from metadata for it to not affect the matching process")
        if "repository" in metadata and not metadata.get("repository"):
            del metadata["repository"]
            self.logger.info("repository is empty removed from metadata for it to not affect the matching process")
        return metadata


    def filter_uuids_on_index(
        self,
        metadata: Dict[str, Any],
        benchmark_index: str,
        uuids: List[str],
        match: Matcher,
        baseline: str,
        filter_node_count: bool,
    ) -> List[str]:
        """returns the index to be used and runs as uuids

        Args:
            metadata (_type_): metadata from config
            uuids (_type_): uuids collected
            match (_type_): Matcher object

        Returns:
            _type_: index and uuids
        """
        if "jobName.keyword" in metadata:
            return uuids
        if "benchmark.keyword" in metadata:
            if metadata["benchmark.keyword"] in ["ingress-perf", "k8s-netperf"]:
                return uuids
            if baseline == "" and not filter_node_count and "kube-burner" in benchmark_index:
                runs = match.match_kube_burner(uuids)
                ids = match.filter_runs(runs, runs)
            else:
                ids = uuids
        else:
            ids = uuids
        return ids

    def get_version(self, uuids: List[str], match: Matcher, timestamp_field: str) -> dict:
        """Gets the version of the run from each test

        Args:
            uuids (List[str]): list of uuids to find version of
            match (Matcher): the fmatch instance
            timestamp_field (str): timestamp field in data
        """
        test = match.get_results("", uuids, {}, [self.version_field], timestamp_field=timestamp_field)
        if "." in self.version_field:
            return {
                run[self.uuid_field]: match.dotDictFind(run, self.version_field)
                for run in test
            }
        return {run[self.uuid_field]: run[self.version_field] for run in test}

    def get_build_meta(self, uuids: List[str], match: Matcher, timestamp_field: str):
        """Gets the build URL and build tag for each run

        Args:
            uuids (list): str list of uuid to find build meta of
            match: the fmatch instance
            timestamp_field (str): timestamp field in data

        Returns:
            dict: {uuid: {"buildUrl": ..., "buildTag": ...}}
        """
        test = match.get_results("", uuids, {}, ["buildUrl"], timestamp_field=timestamp_field)
        return {
            run[self.uuid_field]: {
                "buildUrl": run.get("buildUrl") or "N/A",
                "buildTag": run.get("buildTag") or run.get("build_tag") or "N/A",
            }
            for run in test
        }

    def map_prs_version(self, uuids: List[str], match: Matcher, ftimestamp: str="timestamp") -> Tuple[dict, Dict[str, List[str]]]:
        """
        Get list of PRs for OCP version and map it to UUID

        Args:
            uuids (List): List uuids
            match (Matcher): the matcher object
            ftimestamp (str): timestamp field

        Returns:
            A tuple of:
            dictionary of uuid as key and OCP version as value.
            dictionary of uuid as key and list of PRs for corresponding OCP build as values.

        """
        versions = self.get_version(uuids, match, ftimestamp)
        return (versions, {uuid : self.sippy_pr_search(version) for uuid, version in versions.items()})

    def process_test(
        self,
        test: Dict[str, Any],
        match: Matcher,
        options: Dict[str, Any],
        start_timestamp: datetime,
        inject_local_row: bool = False
    ) -> Tuple[pd.DataFrame, Dict[str, Any]]:
        """
        Process a test and get the data for the test

        Args:
            test (dict): test configuration
            match (Matcher): the matcher object
            options (dict): options for the run
            start_timestamp (datetime): start time for the run

        Returns:
            tuple: A tuple of a dataframe and a dictionary of metrics
        """
        self.logger.info("The test %s has started", test["name"])

        kube_burner = None
        if options.get("kube_burner_results") and inject_local_row:
            # Only the series that injects the local row (the periodic
            # worker) owns the folder. Initializing the loader in the pull
            # worker would switch its metadata source from the --uuid
            # lookup to the test config, silently changing which runs the
            # PR series selects even though no local row is added there.
            kube_burner = self._get_kube_burner_loader(
                options["kube_burner_results"], self.uuid_field
            )
            self.logger.info(
                "Using local kube-burner results from %s for uuid %s",
                options["kube_burner_results"], kube_burner.uuid,
            )
        local_uuid = kube_burner.uuid if kube_burner is not None else ""

        test_threshold=0
        if "threshold" in test:
            test_threshold=test["threshold"]
        timestamp_field = "timestamp"
        if "timestamp" in test:
            timestamp_field=test["timestamp"]
        # getting metadata
        if kube_burner is not None or options["uuid"] in ("", None):
            # local results mode (or no uuid given): metadata comes from the
            # test config — no ES metadata lookup
            metadata = self.extract_metadata_from_test(test)
        else:
            metadata = self.get_metadata_with_uuid(options["uuid"], match)
        # get uuids, buildUrls matching with the metadata

        # Parse since_date if provided
        since_date = None
        if options.get("since") and options["since"] != "":
            try:
                since_date = datetime.strptime(options["since"], "%Y-%m-%d")
            except ValueError:
                self.logger.warning("Invalid since date format: %s. Expected YYYY-MM-DD", options["since"])
        runs = match.get_uuid_by_metadata(
            metadata,
            lookback_date=start_timestamp,
            lookback_size=options["lookback_size"],
            timestamp_field=timestamp_field,
            additional_fields=options.get("display", []),
            since_date=since_date
        )
        uuids = list(set(run[self.uuid_field] for run in runs))
        build_meta = {
            run[self.uuid_field]: {
                "buildUrl": run.get("buildUrl") or "N/A",
                "buildTag": run.get("buildTag") or "N/A",
            }
            for run in runs
        }
        versions, prs = self.map_prs_version(uuids, match, timestamp_field)
        # get uuids if there is a baseline
        if options["baseline"] not in ("", None):
            uuids = [uuid for uuid in re.split(r" |,", options["baseline"]) if uuid]
            if options["uuid"]:
                uuids.append(options["uuid"])
            build_meta = self.get_build_meta(uuids, match, timestamp_field)
            versions, prs = self.map_prs_version(uuids, match, timestamp_field)
        elif not uuids:
            self.logger.info("No UUID present for given metadata")
            return None, None
        if kube_burner is not None:
            # local run metadata: version from the folder's jobSummary,
            # build metadata opportunistically from ci-index.json
            local_version = kube_burner.local_version(self.version_field)
            if local_version:
                versions.setdefault(local_uuid, local_version)
            build_meta.setdefault(local_uuid, kube_burner.local_build_meta())
        match.index = options.get("benchmark_index") or test.get("benchmark_index")

        uuids = self.filter_uuids_on_index(
            metadata,
            options["benchmark_index"],
            uuids,
            match,
            options["baseline"],
            options["node_count"],
        )
        if kube_burner is not None and inject_local_row:
            # local data wins: exclude the local uuid from the ES metric queries
            metric_uuids = [uuid for uuid in uuids if uuid != local_uuid]
            metric_kube_burner = kube_burner
        else:
            metric_uuids = uuids
            metric_kube_burner = None
        # expand groupBy metric templates using live OpenSearch data
        test["metrics"] = expand_group_by(
            test["metrics"], match, metric_uuids, self.logger
        )

        metrics = test["metrics"]
        dataframe_list, metrics_config, metadata_columns = self.get_metric_data(
            metric_uuids, metrics, match, test_threshold, timestamp_field,
            kube_burner=metric_kube_burner
        )
        test["metadata_columns"] = metadata_columns
        if not dataframe_list:
            return None, metrics_config
        if metric_kube_burner is not None and not any(
            local_uuid in set(df[self.uuid_field])
            for df in dataframe_list
            if self.uuid_field in df.columns
        ):
            # The local run is the run the operator asked to analyze. If no
            # configured metric produced a row for it, analyzing the matched
            # history alone would evaluate the wrong series — possibly
            # reporting a clean result without ever looking at the folder.
            self.logger.error(
                "Local run %s contributed no metric rows from %s: none of "
                "the configured metrics matched the folder. Refusing to "
                "analyze history alone.",
                local_uuid, options.get("kube_burner_results"),
            )
            return None, metrics_config

        uuid_timestamp_map = pd.DataFrame()
        for df in dataframe_list:
            if "timestamp" in df.columns:
                uuid_timestamp_map = pd.concat(
                    [uuid_timestamp_map, df[[self.uuid_field, "timestamp"]].drop_duplicates()]
                )
        uuid_timestamp_map = uuid_timestamp_map.drop_duplicates(subset=[self.uuid_field])

        for i, df in enumerate(dataframe_list):
            dataframe_list[i] = df.drop(columns=["timestamp"], errors="ignore")

        merged_df = reduce(
            lambda left, right: pd.merge(left, right, on=self.uuid_field, how="outer"),
            dataframe_list,
        )

        merged_df = merged_df.merge(uuid_timestamp_map, on=self.uuid_field, how="left")
        merged_df = merged_df.sort_values(by="timestamp")
        if (
            inject_local_row
            and local_uuid
            and options.get("kube_burner_position") != "timestamp"
        ):
            # The local run is the analyzed run: always the last point of
            # the series, even when the folder is older than the matched
            # history (its real timestamp is kept). --kube-burner-position
            # timestamp opts out: the sort above already places the local
            # row at its real chronological position.
            merged_df = pd.concat(
                [
                    merged_df[merged_df[self.uuid_field] != local_uuid],
                    merged_df[merged_df[self.uuid_field] == local_uuid],
                ],
                ignore_index=True,
            )

        if len(versions) > 0 :
            merged_df.loc[:, self.version_field] = merged_df[self.uuid_field].apply(
                lambda uuid: versions.get(uuid, "N/A")
            )

        # Add display field data if requested
        display_data = {run[self.uuid_field]: {field: (run.get(field) or "N/A") for field in options["display"]} for run in runs}
        if kube_burner is not None:
            # The local run has no OpenSearch metadata row to source display
            # fields from: fall back to the folder's ci-index.json build
            # metadata (e.g. the default buildUrl display column), the same
            # values the build_meta fill below and --convert-tinyurl use.
            display_data.setdefault(local_uuid, build_meta.get(local_uuid, {}))
        for field in options.get("display", []):
            merged_df.loc[:, field] = merged_df[self.uuid_field].apply(
                lambda uuid, f=field: display_data.get(uuid, {}).get(f) or "N/A"
            )

        # Add build metadata columns (buildUrl, buildTag) used by the viz hover tooltip
        if "buildUrl" not in merged_df.columns:
            merged_df.loc[:, "buildUrl"] = merged_df[self.uuid_field].apply(
                lambda uuid: build_meta.get(uuid, {}).get("buildUrl") or "N/A"
            )
        if "buildTag" not in merged_df.columns:
            merged_df.loc[:, "buildTag"] = merged_df[self.uuid_field].apply(
                lambda uuid: build_meta.get(uuid, {}).get("buildTag") or "N/A"
            )
        if options["convert_tinyurl"]:
            all_urls = {
                uuid: (build_meta.get(uuid, {}).get("buildUrl") or "N/A")
                for uuid in merged_df[self.uuid_field]
            }
            shortened = self.shorten_urls_batch(all_urls)
            merged_df.loc[:, "buildUrl"] = merged_df[self.uuid_field].apply(
                lambda uuid: shortened.get(
                    uuid, build_meta.get(uuid, {}).get("buildUrl") or "N/A"
                )
            )
        # Print PRs at the end, since they include commas and confuse other tools
        if len(prs) > 0:
            merged_df.loc[:, "prs"] = merged_df[self.uuid_field].apply(
                lambda uuid: prs.get(uuid, [])
            )

        merged_df = merged_df.reset_index(drop=True)
        # save the dataframe
        output_file_path = f"{options['save_data_path'].split('.')[0]}-{test['name']}.csv"
        match.save_results(merged_df, csv_file_path=output_file_path)
        return merged_df, metrics_config


    def shorten_urls_batch(self, urls_by_uuid: Dict[str, str]) -> Dict[str, str]:
        """Shorten all build URLs concurrently using TinyURL API directly.

        Args:
            urls_by_uuid: mapping of uuid to build URL

        Returns:
            mapping of uuid to shortened URL
        """
        unique_urls = set(urls_by_uuid.values())

        url_map = {}
        session = requests.Session()

        def _shorten(url: str) -> Tuple[str, str]:
            try:
                resp = session.get(
                    "https://tinyurl.com/api-create.php",
                    params={"url": url},
                    timeout=10,
                )
                resp.raise_for_status()
                short = resp.text.strip()
                return url, short or url
            except requests.RequestException as exc:
                self.logger.warning("TinyURL shortening failed for %s: %s", url, exc)
                return url, url

        with ThreadPoolExecutor(max_workers=min(20, len(unique_urls) or 1)) as pool:
            futures = {pool.submit(_shorten, u): u for u in unique_urls}
            for future in as_completed(futures):
                original, short = future.result()
                url_map[original] = short

        return {uuid: url_map.get(url, url) for uuid, url in urls_by_uuid.items()}


    def get_metadata_with_uuid(self, uuid: str, match: Matcher) -> Dict[Any, Any]:
        """Gets metadata of the run from each test

        Args:
            uuid (str): str of uuid ot find metadata of
            match: the fmatch instance


        Returns:
            dict: dictionary of the metadata
        """
        test = match.get_metadata_by_uuid(uuid)
        metadata = {
            "platform": "",
            "clusterType": "",
            "masterNodesCount": 0,
            "workerNodesCount": 0,
            "infraNodesCount": 0,
            "masterNodesType": "",
            "workerNodesType": "",
            "infraNodesType": "",
            "totalNodesCount": 0,
            self.version_field: "",
            "networkType": "",
            "ipsec": "",
            "fips": "",
            "encrypted": "",
            "publish": "",
            "computeArch": "",
            "controlPlaneArch": "",
        }
        for k, v in test.items():
            if k not in metadata:
                continue
            metadata[k] = v
        if "benchmark" in test:
            metadata["benchmark.keyword"] = test["benchmark"]
        if self.version_field in metadata:
            metadata[self.version_field] = str(metadata[self.version_field])

        # Remove any keys that have blank values
        no_blank_meta = {k: v for k, v in metadata.items() if v}
        self.logger.debug("No blank metadata dict: " + str(no_blank_meta))
        return no_blank_meta

    def sippy_pr_diff(self, base_version: str, new_version: str) -> List[str]:
        """Get diff between two versions in sippy
        Args:
            base_version (str): base version
            new_version (str): diff version
        Returns:
            list: list of PRs
        """
        base_url = "https://sippy.dptools.openshift.org/api/payloads/"
        filter_url = f"diff?fromPayload={base_version}&toPayload={new_version}"
        url = base_url + filter_url
        response = requests.get(url, timeout=30)
        if response.status_code != 200:
            self.logger.debug("Failed to get diff between %s and %s in sippy", base_version, new_version)
            return []
        return self.process_sippy_pr_list(response.json())

    def process_sippy_pr_list(self, pr_list: List[Dict[Any, Any]]) -> List[str]:
        """Process the list of PRs
        Args:
            pr_list (List[Dict[Any, Any]]): list of PRs
        Returns:
            List[str]: list of PR URLs
        """
        prs = list(dict.fromkeys(pr['url'] for pr in pr_list))
        return prs

    def sippy_pr_search(self, version: str) -> List[str]:
        """Search for PRs in sippy

        Args:
            version (str): version to search for
        Returns:
            List[str]: list of PRs
        """
        base_url = "https://sippy.dptools.openshift.org/api/releases/pull_requests"
        filter_dict = {
            "items": [
                {
                    "columnField": "release_tag",
                    "operatorValue": "equals",
                    "value": version
                }
            ]
        }
        params = {
            "filter": json.dumps(filter_dict),
            "sortField": "pull_request_id",
            "sort": "asc"
        }
        url = f"{base_url}?{urllib.parse.urlencode(params)}"
        response = requests.get(url, timeout=30)
        if response.status_code != 200:
            self.logger.debug("Failed to search for PRs in sippy for version %s", version)
            return []
        return self.process_sippy_pr_list(response.json())

# pylint: disable=too-many-locals
def json_to_junit(
    test_name: str,
    data_json: Dict[Any, Any],
    metrics_config: Dict[Any, Any],
    uuid_field: str,
    display_fields: List[str] = None,
    average: bool = False
) -> ET.Element:
    """Convert json to junit format

    Args:
        test_name (_type_): _description_
        data_json (_type_): _description_

    Returns:
        _type_: _description_
    """
    testsuite = ET.Element(
        "testsuite", name=f"{test_name} nightly compare"
    )
    failures_count = 0
    test_count = 0
    for metric, value in metrics_config.items():
        test_count += 1
        labels = value.get("labels") if isinstance(value, dict) else None
        label_string = " ".join(labels) if labels else ""
        if not average:
            testcase = ET.SubElement(
                testsuite,
                "testcase",
                name=f"{label_string} {metric} regression detection",
                timestamp=str(int(datetime.now().timestamp())),
            )
            if [
                run
                for run in data_json
                if not run["metrics"][metric]["percentage_change"] == 0
            ]:
                failures_count += 1
                failure = ET.SubElement(testcase, "failure")
                failure.text = (
                    "\n" + generate_tabular_output(data_json, metric_name=metric, uuid_field=uuid_field, display_fields=display_fields) + "\n"
                )
        else:
            data = json.loads(data_json)
            value = data.get(metric)
            testcase = ET.SubElement(
                testsuite,
                "testcase",
                name=f"{label_string} {metric} average",
                timestamp=str(int(datetime.now().timestamp())),
                value=str(value),
            )

    testsuite.set("failures", str(failures_count))
    testsuite.set("tests", str(test_count))
    return testsuite


def generate_tabular_output(data: list, metric_name: str, uuid_field: str = "uuid", display_fields: List[str] = None) -> str:
    """converts json to tabular format

    Args:
        data (list):data in json format
        metric_name (str): metric name
        uuid_field (str): field name for UUID
        display_field (str): optional metadata field to display as a column
    Returns:
        str: tabular form of data
    """
    records = []
    def create_record(record):
        base_record = {
            uuid_field: record[uuid_field],
            "timestamp": datetime.fromtimestamp(record["timestamp"], timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
            metric_name: record["metrics"][metric_name]["value"],
            "is_changepoint": record["metrics"][metric_name].get("is_changepoint", False),
            "percentage_change": f"{record['metrics'][metric_name]['percentage_change']:.2f}%",
        }
        conf = record["metrics"][metric_name].get("confidence")
        base_record["Confidence"] = conf.get("label", "") if conf else ""
        # Add metadata field if it exists in the record
        for display_field in display_fields:
            if display_field and display_field in record:
                base_record[display_field] = record[display_field]
        return base_record
    for i in range(0, len(data)):
        records.append(create_record(data[i]))

    df = pd.DataFrame(records).drop_duplicates().reset_index(drop=True)
    table = tabulate(df, headers="keys", tablefmt="psql")
    lines = table.split("\n")
    highlighted_lines = []
    if lines:
        highlighted_lines += lines[0:3]
    for i, line in enumerate(lines[3:-1]):
        if df["is_changepoint"][
            i
        ]:  # Offset by 3 to account for header and separator
            highlighted_line = f"{lines[i+3]} -- changepoint"
            highlighted_lines.append(highlighted_line)
        else:
            highlighted_lines.append(line)
    highlighted_lines.append(lines[-1])

    # Join the lines back into a single string
    highlighted_table = "\n".join(highlighted_lines)

    return highlighted_table


def get_subtracted_timestamp(time_duration: str, start_timestamp=datetime.now(timezone.utc)) -> datetime:
    """Get subtracted datetime from now

    Args:
        time_duration (str): time_gap in XdYh format

    Returns:
        datetime: return datetime of given timegap from now
    """
    logger = SingletonLogger.get_or_create_logger("Orion")
    reg_ex = re.match(r"^(?:(\d+)d)?(?:(\d+)h)?$", time_duration)
    if not reg_ex:
        logger.error("Wrong format for time duration, please provide in XdYh")
    days = int(reg_ex.group(1)) if reg_ex.group(1) else 0
    hours = int(reg_ex.group(2)) if reg_ex.group(2) else 0
    duration_to_subtract = timedelta(days=days, hours=hours)
    logger.info("Duration to subtract: %s", duration_to_subtract)
    if isinstance(start_timestamp, str):
        start_timestamp = datetime.strptime(start_timestamp, "%Y-%m-%d")
    logger.info("Start timestamp: %s", start_timestamp)
    current_time = start_timestamp
    timestamp_before = current_time - duration_to_subtract
    return timestamp_before
