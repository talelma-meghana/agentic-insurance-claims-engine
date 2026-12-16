"""
Integration tests for FastAPI REST API endpoints.
"""

from io import BytesIO
from pathlib import Path
import sys

from fastapi.testclient import TestClient
from pypdf import PdfWriter

import server
from server import app

client = TestClient(app)


def test_api_health():
    response = client.get("/api/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "online"
    assert "Autonomous Enterprise Workflow Agent" in data["system"]


def test_api_get_samples():
    response = client.get("/api/samples")
    assert response.status_code == 200
    samples = response.json()
    assert isinstance(samples, list)
    assert len(samples) >= 4
    filenames = [s["filename"] for s in samples]
    assert "clean_approve.txt" in filenames
    assert "clean_reject.txt" in filenames
    assert "over_threshold.txt" in filenames
    assert "conflicting_data.txt" in filenames


def test_api_process_clean_approve():
    with open("sample_claims/clean_approve.txt", "r", encoding="utf-8") as f:
        text = f.read()

    response = client.post("/api/workflow/process", json={"raw_text": text})
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "resolved_approved"
    assert data["decision"] == "approved"
    assert data["extracted_entities"]["claimant_name"] == "Sarah Jenkins"
    assert data["extracted_entities"]["policy_number"] == "POL-8829104"


def test_api_process_over_threshold_and_resume():
    with open("sample_claims/over_threshold.txt", "r", encoding="utf-8") as f:
        text = f.read()

    # 1. Process claim -> MUST HALT for HITL review
    response = client.post("/api/workflow/process", json={"raw_text": text})
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "pending_human_review"
    claim_id = data["claim_id"]

    # 2. Fetch claim by ID via API
    get_resp = client.get(f"/api/claims/{claim_id}")
    assert get_resp.status_code == 200
    assert get_resp.json()["claim_id"] == claim_id

    # 3. Resume claim via API
    resume_payload = {
        "claim_id": claim_id,
        "action": "approve",
        "notes": "Verified surgery authorization with CMO.",
        "caseworker_signature": "Dr. Vance"
    }
    resume_resp = client.post("/api/workflow/resume", json=resume_payload)
    assert resume_resp.status_code == 200
    resumed_data = resume_resp.json()
    assert resumed_data["status"] == "resolved_approved"
    assert resumed_data["decision"] == "approved"
    assert resumed_data["caseworker_decision"]["caseworker_signature"] == "Dr. Vance"


def test_api_process_clean_reject():
    with open("sample_claims/clean_reject.txt", "r", encoding="utf-8") as f:
        text = f.read()

    response = client.post("/api/workflow/process", json={"raw_text": text})
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "resolved_rejected"
    assert data["decision"] == "rejected"
    assert data["extracted_entities"]["policy_number"] == "INVALID_9999"


def test_api_claim_not_found_404():
    response = client.get("/api/claims/NON_EXISTENT_ID_999")
    assert response.status_code == 404


def test_api_upload_txt_preserves_text_claim_workflow():
    with open("sample_claims/clean_approve.txt", "rb") as claim_file:
        response = client.post(
            "/api/workflow/upload",
            files={"file": ("clean_approve.txt", claim_file, "text/plain")},
        )

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "resolved_approved"
    assert data["extracted_entities"]["claimant_name"] == "Sarah Jenkins"


def test_api_upload_pdf_extracts_claim_text():
    with open("sample_claims/Alzheimer.pdf", "rb") as claim_file:
        response = client.post(
            "/api/workflow/upload",
            files={"file": ("claim.pdf", claim_file, "application/pdf")},
        )

    assert response.status_code == 200
    assert "Patient Information" in response.json()["raw_text"]


def test_api_upload_rejects_unsupported_file_type():
    response = client.post(
        "/api/workflow/upload",
        files={"file": ("claim.docx", b"some claim content", "application/octet-stream")},
    )

    assert response.status_code == 415


def test_api_upload_rejects_empty_file():
    response = client.post(
        "/api/workflow/upload",
        files={"file": ("empty.txt", b"", "text/plain")},
    )

    assert response.status_code == 400


def test_api_upload_rejects_non_utf8_text():
    response = client.post(
        "/api/workflow/upload",
        files={"file": ("invalid.txt", b"\xff\xfe\x00", "text/plain")},
    )

    assert response.status_code == 400


def test_api_upload_rejects_oversized_file(monkeypatch):
    monkeypatch.setattr(server, "MAX_UPLOAD_BYTES", 32)
    response = client.post(
        "/api/workflow/upload",
        files={"file": ("large.txt", b"x" * 33, "text/plain")},
    )

    assert response.status_code == 413


def test_api_upload_rejects_corrupted_pdf():
    response = client.post(
        "/api/workflow/upload",
        files={"file": ("corrupted.pdf", b"%PDF-1.7\nnot a valid PDF", "application/pdf")},
    )

    assert response.status_code == 400


def test_api_upload_rejects_encrypted_pdf():
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.encrypt("test-password")
    pdf_content = BytesIO()
    writer.write(pdf_content)

    response = client.post(
        "/api/workflow/upload",
        files={"file": ("encrypted.pdf", pdf_content.getvalue(), "application/pdf")},
    )

    assert response.status_code == 400


def test_api_upload_reports_ocr_required_when_pdf_has_no_text():
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    pdf_content = BytesIO()
    writer.write(pdf_content)

    response = client.post(
        "/api/workflow/upload",
        files={"file": ("scanned.pdf", pdf_content.getvalue(), "application/pdf")},
    )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "ocr_required"


def test_api_upload_reports_unavailable_when_ocr_dependencies_are_missing(monkeypatch):
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    pdf_content = BytesIO()
    writer.write(pdf_content)
    monkeypatch.setenv("OCR_ENABLED", "true")
    monkeypatch.setitem(sys.modules, "pypdfium2", None)

    response = client.post(
        "/api/workflow/upload",
        files={"file": ("scanned.pdf", pdf_content.getvalue(), "application/pdf")},
    )

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "ocr_unavailable"


def test_api_upload_processes_text_returned_by_ocr(monkeypatch):
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    pdf_content = BytesIO()
    writer.write(pdf_content)
    monkeypatch.setenv("OCR_ENABLED", "true")
    monkeypatch.setattr(
        server,
        "_ocr_scanned_pdf",
        lambda _: Path("sample_claims/clean_approve.txt").read_text(encoding="utf-8"),
    )

    response = client.post(
        "/api/workflow/upload",
        files={"file": ("scanned.pdf", pdf_content.getvalue(), "application/pdf")},
    )

    assert response.status_code == 200
    assert response.json()["extracted_entities"]["claimant_name"] == "Sarah Jenkins"
