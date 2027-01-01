"""Request/response models for the Shield-Link service.

Shield-Link orchestrates three physical-inspection and logistics operations:

  QC booking        PO_ISSUED → SUPPLIER_DISPATCH_READY
  QC result webhook SUPPLIER_DISPATCH_READY → QC_PASSED | QC_FAILED
  Freight booking   QC_PASSED → IN_TRANSIT
  Freight milestone IN_TRANSIT → CLEARED (when cargo arrives)
  CHA filing        CHA docs submitted for customs clearance
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from shared.record_merge import Remembering


# ---------------------------------------------------------------------------
# Third-party order record (persisted)
# ---------------------------------------------------------------------------

class ThirdPartyOrderRecord(Remembering):
    """One external provider order — QC booking, freight booking, or CHA filing."""
    FINAL = {"status": frozenset(["CANCELLED", "COMPLETED"])}

    tpo_id: str
    deal_id: str
    order_type: Literal["QC", "FREIGHT", "CHA", "SPACE"]
    """SPACE: ship space reserved before loading (``space.py``). It becomes the FREIGHT order once the
    goods have passed; until then nothing that reads freight orders sees it."""
    provider: str
    status: Literal["PENDING", "BOOKED", "IN_PROGRESS", "COMPLETED", "FAILED", "CANCELLED"]
    ext_ref: str | None = None
    crf_hash: str | None = None

    # Logistics details
    pickup_ready_at: str | None = None
    origin_port: str | None = None
    destination_port: str | None = None
    incoterm: str | None = None
    container_number: str | None = None
    vessel: str | None = None
    voyage: str | None = None
    etd: str | None = None
    eta: str | None = None
    last_milestone: str | None = None
    last_milestone_at: datetime | None = None
    last_milestone_source: str | None = None
    delivered_at: datetime | None = None
    empty_returned_at: datetime | None = None
    """The empty container is back at the carrier's depot (carrier event or staff) — detention stops."""

    leg_id: str | None = None
    """The supplier leg this QC order inspects (multi-supplier deals, todo 13.4)."""

    # QC result (populated by webhook, provider poll or operator)
    qc_result: Literal["PASS", "FAIL", "PENDING"] | None = None
    qc_report_url: str | None = None
    qc_completed_at: datetime | None = None

    # QC lifecycle at the provider (shared/connectors/qc_providers.py)
    channel: str | None = None
    """``api`` (QIMA) · ``portal`` (SGS SMART / BV OneSource Connect) · ``stub`` · ``sandbox``."""
    provider_order_number: str | None = None
    """The provider's own order number (QIMA ``Q26…-PP``, SGS / BV job number)."""
    provider_status: str | None = None
    """REQUESTED · CONFIRMED · INSPECTED · REPORT_ISSUED · CANCELLED."""
    provider_status_code: str | None = None
    provider_status_text: str | None = None
    inspection_date: str | None = None
    """Scheduled inspection day (ISO) — the supplier's ready date or later."""
    goods_ready_date: str | None = None
    """Day the supplier said the lot is produced and packed for inspection."""
    qc_defects: dict[str, Any] = Field(default_factory=dict)
    qc_documents: list[dict[str, Any]] = Field(default_factory=list)
    """Reports kept by PortLess: name, file_type, storage_uri, sha256, size, mime, source."""
    last_polled_at: datetime | None = None
    status_history: list[dict[str, Any]] = Field(default_factory=list)
    superseded: bool = False
    """QC of a supplier that was replaced: it says nothing about the present supplier's goods."""
    inspection_type: str = "PSI"
    """QC phase: ``DUPRO`` (during production), ``PSI`` (pre-shipment — the release
    check that moves the deal), ``PEO`` (pre-customs clearance, before the export filing)."""

    # -- carrier booking lifecycle (FREIGHT orders with a carrier API: Maersk) --
    carrier: str | None = None
    booking_status: str | None = None
    """Carrier's own status: RECEIVED / PENDING_UPDATE / CONFIRMED / REJECTED / CANCELLED / COMPLETED."""
    transport_document_reference: str | None = None
    ebl_status: str | None = None
    """DRAFT / APPROVED / ISSUED / SURRENDERED / VOIDED."""
    ebl_issued_at: datetime | None = None
    vgm_status: str | None = None
    """None → not due yet; ``GATED`` (waiting for an operator) / ``SUBMITTED`` / ``FAILED``."""
    vgm_submitted_at: datetime | None = None
    containers: list[dict[str, Any]] = Field(default_factory=list)
    """[{equipment_reference, iso_code, tare_kg, seal, last_event, last_event_at, location}]"""
    tracking_events: list[dict[str, Any]] = Field(default_factory=list)
    """Normalised carrier events, oldest first (``shared.connectors.maersk.normalize_events``)."""
    note: str | None = None
    """The trade brief sent with the order (``shared.orchestration.trade_brief``)."""

    # Audit
    created_at: datetime
    updated_at: datetime
    provider_payload: dict[str, Any] = Field(default_factory=dict)
    idempotency_key: str | None = None


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------

class QcBookingRequest(BaseModel):
    deal_id: str
    provider: str | None = None
    """QC provider key (sgs/qima/bv/intertek/tuv_sud). When unset the service
    resolves it: buyer-opted provider from the deal's negotiation session,
    else the configured default."""
    pickup_ready_at: str | None = None
    """ISO date string — when the goods will be ready for inspection."""
    location: str | None = None
    """Supplier warehouse address or GPS coords."""
    hs_code: str | None = None
    quantity_mt: float | None = None
    goods_ready_date: str | None = None
    """ISO date the supplier said the goods are 100 % produced and packed."""
    inspection_date: str | None = None
    """ISO date to book; never earlier than the agency's lead time allows."""
    inspection_type: str = "PSI"
    """``DUPRO`` / ``PSI`` / ``PEO`` — only a PSI moves the deal (QC_PASSED / QC_FAILED)."""
    idempotency_key: str | None = None
    leg_id: str | None = None
    """One supplier leg of a multi-supplier deal (todo 13.4): the inspection is at that leg's
    facility; the deal passes QC only when every leg passed (supplier_legs.on_leg_qc_result)."""


class QcQuoteRequest(BaseModel):
    """Quote the QC inspection cost for a provider — used pre-negotiation to
    price the QC component into the buyer's CIF offer."""

    provider: str | None = None
    """QC provider key or alias; default provider when unset."""
    deal_id: str | None = None
    location: str | None = None
    hs_code: str | None = None
    quantity_mt: float | None = None


class QcQuoteResponse(BaseModel):
    provider: str
    display_name: str
    available: bool = True
    inspection_date: str | None = None
    fee_usd: float
    qc_cost_per_unit_usd: float | None = None
    """fee_usd / quantity_mt when a quantity was supplied."""
    currency: str = "USD"
    evidence: dict[str, bool] = Field(default_factory=dict)
    stub: bool = False


class QcProviderInfo(BaseModel):
    """Buyer-facing catalog entry for one supported QC provider."""

    provider: str
    display_name: str
    headquarters: str
    acceptance: str
    api_integration: str
    evidence: dict[str, bool]
    available_in_india: bool
    indicative_fee_usd: float
    channel: str = "api"
    """How PortLess reaches it: ``api`` (status polled) or ``portal`` (booking desk; result by webhook / operator)."""
    notes: str = ""


class QcProvidersResponse(BaseModel):
    default_provider: str
    providers: list[QcProviderInfo]


class FreightBookingRequest(BaseModel):
    deal_id: str
    provider: str | None = None
    """``maersk`` (carrier API) / ``cogoport`` / ``freightos``; None → ``FREIGHT_PROVIDER`` (default maersk)."""
    incoterm: str = "FOB"
    origin_port: str | None = None
    destination_port: str | None = None
    container_type: str = "40HC"
    quantity_mt: float | None = None
    hs_code: str | None = None
    container_numbers: list[str] = Field(default_factory=list)
    seal_numbers: list[str] = Field(default_factory=list)
    expected_departure_date: str | None = None
    """ISO date the goods can leave at the earliest (a reservation made before loading)."""
    space_tpo_id: str | None = None
    """The reserved ship space these goods now travel in; nothing new is booked then."""
    idempotency_key: str | None = None


class FreightQuoteRequest(BaseModel):
    """Quote the freight cost for a lane — used pre-negotiation so the CIF
    price floor covers ocean freight (buyer prices are CIF, supplier Ex-Works).
    Read-only: no booking is created."""

    provider: str | None = None
    """Freight provider (cogoport/freightos); default provider when unset."""
    deal_id: str | None = None
    origin_port: str | None = None
    destination_port: str | None = None
    container_type: str = "40HC"
    quantity_mt: float | None = None
    hs_code: str | None = None
    incoterm: str = "FOB"


class FreightQuoteResponse(BaseModel):
    provider: str
    origin: str | None = None
    destination: str | None = None
    container_type: str = "40HC"
    rate_usd_per_container: float
    containers: int = 1
    total_freight_usd: float
    logistics_cost_per_unit_usd: float | None = None
    """total_freight_usd / quantity_mt when a quantity was supplied."""
    transit_days: int | None = None
    valid_until: str | None = None
    stub: bool = False


class ChaFilingRequest(BaseModel):
    deal_id: str
    provider: str = "icegate"
    documents: list[str] = Field(default_factory=list)
    """List of document IDs (DocuGen doc_ids) to include in the filing."""
    rodtep_declaration: bool = True
    idempotency_key: str | None = None


QcProviderStatus = Literal["REQUESTED", "CONFIRMED", "INSPECTED", "REPORT_ISSUED", "CANCELLED"]


class QcDocumentRef(BaseModel):
    """A report file the provider published: fetched from ``url`` and kept by PortLess."""
    name: str | None = None
    type: str = "INSPECTION_REPORT"
    url: str


class QcWebhookPayload(BaseModel):
    """Inbound webhook from a QC provider (or the portal relay) — a status
    update and / or the inspection result.

    ``result`` set → the report is out (PASS / FAIL moves the deal). Without a
    result the call only records ``status`` (CONFIRMED date, INSPECTED …).
    When the inspector also supervised the container stuffing, the loading
    fields carry what went into the container and the seal applied."""
    ext_ref: str
    result: Literal["PASS", "FAIL"] | None = None
    status: QcProviderStatus | None = None
    provider_order_number: str | None = None
    inspection_date: str | None = None
    report_url: str | None = None
    crf_hash: str | None = None
    completed_at: str | None = None
    notes: str | None = None
    documents: list[QcDocumentRef] = Field(default_factory=list)
    defects: dict[str, Any] = Field(default_factory=dict)
    container_numbers: list[str] = Field(default_factory=list)
    seal_numbers: list[str] = Field(default_factory=list)
    loaded_quantity_mt: float | None = None
    loaded_hs_code: str | None = None
    goods_description: str | None = None
    photos: list[str] = Field(default_factory=list)
    container_surveys: list[dict[str, Any]] = Field(default_factory=list)
    """Empty-container survey per box: container, status (passed / rejected), defects, photos, surveyor."""


class QcStatusUpdateRequest(BaseModel):
    """Operator relay of what the provider's portal or e-mail says (SGS SMART,
    BV OneSource Connect have no API) — same effect as the signed webhook."""
    status: QcProviderStatus
    result: Literal["PASS", "FAIL"] | None = None
    provider_order_number: str | None = None
    inspection_date: str | None = None
    report_url: str | None = None
    crf_hash: str | None = None
    notes: str | None = None
    documents: list[QcDocumentRef] = Field(default_factory=list)
    defects: dict[str, Any] = Field(default_factory=dict)
    container_numbers: list[str] = Field(default_factory=list)
    seal_numbers: list[str] = Field(default_factory=list)
    loaded_quantity_mt: float | None = None
    loaded_hs_code: str | None = None
    goods_description: str | None = None
    photos: list[str] = Field(default_factory=list)
    container_surveys: list[dict[str, Any]] = Field(default_factory=list)
    source: str = "operator"


class QcReadinessRequest(BaseModel):
    """The supplier's goods-ready date for the inspection (heard by phone, or
    corrected by an operator). Books the inspection when the PO stage allows."""
    ready_date: str
    """ISO date the lot is 100 % produced and at least QC_MIN_PACKED_PCT % packed."""
    produced_pct: float | None = Field(default=None, ge=0, le=100)
    packed_pct: float | None = Field(default=None, ge=0, le=100)
    note: str | None = None
    evidence: dict[str, Any] | None = None
    """How the date was heard (relay_evidence.Evidence: call note, WhatsApp, photo)."""


class QcRescheduleRequest(BaseModel):
    """Move the inspection: the booking is cancelled at the provider and a new one made."""
    inspection_date: str
    reason: str = Field(min_length=3)


class QcNotReadyRequest(BaseModel):
    """The inspector came and the goods were not ready."""
    notes: str = Field(min_length=3, max_length=500)
    new_ready_date: str | None = None
    fee_usd: float | None = Field(default=None, ge=0)
    """What the inspector charges for the wasted visit; without it the planned fee is booked."""


class QcOrderView(BaseModel):
    tpo_id: str
    provider: str
    channel: str | None = None
    status: str
    provider_status: str | None = None
    provider_status_code: str | None = None
    provider_status_text: str | None = None
    provider_order_number: str | None = None
    ext_ref: str | None = None
    goods_ready_date: str | None = None
    inspection_date: str | None = None
    qc_result: str | None = None
    qc_report_url: str | None = None
    crf_hash: str | None = None
    qc_defects: dict[str, Any] = Field(default_factory=dict)
    documents: list[dict[str, Any]] = Field(default_factory=list)
    last_polled_at: datetime | None = None
    status_history: list[dict[str, Any]] = Field(default_factory=list)
    booking_email: str | None = None
    portal_url: str | None = None
    created_at: datetime


class DealQcResponse(BaseModel):
    deal_id: str
    qc_status: str | None = None
    """shared.domain.enums.QcStatus — where the inspection stands."""
    qc_status_label: str | None = None
    qc_status_detail: str | None = None
    orders: list[QcOrderView]
    readiness: dict[str, Any] = Field(default_factory=dict)
    """The supplier's goods-ready date and whether PortLess is waiting for it."""
    next_step: str = ""


class LoadedProduct(BaseModel):
    line_no: int = Field(ge=1)
    loaded_mt: float = Field(ge=0, le=100_000)


class LoadingRecordRequest(BaseModel):
    """Supervised loading (stuffing) record: what went into which container
    under which seal — from the inspector's report, entered by an operator or
    posted by the inspection provider."""
    container_numbers: list[str] = Field(min_length=1)
    seal_numbers: list[str] = Field(min_length=1)
    loaded_quantity_mt: float | None = None
    lines: list[LoadedProduct] = Field(default_factory=list)
    """Several products in one order: the loaded tonnes of each; their sum is the loaded quantity."""
    hs_code: str | None = None
    goods_description: str | None = None
    inspector_ref: str | None = None
    photos: list[str] = Field(default_factory=list)
    """Links to stuffing / seal photos."""
    container_surveys: list[dict] = Field(default_factory=list)
    """Empty-container survey per box: container, status (passed / rejected), defects, photos, surveyor."""
    source: str = "operator"


class ManualFreightRequest(BaseModel):
    """A booking made outside the platform."""
    carrier: str = Field(min_length=2, max_length=80)
    booking_reference: str = Field(min_length=3, max_length=60)
    vessel: str | None = Field(default=None, max_length=80)
    voyage: str | None = Field(default=None, max_length=40)
    etd: date | None = None
    eta: date | None = None
    container_numbers: list[str] = Field(default_factory=list)
    """Empty: the containers of the inspector's loading record."""
    bill_of_lading: str | None = Field(default=None, max_length=60)
    origin_port: str | None = None
    destination_port: str | None = None
    cost_usd: float | None = Field(default=None, ge=0)
    evidence: str = Field(min_length=5, max_length=300)
    """Where the booking confirmation is (link, e-mail from the forwarder)."""


class SpaceCancelRequest(BaseModel):
    reason: str = Field(min_length=5, max_length=300)
    fee_usd: float | None = Field(default=None, ge=0)
    """What the carrier charges for it, when known."""


class SpaceFeeRequest(BaseModel):
    fee_usd: float = Field(ge=0)
    evidence: str = Field(min_length=5, max_length=300)


FreightMilestone = Literal["DEPARTED", "IN_TRANSIT", "ARRIVED", "CLEARED", "DELIVERED"]


class FreightMilestonePayload(BaseModel):
    """Inbound webhook from freight provider with shipment milestone."""
    ext_ref: str
    milestone: FreightMilestone
    location: str | None = None
    timestamp: str | None = None
    notes: str | None = None
    seal_numbers: list[str] = Field(default_factory=list)
    """Seal number(s) on the bill of lading — must match the inspector's seal."""
    container_number: str | None = None


class RecordMilestoneRequest(BaseModel):
    """Operator / tracking-poll milestone (no provider signature)."""
    milestone: FreightMilestone
    location: str | None = None
    timestamp: str | None = None
    notes: str | None = None
    source: str = "operator"
    seal_numbers: list[str] = Field(default_factory=list)
    container_number: str | None = None


# ---------------------------------------------------------------------------
# Response models
# ---------------------------------------------------------------------------

class ThirdPartyOrderResponse(BaseModel):
    tpo_id: str
    deal_id: str
    order_type: str
    provider: str
    status: str
    ext_ref: str | None = None
    origin_port: str | None = None
    destination_port: str | None = None
    eta: str | None = None
    qc_result: str | None = None
    container_number: str | None = None
    last_milestone: str | None = None
    last_milestone_at: datetime | None = None
    delivered_at: datetime | None = None
    channel: str | None = None
    provider_status: str | None = None
    provider_order_number: str | None = None
    inspection_date: str | None = None
    inspection_type: str | None = None
    carrier: str | None = None
    booking_status: str | None = None
    transport_document_reference: str | None = None
    ebl_status: str | None = None
    vgm_status: str | None = None
    vessel: str | None = None
    voyage: str | None = None
    etd: str | None = None
    created_at: datetime
    provider_payload: dict[str, Any] = Field(default_factory=dict, exclude=True)
    """What the provider answered (its real fees). For our own bookkeeping only: never in an API answer."""

    @classmethod
    def from_record(cls, r: ThirdPartyOrderRecord) -> "ThirdPartyOrderResponse":
        return cls(
            provider_payload=r.provider_payload or {},
            inspection_type=r.inspection_type if r.order_type == "QC" else None,
            carrier=r.carrier,
            booking_status=r.booking_status,
            transport_document_reference=r.transport_document_reference,
            ebl_status=r.ebl_status,
            vgm_status=r.vgm_status,
            vessel=r.vessel,
            voyage=r.voyage,
            etd=r.etd,
            channel=r.channel,
            provider_status=r.provider_status,
            provider_order_number=r.provider_order_number,
            inspection_date=r.inspection_date,
            tpo_id=r.tpo_id,
            deal_id=r.deal_id,
            order_type=r.order_type,
            provider=r.provider,
            status=r.status,
            ext_ref=r.ext_ref,
            origin_port=r.origin_port,
            destination_port=r.destination_port,
            eta=r.eta,
            qc_result=r.qc_result,
            container_number=r.container_number,
            last_milestone=r.last_milestone,
            last_milestone_at=r.last_milestone_at,
            delivered_at=r.delivered_at,
            created_at=r.created_at,
        )


class DealOrdersResponse(BaseModel):
    deal_id: str
    orders: list[ThirdPartyOrderResponse]
