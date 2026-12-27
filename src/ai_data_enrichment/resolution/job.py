"""Audited, policy-keyed execution bridge for existing DAG capability handlers.

The ordinary JobExecutor still sees OperationResult; the paired report cannot
be lost on memo/cache hits and is captured for every invoked step and source row.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from json import dumps
from typing import Protocol, cast

from ai_data_enrichment.capabilities.bindings import find_binding, name_resolution_for
from ai_data_enrichment.domain.enrichment_plan import PlanStep
from ai_data_enrichment.execution.contracts import CapabilityHandler
from ai_data_enrichment.execution.job_models import JobExecutionPolicy
from ai_data_enrichment.execution.memoization import UNRESOLVED_ANSWERS, MemoCapacity
from ai_data_enrichment.execution.models import OperationResult, RuntimeValue
from ai_data_enrichment.execution.operation_keys import persistent_key_digest
from ai_data_enrichment.resolution.input_errors import MAX_NAME_LENGTH, UnusableInput
from ai_data_enrichment.resolution.models import (
    CandidateSet,
    ResolutionAttribute,
    ResolutionDecision,
    ResolutionJobReport,
    ResolutionOperationAudit,
    ResolutionPolicy,
    ResolutionQuery,
    ResolutionRecordLink,
    ResolutionReport,
)
from ai_data_enrichment.resolution.sqlite_cache import (
    ResolutionCacheHit,
    SQLiteResolutionCache,
    validate_paired_result,
)

_RESOLVER_VERSION = "audited-resolution-engine:v1"


class ResolutionOutcome(Protocol):
    @property
    def operation(self) -> OperationResult: ...

    @property
    def report(self) -> ResolutionReport: ...


class ResolutionService(Protocol):
    """Existing Open-Meteo and Wikidata services satisfy this structurally."""

    def resolve(
        self, *, inputs: Mapping[str, RuntimeValue], policy: ResolutionPolicy
    ) -> ResolutionOutcome: ...


class ParameterizedResolutionService(ResolutionService, Protocol):
    """Resolution service accepting validated step parameters."""

    def resolve(
        self,
        *,
        inputs: Mapping[str, RuntimeValue],
        policy: ResolutionPolicy,
        parameters: Mapping[str, str] | None = None,
    ) -> ResolutionOutcome: ...


class ApprovedResolutionService(ResolutionService, Protocol):
    """Contract for a user-approved resolution service."""

    def validate_step(
        self,
        step: PlanStep,
        *,
        provider_id: str,
    ) -> None: ...

    def validate_inputs(
        self,
        inputs: Mapping[str, RuntimeValue],
    ) -> None: ...


def effective_configuration_id(configuration_id: str, policy: ResolutionPolicy) -> str:
    """Include *all* policy fields, schema and engine version in key identity."""
    if not configuration_id.strip():
        raise ValueError("Audited configuration ID must not be blank.")
    canonical = dumps(
        [_RESOLVER_VERSION, policy.model_dump(mode="json")],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return f"{configuration_id}|{_RESOLVER_VERSION}|{sha256(canonical.encode()).hexdigest()}"


class _ResolutionInvoker:
    """Call an approved resolution provider and retain its paired report."""

    def __init__(
        self,
        service: ResolutionService,
        policy: ResolutionPolicy,
        capability_id: str,
    ) -> None:
        self.service = service
        self.policy = policy
        self.capability_id = capability_id
        self._takes_parameters = name_resolution_for(capability_id).service_takes_parameters
        self.latest: ResolutionCacheHit | None = None
        self.rejected: UnusableInput | None = None

    def execute(
        self,
        *,
        inputs: Mapping[str, RuntimeValue],
        parameters: Mapping[str, str],
    ) -> OperationResult:
        self.latest = None
        self.rejected = None

        try:
            if self._takes_parameters:
                service = cast(ParameterizedResolutionService, self.service)
                result = service.resolve(
                    inputs=inputs,
                    policy=self.policy,
                    parameters=parameters,
                )
            else:
                result = self.service.resolve(
                    inputs=inputs,
                    policy=self.policy,
                )
        except UnusableInput as rejection:
            # One unusable cell costs its row, not the run. The audited handler
            # writes the audit entry for it.
            self.rejected = rejection
            return OperationResult(
                status="failure",
                error_code=rejection.error_code,
                message=rejection.message,
            )

        self.latest = ResolutionCacheHit(
            operation=result.operation,
            report=result.report,
        )
        return result.operation


@dataclass(frozen=True)
class ResolutionMemoMetrics:
    logical: int
    executed: int
    reused: int
    persistent_hits: int
    persistent_misses: int
    persistent_writes: int
    persistent_invalid: int
    memoized: int
    capacity_skips: int


# The decisions behind the two kept answers: several plausible matches, and a completed
# search with none. An incomplete search or a provider failure has another status.
_UNRESOLVED_DECISIONS = frozenset({"needs_review", "unresolved"})


class AuditedResolutionHandler:
    """Cache *paired* approved successes and expose the last source decision.

    Where the job policy asks for it (``kept_unresolved``), the pairs of the answers
    "ambiguous" and "not found" are kept too, in this job's memory only.
    """

    def __init__(
        self,
        *,
        capability_id: str,
        provider_id: str,
        configuration_id: str,
        capability_version: str,
        provider_version: str,
        service: ResolutionService,
        policy: ResolutionPolicy,
        job_policy: JobExecutionPolicy,
        shared_capacity: MemoCapacity,
        persistent_cache: SQLiteResolutionCache | None,
        wrap_provider: "ProviderWrapper | None" = None,
    ) -> None:
        binding = find_binding(capability_id)
        if binding is None or binding.name_resolution is None:
            raise ValueError("Unsupported audited resolution capability.")
        if not capability_version.strip() or not provider_version.strip():
            raise ValueError("Audited resolution requires explicit capability/provider versions.")
        if not provider_id.strip():
            raise ValueError("Audited resolution requires an approved provider.")
        self.capability_id = capability_id
        self.provider_id = provider_id
        self._configuration_id = effective_configuration_id(configuration_id, policy)
        self._capability_version = capability_version
        self._provider_version = provider_version
        self.policy = policy
        self._job_policy = job_policy
        self._shared_capacity = shared_capacity
        self._cache = persistent_cache
        self._invoker = _ResolutionInvoker(
            service,
            policy,
            capability_id,
        )
        self._provider_handler: CapabilityHandler = (
            wrap_provider(self._invoker) if wrap_provider is not None else self._invoker
        )
        self._memory: dict[str, ResolutionCacheHit] = {}
        self.last: ResolutionCacheHit | None = None
        self.last_operation_id: str | None = None
        self._logical = 0
        self._executed = 0
        self._reused = 0
        self._hits = 0
        self._misses = 0
        self._writes = 0
        self._invalid = 0
        self._skips = 0

    def execute(
        self, *, inputs: Mapping[str, RuntimeValue], parameters: Mapping[str, str]
    ) -> OperationResult:
        if dict(parameters) not in name_resolution_for(self.capability_id).approved_parameters:
            raise ValueError("Unexpected parameters for audited resolution.")

        # The key includes capability/provider versions, policy-scoped config,
        # validated inputs and step parameters: changing the decision policy
        # must not reuse a previous decision for a different request.
        digest = persistent_key_digest(
            capability_id=self.capability_id,
            capability_version=self._capability_version,
            provider_id=self.provider_id,
            provider_version=self._provider_version,
            configuration_id=self._configuration_id,
            inputs=inputs,
            parameters=parameters,
        )
        if digest is None:
            raise ValueError("Unsupported audited runtime input types.")
        self.last_operation_id = digest
        self.last = None
        self._logical += 1
        binding = (self.capability_id, self.provider_id)
        memo_allowed = binding in self._job_policy.memoizable_providers
        ttl = self._job_policy.persistent_cache_ttls.get(binding)
        # A memo hit reuses the RESULT AND its original decision report;
        # returning the value alone would silently erase audit evidence.
        if memo_allowed and digest in self._memory:
            self._reused += 1
            self.last = self._memory[digest]
            return self.last.operation

        # Persistent audited reuse is a separate paired-result store, never
        # the ordinary OperationResult-only SQLite cache.
        if ttl is not None:
            if self._cache is None:
                raise ValueError("Audited persistent cache is not configured.")
            lookup = self._cache.get(digest, provider_id=self.provider_id)
            if lookup.status == "hit":
                assert lookup.value is not None
                if lookup.value.report.policy != self.policy:
                    raise ValueError("Resolution cache returned the wrong decision policy.")
                self._hits += 1
                self.last = lookup.value
                self._retain(digest, lookup.value, memo_allowed)
                return lookup.value.operation
            self._misses += 1
            if lookup.status == "invalid":
                self._invalid += 1

        # A cache miss reaches the approved provider. The invoker retains
        # the paired report even though the DAG handler returns only the
        # ordinary OperationResult contract.
        self._executed += 1
        self._invoker.latest = None
        result = self._provider_handler.execute(inputs=inputs, parameters=parameters)
        pair = self._invoker.latest
        if pair is None:
            pair = ResolutionCacheHit(
                operation=result,
                report=_unreached_source_report(
                    inputs=inputs,
                    capability_id=self.capability_id,
                    provider_id=self.provider_id,
                    policy=self.policy,
                    failure=result,
                    rejected=self._invoker.rejected,
                ),
            )
        if pair.operation != result:
            raise ValueError("Provider result and retained audit disagree.")
        if pair.report.policy != self.policy:
            raise ValueError("Provider returned a report under a different policy.")
        if pair.report.candidate_set.provider_id != self.provider_id:
            raise ValueError("Provider returned a report under a different provider identity.")
        if result.status == "success":
            validate_paired_result(result, pair.report, provider_id=self.provider_id)
            if ttl is not None:
                assert self._cache is not None
                self._cache.put(
                    digest,
                    pair,
                    provider_id=self.provider_id,
                    ttl_seconds=ttl,
                )
                self._writes += 1
            self._retain(digest, pair, memo_allowed)
        elif pair.report.decision.selected is not None:
            raise ValueError("Failed operation cannot contain a resolved decision.")
        elif (
            binding in self._job_policy.kept_unresolved
            and result.error_code in UNRESOLVED_ANSWERS
            and pair.report.decision.status in _UNRESOLVED_DECISIONS
        ):
            # The source answered, and a repeat of the name would get the same answer.
            # The pair is kept with its report, so every later row links to the same
            # review item. Memory only: the paired SQLite store is not written.
            self._retain(digest, pair, memo_allowed)
        self.last = pair
        return result

    def _retain(self, digest: str, pair: ResolutionCacheHit, allowed: bool) -> None:
        if not allowed:
            return
        # Capacity is shared with ordinary operation memoization. Once full,
        # further results are not retained; existing entries stay put.
        if self._shared_capacity.reserve():
            self._memory[digest] = pair
        else:
            self._skips += 1

    def snapshot(self) -> ResolutionMemoMetrics:
        return ResolutionMemoMetrics(
            logical=self._logical,
            executed=self._executed,
            reused=self._reused,
            persistent_hits=self._hits,
            persistent_misses=self._misses,
            persistent_writes=self._writes,
            persistent_invalid=self._invalid,
            memoized=len(self._memory),
            capacity_skips=self._skips,
        )


class ProviderWrapper(Protocol):
    def __call__(self, handler: CapabilityHandler) -> CapabilityHandler: ...


def _unreached_source_report(
    *,
    inputs: Mapping[str, RuntimeValue],
    capability_id: str,
    provider_id: str,
    policy: ResolutionPolicy,
    failure: OperationResult,
    rejected: UnusableInput | None,
) -> ResolutionReport:
    """Audit entry for an operation that made no source request.

    Either the request budget refused it, or the row's own values could not be
    used. Neither invents a selected entity.
    """
    if failure.status != "failure" or failure.error_code is None:
        raise ValueError("Provider blocked execution without a typed failure.")
    resolution = name_resolution_for(capability_id)
    label = inputs.get(resolution.name_input)
    if not isinstance(label, str) or not label.strip():
        raise ValueError("Blocked resolution has no valid lookup name.")
    country = inputs.get("country")
    context = (
        (ResolutionAttribute(name="country", value=country),)
        if isinstance(country, str) and country.strip()
        else ()
    )
    query = ResolutionQuery(
        # An over-long name is shown shortened; the reason says it was not used.
        name=label if len(label) <= MAX_NAME_LENGTH else label[: MAX_NAME_LENGTH - 1] + "…",
        entity_type=resolution.entity_type,
        context=context,
    )
    if rejected is not None:
        # The source was not at fault and was not asked, so this is no provider
        # error; and nothing was searched, so it is no "no match" either. The
        # report model's status for "nothing could be confirmed" fits, with the
        # reason saying why.
        return ResolutionReport(
            candidate_set=CandidateSet(
                query=query,
                provider_id=provider_id,
                search_complete=False,
                verification_complete=False,
                incomplete_reason=rejected.reason_code,
            ),
            policy=policy,
            decision=ResolutionDecision(
                status="incomplete_verification",
                reason_codes=(rejected.reason_code,),
                explanation=rejected.message,
            ),
        )
    return ResolutionReport(
        candidate_set=CandidateSet(
            query=query,
            provider_id=provider_id,
            search_complete=False,
            verification_complete=False,
            provider_error_code=failure.error_code,
        ),
        policy=policy,
        decision=ResolutionDecision(
            status="provider_failure",
            reason_codes=("operation_admission_denied",),
            explanation="Provider operation budget prevented a source request.",
        ),
    )


class ResolutionAuditCollector:
    """Merge identical reports while keeping every row+step reference."""

    def __init__(self) -> None:
        self._entries: dict[str, tuple[ResolutionReport, list[ResolutionRecordLink]]] = {}

    def add(
        self, *, operation_key: str, report: ResolutionReport, record_id: str, step_id: str
    ) -> None:
        # Include the report's content: repeated failures may yield different
        # candidate sets if a provider changes between attempts.
        report_hash = sha256(report.model_dump_json().encode()).hexdigest()
        # Count distinct key/report combinations, NOT provider invocations.
        # Every source row/step still gets a link even when the report is shared.
        identity = sha256(f"{operation_key}|{report_hash}".encode()).hexdigest()
        link = ResolutionRecordLink(record_id=record_id, step_id=step_id)
        previous = self._entries.get(identity)
        if previous is None:
            self._entries[identity] = (report, [link])
        else:
            previous[1].append(link)

    def finalize(
        self,
        *,
        job_id: str,
        previous_job_id: str | None,
        total_rows: int,
    ) -> ResolutionJobReport:
        operations = tuple(
            ResolutionOperationAudit(
                operation_id=identifier,
                report=report,
                record_links=tuple(links),
            )
            for identifier, (report, links) in self._entries.items()
        )
        decisions = [entry.report.decision.status for entry in operations]
        if "provider_failure" in decisions:
            status = "failed"
        elif any(
            state in {"needs_review", "unresolved", "incomplete_verification"}
            for state in decisions
        ):
            status = "awaiting_review"
        else:
            status = "completed"
        return ResolutionJobReport(
            job_id=job_id,
            previous_job_id=previous_job_id,
            status=status,
            total_rows=total_rows,
            processed_rows=total_rows,
            operations=operations,
        )
