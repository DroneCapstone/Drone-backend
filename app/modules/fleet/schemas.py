from pydantic import BaseModel, ConfigDict
from datetime import datetime
from typing import List, Optional, Union
from app.modules.fleet.models import WorkOrderStatus, BatteryAvailableStatus, compute_battery_available_status

# ==================== DTO CHO CHECK AVAILABILITY ====================
class CheckAvailabilityRequest(BaseModel):
    scheduled_time: datetime
    payload_weight_kg: float
    estimated_energy_wh: Optional[float] = None # Lấy từ AI Model Prediction để lọc Pin

class AvailableDroneSchema(BaseModel):
    # Cấu hình để Pydantic convert từ SQLAlchemy instance
    model_config = ConfigDict(from_attributes=True)
    
    id: Union[str, int]
    name: str
    model: str
    payload_capacity_kg: float
    status: str

class AvailableBatterySchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    
    id: str
    serial_number: Optional[str] = None
    capacity_wh: float
    status: str
    drone_id: Optional[Union[str, int]] = None

    current_hub_id: Optional[int] = None
    charge_level_pct: Optional[int] = None
    create_at: Optional[datetime] = None
    update_at: Optional[datetime] = None
    battery_model: Optional[str] = None
    available_status: Optional[BatteryAvailableStatus] = None  # computed, không lưu DB

    @classmethod
    def from_battery(cls, battery) -> "AvailableBatterySchema":
        """Tạo schema kèm computed available_status từ Battery ORM object."""
        data = {c.name: getattr(battery, c.name) for c in battery.__table__.columns}
        data["available_status"] = compute_battery_available_status(battery)
        return cls(**data)

class AvailabilityResponse(BaseModel):
    available_drones: List[AvailableDroneSchema]
    available_batteries: List[AvailableBatterySchema]


# ==================== DTO CHO WORK ORDER (BẢO TRÌ) ====================
class WorkOrderCreate(BaseModel):
    drone_id: Optional[Union[str, int]] = None
    battery_id: Optional[str] = None
    issue_description: str
    alert_id: Optional[int] = None
    parts_replaced: Optional[list[dict]] = None  # [{part_category_id: int, quantity: int}, ...]

class WorkOrderUpdate(BaseModel):
    issue_description: Optional[str] = None
    action_taken: Optional[str] = None
    parts_replaced: Optional[list[dict]] = None  # [{part_category_id: int, quantity: int}, ...]

class InspectionUpdate(BaseModel):
    action_taken: str
    status: WorkOrderStatus
    diagnosis: Optional[str] = None
    resulting_drone_status: Optional[str] = None
    proof_image_url: Optional[str] = None  # Base64 Data URL or URL to proof image
    parts_replaced_proof_url: Optional[str] = None  # Proof image showing parts replaced
    inspection_items: Optional[list[dict]] = None  # [{item, checked, status, note}, ...]
    defect_type: Optional[str] = None  # Auto-generate inspection_items from defect type (MOTOR_ESC, SIGNAL_LOSS, BATTERY_BMS, SENSOR_GPS, FRAME_DAMAGE, PROPELLER_DAMAGE)

class WorkOrderResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    drone_id: Optional[Union[str, int]] = None
    battery_id: Optional[str] = None
    technician_id: str
    issue_description: str
    action_taken: Optional[str] = None
    status: WorkOrderStatus
    resolved_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
    alert_id: Optional[int] = None
    title: Optional[str] = None
    priority: Optional[str] = None
    created_by: Optional[str] = None
    assigned_to: Optional[str] = None
    scheduled_at: Optional[datetime] = None
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    diagnosis: Optional[str] = None  # ← Thêm diagnosis
    drone_code: Optional[str] = None
    model: Optional[str] = None
    assigned_technician_name: Optional[str] = None
    parts_replaced_json: Optional[list] = None  # [{part_category_id, quantity}, ...]
    resulting_drone_status: Optional[str] = None  # Status technician chose after completion
    inspection_items_json: Optional[list] = None  # [{item, checked, status, note}, ...]
    status_logs_json: Optional[list] = None  # Log of status changes
    proof_image_url: Optional[str] = None  # Proof image for work order (before/after/during) - Base64 Data URL
    parts_replaced_proof_url: Optional[str] = None  # Proof image for parts replaced - Base64 Data URL