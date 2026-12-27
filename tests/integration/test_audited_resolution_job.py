"""Audited JobExecutor integration: DAG, paired memo, cache and row-linked reports."""

import sqlite3
from collections.abc import Mapping
from pathlib import Path
from unittest.mock import Mock

import pytest
from tests.support.http import StubJsonTransport
from tests.support.wikidata import entity_statement

from ai_data_enrichment.domain.capability import Identifier
from ai_data_enrichment.domain.enrichment_plan import (
    ColumnReference,
    EnrichmentPlan,
    InputReference,
    OutputMapping,
    PlanStep,
    StepOutputReference,
)
from ai_data_enrichment.execution.job_executor import JobExecutor
from ai_data_enrichment.execution.job_models import (
    InputRecord,
    JobExecutionPolicy,
    JobExecutionResult,
)
from ai_data_enrichment.execution.models import EntityRef, GeoPoint, Quantity, RuntimeValue
from ai_data_enrichment.providers.geodesic import GeodesicDistanceHandler
from ai_data_enrichment.providers.http_transport import JsonTransport
from ai_data_enrichment.providers.open_meteo import OpenMeteoGeocodingHandler
from ai_data_enrichment.providers.open_meteo_resolution import OpenMeteoResolutionService
from ai_data_enrichment.providers.request_policy import (
    ProviderRequestPolicy,
    ProviderRequestSession,
)
from ai_data_enrichment.providers.wikidata import (
    WikidataElevationHandler,
    WikidataMountainResolver,
)
from ai_data_enrichment.providers.wikidata_resolution import WikidataMountainResolutionService
from ai_data_enrichment.resolution.models import ResolutionJobReport, ResolutionPolicy
from ai_data_enrichment.resolution.sqlite_cache import SQLiteResolutionCache


def _locations() -> list[dict[str, object]]:
    return [
        {
            "id": 2950159,
            "name": "Berlin",
            "country_code": "DE",
            "admin1": "State of Berlin",
            "feature_code": "PPLC",
            "population": 3500000,
            "latitude": 52.52437,
            "longitude": 13.41053,
        },
        {
            "id": 2950158,
            "name": "Berlin",
            "country_code": "DE",
            "admin1": "Schleswig-Holstein",
            "feature_code": "PPL",
            "latitude": 54.033,
            "longitude": 10.45,
        },
    ]


def _plan(*, region: bool = False) -> EnrichmentPlan:
    refs: dict[Identifier, InputReference] = {
        "city": ColumnReference(kind="column", name="City"),
        "country": ColumnReference(kind="column", name="Country"),
    }
    if region:
        refs["administrative_area"] = ColumnReference(kind="column", name="Bundesland")
    return EnrichmentPlan(
        version="1.0",
        steps=[
            PlanStep(
                id="geocode",
                capability="geocode",
                inputs=refs,
                parameters={},
            ),
            PlanStep(
                id="zero_distance",
                capability="geodesic_distance",
                inputs={
                    "point_a": StepOutputReference(kind="step_output", step_id="geocode"),
                    "point_b": StepOutputReference(kind="step_output", step_id="geocode"),
                },
                parameters={"unit": "km"},
            ),
        ],
        outputs=[
            OutputMapping(
                step_id="zero_distance",
                value_field="value",
                target_column="DistanceKm",
            )
        ],
        assumptions=[],
    )


def _policy(*, version: str = "1", strict: bool = False) -> ResolutionPolicy:
    return ResolutionPolicy(
        policy_id="strict_geo" if strict else "ranked_geo",
        version=version,
        strategy="strict" if strict else "ranked",
        auto_accept_ranked=not strict,
        prefer_prominent=not strict,
    )


def _job(
    transport: StubJsonTransport,
    *,
    policy: ResolutionPolicy | None = None,
    persistent_cache: SQLiteResolutionCache | None = None,
    config: str = "geo-v1",
    provider_version: str = "openmeteo-v1",
    memoize: bool = True,
    memoize_local: bool = False,
    max_memoized_results: int = 1000,
    request_session: ProviderRequestSession | None = None,
    keep_unresolved: bool = False,
    service_transport: JsonTransport | None = None,
) -> JobExecutor:
    return JobExecutor(
        handlers={
            "geocode": OpenMeteoGeocodingHandler(transport),
            "geodesic_distance": GeodesicDistanceHandler(),
        },
        selected_providers={"geocode": "open-meteo", "geodesic_distance": "local"},
        configuration_ids={"geocode": config, "geodesic_distance": "hav-v1"},
        capability_versions={"geocode": "1.2"},
        provider_versions={"geocode": provider_version},
        policy=JobExecutionPolicy(
            max_rows=1000,
            batch_size=33,
            max_memoized_results=max_memoized_results,
            memoizable_providers=frozenset(
                ({("geocode", "open-meteo")} if memoize else set())
                | ({("geodesic_distance", "local")} if memoize_local else set())
            ),
            persistent_cache_ttls=(
                {("geocode", "open-meteo"): 120.0}
                if persistent_cache is not None and memoize
                else {}
            ),
            kept_unresolved=(
                frozenset({("geocode", "open-meteo")}) if keep_unresolved else frozenset()
            ),
        ),
        resolution_services={"geocode": OpenMeteoResolutionService(service_transport or transport)},
        resolution_policies={"geocode": policy or _policy()},
        resolution_cache=persistent_cache,
        request_session=request_session,
    )


def _record(i: int, *, state: str | None = None) -> InputRecord:
    values: dict[str, RuntimeValue | None] = {"City": "Berlin", "Country": "Germany"}
    if state is not None:
        values["Bundesland"] = state
    return InputRecord(record_id=f"row-{i}", values=values)


def test_ranked_job_has_audited_capital_selection_and_downstream_dependency() -> None:
    transport = StubJsonTransport({"results": _locations()})
    result = _job(transport).execute(
        _plan(),
        [_record(1), _record(2)],
        job_id="job-Berlin-1",
    )
    assert result.metrics.total_rows == 2
    assert result.metrics.successful_rows == 2
    assert result.metrics.logical_operations == 4
    assert result.metrics.executed_handler_calls == 3
    assert result.metrics.reused_operations == 1
    assert len(transport.requests) == 1
    assert result.resolution_report is not None
    assert result.resolution_report.status == "completed"
    assert len(result.resolution_report.operations) == 1
    audited = result.resolution_report.operations[0]
    assert audited.report.decision.status == "auto_resolved"
    assert audited.report.decision.selected is not None
    assert audited.report.decision.selected.entity_id == "2950159"
    assert len(audited.report.candidate_set.candidates) == 2
    assert {(x.record_id, x.step_id) for x in audited.record_links} == {
        ("row-1", "geocode"),
        ("row-2", "geocode"),
    }
    assert all(
        rec.row_result.steps[0].result.value
        == GeoPoint(latitude=52.52437, longitude=13.41053, population=3500000)
        for rec in result.records
    )
    assert all(rec.row_result.steps[1].result.status == "success" for rec in result.records)
    assert (
        ResolutionJobReport.model_validate_json(result.resolution_report.model_dump_json())
        == result.resolution_report
    )


def test_strict_ambiguity_is_grouped_but_not_cached_as_success() -> None:
    transport = StubJsonTransport({"results": _locations()})
    result = _job(transport, policy=_policy(strict=True)).execute(
        _plan(),
        [_record(1), _record(2), _record(3)],
    )
    assert result.metrics.failed_rows == 3
    assert result.metrics.executed_handler_calls == 3
    assert result.metrics.reused_operations == 0
    assert len(transport.requests) == 3
    assert all(
        r.row_result.steps[1].result.error_code == "DEPENDENCY_FAILED" for r in result.records
    )
    assert result.resolution_report is not None
    assert result.resolution_report.status == "awaiting_review"
    assert len(result.resolution_report.operations) == 1
    assert len(result.resolution_report.operations[0].record_links) == 3
    assert result.resolution_report.operations[0].report.decision.status == "needs_review"


def _rows_and_report(result: JobExecutionResult) -> tuple[object, object]:
    assert result.resolution_report is not None
    return (
        [(record.record_id, record.row_result) for record in result.records],
        result.resolution_report.model_dump(mode="json"),
    )


def test_a_repeated_ambiguous_name_asks_once_and_keeps_the_review_item_and_report() -> None:
    rows = [_record(i) for i in range(1, 6)]
    before_transport = StubJsonTransport({"results": _locations()})
    before = _job(before_transport, policy=_policy(strict=True)).execute(
        _plan(), rows, job_id="job-1"
    )
    transport = StubJsonTransport({"results": _locations()})
    kept = _job(transport, policy=_policy(strict=True), keep_unresolved=True).execute(
        _plan(), rows, job_id="job-1"
    )

    assert (len(before_transport.requests), len(transport.requests)) == (5, 1)
    assert kept.metrics.executed_handler_calls == 1
    assert kept.metrics.reused_operations == 4
    assert kept.metrics.logical_operations == before.metrics.logical_operations == 5
    assert kept.metrics.failed_rows == 5
    # One review item, linked from every row, with the full candidate set.
    assert kept.resolution_report is not None
    assert kept.resolution_report.status == "awaiting_review"
    (item,) = kept.resolution_report.operations
    assert item.report.decision.status == "needs_review"
    assert len(item.report.candidate_set.candidates) == 2
    assert [(link.record_id, link.step_id) for link in item.record_links] == [
        (f"row-{i}", "geocode") for i in range(1, 6)
    ]
    assert all(r.row_result.steps[0].result.error_code == "AMBIGUOUS" for r in kept.records)
    # Rows, report and audit are what they were when every row asked the source.
    assert _rows_and_report(kept) == _rows_and_report(before)


def test_a_repeated_name_the_source_does_not_know_asks_once() -> None:
    rows = [_record(i) for i in range(1, 5)]
    before_transport = StubJsonTransport({"results": []})
    before = _job(before_transport).execute(_plan(), rows, job_id="job-1")
    transport = StubJsonTransport({"results": []})
    kept = _job(transport, keep_unresolved=True).execute(_plan(), rows, job_id="job-1")

    assert (len(before_transport.requests), len(transport.requests)) == (4, 1)
    assert kept.metrics.executed_handler_calls == 1
    assert kept.metrics.reused_operations == 3
    assert all(r.row_result.steps[0].result.error_code == "NOT_FOUND" for r in kept.records)
    assert kept.resolution_report is not None
    (item,) = kept.resolution_report.operations
    assert item.report.decision.status == "unresolved"
    assert len(item.record_links) == 4
    assert _rows_and_report(kept) == _rows_and_report(before)


def test_a_provider_error_is_asked_again_on_every_row_even_when_answers_are_kept() -> None:
    transport = StubJsonTransport({}, error=OSError("connection reset"))
    result = _job(transport, policy=_policy(strict=True), keep_unresolved=True).execute(
        _plan(), [_record(i) for i in range(1, 5)]
    )
    assert len(transport.requests) == 4
    assert result.metrics.executed_handler_calls == 4
    assert result.metrics.reused_operations == 0
    assert result.metrics.memoized_results == 0
    assert all(r.row_result.steps[0].result.error_code == "PROVIDER_ERROR" for r in result.records)
    assert result.resolution_report is not None
    assert result.resolution_report.status == "failed"

    # A passing error does not stand in for the answer: the next row asks, and the
    # answer it gets is the one the remaining rows share.
    transport.error = None
    transport.payload = {"results": _locations()}
    failing = _FailFirst(transport)
    job = _job(
        transport, policy=_policy(strict=True), keep_unresolved=True, service_transport=failing
    )
    mixed = job.execute(_plan(), [_record(i) for i in range(1, 5)])
    assert [r.row_result.steps[0].result.error_code for r in mixed.records] == [
        "PROVIDER_ERROR",
        "AMBIGUOUS",
        "AMBIGUOUS",
        "AMBIGUOUS",
    ]
    assert failing.calls == 2
    assert mixed.metrics.reused_operations == 2


class _FailFirst:
    """Fail the first request, then answer from the wrapped transport."""

    def __init__(self, transport: StubJsonTransport) -> None:
        self._transport = transport
        self.calls = 0

    def get_json(self, *, url: str, params: Mapping[str, str], timeout_seconds: float) -> object:
        self.calls += 1
        if self.calls == 1:
            raise OSError("connection reset")
        return self._transport.get_json(url=url, params=params, timeout_seconds=timeout_seconds)


@pytest.mark.parametrize(
    ("payload", "strict", "code"),
    [({"results": _locations()}, True, "AMBIGUOUS"), ({"results": []}, False, "NOT_FOUND")],
)
def test_unresolved_answers_are_not_written_to_the_paired_sqlite_cache(
    tmp_path: Path, payload: dict[str, object], strict: bool, code: str
) -> None:
    path = tmp_path / "audited.db"
    transport = StubJsonTransport(payload)
    with SQLiteResolutionCache(path) as cache:
        for job_number in (1, 2):
            result = _job(
                transport,
                policy=_policy(strict=strict),
                persistent_cache=cache,
                keep_unresolved=True,
            ).execute(_plan(), [_record(1), _record(2), _record(3)], job_id=f"job-{job_number}")
            assert all(r.row_result.steps[0].result.error_code == code for r in result.records)
            assert result.metrics.persistent_cache_writes == 0
            assert result.metrics.persistent_cache_hits == 0
            assert result.metrics.reused_operations == 2
            # One request per job: the second job found nothing kept.
            assert len(transport.requests) == job_number
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM resolution_cache").fetchone() == (0,)


def test_1000_rows_preserve_two_region_decisions_and_source_provenance() -> None:
    transport = StubJsonTransport({"results": _locations()})
    rows = [_record(i, state="Berlin" if i % 2 == 0 else "Schleswig-Holstein") for i in range(1000)]
    result = _job(transport).execute(_plan(region=True), rows, job_id="bench-1000")
    assert result.metrics.successful_rows == 1000
    assert result.metrics.logical_operations == 2000
    assert result.metrics.executed_handler_calls == 1002
    assert result.metrics.reused_operations == 998
    assert len(transport.requests) == 2
    assert result.resolution_report is not None
    assert len(result.resolution_report.operations) == 2
    assert sorted(len(item.record_links) for item in result.resolution_report.operations) == [
        500,
        500,
    ]
    assert sum(len(item.record_links) for item in result.resolution_report.operations) == 1000
    assert {
        item.report.decision.selected.entity_id
        for item in result.resolution_report.operations
        if item.report.decision.selected is not None
    } == {"2950158", "2950159"}
    assert result.resolution_report.status == "completed"


def test_paired_sqlite_cache_reuses_provenance_across_jobs_and_policy_versions(
    tmp_path: Path,
) -> None:
    transport = StubJsonTransport({"results": _locations()})
    with SQLiteResolutionCache(tmp_path / "audited.db") as cache:
        first = _job(transport, persistent_cache=cache).execute(
            _plan(), [_record(1)], job_id="job-1"
        )
        second = _job(transport, persistent_cache=cache).execute(
            _plan(), [_record(1)], job_id="job-2", previous_job_id="job-1"
        )
        third = _job(transport, persistent_cache=cache, policy=_policy(version="2")).execute(
            _plan(), [_record(1)], job_id="job-3"
        )
        fourth = _job(transport, persistent_cache=cache, config="geo-v2").execute(
            _plan(), [_record(1)], job_id="job-4"
        )
        fifth = _job(transport, persistent_cache=cache, provider_version="openmeteo-v2").execute(
            _plan(), [_record(1)], job_id="job-5"
        )
    assert len(transport.requests) == 4
    assert first.metrics.persistent_cache_writes == 1
    assert second.metrics.persistent_cache_hits == 1
    assert second.metrics.executed_handler_calls == 1  # downstream local step
    assert third.metrics.persistent_cache_misses == 1
    assert fourth.metrics.persistent_cache_misses == 1
    assert fifth.metrics.persistent_cache_misses == 1
    assert first.resolution_report is not None
    assert second.resolution_report is not None
    assert (
        first.resolution_report.operations[0].report
        == second.resolution_report.operations[0].report
    )
    assert second.resolution_report.previous_job_id == "job-1"
    assert first.resolution_report.operations[0].operation_id == (
        second.resolution_report.operations[0].operation_id
    )


def test_explicit_state_is_in_policy_aware_key_and_wins_over_prominence() -> None:
    transport = StubJsonTransport({"results": _locations()})
    result = _job(transport).execute(
        _plan(region=True),
        [_record(1, state="Berlin"), _record(2, state="Schleswig-Holstein")],
    )
    assert result.metrics.executed_handler_calls == 4
    assert result.metrics.reused_operations == 0
    assert result.resolution_report is not None
    assert {
        a.report.decision.selected.entity_id
        for a in result.resolution_report.operations
        if a.report.decision.selected is not None
    } == {"2950159", "2950158"}
    assert len(transport.requests) == 2


def test_no_opt_in_audited_handlers_preserves_legacy_strict_job() -> None:
    transport = StubJsonTransport({"results": _locations()})
    legacy = JobExecutor(
        handlers={
            "geocode": OpenMeteoGeocodingHandler(transport),
            "geodesic_distance": GeodesicDistanceHandler(),
        },
        selected_providers={"geocode": "open-meteo", "geodesic_distance": "local"},
        configuration_ids={"geocode": "legacy", "geodesic_distance": "local"},
        policy=JobExecutionPolicy(),
    )
    result = legacy.execute(_plan(), [_record(1)])
    assert result.resolution_report is None
    assert result.records[0].row_result.steps[0].result.error_code == "AMBIGUOUS"
    assert result.records[0].row_result.steps[1].result.error_code == "DEPENDENCY_FAILED"


def test_incomplete_resolution_configuration_rejected_before_provider_execution() -> None:
    transport = StubJsonTransport({"results": _locations()})
    with pytest.raises(ValueError, match="matching policies"):
        job = _job(transport)
        job._resolution_policies = {}
        job.execute(_plan(), [_record(1)])
    assert not transport.requests


def test_failed_unverified_candidate_stays_audit_failure() -> None:
    raw = _locations() + [
        {
            "id": 777,
            "name": "Berlin",
            "country_code": "DE",
            "latitude": 50.0,
            "longitude": 10.0,
        }
    ]
    transport = StubJsonTransport({"results": raw})
    result = _job(transport).execute(_plan(), [_record(1)])
    assert result.metrics.failed_rows == 1
    assert result.resolution_report is not None
    assert result.resolution_report.status == "awaiting_review"
    entry = result.resolution_report.operations[0]
    assert entry.report.decision.selected is None
    assert entry.report.decision.status == "needs_review"


def test_audited_persistent_cache_requires_separate_resolved_cache() -> None:
    transport = StubJsonTransport({"results": _locations()})
    job = _job(transport)
    job._policy = JobExecutionPolicy(
        memoizable_providers=frozenset({("geocode", "open-meteo")}),
        persistent_cache_ttls={("geocode", "open-meteo"): 60.0},
    )
    with pytest.raises(ValueError, match="separate paired cache"):
        job.execute(_plan(), [_record(1)])
    assert not transport.requests


def test_provider_operation_budget_preserves_failure_report_without_stale_selection() -> None:
    transport = StubJsonTransport({"results": _locations()})
    request_session = ProviderRequestSession(
        {
            "open-meteo": ProviderRequestPolicy(
                max_requests_per_job=10,
                max_operations_per_job=1,
            )
        }
    )
    result = _job(
        transport,
        memoize=False,
        request_session=request_session,
    ).execute(_plan(), [_record(1), _record(2)])
    assert len(transport.requests) == 1
    assert result.provider_requests["open-meteo"].operations_started == 1
    assert result.provider_requests["open-meteo"].operations_blocked_by_budget == 1
    assert result.records[0].row_result.steps[0].result.status == "success"
    assert result.records[1].row_result.steps[0].result.error_code == (
        "PROVIDER_OPERATION_BUDGET_EXCEEDED"
    )
    assert result.records[1].row_result.steps[1].result.error_code == "DEPENDENCY_FAILED"
    assert result.resolution_report is not None
    assert result.resolution_report.status == "failed"
    assert {entry.report.decision.status for entry in result.resolution_report.operations} == {
        "auto_resolved",
        "provider_failure",
    }
    assert all(len(entry.record_links) == 1 for entry in result.resolution_report.operations)


def test_memo_capacity_applies_to_audited_and_ordinary_handlers_together() -> None:
    transport = StubJsonTransport({"results": _locations()})
    job = _job(
        transport,
        memoize=True,
        memoize_local=True,
        max_memoized_results=1,
    )
    result = job.execute(_plan(), [_record(1), _record(2)])
    assert result.metrics.successful_rows == 2
    assert result.metrics.memoized_results == 1
    assert result.metrics.memo_capacity_skips >= 1
    assert result.metrics.reused_operations == 1
    assert len(transport.requests) == 1
    assert result.resolution_report is not None
    assert len(result.resolution_report.operations[0].record_links) == 2


def test_wikidata_audited_job_produces_verified_entity_for_elevation_dependency() -> None:
    """Two rows reuse one complete mountain report; downstream quantities remain sourced."""
    search_hits = [
        {"id": "Q513", "label": "Mount Everest"},
        {
            "id": "Q61882061",
            "label": "The Climbers",
            "match": {"type": "alias", "text": "Mount Everest"},
        },
    ]
    mountain = {
        "id": "Q513",
        "claims": {
            "P31": [entity_statement("Q8502")],
            "P17": [entity_statement("Q837")],
            "P2044": [
                {
                    "rank": "preferred",
                    "mainsnak": {
                        "snaktype": "value",
                        "datavalue": {
                            "type": "quantity",
                            "value": {
                                "amount": "+8848.86",
                                "unit": "http://www.wikidata.org/entity/Q11573",
                            },
                        },
                    },
                },
            ],
        },
    }
    country = {
        "id": "Q837",
        "claims": {
            "P297": [
                {
                    "rank": "normal",
                    "mainsnak": {
                        "snaktype": "value",
                        "datavalue": {"type": "string", "value": "NP"},
                    },
                },
            ],
        },
    }
    film = {
        "id": "Q61882061",
        "claims": {"P31": [entity_statement("Q11424")], "P17": [entity_statement("Q837")]},
    }
    entities: dict[str, object] = {
        "Q513": mountain,
        "Q837": country,
        "Q61882061": film,
        "Q11424": {"id": "Q11424", "claims": {"P279": []}},
    }

    def respond(*, url: str, params: Mapping[str, str], timeout_seconds: float) -> object:
        assert url == "https://www.wikidata.org/w/api.php"
        assert timeout_seconds == 10.0
        if params["action"] == "wbsearchentities":
            return {"search": search_hits}
        assert params["action"] == "wbgetentities"
        return {"entities": {qid: entities[qid] for qid in params["ids"].split("|")}}

    transport = Mock()
    transport.get_json.side_effect = respond
    plan = EnrichmentPlan(
        version="1.0",
        steps=[
            PlanStep(
                id="mountain",
                capability="resolve_entity",
                inputs={
                    "name": ColumnReference(kind="column", name="Mountain"),
                    "country": ColumnReference(kind="column", name="Country"),
                },
                parameters={"entity_type": "mountain"},
            ),
            PlanStep(
                id="height",
                capability="lookup_property",
                inputs={
                    "entity": StepOutputReference(kind="step_output", step_id="mountain"),
                },
                parameters={"property": "elevation"},
            ),
        ],
        outputs=[OutputMapping(step_id="height", value_field="value", target_column="Height")],
        assumptions=[],
    )
    job = JobExecutor(
        handlers={
            "resolve_entity": WikidataMountainResolver(transport),
            "lookup_property": WikidataElevationHandler(transport),
        },
        selected_providers={"resolve_entity": "wikidata", "lookup_property": "wikidata"},
        configuration_ids={"resolve_entity": "mountains-v1", "lookup_property": "height-v1"},
        capability_versions={"resolve_entity": "1.0"},
        provider_versions={"resolve_entity": "wikidata-v1"},
        policy=JobExecutionPolicy(
            memoizable_providers=frozenset({("resolve_entity", "wikidata")}),
        ),
        resolution_services={"resolve_entity": WikidataMountainResolutionService(transport)},
        resolution_policies={
            "resolve_entity": ResolutionPolicy(policy_id="strict_mountain", version="1.0")
        },
    )
    rows = [
        InputRecord(
            record_id=f"row-{index}",
            values={"Mountain": "Mount Everest", "Country": "Nepal"},
        )
        for index in (1, 2)
    ]
    result = job.execute(plan, rows, job_id="mountain-enrichment-2")
    assert result.metrics.successful_rows == 2
    assert result.metrics.logical_operations == 4
    assert result.metrics.executed_handler_calls == 3
    assert result.metrics.reused_operations == 1
    assert transport.get_json.call_count == 6
    assert result.resolution_report is not None
    assert len(result.resolution_report.operations) == 1
    audit = result.resolution_report.operations[0]
    assert audit.report.decision.status == "resolved"
    assert audit.report.decision.selected == EntityRef(source="wikidata", entity_id="Q513")
    assert len(audit.record_links) == 2
    assert all(
        record.row_result.steps[1].result.value == Quantity(value=8848.86, unit="m")
        for record in result.records
    )


def test_a_repeated_mountain_wikidata_does_not_know_costs_one_search() -> None:
    transport = Mock()
    transport.get_json.return_value = {"search": []}

    def job(*, keep: bool) -> JobExecutor:
        binding = ("resolve_entity", "wikidata")
        return JobExecutor(
            handlers={"resolve_entity": WikidataMountainResolver(transport)},
            selected_providers={"resolve_entity": "wikidata"},
            configuration_ids={"resolve_entity": "mountains-v1"},
            capability_versions={"resolve_entity": "1.0"},
            provider_versions={"resolve_entity": "wikidata-v1"},
            policy=JobExecutionPolicy(
                memoizable_providers=frozenset({binding}),
                kept_unresolved=frozenset({binding}) if keep else frozenset(),
            ),
            resolution_services={"resolve_entity": WikidataMountainResolutionService(transport)},
            resolution_policies={
                "resolve_entity": ResolutionPolicy(policy_id="strict_mountain", version="1.0")
            },
        )

    plan = EnrichmentPlan(
        version="1.0",
        steps=[
            PlanStep(
                id="mountain",
                capability="resolve_entity",
                inputs={
                    "name": ColumnReference(kind="column", name="Mountain"),
                    "country": ColumnReference(kind="column", name="Country"),
                },
                parameters={"entity_type": "mountain"},
            )
        ],
        outputs=[],
        assumptions=[],
    )
    rows = [
        InputRecord(
            record_id=f"row-{index}", values={"Mountain": "Mount Toubkal", "Country": "Morocco"}
        )
        for index in range(1, 6)
    ]
    before = job(keep=False).execute(plan, rows, job_id="job-1")
    requests_before = transport.get_json.call_count
    kept = job(keep=True).execute(plan, rows, job_id="job-1")
    requests_kept = transport.get_json.call_count - requests_before

    assert all(r.row_result.steps[0].result.error_code == "NOT_FOUND" for r in kept.records)
    assert requests_before == 5 * requests_kept
    assert kept.metrics.executed_handler_calls == 1
    assert kept.metrics.reused_operations == 4
    assert kept.resolution_report is not None
    (item,) = kept.resolution_report.operations
    assert item.report.decision.status == "unresolved"
    assert len(item.record_links) == 5
    assert _rows_and_report(kept) == _rows_and_report(before)
