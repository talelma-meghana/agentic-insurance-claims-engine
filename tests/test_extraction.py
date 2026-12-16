"""
Unit tests for Entity Extractor.
"""

import json
from pathlib import Path

import httpx

from src.extraction import extractor as extractor_module
from src.extraction.extractor import ClaimEntityExtractor


def test_extraction_clean_approve():
    sample_file = Path("sample_claims/clean_approve.txt")
    assert sample_file.exists()
    
    with open(sample_file, "r", encoding="utf-8") as f:
        text = f.read()

    extractor = ClaimEntityExtractor()
    entities, confidence, warnings = extractor.extract(text)

    assert entities.claimant_name == "Sarah Jenkins"
    assert entities.policy_number == "POL-8829104"
    assert entities.claim_amount == 3450.00
    assert confidence == 1.0
    assert len(warnings) == 0


def test_extraction_over_threshold():
    sample_file = Path("sample_claims/over_threshold.txt")
    assert sample_file.exists()
    
    with open(sample_file, "r", encoding="utf-8") as f:
        text = f.read()

    extractor = ClaimEntityExtractor()
    entities, confidence, warnings = extractor.extract(text)

    assert entities.claimant_name == "Robert T. Chen"
    assert entities.policy_number == "POL-4401928"
    assert entities.claim_amount == 45200.00
    assert len(entities.line_items) == 3


def test_extraction_conflicting_data():
    sample_file = Path("sample_claims/conflicting_data.txt")
    assert sample_file.exists()
    
    with open(sample_file, "r", encoding="utf-8") as f:
        text = f.read()

    extractor = ClaimEntityExtractor()
    entities, confidence, warnings = extractor.extract(text)

    assert entities.claimant_name == "Elena Rostova"
    assert entities.policy_number == "POL-5539201"
    assert len(warnings) > 0  # Should detect name variance & conflicting amounts
    assert confidence < 1.0


def test_extraction_clean_reject():
    sample_file = Path("sample_claims/clean_reject.txt")
    assert sample_file.exists()
    
    with open(sample_file, "r", encoding="utf-8") as f:
        text = f.read()

    extractor = ClaimEntityExtractor()
    entities, confidence, warnings = extractor.extract(text)

    assert entities.claimant_name == "Marcus Vance"
    assert entities.policy_number == "INVALID_9999"  # Must NOT be decoy POL-XXXXXXX placeholder!
    assert entities.claim_amount == 0.0


def test_llm_extractor_prompt_formatting_and_fallback(monkeypatch):
    """
    Ensures that when OPENAI_API_KEY is set, try_llm_extract formats the prompt correctly
    (no f-string unescaped brace ValueError) and falls back cleanly if API is unavailable.
    """
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-dummy-key")
    monkeypatch.setenv("LLM_MAX_RETRIES", "0")
    monkeypatch.setattr(
        extractor_module.httpx,
        "post",
        lambda *args, **kwargs: (_ for _ in ()).throw(httpx.ConnectError("unavailable")),
    )
    extractor = ClaimEntityExtractor()
    
    # Should not raise ValueError format specifier exception
    entities, confidence, warnings = extractor.extract_with_provider_fallback("Sample text with Policy Number: POL-1234567")
    assert entities.policy_number == "POL-1234567"
    assert any("LLM extraction failed" in warning for warning in warnings)


def _llm_entity_payload(**overrides):
    payload = {
        "claimant_name": "Sarah Jenkins",
        "policy_number": "POL-8829104",
        "claim_amount": 3450.0,
        "date_of_service": "October 02, 2025",
        "provider_name": "Metro Health Orthopedics",
        "diagnosis_code": "M25.561",
        "procedure_code": "CPT-73721",
        "line_items": [{"description": "MRI scan", "amount": 2400.0}],
        "confidence": 0.96,
        "warnings": [],
    }
    payload.update(overrides)
    return payload


def _llm_http_response(payload, status_code=200):
    return httpx.Response(
        status_code,
        json={"choices": [{"message": {"content": json.dumps(payload)}}]},
        request=httpx.Request("POST", "https://llm.example/v1/chat/completions"),
    )


def test_llm_extraction_validates_structured_response(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("LLM_MAX_RETRIES", "0")
    monkeypatch.setattr(
        extractor_module.httpx,
        "post",
        lambda *args, **kwargs: _llm_http_response(_llm_entity_payload()),
    )

    entities, confidence, warnings = ClaimEntityExtractor().extract_with_provider_fallback(
        "Claimant Name: Sarah Jenkins\nPolicy Number: POL-8829104\nTotal Claim Amount: $3,450.00"
    )

    assert entities.claimant_name == "Sarah Jenkins"
    assert entities.claim_amount == 3450.0
    assert entities.line_items[0].description == "MRI scan"
    assert confidence == 0.96
    assert warnings == []


def test_llm_extraction_retries_transient_http_error(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("LLM_MAX_RETRIES", "1")
    calls = []

    def post(*args, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return _llm_http_response({}, status_code=503)
        return _llm_http_response(_llm_entity_payload())

    monkeypatch.setattr(extractor_module.httpx, "post", post)
    monkeypatch.setattr(extractor_module.time, "sleep", lambda _: None)

    result = ClaimEntityExtractor().try_llm_extract("claim text")

    assert result is not None
    assert len(calls) == 2
    assert calls[0]["timeout"].read == 15.0


def test_llm_extraction_retries_timeout_then_uses_heuristic(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("LLM_MAX_RETRIES", "1")
    calls = []

    def post(*args, **kwargs):
        calls.append(kwargs)
        raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(extractor_module.httpx, "post", post)
    monkeypatch.setattr(extractor_module.time, "sleep", lambda _: None)

    entities, _, warnings = ClaimEntityExtractor().extract_with_provider_fallback(
        "Policy Number: POL-1234567"
    )

    assert len(calls) == 2
    assert entities.policy_number == "POL-1234567"
    assert any("LLM extraction failed (ReadTimeout)" in warning for warning in warnings)


def test_llm_extraction_rejects_invalid_json_schema_and_uses_heuristic(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("LLM_MAX_RETRIES", "0")
    invalid_payload = _llm_entity_payload(claim_amount="3450.00")
    monkeypatch.setattr(
        extractor_module.httpx,
        "post",
        lambda *args, **kwargs: _llm_http_response(invalid_payload),
    )
    text = Path("sample_claims/clean_approve.txt").read_text(encoding="utf-8")

    entities, _, warnings = ClaimEntityExtractor().extract_with_provider_fallback(text)

    assert entities.claimant_name == "Sarah Jenkins"
    assert entities.claim_amount == 3450.0
    assert any("LLM extraction failed" in warning for warning in warnings)


def test_llm_extraction_detects_conflicts_with_heuristic_values(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("LLM_MAX_RETRIES", "0")
    conflicting = _llm_entity_payload(claimant_name="Different Person", claim_amount=9000.0)
    monkeypatch.setattr(
        extractor_module.httpx,
        "post",
        lambda *args, **kwargs: _llm_http_response(conflicting),
    )
    text = Path("sample_claims/clean_approve.txt").read_text(encoding="utf-8")

    entities, confidence, warnings = ClaimEntityExtractor().extract_with_provider_fallback(text)

    assert entities.claimant_name == "Different Person"
    assert entities.claim_amount == 9000.0
    assert any("LLM and heuristic values conflict" in warning for warning in warnings)
    assert confidence < 0.8


def test_extraction_policy_renewal_conflict():
    sample_file = Path("sample_claims/policy_renewal_conflict.txt")
    assert sample_file.exists()
    
    with open(sample_file, "r", encoding="utf-8") as f:
        text = f.read()

    extractor = ClaimEntityExtractor()
    entities, confidence, warnings = extractor.extract(text)

    assert entities.claimant_name == "Diane Okafor"
    assert entities.policy_number == "POL-7734410"
    assert entities.claim_amount == 10050.75
    assert confidence == 1.0


def test_extraction_multiple_policy_refs():
    sample_file = Path("sample_claims/multiple_policy_refs.txt")
    assert sample_file.exists()
    
    with open(sample_file, "r", encoding="utf-8") as f:
        text = f.read()

    extractor = ClaimEntityExtractor()
    entities, confidence, warnings = extractor.extract(text)

    assert entities.claimant_name == "Miguel Santos"
    assert entities.claim_amount == 640.00
    assert len(warnings) == 1
    assert "Multiple policy numbers detected" in warnings[0]
    assert confidence == 0.8



