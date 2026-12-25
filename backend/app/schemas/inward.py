from datetime import date, datetime
import uuid
from typing import Any, Optional
from pydantic import BaseModel, ConfigDict, Field, model_validator


class InwardValidateSerialRequest(BaseModel):
    serial_number: str = Field(..., min_length=1, max_length=100)
    inward_type: Optional[str] = Field(default="stock_in", description="'stock_in', 'return', or 'damaged'")
    product_id: Optional[uuid.UUID] = None


class InwardValidateSerialResponse(BaseModel):
    serial_number: str
    is_valid: bool
    already_exists: bool
    requires_confirmation: bool = False
    warning_not_dispatched: bool = False
    registered_model_name: Optional[str] = None
    registered_model_id: Optional[uuid.UUID] = None
    brand: Optional[str] = None
    model: Optional[str] = None
    unit_type: Optional[str] = None
    has_dual_serial: Optional[bool] = None
    message: Optional[str] = None


class InwardBatchCreate(BaseModel):
    product_id: uuid.UUID
    inward_type: str = Field(default="stock_in", description="'stock_in', 'return', or 'damaged'")
    transaction_date: date = Field(default_factory=date.today)
    invoice_reference: Optional[str] = Field(None, max_length=100)
    serials: list[str] = Field(default_factory=list, description="List of scanned serial numbers")
    unit_types: Optional[dict[str, str]] = Field(default=None, description="Optional mapping of serial to unit_type (indoor/outdoor)")
    remarks: Optional[str] = None
    client_request_id: Optional[str] = Field(None, max_length=100)
    created_at: Optional[datetime] = Field(None, description="Original offline scan/queue timestamp")

    @model_validator(mode="before")
    @classmethod
    def handle_serial_aliases(cls, data: Any) -> Any:
        if isinstance(data, dict):
            if "serials" not in data or not data["serials"]:
                if "serial_numbers" in data:
                    data["serials"] = data["serial_numbers"]
        return data


class InwardProductBatchItem(BaseModel):
    product_id: uuid.UUID
    inward_type: str = Field(default="stock_in", description="'stock_in', 'return', or 'damaged'")
    serials: list[str] = Field(default_factory=list, description="List of scanned serial numbers")
    unit_types: Optional[dict[str, str]] = Field(default=None, description="Optional mapping of serial to unit_type (indoor/outdoor)")

    @model_validator(mode="before")
    @classmethod
    def handle_serial_aliases(cls, data: Any) -> Any:
        if isinstance(data, dict):
            if "serials" not in data or not data["serials"]:
                if "serial_numbers" in data:
                    data["serials"] = data["serial_numbers"]
        return data


class InwardMultiBatchCreate(BaseModel):
    transaction_date: date = Field(default_factory=date.today)
    invoice_reference: Optional[str] = Field(None, max_length=100)
    remarks: Optional[str] = None
    items: list[InwardProductBatchItem] = Field(..., min_length=1)
    client_request_id: Optional[str] = Field(None, max_length=100)
    created_at: Optional[datetime] = Field(None, description="Original offline scan/queue timestamp")


class InwardLineResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    serial_number_id: uuid.UUID
    serial_number: str


class InwardBatchResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    product_id: uuid.UUID
    product_name: str
    brand: str
    model: str
    inward_type: str = "stock_in"
    invoice_reference: Optional[str] = None
    transaction_date: date
    quantity: int
    received_by_user_id: uuid.UUID
    received_by_name: str
    device_id: Optional[uuid.UUID] = None
    device_label: Optional[str] = None
    remarks: Optional[str] = None
    created_at: datetime
    serials: list[str] = []
    unit_types: Optional[dict[str, str]] = None
    verification_status: str = "verified"
    verified_by_user_id: Optional[uuid.UUID] = None
    verified_at: Optional[datetime] = None
    rejection_reason: Optional[str] = None
    category_id: Optional[uuid.UUID] = None
    category_name: Optional[str] = None
    has_dual_serial: Optional[bool] = None
    product_source: Optional[str] = None


class InwardMultiBatchResponse(BaseModel):
    batches: list[InwardBatchResponse] = []
    total_units: int
    invoice_reference: Optional[str] = None
    verification_status: str = "verified"
    pending_verification: bool = False


class PendingInwardSerialItem(BaseModel):
    serial_number: str = Field(..., min_length=1, max_length=100)
    unit_type: Optional[str] = None


class PendingInwardBatchUpdate(BaseModel):
    product_id: Optional[uuid.UUID] = None
    inward_type: Optional[str] = None
    invoice_reference: Optional[str] = Field(None, max_length=100)
    remarks: Optional[str] = None
    has_dual_serial: Optional[bool] = None
    brand: Optional[str] = Field(None, max_length=100)
    model: Optional[str] = Field(None, max_length=150)
    serials: Optional[list[PendingInwardSerialItem]] = None


class InwardRejectRequest(BaseModel):
    reason: Optional[str] = None