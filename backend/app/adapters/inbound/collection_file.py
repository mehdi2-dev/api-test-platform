"""Komut satırı: dışa aktarılmış koleksiyon dosyasını çalıştırır (ATOP-66).

    python -m app.cli run-collection koleksiyon.json --var base_url=http://localhost:8080 \
        --secret password=... --junit sonuc.xml

- Dosya, içe aktarma (POST /api/collections/import) ile aynı kurallarla doğrulanır.
- --var / --secret değeri verilmezse (--secret password) ortam değişkeninden okunur:
  CI sırları komut satırında görünmesin diye.
- --secret ile verilen değerler ve "secret" işaretli çıkarılan değerler çıktıda maskelenir.
- Bir adım geçemezse, dosya geçersizse veya zorunlu değişken eksikse çıkış kodu 1'dir.
"""

import json
import os
import re
import sys
from pathlib import Path
from typing import TextIO
from xml.etree import ElementTree as ET

from pydantic import ValidationError

from app.adapters.inbound.http.collections import imported_apis
from app.adapters.inbound.http.schemas.collection import CollectionExport
from app.adapters.outbound.http.sender import HttpxApiSender
from app.application.use_cases.collection_file_runs import (
    FileRunResult,
    FileStep,
    FileStepReport,
    RunCollectionFile,
)
from app.domain.api_definitions import ApiDefinition
from app.domain.errors import InvalidInput
from app.domain.testing.variables import mask_secrets

VARIABLE_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
ICONS = {"passed": "✔", "failed": "✘", "error": "!", "skipped": "-"}
BODY_PREVIEW_CHARS = 500


class CollectionFileError(Exception):
    """Koleksiyon çalıştırılamadı (dosya, değişken veya doğrulama hatası)."""


def parse_assignments(items: list[str], environ: dict[str, str]) -> dict[str, str]:
    """`ad=değer` ya da yalnızca `ad` (değer ortam değişkeninden) listesini sözlüğe çevirir."""
    result: dict[str, str] = {}
    for item in items:
        name, sep, value = item.partition("=")
        name = name.strip()
        if not VARIABLE_NAME.match(name):
            raise CollectionFileError(f"Geçersiz değişken adı: '{name}'")
        if not sep:
            if name not in environ:
                raise CollectionFileError(
                    f"'{name}' için değer verilmedi ve bu adda ortam değişkeni yok"
                )
            value = environ[name]
        result[name] = value
    return result


def load_collection(path: Path) -> tuple[CollectionExport, list[FileStep]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise CollectionFileError(f"Dosya bulunamadı: {path}") from exc
    except json.JSONDecodeError as exc:
        raise CollectionFileError(
            f"{path}: geçerli JSON değil (satır {exc.lineno}, sütun {exc.colno}): {exc.msg}"
        ) from exc
    try:
        export = CollectionExport.model_validate(raw)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(part) for part in first["loc"]) or "(kök)"
        raise CollectionFileError(f"{path}: geçersiz koleksiyon: {where}: {first['msg']}") from exc
    try:
        apis = imported_apis(export)
    except InvalidInput as exc:
        raise CollectionFileError(f"{path}: {exc}") from exc

    steps: list[FileStep] = []
    for step in export.steps:
        item = apis[step.api]
        api = ApiDefinition(
            name=item.name,
            description=item.description,
            method=item.method,
            url=item.url,
            headers=item.headers,
            query_params=item.query_params,
            body_type=item.body_type,
            body=item.body,
            auth_type=item.auth_type,
            assertions=item.assertions,
        )
        steps.append(
            FileStep(
                api=api,
                auth=item.auth_fields,
                enabled=step.enabled,
                extractions=[extraction.model_dump() for extraction in step.extractions],
            )
        )
    return export, steps


def _step_messages(step: FileStepReport) -> list[str]:
    messages: list[str] = []
    if step.error:
        error = step.error
        if error.startswith("Tanımsız değişken"):
            error = error.replace("Bir ortam seçin.", "--var ile verin.")
        messages.append(error)
        return messages  # cevap yoksa kuralların hepsi "Cevap alınamadı" der; tekrar etme
    for rule in step.rules:
        if rule.passed:
            continue
        where = f"{rule.target}: " if rule.target and rule.target not in rule.message else ""
        # Bazı mesajlar gelen değeri zaten içerir ("Beklenen 200, gelen 401")
        actual = (
            f", gelen {rule.actual}"
            if rule.actual is not None and "gelen" not in rule.message
            else ""
        )
        messages.append(f"{where}{rule.message}{actual}")
    return messages


def _preview(body: str) -> str:
    text = " ".join(body.split())
    return text if len(text) <= BODY_PREVIEW_CHARS else text[:BODY_PREVIEW_CHARS] + "…"


def print_report(name: str, result: FileRunResult, out: TextIO) -> None:
    def mask(text: str) -> str:
        return mask_secrets(text, result.secrets)

    print(f"Koleksiyon: {name}", file=out)
    for step in result.steps:
        code = f" → {step.status_code}" if step.status_code is not None else ""
        timing = f" ({step.elapsed_ms:g} ms)" if step.status != "skipped" else ""
        print(
            f"  {ICONS[step.status]} {step.position}. {step.method} {step.name}{code}{timing}",
            file=out,
        )
        for message in _step_messages(step):
            print(f"      {mask(message)}", file=out)
        if step.status == "failed" and step.body:
            print(f"      Cevap: {mask(_preview(step.body))}", file=out)
        for value in step.extracted:
            if value.found:
                print(f"      {{{{{value.variable}}}}} = {mask(value.value or '')}", file=out)
    summary = ", ".join(
        f"{result.count(status)} {label}"
        for status, label in (
            ("passed", "geçti"),
            ("failed", "kaldı"),
            ("error", "hata"),
            ("skipped", "atlandı"),
        )
        if result.count(status)
    )
    verdict = "BAŞARILI" if result.passed else "BAŞARISIZ"
    print(f"{verdict}: {summary}", file=out)


def write_junit(name: str, result: FileRunResult, path: Path) -> None:
    """CI'ın test raporu olarak gösterebileceği JUnit XML."""

    def mask(text: str) -> str:
        return mask_secrets(text, result.secrets)

    suite = ET.Element(
        "testsuite",
        name=name,
        tests=str(len(result.steps)),
        failures=str(result.count("failed")),
        errors=str(result.count("error")),
        skipped=str(result.count("skipped")),
        time=f"{sum(step.elapsed_ms for step in result.steps) / 1000:.3f}",
    )
    for step in result.steps:
        case = ET.SubElement(
            suite,
            "testcase",
            classname=name,
            name=f"{step.position:02d}. {step.method} {step.name}",
            time=f"{step.elapsed_ms / 1000:.3f}",
        )
        messages = [mask(message) for message in _step_messages(step)]
        if step.status == "failed":
            ET.SubElement(
                case, "failure", message=messages[0] if messages else ""
            ).text = "\n".join(messages)
        elif step.status == "error":
            ET.SubElement(case, "error", message=messages[0] if messages else "")
        elif step.status == "skipped":
            ET.SubElement(case, "skipped", message=messages[0] if messages else "")
    path.parent.mkdir(parents=True, exist_ok=True)
    ET.ElementTree(suite).write(path, encoding="utf-8", xml_declaration=True)


def run_collection_file(
    path: Path,
    *,
    variables: list[str],
    secrets: list[str],
    junit: Path | None = None,
    sender: HttpxApiSender | None = None,
    environ: dict[str, str] | None = None,
    out: TextIO = sys.stdout,
    err: TextIO = sys.stderr,
) -> int:
    """Koleksiyonu çalıştırır, sonucu yazdırır; çıkış kodunu döndürür (0 geçti, 1 kaldı)."""
    environ = dict(os.environ) if environ is None else environ
    try:
        given = parse_assignments(variables, environ)
        secret_values = parse_assignments(secrets, environ)
        export, steps = load_collection(path)
        known = {**given, **secret_values}
        missing = [name for name in export.required_variables if name not in known]
        if missing:
            raise CollectionFileError(
                "Zorunlu değişken eksik: "
                + ", ".join(missing)
                + ". --var ad=değer veya --secret ad ile verin."
            )
    except CollectionFileError as exc:
        print(f"HATA: {exc}", file=err)
        return 1

    result = RunCollectionFile(sender or HttpxApiSender())(
        steps,
        stop_on_failure=export.stop_on_failure,
        variables=known,
        secrets=[value for value in secret_values.values() if value],
    )
    print_report(export.name, result, out)
    if junit is not None:
        write_junit(export.name, result, junit)
    return 0 if result.passed else 1
