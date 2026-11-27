import base64
import json
import logging
import re
import uuid
from urllib.parse import urlparse

import httpx
from fastapi import HTTPException, status
from sqlalchemy.orm import Session
from sqlalchemy import select

from app.core.config import settings
from app.core.enums import DamageSeverity, DamageType
from app.routers.files import UPLOAD_DIR
from app.models.vehicle import Vehicle
from app.models.invoice import Invoice
from app.models.trip import Trip
from app.models.contract import Contract
from app.schemas.ai import (
    OcrScanRequest,
    OcrScanResponse,
    DamageDetectionRequest,
    DamageDetectionResponse,
    DetectedDamageItem,
    AskFleetRequest,
    AskFleetResponse,
    SmartMessageDraftRequest,
    SmartMessageDraftResponse,
)

logger = logging.getLogger("twende.ai")

IMAGE_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
MAX_VISION_BYTES = 4 * 1024 * 1024  # Groq's limit for base64 images


def _clamp01(value, default: float) -> float:
    try:
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return default


class AiService:
    def _call_groq(
        self,
        messages: list[dict],
        max_tokens: int = 500,
        temperature: float = 0.3,
    ) -> str | None:
        """Invokes the Groq OpenAI-compatible Chat Completion API."""
        if not settings.GROQ_API_KEY:
            return None
        try:
            headers = {
                "Authorization": f"Bearer {settings.GROQ_API_KEY}",
                "Content-Type": "application/json",
            }
            payload = {
                "model": settings.GROQ_MODEL,
                "messages": messages,
                "max_tokens": max_tokens,
                "temperature": temperature,
            }
            with httpx.Client(timeout=15.0) as client:
                res = client.post(
                    f"{settings.GROQ_BASE_URL}/chat/completions",
                    json=payload,
                    headers=headers,
                )
                if res.status_code == 200:
                    data = res.json()
                    choices = data.get("choices", [])
                    if choices:
                        return choices[0].get("message", {}).get("content", "").strip()
                else:
                    logger.warning("Groq API returned HTTP %s: %s", res.status_code, res.text)
        except Exception as e:
            logger.error("Failed to query Groq LLM: %s", e)
        return None

    # ── Vision (AI-01 ID scan, AI-02 damage photos) ─────────────────────────

    def _image_data_url(self, url: str, tenant_id: uuid.UUID) -> str:
        """Reads one of this tenant's uploaded images and returns it as a base64 data URL.

        Only files under /uploads/<tenant_id>/ are accepted, so a caller can neither reach
        another tenant's files nor make the server fetch arbitrary URLs.
        """
        path = urlparse(url).path if "://" in url else url
        prefix = f"/uploads/{tenant_id}/"
        if not path.startswith(prefix):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Upload the photo through Twende before scanning it.")
        folder = (UPLOAD_DIR / str(tenant_id)).resolve()
        file = (folder / path[len(prefix):]).resolve()
        if file.parent != folder or not file.is_file():
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Photo not found. Upload it again.")
        mime = IMAGE_TYPES.get(file.suffix.lower())
        if not mime:
            raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "Scanning needs a JPEG, PNG or WebP photo, not a PDF.")
        data = file.read_bytes()
        if len(data) > MAX_VISION_BYTES:
            raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "Photo is too large to scan (4 MB max).")
        return f"data:{mime};base64,{base64.b64encode(data).decode()}"

    def _vision_json(self, prompt: str, images: list[str], max_tokens: int = 700) -> dict:
        """Sends a prompt plus images to the Groq vision model and returns its JSON reply."""
        if not settings.GROQ_API_KEY:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "AI scanning is not configured on this server.")
        content = [{"type": "text", "text": prompt}] + [
            {"type": "image_url", "image_url": {"url": img}} for img in images
        ]
        payload = {
            "model": settings.GROQ_VISION_MODEL,
            "messages": [{"role": "user", "content": content}],
            "max_tokens": max_tokens,
            "temperature": 0,
            "response_format": {"type": "json_object"},
        }
        try:
            with httpx.Client(timeout=45.0) as client:
                res = client.post(
                    f"{settings.GROQ_BASE_URL}/chat/completions",
                    json=payload,
                    headers={"Authorization": f"Bearer {settings.GROQ_API_KEY}"},
                )
        except httpx.HTTPError as e:
            logger.error("Groq vision request failed: %s", e)
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, "The AI service could not be reached. Try again.")
        if res.status_code != 200:
            logger.warning("Groq vision returned HTTP %s: %s", res.status_code, res.text[:500])
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, "The AI service could not read the photo. Try again.")
        text = (res.json().get("choices") or [{}])[0].get("message", {}).get("content") or ""
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            start, end = text.find("{"), text.rfind("}")
            if start != -1 and end > start:
                try:
                    return json.loads(text[start:end + 1])
                except json.JSONDecodeError:
                    pass
        logger.warning("Groq vision reply was not JSON: %s", text[:300])
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "The AI reply could not be understood. Try again.")

    def parse_document_ocr(self, req: OcrScanRequest, tenant_id: uuid.UUID) -> OcrScanResponse:
        """Reads an ID card, passport or driving licence photo. Staff review every field."""
        doc = {"NATIONAL_ID": "national ID card", "PASSPORT": "passport", "DRIVING_LICENCE": "driving licence"}.get(
            req.document_type, "identity document"
        )
        prompt = (
            f"This photo should show a {doc}. Read it and reply with JSON only, using these keys: "
            '"document_number" (ID, passport or licence number exactly as printed, no spaces), '
            '"full_name" (as printed, surname and given names), '
            '"nationality" (country name in English, e.g. "Rwandan"), '
            '"expiry_date" (YYYY-MM-DD, or null if not shown), '
            '"confidence" (0 to 1, how sure you are of the whole reading), '
            '"readable" (false if this is not a legible identity document). '
            "Never guess: use an empty string for any field you cannot read."
        )
        out = self._vision_json(prompt, [self._image_data_url(req.image_url, tenant_id)], max_tokens=300)
        number = str(out.get("document_number") or "").replace(" ", "").strip()
        name = str(out.get("full_name") or "").strip()
        if out.get("readable") is False or not (number or name):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "Could not read this document. Retake the photo in good light, or fill the form by hand.",
            )
        expiry = out.get("expiry_date") or None
        if expiry and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(expiry)):
            expiry = None
        return OcrScanResponse(
            document_number=number,
            full_name=name,
            nationality=str(out.get("nationality") or "").strip(),
            expiry_date=expiry,
            confidence_score=_clamp01(out.get("confidence"), default=0.5),
        )

    def detect_photo_damage(self, req: DamageDetectionRequest, tenant_id: uuid.UUID) -> DamageDetectionResponse:
        """Compares handover and return photos and lists damage that is new at return."""
        if not req.handover_photos or not req.return_photos:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Add both handover and return photos to compare.")
        # The vision model takes at most 5 images per request.
        handover = req.handover_photos[:2]
        returned = req.return_photos[: 5 - len(handover)]
        images = [self._image_data_url(u, tenant_id) for u in handover + returned]
        prompt = (
            f"The first {len(handover)} photo(s) show a rental vehicle at handover; the last {len(returned)} "
            "show the same vehicle at return. List only damage visible at return that is NOT visible at handover. "
            "Ignore dirt, reflections, lighting and angle differences. Reply with JSON only: "
            '{"findings": [{"location": "e.g. Rear right bumper", '
            '"damage_type": one of SCRATCH, DENT, CRACK, TEAR, PUNCTURE, MECHANICAL, OTHER, '
            '"severity": one of LOW, MEDIUM, HIGH, CRITICAL, '
            '"confidence": 0 to 1, "description": "one short sentence"}]}. '
            'If you see no new damage, or the photos do not show comparable views, reply {"findings": []}.'
        )
        out = self._vision_json(prompt, images)
        findings = []
        for f in out.get("findings") or []:
            if not isinstance(f, dict):
                continue
            dtype = str(f.get("damage_type") or "").upper()
            sev = str(f.get("severity") or "").upper()
            findings.append(
                DetectedDamageItem(
                    location=str(f.get("location") or "Unspecified").strip()[:120],
                    damage_type=dtype if dtype in DamageType.__members__ else DamageType.OTHER.value,
                    severity=sev if sev in DamageSeverity.__members__ else DamageSeverity.LOW.value,
                    confidence=_clamp01(f.get("confidence"), default=0.5),
                    description=str(f.get("description") or "").strip()[:500],
                )
            )
        return DamageDetectionResponse(new_damages_detected=bool(findings), findings=findings)

    def ask_fleet_query(
        self, db: Session, tenant_id: uuid.UUID, req: AskFleetRequest
    ) -> AskFleetResponse:
        """Natural language fleet insights powered by Groq LLM + live PostgreSQL context."""
        # 1. Fetch live tenant records for grounded context
        vehicles = (
            db.execute(select(Vehicle).where(Vehicle.tenant_id == tenant_id))
            .scalars()
            .all()
        )
        unpaid_invoices = (
            db.execute(
                select(Invoice)
                .where(Invoice.tenant_id == tenant_id, Invoice.balance_due > 0)
                .limit(10)
            )
            .scalars()
            .all()
        )
        trips = (
            db.execute(select(Trip).where(Trip.tenant_id == tenant_id).limit(10))
            .scalars()
            .all()
        )
        contracts = (
            db.execute(select(Contract).where(Contract.tenant_id == tenant_id).limit(10))
            .scalars()
            .all()
        )

        q_lower = req.query.lower()

        # 2. Select appropriate tabular data based on intent
        if any(w in q_lower for w in ["who owes", "debt", "unpaid", "invoice", "balance", "money"]):
            data_table = [
                {
                    "invoice_number": inv.invoice_number,
                    "customer_id": str(inv.customer_id),
                    "balance_due": float(inv.balance_due),
                    "issue_date": str(inv.issue_date),
                }
                for inv in unpaid_invoices
            ]
        elif any(w in q_lower for w in ["least money", "least revenue", "profit", "trip", "truck"]):
            data_table = [
                {
                    "trip_number": t.trip_number,
                    "truck_id": str(t.truck_id),
                    "revenue": float(t.revenue),
                    "status": t.status.value,
                }
                for t in trips
            ]
        else:
            data_table = [
                {
                    "plate_number": v.plate_number,
                    "make": v.make,
                    "model": v.model,
                    "status": v.status.value,
                    "current_mileage": float(v.current_mileage),
                }
                for v in vehicles[:10]
            ]

        # 3. Context string for LLM reasoning
        total_debt = sum(float(inv.balance_due) for inv in unpaid_invoices)
        fleet_summary = (
            f"Tenant Data Context:\n"
            f"- Registered vehicles: {len(vehicles)}\n"
            f"- Available: {sum(1 for v in vehicles if v.status.value == 'AVAILABLE')}\n"
            f"- Rented: {sum(1 for v in vehicles if v.status.value == 'RENTED')}\n"
            f"- Maintenance: {sum(1 for v in vehicles if v.status.value == 'MAINTENANCE')}\n"
            f"- Unpaid invoices: {len(unpaid_invoices)} (total balance due: {total_debt:,.2f} RWF)\n"
            f"- Active contracts: {len(contracts)}\n"
            f"- Truck trips logged: {len(trips)}\n"
            f"- Sample records in view: {json.dumps(data_table[:5])}\n"
        )

        # 4. Attempt Groq LLM completion
        llm_messages = [
            {
                "role": "system",
                "content": (
                    "You are Twende AI, an intelligent vehicle and fleet operations assistant in Rwanda. "
                    "Answer the user's question clearly, concisely, and accurately based on the provided live fleet context. "
                    "Always mention figures in RWF (Rwandan Francs) when discussing money. "
                    "Provide practical, actionable management advice when applicable."
                ),
            },
            {
                "role": "user",
                "content": f"{fleet_summary}\nQuestion: {req.query}",
            },
        ]

        llm_answer = self._call_groq(llm_messages, max_tokens=300)

        if not llm_answer:
            # Deterministic fallback if offline or API key missing
            if "unpaid" in q_lower or "debt" in q_lower or "who owes" in q_lower:
                llm_answer = f"Found {len(data_table)} unpaid invoices totaling {total_debt:,.2f} RWF."
            elif "trip" in q_lower or "profit" in q_lower:
                llm_answer = f"Here is the performance breakdown for {len(data_table)} recorded truck trips."
            else:
                llm_answer = f"You currently have {len(vehicles)} vehicles registered in your fleet."

        return AskFleetResponse(
            query=req.query,
            answer=llm_answer,
            data_table=data_table,
        )

    def draft_smart_message(
        self, req: SmartMessageDraftRequest
    ) -> SmartMessageDraftResponse:
        """Drafts localized SMS / WhatsApp messages using Groq LLM."""
        name = req.recipient_name
        event = req.event_type.upper()
        lang = req.language.lower()

        # Try Groq generation first
        groq_messages = [
            {
                "role": "system",
                "content": (
                    "You are Twende AI Communication Assistant for car and truck rentals in Rwanda. "
                    "Generate a concise, friendly, and professional SMS / WhatsApp notification. "
                    f"Target language code: '{lang}' ('rw' = Kinyarwanda, 'fr' = French, 'en' = English). "
                    "Respond ONLY with a JSON object containing keys 'subject' and 'body'. Do not output extra explanation."
                ),
            },
            {
                "role": "user",
                "content": (
                    f"Recipient name: {name}\n"
                    f"Event: {event}\n"
                    f"Details: {json.dumps(req.details)}"
                ),
            },
        ]

        raw = self._call_groq(groq_messages, max_tokens=200, temperature=0.2)
        if raw:
            try:
                # Strip markdown code fencing if returned
                cleaned = raw.strip()
                if cleaned.startswith("```"):
                    cleaned = cleaned.split("```")[1]
                    if cleaned.startswith("json"):
                        cleaned = cleaned[4:]
                cleaned = cleaned.strip()
                parsed = json.loads(cleaned)
                if "subject" in parsed and "body" in parsed:
                    return SmartMessageDraftResponse(
                        language=lang,
                        channel="WHATSAPP_SMS",
                        subject=parsed["subject"],
                        body=parsed["body"],
                    )
            except Exception as e:
                logger.warning("Could not parse Groq smart message JSON: %s (raw=%s)", e, raw)

        # Fallback templates if Groq not available
        if lang == "rw":
            if "CONFIRM" in event:
                subject = "Twende - Kwemeza Gusaba Imodoka"
                body = f"Muraho {name}, ubusabe bwawe bwo gukodesha imodoka bwemejwe. Murakoze guhitamo Twende!"
            elif "RETURN" in event:
                subject = "Twende - Kwibutsa kugarura imodoka"
                body = f"Muraho {name}, turakwibutsa ko igihe cyo kugarura imodoka kigeze uyu munsi. Murakoze!"
            else:
                subject = "Twende - Kuriha fagitire"
                body = f"Muraho {name}, fagitire yawe irategereje kwishyurwa. Koresha MTN MoMo cyangwa Airtel Money."
        elif lang == "fr":
            if "CONFIRM" in event:
                subject = "Twende - Confirmation de Réservation"
                body = f"Bonjour {name}, votre réservation de véhicule a été confirmée avec succès. Merci d'avoir choisi Twende!"
            elif "RETURN" in event:
                subject = "Twende - Rappel de Restitution"
                body = f"Bonjour {name}, nous vous rappelons que la restitution de votre véhicule est prévue aujourd'hui."
            else:
                subject = "Twende - Facture en Attente"
                body = f"Bonjour {name}, votre facture est en attente de règlement via MTN MoMo ou carte."
        else:
            if "CONFIRM" in event:
                subject = "Twende - Booking Confirmation"
                body = f"Hello {name}, your vehicle rental booking has been confirmed. Thank you for choosing Twende!"
            elif "RETURN" in event:
                subject = "Twende - Return Reminder"
                body = f"Hello {name}, your vehicle return is scheduled for today. Please remember to arrive on time."
            else:
                subject = "Twende - Payment Due Reminder"
                body = f"Hello {name}, your rental invoice is due. You can pay conveniently via MTN MoMo or card."

        return SmartMessageDraftResponse(
            language=lang,
            channel="WHATSAPP_SMS",
            subject=subject,
            body=body,
        )


ai_service = AiService()
