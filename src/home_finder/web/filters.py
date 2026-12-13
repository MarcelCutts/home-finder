"""PropertyFilter model and FastAPI dependency for dashboard filter parsing."""

from __future__ import annotations

from typing import Annotated, Final

from fastapi import Depends, Query
from pydantic import BaseModel, field_validator

from home_finder.models import PropertyHighlight, PropertyLowlight, UserStatus
from home_finder.models.quality import lowlight_display_label

# ---------------------------------------------------------------------------
# Valid option sets (moved from routes.py)
# ---------------------------------------------------------------------------

VALID_SORT_OPTIONS: Final = {
    "newest",
    "price_asc",
    "price_desc",
    "fit_desc",
    "longest_listed",
}
# With hundreds of homes saved, the best matches belong on the first page.
DEFAULT_SORT: Final = "fit_desc"
VALID_USER_STATUSES: Final = {s.value for s in UserStatus}
VALID_PROPERTY_TYPES: Final = {
    "victorian",
    "edwardian",
    "georgian",
    "new_build",
    "purpose_built",
    "warehouse",
    "ex_council",
    "period_conversion",
}
VALID_NATURAL_LIGHT: Final = {"excellent", "good", "fair", "poor"}
VALID_HOB_TYPES: Final = {"gas", "induction", "electric"}
VALID_VALUE_RATINGS: Final = {"excellent", "good", "fair", "poor"}
VALID_FLOOR_LEVELS: Final = {"basement", "ground", "lower", "upper", "top"}
VALID_BUILDING_CONSTRUCTION: Final = {"solid_brick", "concrete", "timber_frame", "mixed"}
VALID_OFFICE_SEPARATION: Final = {"dedicated_room", "separate_area", "shared_space", "none"}
VALID_HOSTING_LAYOUT: Final = {"excellent", "good", "awkward", "poor"}
VALID_HOSTING_NOISE_RISK: Final = {"low", "moderate", "high"}
VALID_BROADBAND_TYPE: Final = {"fttp", "fttc", "cable", "standard"}

VALID_TAGS: Final = {v.value for v in PropertyHighlight} | {v.value for v in PropertyLowlight}

# Single source of truth for temporal filter options: (query_value, label, days)
ADDED_OPTIONS: Final = (
    ("1d", "Today", 1),
    ("3d", "Last 3 days", 3),
    ("7d", "Last week", 7),
    ("30d", "Last month", 30),
)
VALID_ADDED_OPTIONS: Final = {v for v, _, _ in ADDED_OPTIONS}


def page_count(total: int, per_page: int) -> int:
    """Return the last valid page number, including page one for empty results."""
    return max(1, (total + per_page - 1) // per_page)


def _parse_optional_int(value: str | None) -> int | None:
    """Parse a string to int, returning None for empty/whitespace/non-numeric values."""
    if value is None:
        return None
    value = value.strip()
    if not value:
        return None
    try:
        return int(value)
    except (ValueError, TypeError):
        return None


def _validate_enum_field(value: object, valid_set: set[str]) -> str | None:
    """Strip, lowercase, and validate against a set. Returns None if invalid."""
    if not value:
        return None
    cleaned = str(value).strip().lower()
    return cleaned if cleaned in valid_set else None


# ---------------------------------------------------------------------------
# PropertyFilter model
# ---------------------------------------------------------------------------


class PropertyFilter(BaseModel):
    """Validated dashboard filter parameters.

    All fields default to None/[] (no filter). Validators coerce strings
    to the correct type and silently discard invalid values.
    """

    min_price: int | None = None
    max_price: int | None = None
    bedrooms: int | None = None
    min_fit_score: int | None = None
    area: str | None = None
    property_type: str | None = None
    outdoor_space: str | None = None
    natural_light: str | None = None
    pets: str | None = None
    value_rating: str | None = None
    hob_type: str | None = None
    floor_level: str | None = None
    building_construction: str | None = None
    office_separation: str | None = None
    hosting_layout: str | None = None
    hosting_noise_risk: str | None = None
    broadband_type: str | None = None
    min_living_room_sqm: int | None = None
    min_floor_area_sqm: int | None = None
    tags: list[str] = []
    added: str | None = None
    status: str | None = None
    processing: str | None = None
    off_market: str | None = None

    # --- validators ---

    @field_validator("min_price", "max_price", mode="before")
    @classmethod
    def coerce_price(cls, v: object) -> int | None:
        if v is None:
            return None
        parsed = v if isinstance(v, int) else _parse_optional_int(str(v))
        # Keep the same "ignore invalid input" behavior for integers that
        # Python accepts but SQLite cannot bind.
        return parsed if parsed is not None and -(2**63) <= parsed < 2**63 else None

    @field_validator("bedrooms", mode="before")
    @classmethod
    def coerce_bedrooms(cls, v: object) -> int | None:
        if v is None:
            return None
        parsed = v if isinstance(v, int) else _parse_optional_int(str(v))
        if parsed is None:
            return None
        return max(0, min(10, parsed))

    @field_validator("min_fit_score", mode="before")
    @classmethod
    def coerce_min_fit_score(cls, v: object) -> int | None:
        if v is None:
            return None
        parsed = v if isinstance(v, int) else _parse_optional_int(str(v))
        if parsed is None:
            return None
        return max(0, min(100, parsed))

    @field_validator("area", mode="before")
    @classmethod
    def clean_area(cls, v: object) -> str | None:
        if v is None:
            return None
        s = str(v).strip()
        return s if s else None

    @field_validator("property_type", mode="before")
    @classmethod
    def validate_property_type(cls, v: object) -> str | None:
        return _validate_enum_field(v, VALID_PROPERTY_TYPES)

    @field_validator("outdoor_space", mode="before")
    @classmethod
    def validate_outdoor_space(cls, v: object) -> str | None:
        if not v:
            return None
        cleaned = str(v).strip().lower()
        return cleaned if cleaned in ("yes", "no", "unknown") else None

    @field_validator("natural_light", mode="before")
    @classmethod
    def validate_natural_light(cls, v: object) -> str | None:
        return _validate_enum_field(v, VALID_NATURAL_LIGHT)

    @field_validator("pets", mode="before")
    @classmethod
    def validate_pets(cls, v: object) -> str | None:
        if not v:
            return None
        cleaned = str(v).strip().lower()
        return "yes" if cleaned == "yes" else None

    @field_validator("value_rating", mode="before")
    @classmethod
    def validate_value_rating(cls, v: object) -> str | None:
        return _validate_enum_field(v, VALID_VALUE_RATINGS)

    @field_validator("hob_type", mode="before")
    @classmethod
    def validate_hob_type(cls, v: object) -> str | None:
        return _validate_enum_field(v, VALID_HOB_TYPES)

    @field_validator("floor_level", mode="before")
    @classmethod
    def validate_floor_level(cls, v: object) -> str | None:
        return _validate_enum_field(v, VALID_FLOOR_LEVELS)

    @field_validator("building_construction", mode="before")
    @classmethod
    def validate_building_construction(cls, v: object) -> str | None:
        return _validate_enum_field(v, VALID_BUILDING_CONSTRUCTION)

    @field_validator("office_separation", mode="before")
    @classmethod
    def validate_office_separation(cls, v: object) -> str | None:
        return _validate_enum_field(v, VALID_OFFICE_SEPARATION)

    @field_validator("hosting_layout", mode="before")
    @classmethod
    def validate_hosting_layout(cls, v: object) -> str | None:
        return _validate_enum_field(v, VALID_HOSTING_LAYOUT)

    @field_validator("hosting_noise_risk", mode="before")
    @classmethod
    def validate_hosting_noise_risk(cls, v: object) -> str | None:
        return _validate_enum_field(v, VALID_HOSTING_NOISE_RISK)

    @field_validator("broadband_type", mode="before")
    @classmethod
    def validate_broadband_type(cls, v: object) -> str | None:
        return _validate_enum_field(v, VALID_BROADBAND_TYPE)

    @field_validator("min_living_room_sqm", mode="before")
    @classmethod
    def coerce_min_living_room_sqm(cls, v: object) -> int | None:
        if v is None:
            return None
        parsed = v if isinstance(v, int) else _parse_optional_int(str(v))
        if parsed is None:
            return None
        return max(5, min(60, parsed))

    @field_validator("min_floor_area_sqm", mode="before")
    @classmethod
    def coerce_min_floor_area_sqm(cls, v: object) -> int | None:
        if v is None:
            return None
        parsed = v if isinstance(v, int) else _parse_optional_int(str(v))
        if parsed is None:
            return None
        return max(15, min(200, parsed))

    @field_validator("tags", mode="before")
    @classmethod
    def filter_tags(cls, v: object) -> list[str]:
        if not v:
            return []
        if isinstance(v, list):
            # Repeated identical tags cannot strengthen a filter. Deduplicate
            # before building SQL so expression depth is bounded by VALID_TAGS.
            return list(dict.fromkeys(t for t in v if isinstance(t, str) and t in VALID_TAGS))
        return []

    @field_validator("added", mode="before")
    @classmethod
    def validate_added(cls, v: object) -> str | None:
        return _validate_enum_field(v, VALID_ADDED_OPTIONS)

    @field_validator("status", mode="before")
    @classmethod
    def validate_status(cls, v: object) -> str | None:
        return _validate_enum_field(v, VALID_USER_STATUSES)

    @field_validator("processing", mode="before")
    @classmethod
    def validate_processing(cls, v: object) -> str | None:
        return _validate_enum_field(v, {"assessed", "unassessed"})

    @field_validator("off_market", mode="before")
    @classmethod
    def validate_off_market(cls, v: object) -> str | None:
        return _validate_enum_field(v, {"show", "only"})

    # --- convenience methods ---

    def query_params(self) -> list[tuple[str, str]]:
        """Serialize validated fields, preserving zero and repeated tag parameters."""
        params: list[tuple[str, str]] = []
        for name, value in self.model_dump().items():
            if name == "tags":
                params.extend(("tag", tag) for tag in value)
            elif value is not None:
                params.append((name, str(value)))
        return params

    def active_filter_chips(self) -> list[dict[str, str]]:
        """Build filter chip descriptors for template rendering."""
        chips: list[dict[str, str]] = []
        if self.bedrooms is not None:
            label = "Studio" if self.bedrooms == 0 else f"{self.bedrooms} bed"
            chips.append({"key": "bedrooms", "label": label})
        if self.min_price is not None:
            chips.append({"key": "min_price", "label": f"Min \u00a3{self.min_price:,}"})
        if self.max_price is not None:
            chips.append({"key": "max_price", "label": f"Max \u00a3{self.max_price:,}"})
        if self.min_fit_score is not None:
            chips.append({"key": "min_fit_score", "label": f"Fit {self.min_fit_score}+"})
        if self.area:
            chips.append({"key": "area", "label": self.area})
        if self.added:
            label = next((lbl for v, lbl, _ in ADDED_OPTIONS if v == self.added), self.added)
            chips.append({"key": "added", "label": label})
        if self.property_type:
            chips.append(
                {
                    "key": "property_type",
                    "label": self.property_type.replace("_", " ").title(),
                }
            )
        if self.outdoor_space:
            chips.append({"key": "outdoor_space", "label": f"Outdoor: {self.outdoor_space}"})
        if self.natural_light:
            chips.append(
                {
                    "key": "natural_light",
                    "label": f"{self.natural_light.title()} light",
                }
            )
        if self.pets:
            chips.append({"key": "pets", "label": "Pets allowed"})
        if self.value_rating:
            chips.append(
                {
                    "key": "value_rating",
                    "label": f"{self.value_rating.title()} value",
                }
            )
        if self.hob_type:
            chips.append({"key": "hob_type", "label": f"{self.hob_type.title()} hob"})
        if self.floor_level:
            chips.append(
                {
                    "key": "floor_level",
                    "label": f"{self.floor_level.title()} floor",
                }
            )
        if self.building_construction:
            chips.append(
                {
                    "key": "building_construction",
                    "label": self.building_construction.replace("_", " ").title(),
                }
            )
        if self.office_separation:
            chips.append(
                {
                    "key": "office_separation",
                    "label": self.office_separation.replace("_", " ").title(),
                }
            )
        if self.hosting_layout:
            chips.append(
                {
                    "key": "hosting_layout",
                    "label": f"{self.hosting_layout.title()} hosting",
                }
            )
        if self.hosting_noise_risk:
            chips.append(
                {
                    "key": "hosting_noise_risk",
                    "label": f"{self.hosting_noise_risk.title()} noise risk",
                }
            )
        if self.broadband_type:
            chips.append(
                {
                    "key": "broadband_type",
                    "label": f"{self.broadband_type.upper()} broadband",
                }
            )
        if self.min_living_room_sqm is not None:
            chips.append(
                {
                    "key": "min_living_room_sqm",
                    "label": f"Min {self.min_living_room_sqm}m\u00b2 living",
                }
            )
        if self.min_floor_area_sqm is not None:
            chips.append(
                {
                    "key": "min_floor_area_sqm",
                    "label": f"Min {self.min_floor_area_sqm}m\u00b2 total",
                }
            )
        for t in self.tags:
            chips.append({"key": "tag", "label": lowlight_display_label(t), "value": t})
        if self.status:
            from home_finder.models import USER_STATUS_META

            label = USER_STATUS_META.get(self.status, {}).get("label", self.status.title())
            chips.append({"key": "status", "label": label})
        if self.processing:
            chips.append({"key": "processing", "label": self.processing.title()})
        if self.off_market == "only":
            chips.append({"key": "off_market", "label": "Off-market only"})
        elif self.off_market == "show":
            chips.append({"key": "off_market", "label": "Including off-market"})
        return chips

    @property
    def quality_fields_active(self) -> bool:
        """Whether any quality-analysis filter is set."""
        return any(
            [
                self.property_type,
                self.outdoor_space,
                self.natural_light,
                self.pets,
                self.value_rating,
                self.hob_type,
                self.floor_level,
                self.building_construction,
                self.office_separation,
                self.hosting_layout,
                self.hosting_noise_risk,
                self.broadband_type,
                self.min_living_room_sqm,
                self.min_floor_area_sqm,
                self.tags,
            ]
        )

    @property
    def secondary_filter_count(self) -> int:
        """Count of active secondary (modal) filters for badge display."""
        return sum(
            1
            for v in [
                self.property_type,
                self.outdoor_space,
                self.natural_light,
                self.pets,
                self.value_rating,
                self.hob_type,
                self.floor_level,
                self.building_construction,
                self.office_separation,
                self.hosting_layout,
                self.hosting_noise_risk,
                self.broadband_type,
                self.min_living_room_sqm,
                self.min_floor_area_sqm,
                self.off_market,
            ]
            if v is not None
        ) + len(self.tags)


# ---------------------------------------------------------------------------
# FastAPI dependency
# ---------------------------------------------------------------------------


def parse_filters(
    min_price: str | None = None,
    max_price: str | None = None,
    bedrooms: str | None = None,
    min_fit_score: str | None = None,
    area: str | None = None,
    property_type: str | None = None,
    outdoor_space: str | None = None,
    natural_light: str | None = None,
    pets: str | None = None,
    value_rating: str | None = None,
    hob_type: str | None = None,
    floor_level: str | None = None,
    building_construction: str | None = None,
    office_separation: str | None = None,
    hosting_layout: str | None = None,
    hosting_noise_risk: str | None = None,
    broadband_type: str | None = None,
    min_living_room_sqm: str | None = None,
    min_floor_area_sqm: str | None = None,
    tag: list[str] = Query(default=[]),
    added: str | None = None,
    status: str | None = None,
    processing: str | None = None,
    off_market: str | None = None,
) -> PropertyFilter:
    """FastAPI dependency that parses query params into a PropertyFilter."""
    return PropertyFilter.model_validate(
        {
            "min_price": min_price,
            "max_price": max_price,
            "bedrooms": bedrooms,
            "min_fit_score": min_fit_score,
            "area": area,
            "property_type": property_type,
            "outdoor_space": outdoor_space,
            "natural_light": natural_light,
            "pets": pets,
            "value_rating": value_rating,
            "hob_type": hob_type,
            "floor_level": floor_level,
            "building_construction": building_construction,
            "office_separation": office_separation,
            "hosting_layout": hosting_layout,
            "hosting_noise_risk": hosting_noise_risk,
            "broadband_type": broadband_type,
            "min_living_room_sqm": min_living_room_sqm,
            "min_floor_area_sqm": min_floor_area_sqm,
            "tags": tag,
            "added": added,
            "status": status,
            "processing": processing,
            "off_market": off_market,
        }
    )


FilterDep = Annotated[PropertyFilter, Depends(parse_filters)]
