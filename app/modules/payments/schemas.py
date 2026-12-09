from pydantic import BaseModel, ConfigDict
from datetime import datetime
from typing import Optional


class TransactionResponse(BaseModel):
    """Response schema cho một giao dịch/transaction."""
    model_config = ConfigDict(from_attributes=True)

    payment_id: str
    order_id: str
    customer_id: Optional[str] = None
    amount: float
    payment_status: str
    paid_at: Optional[datetime] = None
    refund_at: Optional[datetime] = None
    refund_amount: Optional[float] = None
    refund_reason: Optional[str] = None
    created_at: Optional[datetime] = None
    # Refund eligibility — FE dùng để ẩn/hiện nút Refund
    can_refund: bool = False
    refundable_amount: float = 0.0
    refund_unavailable_reason: Optional[str] = None


class RefundListResponse(BaseModel):
    """Response schema cho một refund trong danh sách hoàn tiền."""
    model_config = ConfigDict(from_attributes=True)

    refund_id: str  # Dùng order_id làm refund_id
    order_id: str
    refund_amount: float
    reason: str
    status: str  # "PENDING", "COMPLETED", "FAILED", "CANCELLED"
    processed_at: Optional[datetime] = None  # refund_at
    late_delivery_info: Optional[dict] = None
