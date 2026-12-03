"""Use case: dışa aktarılmış koleksiyon dosyasını veritabanı olmadan çalıştırma (ATOP-66).

CI gibi ortamlarda platform ayağa kaldırılmadan koleksiyon çalıştırılır. Adımlar
RunCollection ile aynı kurallarla işler: istek gönderilir, kurallar uygulanır, cevaptan
değişkenler çıkarılır; stop_on_failure açıksa geçemeyen ilk adımdan sonra kalanlar
"skipped" olur. Sonuçlar kaydedilmez, çağırana döner.
"""

from dataclasses import dataclass, field
from typing import Any

from app.application.ports.testing import ApiSender
from app.application.use_cases.collection_runs import extract_step_values
from app.domain.api_definitions import ApiDefinition
from app.domain.collections import ExtractedValue
from app.domain.testing.engine import evaluate
from app.domain.testing.rules import RuleResult
from app.domain.testing.runs import run_status


@dataclass
class FileStep:
    api: ApiDefinition
    auth: dict[str, Any] = field(default_factory=dict)
    enabled: bool = True
    extractions: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class FileStepReport:
    position: int
    name: str
    method: str
    status: str
    """passed | failed | error | skipped"""
    url: str = ""
    status_code: int | None = None
    elapsed_ms: float = 0
    error: str | None = None
    body: str = ""
    """Cevap gövdesi (geçemeyen adımda nedenini göstermek için)."""
    rules: list[RuleResult] = field(default_factory=list)
    extracted: list[ExtractedValue] = field(default_factory=list)


@dataclass
class FileRunResult:
    steps: list[FileStepReport]
    secrets: list[str]
    """Çalıştırma boyunca bilinen gizli değerler (çıktıyı maskelemek için)."""

    @property
    def passed(self) -> bool:
        return all(step.status == "passed" for step in self.steps)

    def count(self, status: str) -> int:
        return sum(1 for step in self.steps if step.status == status)


class RunCollectionFile:
    def __init__(self, sender: ApiSender) -> None:
        self._sender = sender

    def __call__(
        self,
        steps: list[FileStep],
        *,
        stop_on_failure: bool,
        variables: dict[str, str],
        secrets: list[str],
    ) -> FileRunResult:
        variables = dict(variables)
        secrets = list(secrets)
        reports: list[FileStepReport] = []
        stop = False
        for position, step in enumerate((s for s in steps if s.enabled), start=1):
            api = step.api
            if stop:
                reports.append(
                    FileStepReport(
                        position=position,
                        name=api.name,
                        method=api.method.value,
                        status="skipped",
                        error="Önceki adım geçemediği için çalıştırılmadı",
                    )
                )
                continue

            outcome = self._sender.send(
                api, step.auth, variables=variables, secrets=secrets, environment_name=None
            )
            rules = evaluate(api.assertions or [], outcome, variables)
            extracted, missing = extract_step_values(step.extractions, outcome, variables, secrets)
            rules += missing
            status = run_status(outcome, rules).value
            reports.append(
                FileStepReport(
                    position=position,
                    name=api.name,
                    method=api.method.value,
                    status=status,
                    url=outcome.request.url,
                    status_code=outcome.status_code,
                    elapsed_ms=outcome.elapsed_ms,
                    error=outcome.error,
                    body=outcome.body,
                    rules=rules,
                    extracted=extracted,
                )
            )
            if status != "passed" and stop_on_failure:
                stop = True
        return FileRunResult(steps=reports, secrets=secrets)
