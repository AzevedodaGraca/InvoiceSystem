from datetime import date, datetime
from decimal import Decimal
from typing import Dict, List, Optional
import uuid

from pydantic import BaseModel, ConfigDict, Field, AliasChoices


class InvoiceListResponse(BaseModel):
    id: uuid.UUID
    invoice_number: Optional[str] = None
    company_name: Optional[str] = None
    invoice_date: Optional[date] = None
    subtotal: Optional[Decimal] = None
    vat_amount: Optional[Decimal] = None
    total_amount: Optional[Decimal] = None
    currency: Optional[str] = None
    original_filename: Optional[str] = None
    created_at: datetime

    # Enable support for ORM model mapping (SQLAlchemy objects)
    model_config = ConfigDict(from_attributes=True)


class DashboardSummaryResponse(BaseModel):
    total_invoices_count: int
    total_amount_eur: Decimal
    totals_by_currency: Dict[str, Decimal] = Field(default_factory=dict)
    recent_invoices: List[InvoiceListResponse] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class InvoiceResponse(BaseModel):
    id: uuid.UUID
    invoice_number: Optional[str] = None
    company_name: Optional[str] = None
    delivery_type: Optional[str] = None
    delivery_address: Optional[str] = None
    billing_address: Optional[str] = None
    purchase_order: Optional[str] = None
    vat_number: Optional[str] = None
    invoice_date: Optional[date] = None
    due_date: Optional[date] = None
    subtotal: Optional[Decimal] = None
    vat_amount: Optional[Decimal] = None
    total_amount: Optional[Decimal] = None
    currency: Optional[str] = None
    original_filename: Optional[str] = None
    stored_filename: Optional[str] = None
    file_hash: Optional[str] = None
    raw_text: Optional[str] = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class JobResponse(BaseModel):
    job_id: uuid.UUID = Field(validation_alias=AliasChoices("job_id", "id"))
    id: Optional[uuid.UUID] = Field(default=None, validation_alias=AliasChoices("id", "job_id"))
    status: str
    error_message: Optional[str] = None
    retry_count: Optional[int] = 0
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    invoice: Optional[InvoiceResponse] = None
    is_duplicate: Optional[bool] = False
    existing_invoice: Optional[InvoiceResponse] = None

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class JobDetailResponse(BaseModel):
    job_id: uuid.UUID = Field(validation_alias=AliasChoices("job_id", "id"))
    id: Optional[uuid.UUID] = Field(default=None, validation_alias=AliasChoices("id", "job_id"))
    status: str
    retry_count: int
    error_message: Optional[str] = None
    created_at: datetime
    updated_at: datetime
    lease_expires_at: Optional[datetime] = None
    invoice_id: Optional[uuid.UUID] = None
    invoice: Optional[InvoiceResponse] = None
    is_duplicate: Optional[bool] = False
    existing_invoice: Optional[InvoiceResponse] = None

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class DuplicateInvoiceInfo(BaseModel):
    id: uuid.UUID
    company_name: Optional[str] = None
    invoice_number: Optional[str] = None
    total_amount: Optional[Decimal] = None
    currency: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class DuplicateInvoiceResponse(BaseModel):
    status: str = "duplicate"
    message: str = "This invoice is already registered."
    detail: Optional[str] = None
    existing_invoice: DuplicateInvoiceInfo


class UploadInvoiceResponse(BaseModel):
    filename: str
    message: str
    invoice: Optional[InvoiceResponse] = None
    job_id: Optional[uuid.UUID] = None


class RecoverStaleJobsResponse(BaseModel):
    recovered_count: int
    failed_count: int
    recovered_job_ids: List[str]
    failed_job_ids: List[str]



class ExtractTextRequest(BaseModel):
    filename: str


class ExtractTextResponse(BaseModel):
    filename: str
    text: str
    ocr_used: bool
    parsed_invoice: Optional[dict] = None


class ParseInvoiceRequest(BaseModel):
    filename: str


class ParsedInvoice(BaseModel):
    company_name: Optional[str] = None
    delivery_type: Optional[str] = None
    delivery_address: Optional[str] = None
    billing_address: Optional[str] = None
    invoice_number: Optional[str] = None
    purchase_order: Optional[str] = None
    vat_number: Optional[str] = None
    invoice_date: Optional[str] = None
    due_date: Optional[str] = None
    subtotal: Optional[str] = None
    vat_amount: Optional[str] = None
    total_amount: Optional[str] = None
    currency: Optional[str] = None



class ParseInvoiceResponse(BaseModel):
    filename: str
    message: str
    parsed_invoice: Optional[ParsedInvoice] = None


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=128)
    password: str = Field(..., min_length=1, max_length=256)


class AuthStatusResponse(BaseModel):
    authenticated: bool
    username: str


class LogoutResponse(BaseModel):
    message: str






