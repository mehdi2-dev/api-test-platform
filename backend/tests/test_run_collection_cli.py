"""run-collection komutu (ATOP-66): koleksiyon dosyasını veritabanı olmadan çalıştırma.

Ağa çıkılmaz: HttpxApiSender'a httpx.MockTransport verilir.
"""

import io
import json
from pathlib import Path
from xml.etree import ElementTree as ET

import httpx
import pytest

from app.adapters.inbound.collection_file import run_collection_file
from app.adapters.outbound.http.sender import HttpxApiSender
from app.application.use_cases.collection_file_runs import FileStep, RunCollectionFile
from app.domain.api_definitions import ApiDefinition, HttpMethod
from app.domain.testing.runs import SendOutcome, SentRequest
from tests.fakes import FakeApiSender

TOKEN = "gizli-token-123"
PASSWORD = "cok-gizli-sifre"


def status_rule(code: int) -> dict:
    return {"type": "status_code", "operator": "equals", "expected": str(code)}


COLLECTION = {
    "format": "api-test-platform/collection",
    "version": 1,
    "name": "Giriş akışı",
    "stop_on_failure": True,
    "required_variables": ["base_url", "password"],
    "apis": [
        {
            "name": "Giriş",
            "method": "POST",
            "url": "{{base_url}}/login",
            "body_type": "json",
            "body": '{"password": "{{password}}"}',
            "assertions": [status_rule(200)],
        },
        {
            "name": "Profil",
            "method": "GET",
            "url": "{{base_url}}/me",
            "auth": {"type": "bearer", "token": "{{token}}"},
            "assertions": [
                status_rule(200),
                {"type": "json_path", "target": "$.token", "operator": "equals",
                 "expected": "{{token}}"},
            ],
        },
    ],
    "steps": [
        {"api": 0, "extractions": [
            {"variable": "token", "source": "json_path", "path": "$.access_token", "secret": True}
        ]},
        {"api": 1},
    ],
}  # fmt: skip


def handler(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/login":
        if json.loads(request.content)["password"] != PASSWORD:
            return httpx.Response(401, json={"detail": "Hatalı şifre"})
        return httpx.Response(200, json={"access_token": TOKEN})
    if request.headers.get("Authorization") != f"Bearer {TOKEN}":
        return httpx.Response(401, json={"detail": "Token yok"})
    # Token'ı cevapta geri döndürür: çıktıda maskelendiği kontrol edilir
    return httpx.Response(200, json={"token": TOKEN})


@pytest.fixture
def collection_file(tmp_path: Path) -> Path:
    path = tmp_path / "koleksiyon.json"
    path.write_text(json.dumps(COLLECTION), encoding="utf-8")
    return path


def run(path: Path, *, variables=None, secrets=None, junit=None, environ=None):
    out, err = io.StringIO(), io.StringIO()
    code = run_collection_file(
        path,
        variables=variables if variables is not None else ["base_url=http://crm.test"],
        secrets=secrets if secrets is not None else [f"password={PASSWORD}"],
        junit=junit,
        sender=HttpxApiSender(transport=httpx.MockTransport(handler)),
        environ=environ or {},
        out=out,
        err=err,
    )
    return code, out.getvalue(), err.getvalue()


def test_passing_collection_exits_zero_and_masks_secrets(collection_file, tmp_path) -> None:
    junit = tmp_path / "rapor" / "junit.xml"
    code, out, _ = run(collection_file, junit=junit)

    assert code == 0
    assert "✔ 1. POST Giriş → 200" in out
    assert "✔ 2. GET Profil → 200" in out
    assert "{{token}} = ********" in out
    assert "BAŞARILI: 2 geçti" in out
    assert TOKEN not in out and PASSWORD not in out

    suite = ET.parse(junit).getroot()
    assert suite.get("tests") == "2" and suite.get("failures") == "0"


def test_failed_rule_stops_and_exits_one(collection_file, tmp_path) -> None:
    junit = tmp_path / "junit.xml"
    code, out, _ = run(collection_file, secrets=["password=yanlis"], junit=junit)

    assert code == 1
    assert "✘ 1. POST Giriş → 401" in out
    assert "'token' değişkeni cevaptan alınamadı" in out
    assert "- 2. GET Profil" in out
    assert "BAŞARISIZ: 1 kaldı, 1 atlandı" in out
    assert 'Cevap: {"detail":"Hatalı şifre"}' in out
    assert "yanlis" not in out

    suite = ET.parse(junit).getroot()
    assert (suite.get("failures"), suite.get("skipped")) == ("1", "1")
    assert suite.find("testcase/failure") is not None


def test_missing_required_variable(collection_file) -> None:
    code, out, err = run(collection_file, secrets=[])

    assert code == 1
    assert out == ""
    assert "Zorunlu değişken eksik: password" in err


def test_value_can_come_from_environment(collection_file) -> None:
    code, out, _ = run(collection_file, secrets=["password"], environ={"password": PASSWORD})

    assert code == 0
    assert PASSWORD not in out


def test_missing_environment_value_is_reported(collection_file) -> None:
    code, _, err = run(collection_file, secrets=["password"], environ={})

    assert code == 1
    assert "'password' için değer verilmedi" in err


def test_connection_error_is_reported(collection_file) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused", request=request)

    out = io.StringIO()
    code = run_collection_file(
        collection_file,
        variables=["base_url=http://crm.test"],
        secrets=[f"password={PASSWORD}"],
        sender=HttpxApiSender(transport=httpx.MockTransport(refuse)),
        environ={},
        out=out,
        err=io.StringIO(),
    )

    assert code == 1
    assert "Sunucuya bağlanılamadı" in out.getvalue()
    assert "BAŞARISIZ: 1 hata, 1 atlandı" in out.getvalue()


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("{bozuk", "geçerli JSON değil"),
        (json.dumps({**COLLECTION, "format": "baska"}), "geçersiz koleksiyon: format"),
        (json.dumps({**COLLECTION, "steps": [{"api": 5}]}), "geçersiz API'ye işaret ediyor"),
    ],
)
def test_invalid_file(tmp_path, content, message) -> None:
    path = tmp_path / "k.json"
    path.write_text(content, encoding="utf-8")

    code, _, err = run(path)

    assert code == 1
    assert message in err


def test_missing_file(tmp_path) -> None:
    code, _, err = run(tmp_path / "yok.json")

    assert code == 1
    assert "Dosya bulunamadı" in err


def test_use_case_skips_disabled_steps_and_continues_without_stop_on_failure() -> None:
    failing = SendOutcome(
        ok=True, status_code=500, elapsed_ms=1, request=SentRequest(method="GET", url="x")
    )
    sender = FakeApiSender(failing)
    rule = [status_rule(200)]
    steps = [
        FileStep(api=ApiDefinition(name="A", url="https://x", assertions=rule)),
        FileStep(api=ApiDefinition(name="Kapalı", url="https://x"), enabled=False),
        FileStep(api=ApiDefinition(name="B", url="https://x", method=HttpMethod.POST)),
    ]

    result = RunCollectionFile(sender)(steps, stop_on_failure=False, variables={}, secrets=[])

    assert [(s.name, s.status) for s in result.steps] == [("A", "failed"), ("B", "passed")]
    assert len(sender.calls) == 2
    assert not result.passed
