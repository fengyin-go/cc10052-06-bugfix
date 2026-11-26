"""领域服务注册表：通用资源路由按模块 key 分派到独立业务服务。"""
from __future__ import annotations

from app.services.base import BaseModuleService
from app.services.event_stream import EventStreamService
from app.services.exp_design import ExpDesignService
from app.services.variant_assign import VariantAssignService
from app.services.metric_catalog import MetricCatalogService
from app.services.metric_compute import MetricComputeService
from app.services.significance_test import SignificanceTestService
from app.services.attr_analysis import AttrAnalysisService
from app.services.cohort_builder import CohortBuilderService
from app.services.report_gen import ReportGenService
from app.services.report_dist import ReportDistService
from app.services.window_scheduler import WindowSchedulerService
from app.services.data_freshness import DataFreshnessService
from app.services.anomaly_metric import AnomalyMetricService
from app.services.exp_archive import ExpArchiveService
from app.services.sample_ratio import SampleRatioService
from app.services.aa_check import AaCheckService
from app.services.segment_slice import SegmentSliceService
from app.services.exposure_log import ExposureLogService
from app.services.conclusion_review import ConclusionReviewService
from app.services.metric_api import MetricApiService
from app.services.stop_receipt import StopReceiptService

SERVICES: dict[str, BaseModuleService] = {
    "event_stream": EventStreamService(),
    "exp_design": ExpDesignService(),
    "variant_assign": VariantAssignService(),
    "metric_catalog": MetricCatalogService(),
    "metric_compute": MetricComputeService(),
    "significance_test": SignificanceTestService(),
    "attr_analysis": AttrAnalysisService(),
    "cohort_builder": CohortBuilderService(),
    "report_gen": ReportGenService(),
    "report_dist": ReportDistService(),
    "window_scheduler": WindowSchedulerService(),
    "data_freshness": DataFreshnessService(),
    "anomaly_metric": AnomalyMetricService(),
    "exp_archive": ExpArchiveService(),
    "sample_ratio": SampleRatioService(),
    "aa_check": AaCheckService(),
    "segment_slice": SegmentSliceService(),
    "exposure_log": ExposureLogService(),
    "conclusion_review": ConclusionReviewService(),
    "metric_api": MetricApiService(),
}

# 回执查询服务用同一实例挂多个常见命名，兼容不同调用习惯。
_receipt_service = StopReceiptService()
for _alias in (
    "stop_receipt", "stop_receipts",
    "stop_dispatch_receipt", "stop_dispatch_receipts",
    "receipt", "receipts",
    "dispatch_receipt", "dispatch_receipts",
    "distribution_receipt",
):
    SERVICES[_alias] = _receipt_service


def service_for(module: str) -> BaseModuleService | None:
    return SERVICES.get(module)
