"""
FastAPI Server & REST API for Autonomous Enterprise Workflow Agent.
Provides endpoints for claim processing, state inspection, caseworker HITL sign-off,
sample claim loading, and frontend static serving.
"""

from __future__ import annotations
from io import BytesIO
import os
from pathlib import Path
from typing import Optional, List
from fastapi import FastAPI, HTTPException, UploadFile, File, Form
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
import json
from fastapi.responses import HTMLResponse, FileResponse, StreamingResponse
from pydantic import BaseModel
from dotenv import load_dotenv
from pypdf import PdfReader
from pypdf.errors import PdfReadError

load_dotenv(Path(__file__).resolve().parent / ".env")

from src.pipeline import run_pipeline, run_pipeline_stream, resume_pipeline, load_state, list_states
from src.models.schemas import ClaimState, DecisionOutcome, CaseworkerDecision

MAX_UPLOAD_BYTES = 10 * 1024 * 1024

app = FastAPI(
    title="Autonomous Enterprise Workflow Agent API",
    description="Backend API for Healthcare & Insurance Claim Document Review Agent",
    version="1.0.0"
)

# Enable CORS for local development
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class ProcessClaimRequest(BaseModel):
    raw_text: str
    claim_id: Optional[str] = None


class ResumeClaimRequest(BaseModel):
    claim_id: str
    action: str  # "approve" or "reject"
    notes: Optional[str] = "Approved following caseworker review."
    caseworker_signature: Optional[str] = "Senior Caseworker J. Smith, RN"


def _extract_uploaded_text(filename: str, content: bytes) -> str:
    suffix = Path(filename).suffix.lower()
    if suffix not in {".txt", ".pdf"}:
        raise HTTPException(status_code=415, detail="Only .txt and .pdf claim documents are supported.")
    if not content:
        raise HTTPException(status_code=400, detail="Uploaded document is empty.")

    if suffix == ".txt":
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise HTTPException(status_code=400, detail="Text documents must use UTF-8 encoding.") from exc
    else:
        if b"%PDF-" not in content[:1024]:
            raise HTTPException(status_code=400, detail="Uploaded PDF is invalid or corrupted.")
        try:
            reader = PdfReader(BytesIO(content), strict=True)
            if reader.is_encrypted:
                raise HTTPException(status_code=400, detail="Encrypted PDFs are not supported.")
            if not reader.pages:
                raise HTTPException(status_code=400, detail="PDF contains no pages.")
            text = "\n".join(page.extract_text() or "" for page in reader.pages).strip()
        except PdfReadError as exc:
            raise HTTPException(status_code=400, detail="Uploaded PDF is invalid or corrupted.") from exc

        if not text:
            if os.getenv("OCR_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}:
                text = _ocr_scanned_pdf(content)
            else:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "code": "ocr_required",
                        "message": (
                            "No selectable text was found. The PDF may be scanned or blank; "
                            "set OCR_ENABLED=true and install the optional OCR dependencies to attempt OCR."
                        ),
                    },
                )
            if not text:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "code": "ocr_no_text",
                        "message": "OCR completed but did not recognize readable claim text.",
                    },
                )

    if len(text.strip()) < 10:
        raise HTTPException(status_code=400, detail="Uploaded document contains too little text.")
    return text


def _ocr_scanned_pdf(content: bytes) -> str:
    try:
        import pypdfium2 as pdfium
        import pytesseract
    except ImportError as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "ocr_unavailable",
                "message": "OCR dependencies are unavailable. Install requirements-ocr.txt and the Tesseract executable.",
            },
        ) from exc

    tesseract_cmd = os.getenv("TESSERACT_CMD", "").strip()
    if tesseract_cmd:
        pytesseract.pytesseract.tesseract_cmd = tesseract_cmd

    try:
        document = pdfium.PdfDocument(content)
        page_text = [
            pytesseract.image_to_string(page.render(scale=2).to_pil(), lang=os.getenv("OCR_LANGUAGE", "eng"))
            for page in document
        ]
    except pytesseract.TesseractNotFoundError as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "ocr_unavailable",
                "message": "Tesseract was not found. Install it or set TESSERACT_CMD to its executable path.",
            },
        ) from exc
    except (OSError, RuntimeError, ValueError, pytesseract.TesseractError, pdfium.PdfiumError) as exc:
        raise HTTPException(
            status_code=422,
            detail={"code": "ocr_failed", "message": "OCR could not read this PDF."},
        ) from exc

    return "\n".join(page_text).strip()


@app.get("/api/health")
def health_check():
    return {"status": "online", "system": "Autonomous Enterprise Workflow Agent", "version": "1.0.0"}


@app.get("/api/samples")
def get_sample_claims():
    """Returns pre-loaded sample claim files for 1-click testing in UI."""
    sample_dir = Path("sample_claims")
    samples = []
    if sample_dir.exists():
        for f in sample_dir.glob("*.txt"):
            try:
                with open(f, "r", encoding="utf-8") as file:
                    content = file.read()
                    samples.append({
                        "filename": f.name,
                        "title": f.stem.replace("_", " ").title(),
                        "content": content
                    })
            except Exception:
                pass
    return sorted(samples, key=lambda x: x["filename"])


@app.post("/api/workflow/process", response_model=ClaimState)
def process_claim_text(req: ProcessClaimRequest):
    """Ingests raw claim text and executes multi-step workflow pipeline."""
    if not req.raw_text or len(req.raw_text.strip()) < 10:
        raise HTTPException(status_code=400, detail="Raw text content is too short or invalid.")
    try:
        state = run_pipeline(req.raw_text, req.claim_id)
        return state
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Workflow execution failed: {str(e)}")


@app.post("/api/workflow/process-stream")
async def process_claim_stream(req: ProcessClaimRequest):
    """Streams real-time backend agent execution progress events via Server-Sent Events (SSE)."""
    if not req.raw_text or len(req.raw_text.strip()) < 10:
        raise HTTPException(status_code=400, detail="Raw text content is too short or invalid.")

    async def event_generator():
        async for event in run_pipeline_stream(req.raw_text, req.claim_id):
            yield f"data: {json.dumps(event)}\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@app.post("/api/workflow/upload", response_model=ClaimState)
async def process_claim_file(file: UploadFile = File(...)):
    """Uploads a UTF-8 text or text-based PDF claim and executes the workflow."""
    try:
        content = await file.read(MAX_UPLOAD_BYTES + 1)
        if len(content) > MAX_UPLOAD_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"Uploaded document exceeds the {MAX_UPLOAD_BYTES}-byte limit.",
            )
        if not file.filename:
            raise HTTPException(status_code=400, detail="Uploaded document must include a filename.")
        text = _extract_uploaded_text(file.filename, content)
        try:
            return run_pipeline(text)
        except Exception as exc:
            raise HTTPException(
                status_code=500,
                detail="Claim workflow failed while processing the uploaded document.",
            ) from exc
    finally:
        await file.close()


@app.post("/api/workflow/resume", response_model=ClaimState)
def resume_claim_workflow(req: ResumeClaimRequest):
    """Submits human caseworker sign-off and resumes a halted HITL claim."""
    outcome = DecisionOutcome.APPROVED if req.action.lower() == "approve" else DecisionOutcome.REJECTED
    decision = CaseworkerDecision(
        action=outcome,
        notes=req.notes or "",
        caseworker_signature=req.caseworker_signature or "Senior Caseworker"
    )
    try:
        updated_state = resume_pipeline(req.claim_id, decision)
        return updated_state
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to resume workflow: {str(e)}")


@app.get("/api/claims", response_model=List[ClaimState])
def get_all_claims():
    """Lists all persisted claims from state storage."""
    return list_states()


@app.get("/api/claims/{claim_id}", response_model=ClaimState)
def get_claim_by_id(claim_id: str):
    """Fetches details for a specific claim by ID."""
    state = load_state(claim_id)
    if not state:
        raise HTTPException(status_code=404, detail=f"Claim ID '{claim_id}' not found.")
    return state


# Mount static frontend directory if built
frontend_dist = Path("frontend/dist")
if frontend_dist.exists():
    app.mount("/assets", StaticFiles(directory=frontend_dist / "assets"), name="assets")

    @app.get("/{full_path:path}")
    def serve_frontend(full_path: str):
        file_path = frontend_dist / full_path
        if file_path.exists() and file_path.is_file():
            return FileResponse(file_path)
        return FileResponse(frontend_dist / "index.html")


if __name__ == "__main__":
    import uvicorn
    print("Starting Autonomous Enterprise Workflow Agent Web Server on http://localhost:8000 ...")
    uvicorn.run(app, host="0.0.0.0", port=8000)
