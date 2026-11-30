from datetime import datetime, timezone
from time import monotonic
from uuid import uuid4

from app.modules.market_data.symbols import symbol_market
from app.modules.research.agents.client import CancellationToken, FixtureModel, ModelClient
from app.modules.research.agents.tools import ResearchTools
from app.modules.research.enrichment import capture_supplementary_research_inputs, enrich_price_history
from app.modules.research.errors import ModelBudgetError, ModelError, RunCancelledError
from app.modules.research.reports import render_report
from app.modules.research.schemas import SCHEMAS, STAGES
from app.modules.research.validation import validate_output


def now():
    return datetime.now(timezone.utc).isoformat()


def _compact_facts(facts: list[dict]) -> list[dict]:
    """Keep only analysis- and binding-relevant fields in model scope; full provenance stays in run['evidence']."""
    return [
        {
            "evidence_id": fact["evidence_id"],
            "field": fact["field"],
            "value": fact["value"],
            "unit": fact["unit"],
            "currency": fact.get("currency"),
            "period": fact["period"],
            "statement": fact.get("statement"),
        }
        for fact in facts
    ]


def _compact_news(news: list[dict]) -> list[dict]:
    return [
        {
            "headline": item.get("headline"),
            "source_name": item.get("source_name"),
            "published_at": item.get("published_at"),
        }
        for item in news
    ]


def _compact_calculations(calculations: list[dict]) -> list[dict]:
    return [
        {
            "calculation_id": calc["calculation_id"],
            "metric": calc["metric"],
            "value": calc["value"],
            "unit": calc["unit"],
            "reason": calc.get("reason"),
        }
        for calc in calculations
    ]


def _compact_baseline_evidence(evidence: list[dict]) -> list[dict]:
    """Strip repeated URLs and timestamps from Quick Research model input; full provenance stays in run['evidence']."""
    compact = []
    for item in evidence:
        row = {
            "evidence_id": item["evidence_id"],
            "field": item["field"],
            "value": item["value"],
            "unit": item["unit"],
            "currency": item.get("currency"),
            "period": item["period"],
            "source_name": item.get("source_name"),
        }
        if item.get("stale"):
            row["stale"] = True
        compact.append(row)
    return compact


def new_run(symbol, settings, strategy="multi"):
    return {
        "run_id": str(uuid4()),
        "symbol": symbol,
        "market": symbol_market(symbol),
        "model_id": "fixture-stub" if settings.data_mode == "fixtures" else settings.llm_model,
        "strategy": strategy,
        "mode": settings.data_mode,
        "started_at": now(),
        "finished_at": None,
        "status": "queued",
        "stages": [],
        "evidence": [],
        "calculations": [],
        "report": None,
        "gaps": [],
        "usage": [],
        "latency_seconds": None,
    }


class ResearchOrchestrator:
    def __init__(self, repo, data, settings, model=None, cancel_token: CancellationToken | None = None):
        self.repo = repo
        self.data = data
        self.settings = settings
        self.injected_model = model
        self.cancel_token = cancel_token

    def _check_cancelled(self) -> None:
        if self.cancel_token and self.cancel_token.is_cancelled():
            raise RunCancelledError("Research run stopped by user")

    def execute(self, run_id):
        from app.finance.metrics import build_calculations

        run = self.repo.run(run_id)
        start = monotonic()
        model = self.injected_model or (
            FixtureModel()
            if self.settings.data_mode == "fixtures"
            else ModelClient(self.settings, cancel_token=self.cancel_token)
        )
        if isinstance(model, ModelClient):
            model.deadline = start + self.settings.research_run_timeout
            if self.cancel_token is not None:
                model.cancel_token = self.cancel_token
        outputs = {}

        def emit(event, **fields):
            self.repo.event(run_id, {"event": event, "at": now(), **fields})

        def save(force: bool = False):
            if not force and self.cancel_token and self.cancel_token.is_cancelled():
                return
            self.repo.save_run(run)

        def execute_stage(stage, correction=None):
            feedback = [correction] if correction else []
            for attempt in range(1, 4):
                self._check_cancelled()
                if monotonic() - start >= self.settings.research_run_timeout:
                    raise ModelBudgetError("Run wall-clock budget exhausted")
                entry = {
                    "stage": stage,
                    "attempt": attempt,
                    "status": "running",
                    "input_evidence_ids": [e["evidence_id"] for e in stock["evidence"]],
                    "started_at": now(),
                    "finished_at": None,
                    "output": None,
                    "validation_errors": [],
                    "input": None,
                }
                run["stages"].append(entry)
                prior = {key: value for key, value in outputs.items() if key != stage}
                tools = ResearchTools(
                    stock, run["calculations"], history, prior, emit, stage, expose_tools=False
                )
                # Stage scope is distinct; source text remains data within this envelope.
                scopes = {
                    "profile": {
                        "symbol": run["symbol"],
                        "market": stock["market"],
                        "currency": stock["currency"],
                        "reporting_currencies": sorted(
                            {f["currency"] for f in stock.get("facts", []) if f.get("currency")}
                        ),
                        "profile": stock["profile"],
                        "evidence": [
                            e
                            for e in stock["evidence"]
                            if e["field"]
                            in {
                                "company_name",
                                "industry_classification",
                                "listing_exchange",
                                "listing_currency",
                                "reporting_currency",
                            }
                        ],
                    },
                    "financials": {
                        "facts": _compact_facts(stock["facts"]),
                        "calculations": run["calculations"],
                        **(
                            {"quarterly_trends": enrichment.quarterly_summary}
                            if enrichment.quarterly_summary
                            else {}
                        ),
                    },
                    "estimates": {
                        "news": _compact_news(stock["news"]),
                        "consensus": None,
                        **(
                            {"vendor_earnings": enrichment.earnings_summary}
                            if enrichment.earnings_summary
                            else {}
                        ),
                    },
                    "valuation": {
                        "quote": stock["quote"],
                        "calculations": run["calculations"],
                        **(
                            {"price_history": enrichment.price_history_summary}
                            if enrichment.price_history_summary
                            else {}
                        ),
                    },
                    "risk": {
                        "source_gaps": stock["gaps"],
                        "calculations_summary": _compact_calculations(run["calculations"]),
                    },
                    "report": {"gaps": list(dict.fromkeys(run["gaps"]))},
                }
                context = {
                    "stage": stage,
                    "mode": run["mode"],
                    "scope": scopes[stage],
                    "validated_prior": prior,
                    "validation_feedback": feedback,
                }
                if run.get("industry"):
                    context["industry_question"] = run["industry"]
                    context["coverage_limit"] = (
                        "Representative company only; sector-wide conclusions are unsupported."
                    )
                entry["input"] = context
                emit(
                    "stage_started",
                    stage=stage,
                    attempt=attempt,
                    input_evidence_ids=entry["input_evidence_ids"],
                )
                save()
                try:
                    model_context = context
                    if run["strategy"] == "single" and "baseline_inputs" in prior:
                        model_context = {
                            **context,
                            "validated_prior": {
                                **prior,
                                "baseline_inputs": {
                                    "evidence": _compact_baseline_evidence(
                                        prior["baseline_inputs"]["evidence"]
                                    ),
                                    "calculations": prior["baseline_inputs"]["calculations"],
                                },
                            },
                        }
                    raw = model.complete(stage, model_context, SCHEMAS[stage].model_json_schema(), tools)
                    self._check_cancelled()
                    if monotonic() - start >= self.settings.research_run_timeout:
                        raise ModelBudgetError("Run wall-clock budget exhausted")
                    entry["output"] = raw
                    emit("stage_output", stage=stage, attempt=attempt)
                    output = validate_output(stage, raw, run["evidence"], run["calculations"])
                    entry.update(status="complete", output=output, finished_at=now())
                    outputs[stage] = output
                    run["gaps"].extend(output["gaps"])
                    emit("stage_completed", stage=stage, attempt=attempt)
                    save()
                    return True
                except RunCancelledError:
                    entry.update(status="cancelled", finished_at=now())
                    save(force=True)
                    raise
                except (ValueError, ModelError) as exc:
                    # Validation messages only; model transport already redacts provider details.
                    feedback = [str(exc)[:1800]]
                    entry.update(status="failed", validation_errors=feedback, finished_at=now())
                    emit("validation_failed", stage=stage, attempt=attempt, errors=feedback)
                    save()
                    if isinstance(exc, ModelBudgetError):
                        raise
                    if attempt < 3:
                        emit("stage_retry", stage=stage, attempt=attempt + 1, feedback=feedback)
            run["gaps"].append(f"{stage}: exhausted bounded validation attempts")
            return False

        try:
            self._check_cancelled()
            run["status"] = "running"
            emit("run_started", model_id=run["model_id"], mode=run["mode"], strategy=run["strategy"])
            save()
            self._check_cancelled()
            stock_model = self.data.stock(run["symbol"])
            stock = stock_model.model_dump(mode="json")
            run["evidence"] = list(stock["evidence"])
            run["gaps"] = list(stock["gaps"])
            run["calculations"] = [calc.model_dump(mode="json") for calc in build_calculations(stock_model)]
            enrichment = capture_supplementary_research_inputs(self.data, run["symbol"], run["mode"])
            try:
                history = [bar.model_dump(mode="json") for bar in self.data.history(run["symbol"])]
            except Exception:
                history = []
                run["gaps"].append("Price history unavailable")
            enrich_price_history(run["symbol"], stock["market"], history, enrichment)
            seen_ev = {item["evidence_id"] for item in run["evidence"]}
            for item in enrichment.evidence:
                if item["evidence_id"] not in seen_ev:
                    run["evidence"].append(item)
                    seen_ev.add(item["evidence_id"])
            seen_calc = {item["calculation_id"] for item in run["calculations"]}
            for item in enrichment.calculations:
                if item["calculation_id"] not in seen_calc:
                    run["calculations"].append(item)
                    seen_calc.add(item["calculation_id"])
            for gap in enrichment.gaps:
                if gap not in run["gaps"]:
                    run["gaps"].append(gap)
            stock["evidence"] = run["evidence"]
            save()
            stages = ("report",) if run["strategy"] == "single" else STAGES
            for stage in stages:
                if run["strategy"] == "single":
                    # Same full captured evidence, one model session instead of specialist handoffs.
                    outputs["baseline_inputs"] = {
                        "evidence": run["evidence"],
                        "calculations": run["calculations"],
                    }
                if not execute_stage(stage):
                    break
                if stage == "risk" and outputs["risk"]["disputes"]:
                    dispute = outputs["risk"]["disputes"][0]
                    emit("risk_revision_requested", stage=dispute["stage"], reason=dispute["reason"])
                    target = dispute["stage"]
                    if not execute_stage(target, correction=dispute["reason"]):
                        outputs.pop(target, None)
                    # Revalidate dependent interpretations once, not just the requested stage.
                    dependent = list(STAGES[STAGES.index(target) + 1 : STAGES.index("risk")])
                    for downstream in dependent:
                        if not execute_stage(
                            downstream, correction="Upstream correction; reassess findings."
                        ):
                            outputs.pop(downstream, None)
                    if execute_stage(
                        "risk", correction="One revision used; unresolved disputes become gaps."
                    ):
                        if outputs["risk"]["disputes"]:
                            run["gaps"].append("Unresolved risk disputes after single allowed revisit")
                    else:
                        outputs.pop("risk", None)
                        run["gaps"].append("Risk reassessment unavailable after upstream revision")
            expected = {"report"} if run["strategy"] == "single" else set(STAGES)
            run["status"] = "complete" if expected <= outputs.keys() and not run["gaps"] else "incomplete"
            if "report" in outputs:
                run["report"] = render_report(run, outputs)
                emit("report_ready", status=run["status"])
        except RunCancelledError:
            run["status"] = "cancelled"
            msg = "Research run was stopped by the user."
            if msg not in run["gaps"]:
                run["gaps"].append(msg)
            emit("run_cancelled", reason="user_requested")
        except Exception as exc:
            run["status"] = "failed"
            run["gaps"].append(f"Run failed safely ({type(exc).__name__}); check provider configuration")
            emit("run_error", error_type=type(exc).__name__)
        finally:
            run["finished_at"] = now()
            run["latency_seconds"] = round(monotonic() - start, 4)
            run["usage"] = model.usage
            save(force=True)
            emit("run_finished", status=run["status"])
        return run
