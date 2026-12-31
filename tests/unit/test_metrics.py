from __future__ import annotations

import unittest
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from xian.metrics import MetricsConfig, MetricsService, XianMetricsCollector


def test_metrics_parser_uses_its_config_defaults():
    @dataclass(frozen=True)
    class CustomMetricsConfig(MetricsConfig):
        enabled: bool = False
        host: str = "localhost"
        port: int = 9208
        bds_refresh_seconds: float = 7.0

    assert CustomMetricsConfig.from_runtime_settings({}) == CustomMetricsConfig()


class BdsMetricsRefreshTests(unittest.IsolatedAsyncioTestCase):
    async def test_refresh_uses_the_lightweight_monitoring_path(self):
        status = {"db_status": "ok", "height_lag": 2}
        app = SimpleNamespace(
            committed_block_meta=lambda: {"height": 10, "nanos": 123},
            bds=SimpleNamespace(get_monitoring_status=AsyncMock(return_value=status)),
        )
        service = MetricsService(app, MetricsConfig())

        await service._refresh_bds_status_once()

        app.bds.get_monitoring_status.assert_awaited_once_with(
            current_block_height=10, current_block_nanos=123
        )
        self.assertEqual(service.last_bds_status, status)
        self.assertTrue(service.last_bds_refresh_success)

    async def test_failed_refresh_does_not_make_cached_bds_metrics_look_fresh(self):
        read = AsyncMock(side_effect=[{"height_lag": 2}, TimeoutError(), {"height_lag": 0}])
        app = SimpleNamespace(
            chain_id="xian-local",
            bds_enabled=True,
            enable_tx_fee=True,
            committed_block_meta=lambda: {"height": 10, "nanos": 123},
            profiler=SimpleNamespace(snapshot=dict),
            bds=SimpleNamespace(get_monitoring_status=read),
        )
        service = MetricsService(app, MetricsConfig())
        sample = service.registry.get_sample_value

        with patch("xian.metrics.time", return_value=100):
            await service._refresh_bds_status_once()
        with patch("xian.metrics.time", return_value=160):
            await service._refresh_bds_status_once()
            self.assertEqual(sample("xian_bds_metric", {"field": "refresh_success"}), 0)
            self.assertEqual(sample("xian_bds_metric", {"field": "height_lag"}), 2)
            self.assertEqual(sample("xian_bds_metric", {"field": "refresh_age_seconds"}), 60)
            self.assertEqual(
                sample("xian_metrics_exporter", {"field": "bds_refresh_age_seconds"}), 60
            )
            await service._refresh_bds_status_once()
            self.assertEqual(sample("xian_bds_metric", {"field": "refresh_success"}), 1)
            self.assertEqual(sample("xian_bds_metric", {"field": "height_lag"}), 0)
            self.assertEqual(sample("xian_bds_metric", {"field": "refresh_age_seconds"}), 0)


class BdsMetricsCollectorTests(unittest.TestCase):
    def test_metrics_collector_exports_latest_block_metadata(
        self,
    ) -> None:
        app = SimpleNamespace(
            chain_id="xian-local",
            execution_mode="xian_vm_v2",
            execution_runtime=SimpleNamespace(mode="xian_vm_v2"),
            bds_enabled=False,
            enable_tx_fee=True,
            committed_block_meta=lambda: {"height": 129},
            profiler=SimpleNamespace(
                snapshot=lambda: {
                    "recent_blocks": [
                        {
                            "height": 129,
                            "tx_count": 8,
                            "duration_ms": 12.0,
                            "metrics": {},
                            "metadata": {
                                "state_patch_applied": True,
                                "parallel_enabled": True,
                            },
                        }
                    ],
                    "global_metrics": {},
                    "updated_at_unix_ns": 0,
                }
            ),
        )
        service = SimpleNamespace(
            app=app,
            config=SimpleNamespace(enabled=True),
            last_bds_status=None,
            last_bds_refresh_success=False,
            last_bds_refresh_age_seconds=None,
        )

        families = list(XianMetricsCollector(service).collect())
        samples = [sample for family in families for sample in getattr(family, "samples", [])]
        latest_metadata = {
            sample.labels["field"]: sample.value
            for sample in samples
            if sample.name == "xian_perf_latest_block_metadata"
        }

        self.assertEqual(latest_metadata, {"state_patch_applied": 1.0})

    def test_metrics_collector_exports_bds_recovery_fields(self) -> None:
        app = SimpleNamespace(
            chain_id="xian-local",
            execution_mode="xian_vm_v2",
            execution_runtime=SimpleNamespace(mode="xian_vm_v2"),
            bds_enabled=True,
            enable_tx_fee=True,
            committed_block_meta=lambda: {"height": 128},
            profiler=SimpleNamespace(
                snapshot=lambda: {
                    "recent_blocks": [],
                    "global_metrics": {},
                    "updated_at_unix_ns": 0,
                }
            ),
        )
        service = SimpleNamespace(
            app=app,
            config=SimpleNamespace(enabled=True),
            last_bds_status={
                "worker_running": True,
                "catchup_running": True,
                "index_ready": True,
                "queue_depth": 4,
                "queue_capacity": 16,
                "queue_utilization": 0.25,
                "spool_pending_count": 9,
                "spool_total_bytes": 4096,
                "storage": {
                    "filesystem_total_bytes": 1024,
                    "filesystem_used_bytes": 512,
                    "filesystem_free_bytes": 512,
                },
                "current_block_height": 128,
                "height_lag": 3,
                "catching_up": True,
                "db_status": "ok",
                "last_enqueue_error": {
                    "code": "pending_buffer_full",
                    "message": "queue full",
                },
                "alerts": [
                    {
                        "level": "warning",
                        "code": "spool_entries_high",
                        "message": "spool high",
                    }
                ],
                "indexed": {
                    "indexed_block_count": 127,
                    "indexed_height": 125,
                    "indexed_tx_count": 512,
                },
                "pool": {
                    "size": 8,
                    "idle": 3,
                    "in_use": 5,
                    "max_size": 10,
                    "min_size": 2,
                    "utilization": 0.5,
                },
            },
            last_bds_refresh_success=True,
            last_bds_refresh_age_seconds=4.5,
        )

        families = list(XianMetricsCollector(service).collect())
        samples = [sample for family in families for sample in getattr(family, "samples", [])]
        sample_by_name: dict[str, list] = {}
        for sample in samples:
            sample_by_name.setdefault(sample.name, []).append(sample)

        bds_info = sample_by_name["xian_bds_info"][0]
        self.assertEqual(bds_info.labels["enabled"], "true")
        self.assertEqual(bds_info.labels["db_status"], "ok")

        bds_metrics = {
            sample.labels["field"]: sample.value for sample in sample_by_name["xian_bds_metric"]
        }
        self.assertEqual(bds_metrics["enabled"], 1.0)
        self.assertEqual(bds_metrics["refresh_success"], 1.0)
        self.assertEqual(bds_metrics["refresh_age_seconds"], 4.5)
        self.assertEqual(bds_metrics["catchup_running"], 1.0)
        self.assertEqual(bds_metrics["catching_up"], 1.0)
        self.assertEqual(bds_metrics["db_ok"], 1.0)
        self.assertEqual(bds_metrics["alert_count"], 1.0)
        self.assertEqual(bds_metrics["index_ready"], 1.0)
        self.assertTrue(
            {
                "queue_depth",
                "queue_capacity",
                "queue_utilization",
                "last_enqueue_error_present",
            }.isdisjoint(bds_metrics)
        )
        self.assertEqual(bds_metrics["pool_size"], 8.0)
        self.assertEqual(bds_metrics["pool_idle"], 3.0)
        self.assertEqual(bds_metrics["pool_in_use"], 5.0)
        self.assertEqual(bds_metrics["pool_max_size"], 10.0)
        self.assertEqual(bds_metrics["pool_min_size"], 2.0)
        self.assertEqual(bds_metrics["pool_utilization"], 0.5)

        bds_alert = sample_by_name["xian_bds_alert"][0]
        self.assertEqual(bds_alert.labels["severity"], "warning")
        self.assertEqual(bds_alert.labels["kind"], "spool_entries_high")


if __name__ == "__main__":
    unittest.main()
