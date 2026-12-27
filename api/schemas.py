from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Header(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    currency: str = Field(..., pattern=r"^[A-Z]{3}$")
    customer_code: str = Field(..., min_length=1)
    document_class: str | None = Field(default=None, min_length=1)
    remarks: str = Field(..., min_length=1)


class Rows(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    product_code: str = Field(..., min_length=1, max_length=9)
    quantity: int = Field(..., ge=1)
    unitcode: Literal["BAG", "MT"]
    rate: Decimal = Field(default=Decimal(0), ge=0)


class Data_model(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    header: Header
    paymentMethod: Literal[
        "AGAINST PDC",
        "PDC",
        "AGAINST LC",
        "LC",
        "AGAINST CASH",
        "CASH",
        "AGAINST BG",
        "BG",
    ]
    deliveryAddress: str | None = None
    deliveryContact: str | None = Field(default=None, max_length=30)
    deliveryContactNumber: str | None = Field(default=None, max_length=15)
    plant: Literal["BHAIRAHAWA PLANT", "BHAIRAHAWA", "SUNWOL PLANT", "SUNWOL"]
    truckArrangement: str | None = None
    vehicleNumber: str | None = None
    order_remarks: str | None = None
    lines: list[Rows] = Field(..., min_length=1)

    @model_validator(mode="after")
    def _default_document_class_from_plant(self) -> "Data_model":
        if self.header.document_class is None:
            self.header.document_class = {
                "BHAIRAHAWA PLANT": "F",
                "BHAIRAHAWA": "F",
                "SUNWOL PLANT": "S",
                "SUNWOL": "S",
            }[self.plant]
        return self
