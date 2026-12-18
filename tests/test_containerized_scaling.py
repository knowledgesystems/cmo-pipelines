"""Exercise the shared scaler with simulated Cloud API and replica responses."""

from functools import partial
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import requests

from dags import containerized_credentials, containerized_scaling as scaling


def scaling_config():
    targets = ["public", "triage", "containerized", "public_v7"]
    return {
        "database_identifier_list": targets,
        "database_to_clickhouse_service_map": {target: target for target in targets},
        "clickhouse_service_to_id_map": {target: "service-" + target for target in targets},
        "clickhouse_service_to_small_replica_count_map": dict.fromkeys(targets, 2),
        "clickhouse_service_to_large_replica_count_map": dict.fromkeys(targets, 2),
        "clickhouse_service_to_small_replica_memory_gb_map": dict.fromkeys(targets, 32),
        "clickhouse_service_to_large_replica_memory_gb_map": dict.fromkeys(targets, 48),
        "clickhouse_service_to_max_memory_query_url": dict.fromkeys(targets, "https://example.invalid/replicas"),
        "conf_map": {"api_key_id": "test-key", "api_key_secret": "test-secret",
                     "organization_id": "test-org", "clickhouse_cloud_api_base_url": "https://example.invalid"},
    }


def replicas(*hosts, memory_gb=48):
    rows = [{"host": host, "value": str(memory_gb * 1024 ** 3)} for host in hosts]
    return Mock(ok=True, json=Mock(return_value={"data": rows}))


def cloud(size):
    service = dict(numReplicas=2, minReplicaMemoryGb=size, maxReplicaMemoryGb=size, state="running")
    return Mock(json=Mock(return_value={"result": service}))


def cluster(*hosts):
    return Mock(status_code=200, text="".join(json.dumps({"host": host}) + "\n" for host in hosts))


class ScalingTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.config_path = Path(temporary.name) / "scaling.json"
        self.config = scaling_config()
        self.config_path.write_text(json.dumps(self.config))
        self.enterContext(patch.object(containerized_credentials, "CREDS_DIR", temporary.name))
        for target in self.config["database_identifier_list"]:
            filename = ("manage_triage_clickhouse_database_update_tools.properties"
                        if target == "triage" else f"{target}.manage.properties")
            (Path(temporary.name) / filename).write_text(
                f"clickhouse_server_host_name={target}.invalid\n"
                "clickhouse_server_username=probe-user\n"
                "clickhouse_server_password=probe-password\n"
            )
        config_patch = patch.object(scaling, "CONFIG", self.config_path)
        config_patch.start()
        self.addCleanup(config_patch.stop)
        self.scaler = runpy.run_path(str(scaling.SCALER))

    def test_each_target_scales_its_explicit_service_and_returns_to_small_size(self):
        # GIVEN each target has an explicit Cloud service mapping
        for target in self.config["database_identifier_list"]:
            with self.subTest(target=target):
                plan = scaling.prepare_scaling(target)
                small, large = replicas("a", "b", memory_gb=28), replicas("c", "d", memory_gb=43)
                snapshots = [cloud(32), small, large, large, large, cloud(48),
                             cloud(48), large, large, small, replicas("a", memory_gb=28),
                             small, small, small, cloud(32)]
                with patch("requests.patch") as update, patch("requests.get", side_effect=snapshots), \
                        patch("requests.post", side_effect=[cluster("d", "c")] * 3 + [cluster("a", "b")] * 4) as sql, \
                        patch("time.sleep"), self.assertLogs(level="INFO") as logs:
                    # WHEN the DAG scales up, then cleans up
                    scaling.scale(plan, large=True)
                    scaling.scale(plan, large=False)

                # THEN all three readiness polls precede a return to the small size
                self.assertEqual(len(logs.output), 4)
                for line, phase, size, host in zip(logs.output,
                        ["before scale-up", "after scale-up", "before scale-down", "after scale-down"],
                        [32, 48, 48, 32], ["a=28.00", "c=43.00", "c=43.00", "a=28.00"]):
                    self.assertIn(phase, line)
                    self.assertIn(f"2 replicas, {size} GiB", line)
                    self.assertIn(host, line)
                    self.assertNotIn("test-secret", line)
                self.assertEqual(update.call_count, 2)
                self.assertTrue(all(call.args[0].endswith(f"/service-{target}/replicaScaling")
                                    for call in update.call_args_list))
                self.assertEqual([call.kwargs["json"]["minReplicaMemoryGb"] for call in update.call_args_list], [48, 32])
                self.assertNotIn("test-secret", json.dumps(plan))
                self.assertNotIn("probe-password", json.dumps(plan) + str(logs.output))
                self.assertEqual(sql.call_count, 7)
                for call in sql.call_args_list:
                    self.assertEqual(call.args[0], f"https://{target}.invalid:8443/")
                    self.assertEqual(call.kwargs["auth"], ("probe-user", "probe-password"))
                    self.assertIn("clusterAllReplicas('default', system.one)", call.kwargs["data"])
                    self.assertIn("skip_unavailable_shards=0", call.kwargs["data"])

    def test_missing_target_mapping_fails_before_any_api_call(self):
        # GIVEN a legacy config without the preview target
        del self.config["database_to_clickhouse_service_map"]["public_v7"]
        self.config_path.write_text(json.dumps(self.config))

        # WHEN / THEN preview preparation fails rather than resizing Public
        with patch("requests.patch") as update, self.assertRaisesRegex(RuntimeError, "public_v7 is not defined"):
            scaling.prepare_scaling("public_v7")
        update.assert_not_called()

    def test_changed_configuration_cannot_redirect_cleanup(self):
        # GIVEN scale-up was prepared for one service
        plan = scaling.prepare_scaling("public")
        self.config["clickhouse_service_to_id_map"]["public"] = "different-service"
        self.config_path.write_text(json.dumps(self.config))

        # WHEN / THEN cleanup refuses to modify the replacement service
        with patch("requests.patch") as update, self.assertRaisesRegex(RuntimeError, "configuration changed"):
            scaling.scale(plan, large=False)
        update.assert_not_called()

    def test_partial_or_unstable_replicas_delay_import_readiness(self):
        # GIVEN incomplete responses, a connection error, and a replaced replica
        responses = [cloud(32), replicas("a", "b", memory_gb=28),
                     replicas("a"), replicas(), replicas("a", "a"),
                     replicas("a", "b", memory_gb=32), requests.ConnectionError(),
                     replicas("a", "b"), replicas("a", "c"), replicas("a", "c"), replicas("a", "c"), cloud(48)]
        plan = scaling.prepare_scaling("public")

        # WHEN scaling waits for readiness
        with patch("requests.patch"), patch("requests.get", side_effect=responses) as query, patch("time.sleep"), \
                patch("requests.post", side_effect=[cluster("a", "b")] + [cluster("a", "c")] * 3):
            scaling.scale(plan, large=True)

        # THEN readiness requires three polls of the same complete replica set
        self.assertEqual(query.call_count, len(responses))

    def test_retiring_host_resets_readiness_even_after_two_successful_polls(self):
        # GIVEN both new replicas answer before ClickHouse reports a retiring host's failure
        partial = cluster("a", "b")
        partial.text += '{"exception":"Connection refused"}\n'
        healthy = cluster("a", "b")
        plan = scaling.prepare_scaling("public")
        for large, size in [(True, 48), (False, 32)]:
            with self.subTest(large=large):
                memory = replicas("a", "b", memory_gb=size)
                readings = [cloud(size), memory] + [memory] * 6 + [cloud(size)]
                answers = [healthy, healthy, partial, healthy, healthy, healthy]

                # WHEN the DAG waits for the resize
                with patch("requests.patch") as resize, patch("requests.get", side_effect=readings), \
                        patch("requests.post", side_effect=answers) as sql, patch("time.sleep"):
                    scaling.scale(plan, large=large)

                # THEN it waits for three fresh successes without repeating the resize
                self.assertEqual(sql.call_count, 6)
                resize.assert_called_once()

    def test_cluster_must_return_exactly_one_row_per_memory_host(self):
        # GIVEN Cloud reports two correctly sized replicas
        hosts = {"a", "b"}

        # WHEN the SQL response is partial, stale, duplicated, extended or truncated
        for response in (cluster("a"), cluster("a", "old"), cluster("a", "a"),
                         cluster("a", "b", "old"), Mock(status_code=200, text='{"host":')):
            with self.subTest(response=response.text), patch("requests.post", return_value=response):
                # THEN the response cannot confirm readiness
                self.assertFalse(scaling._check_cluster("public", hosts, timeout=5))

    def test_sql_failure_exhausts_the_same_deadline_even_with_correct_memory(self):
        # GIVEN the memory query always succeeds and the cluster query always fails
        args = SimpleNamespace(database="public", large=True, small=False, max_wait_seconds=25)
        now = [0]
        failure = Mock(status_code=500, text="sensitive details")
        with patch("requests.patch") as resize, patch("requests.get", return_value=replicas("a", "b")), \
                patch("requests.post", side_effect=[requests.Timeout(), requests.ConnectionError(), failure]) as sql, \
                patch("time.monotonic", side_effect=lambda: now[0]), \
                patch("time.sleep", side_effect=lambda seconds: now.__setitem__(0, now[0] + seconds)), \
                self.assertLogs(level="WARNING") as logs:
            # WHEN / THEN the SQL retries use only the remaining time
            with self.assertRaisesRegex(RuntimeError, "not ready within 25s"):
                self.scaler["scale_service"](self.config, args, check_cluster=partial(scaling._check_cluster, "public"))

        self.assertEqual([call.kwargs["timeout"] for call in sql.call_args_list], [25, 15, 5])
        self.assertNotIn("sensitive details", str(logs.output))
        resize.assert_called_once()

    def test_incomplete_memory_response_never_counts_as_ready(self):
        # GIVEN two rows followed by a ClickHouse error in the saved memory query
        response = replicas("a", "b")
        response.json.return_value["exception"] = "Connection refused"
        args = SimpleNamespace(database="public")

        # WHEN the scaler checks capacity
        with patch("requests.get", return_value=response):
            rows = self.scaler["replica_memory"](self.config, args, timeout=5)

        # THEN neither partial result can satisfy a poll
        self.assertEqual(rows, [])

    def test_lost_sql_credentials_do_not_prevent_requesting_scale_down(self):
        # GIVEN the management file disappeared after preparation
        plan = scaling.prepare_scaling("public")
        (self.config_path.parent / "public.manage.properties").unlink()
        small = replicas("a", "b", memory_gb=32)

        # WHEN cleanup attempts to verify the smaller replicas
        with patch("requests.patch") as resize, patch("requests.get", side_effect=[cloud(48), small, small]), \
                self.assertRaises(FileNotFoundError):
            scaling.scale(plan, large=False)

        # THEN the restore request was sent and Airflow can retry verification
        self.assertEqual(resize.call_args.kwargs["json"]["minReplicaMemoryGb"], 32)

    def test_readiness_deadline_fails_even_when_cloud_accepted_scaling(self):
        # GIVEN Cloud accepts resizing but a replica never becomes ready
        now = [0]
        args = SimpleNamespace(database="public", large=True, small=False, max_wait_seconds=20)
        with patch("requests.patch") as update, patch("requests.get", return_value=replicas("a")), \
                patch("time.monotonic", side_effect=lambda: now[0]), \
                patch("time.sleep", side_effect=lambda seconds: now.__setitem__(0, now[0] + seconds)):
            # WHEN / THEN the scaler fails instead of starting an import
            with self.assertRaisesRegex(RuntimeError, "not ready within 20s"):
                self.scaler["scale_service"](self.config, args)
        update.assert_called_once()

    def test_failed_scale_down_is_reported_for_airflow_to_retry(self):
        # GIVEN the cleanup API refuses the request
        plan = scaling.prepare_scaling("public")
        response = Mock()
        response.raise_for_status.side_effect = requests.HTTPError("503")

        # WHEN / THEN cleanup fails visibly
        with patch("requests.get", side_effect=requests.Timeout), \
                patch("requests.patch", return_value=response), self.assertRaises(requests.HTTPError):
            scaling.scale(plan, large=False)

    def test_scale_down_fails_if_cloud_accepts_but_replicas_stay_large(self):
        # GIVEN Cloud accepts the smaller size and both hosts still have the large settings
        plan = scaling.prepare_scaling("public")
        with patch("requests.patch") as update, patch("requests.get", side_effect=[
                cloud(48), replicas("a", "b"), replicas("a", "b")]), \
                patch("time.monotonic", side_effect=[0, 0, 900, 900]), patch("time.sleep"):
            # WHEN / THEN cleanup times out so Airflow can retry it
            with self.assertRaisesRegex(RuntimeError, "not ready within"):
                scaling.scale(plan, large=False)
        update.assert_called_once()

    def test_validation_or_transfer_only_runs_do_not_need_scaling(self):
        # GIVEN both heavy stages are disabled
        params = {"skip_tasks": sorted(scaling.HEAVY_TASKS)}

        # WHEN / THEN validation or traffic transfer does not require resizing
        self.assertFalse(scaling.scaling_needed(params))
        self.assertTrue(scaling.scaling_needed({"skip_tasks": ["import_into_standby_database"]}))


if __name__ == "__main__":
    unittest.main()
