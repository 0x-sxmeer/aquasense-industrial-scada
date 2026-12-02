"""Configuration, BIS IS 10500:2012 limits, node definitions, and RBAC rules."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Final

BACKEND_DIR: Final[Path] = Path(__file__).resolve().parent
REPO_ROOT: Final[Path] = BACKEND_DIR.parent
PRIMARY_HTML_PATH: Final[Path] = (
    REPO_ROOT / "03_Prototype_SCADA_Platform" / "AquaSense_Institutional_Platform.html"
)
FALLBACK_HTML_PATH: Final[Path] = REPO_ROOT / "aquasense_industrial_scada_v4_0 (1).html"

STATION_ID: Final[str] = "UP_GN_AQUASENSE_01"
SPARKPLUG_GROUP: Final[str] = "AquaSense_UP"
SPARKPLUG_NODE: Final[str] = "ESP32S3_GN01"
SPARKPLUG_DEVICE: Final[str] = "MODBUS_01"

MAX_HISTORY_LEN: Final[int] = 120
BOOTSTRAP_TICKS: Final[int] = 20
WIPER_DURATION_SEC: Final[float] = 5.0
DRY_RUN_FLOW_THRESHOLD: Final[float] = 15.0

PARAM_ORDER: Final[tuple[str, ...]] = (
    "ph",
    "temp",
    "tur",
    "tds",
    "do",
    "orp",
    "chl",
    "flow",
)


def get_db_path() -> str:
    """Return configured SQLite database path (supports ':memory:')."""
    raw = os.getenv("AQUASENSE_DB_PATH", "").strip()
    if raw:
        return raw
    return str(BACKEND_DIR / "aquasense.db")


def get_tick_interval() -> float:
    """Return telemetry background/WS tick interval in seconds."""
    raw = (
        os.getenv("AQUASENSE_TICK_INTERVAL")
        or os.getenv("AQUASENSE_TICK_INTERVAL_SEC")
        or "1.5"
    )
    try:
        val = float(raw)
    except ValueError:
        val = 1.5
    return max(0.02, val)


def is_bg_loop_disabled() -> bool:
    """Return True if background simulation loop is disabled via env."""
    return os.getenv("AQUASENSE_DISABLE_BG_LOOP", "0").strip().lower() in {
        "1",
        "true",
        "yes",
    }


def get_webhook_url() -> str:
    """Return configured webhook target URL."""
    raw = os.getenv("AQUASENSE_WEBHOOK_URL", "/api/webhooks/sink").strip()
    return raw or "/api/webhooks/sink"


@dataclass(frozen=True)
class ParamSpec:
    key: str
    name: str
    unit: str
    acc_lo: float
    acc_hi: float
    perm_lo: float
    perm_hi: float
    decimals: int
    weight: float
    base: float
    noise: float
    dual: str


PARAMS: Final[dict[str, ParamSpec]] = {
    "ph": ParamSpec(
        key="ph",
        name="pH",
        unit="",
        acc_lo=6.5,
        acc_hi=8.5,
        perm_lo=6.5,
        perm_hi=8.5,
        decimals=2,
        weight=0.25,
        base=7.35,
        noise=0.03,
        dual="Acc: 6.5–8.5 | No relax",
    ),
    "temp": ParamSpec(
        key="temp",
        name="Temperature",
        unit="°C",
        acc_lo=10.0,
        acc_hi=30.0,
        perm_lo=10.0,
        perm_hi=35.0,
        decimals=1,
        weight=0.10,
        base=24.5,
        noise=0.12,
        dual="Safe: 10–30 | CPCB ±1°C",
    ),
    "tur": ParamSpec(
        key="tur",
        name="Turbidity",
        unit="NTU",
        acc_lo=0.0,
        acc_hi=1.0,
        perm_lo=0.0,
        perm_hi=5.0,
        decimals=2,
        weight=0.20,
        base=0.85,
        noise=0.06,
        dual="Acc: ≤1 | Perm: ≤5",
    ),
    "tds": ParamSpec(
        key="tds",
        name="TDS",
        unit="mg/L",
        acc_lo=0.0,
        acc_hi=500.0,
        perm_lo=0.0,
        perm_hi=2000.0,
        decimals=0,
        weight=0.15,
        base=295.0,
        noise=4.0,
        dual="Acc: ≤500 | Perm: ≤2000",
    ),
    "do": ParamSpec(
        key="do",
        name="Dissolved O₂",
        unit="mg/L",
        acc_lo=5.0,
        acc_hi=14.0,
        perm_lo=4.0,
        perm_hi=14.0,
        decimals=2,
        weight=0.12,
        base=6.80,
        noise=0.08,
        dual="Safe: ≥5.0 | Min: 4.0",
    ),
    "orp": ParamSpec(
        key="orp",
        name="ORP",
        unit="mV",
        acc_lo=250.0,
        acc_hi=650.0,
        perm_lo=200.0,
        perm_hi=750.0,
        decimals=0,
        weight=0.06,
        base=390.0,
        noise=4.0,
        dual="Safe: 250–650 mV",
    ),
    "chl": ParamSpec(
        key="chl",
        name="Free Chlorine",
        unit="mg/L",
        acc_lo=0.20,
        acc_hi=1.00,
        perm_lo=0.20,
        perm_hi=1.00,
        decimals=2,
        weight=0.07,
        base=0.48,
        noise=0.02,
        dual="BIS: 0.2–1.0 mg/L",
    ),
    "flow": ParamSpec(
        key="flow",
        name="Flow Rate",
        unit="m³/h",
        acc_lo=15.0,
        acc_hi=500.0,
        perm_lo=15.0,
        perm_hi=800.0,
        decimals=1,
        weight=0.05,
        base=84.0,
        noise=1.2,
        dual="Dry-Run Min: 15 m³/h",
    ),
}


@dataclass(frozen=True)
class PlantNodeSpec:
    id: str
    index: int
    name: str
    stage: str
    offset: dict[str, float]


PLANT_NODES: Final[list[PlantNodeSpec]] = [
    PlantNodeSpec(
        id="NODE-01",
        index=0,
        name="Raw Intake [Hindon Canal]",
        stage="Inlet Screen",
        offset={
            "ph": -0.25,
            "tur": 2.1,
            "tds": 110.0,
            "do": -1.2,
            "chl": -0.40,
            "orp": -85.0,
            "flow": 6.0,
        },
    ),
    PlantNodeSpec(
        id="NODE-02",
        index=1,
        name="Aeration Basin",
        stage="Biological",
        offset={
            "ph": -0.10,
            "tur": 1.2,
            "tds": 65.0,
            "do": 0.9,
            "chl": -0.35,
            "orp": -20.0,
            "flow": 2.0,
        },
    ),
    PlantNodeSpec(
        id="NODE-03",
        index=2,
        name="Clarifier Tank",
        stage="Sedimentation",
        offset={
            "ph": -0.04,
            "tur": 0.3,
            "tds": 20.0,
            "do": 0.2,
            "chl": -0.15,
            "orp": 15.0,
            "flow": 0.0,
        },
    ),
    PlantNodeSpec(
        id="NODE-04",
        index=3,
        name="Treated Outlet / OCEMS",
        stage="Final Outfall",
        offset={
            "ph": 0.0,
            "tur": 0.0,
            "tds": 0.0,
            "do": 0.0,
            "chl": 0.0,
            "orp": 0.0,
            "flow": 0.0,
        },
    ),
]

NODE_MAP: Final[dict[str, PlantNodeSpec]] = {n.id: n for n in PLANT_NODES}
DEFAULT_NODE_ID: Final[str] = "NODE-04"


SIM_SCENARIOS: Final[dict[str, dict[str, object]]] = {
    "normal": {
        "name": "Normal Plant Operation",
        "effects": {},
        "flatline": None,
        "flatline_value": None,
    },
    "acidic": {
        "name": "Acidic Industrial Effluent Discharge",
        "effects": {
            "ph": -2.1,
            "tur": 5.8,
            "tds": 640.0,
            "do": -2.4,
            "orp": -190.0,
            "chl": -0.35,
        },
        "flatline": None,
        "flatline_value": None,
    },
    "monsoon": {
        "name": "Monsoon Heavy Runoff",
        "effects": {
            "ph": -0.45,
            "tur": 11.5,
            "tds": -60.0,
            "do": -0.8,
            "flow": 140.0,
        },
        "flatline": None,
        "flatline_value": None,
    },
    "sewage": {
        "name": "High-TDS Sewage Surge",
        "effects": {
            "ph": -0.7,
            "tur": 7.2,
            "tds": 1850.0,
            "do": -3.2,
            "orp": -210.0,
            "chl": -0.42,
        },
        "flatline": None,
        "flatline_value": None,
    },
    "biofouling": {
        "name": "Probe Biofouling / pH Flatline Fault",
        "effects": {},
        "flatline": "ph",
        "flatline_value": 7.4200,
    },
}


USGS_CACHE: Final[dict[str, dict[str, object]]] = {
    "01646500": {
        "name": "Potomac River near Wash, DC",
        "ph": 7.75,
        "temp": 11.4,
        "tur": 2.4,
        "sc": 285,
        "do": 9.8,
        "flowCfs": 3850,
    },
    "07374000": {
        "name": "Mississippi River at Baton Rouge",
        "ph": 7.82,
        "temp": 14.8,
        "tur": 18.5,
        "sc": 410,
        "do": 8.6,
        "flowCfs": 195000,
    },
    "09380000": {
        "name": "Colorado River at Lees Ferry, AZ",
        "ph": 8.05,
        "temp": 9.6,
        "tur": 1.8,
        "sc": 690,
        "do": 10.2,
        "flowCfs": 8200,
    },
    "02336490": {
        "name": "Chattahoochee River, GA",
        "ph": 7.12,
        "temp": 13.9,
        "tur": 4.1,
        "sc": 145,
        "do": 9.4,
        "flowCfs": 1420,
    },
    "14211720": {
        "name": "Willamette River at Portland, OR",
        "ph": 7.38,
        "temp": 10.2,
        "tur": 3.2,
        "sc": 92,
        "do": 10.9,
        "flowCfs": 16400,
    },
    "08330000": {
        "name": "Rio Grande at Albuquerque, NM",
        "ph": 8.15,
        "temp": 11.8,
        "tur": 12.6,
        "sc": 520,
        "do": 8.9,
        "flowCfs": 640,
    },
}


@dataclass(frozen=True)
class CalibrationSpec:
    key: str
    name: str
    sched: str
    max_dev: str
    mode: str  # "abs" or "pct"
    tolerance: float
    zero_ref_abs_tol: float
    default_last: str
    default_status: str


CALIBRATION_SPECS: Final[dict[str, CalibrationSpec]] = {
    "ph": CalibrationSpec(
        key="ph",
        name="pH Probe",
        sched="Fortnightly",
        max_dev="±0.20",
        mode="abs",
        tolerance=0.20,
        zero_ref_abs_tol=0.20,
        default_last="2026-11-24",
        default_status="COMPLIANT",
    ),
    "temp": CalibrationSpec(
        key="temp",
        name="Temperature",
        sched="Fortnightly",
        max_dev="±1.0°C",
        mode="abs",
        tolerance=1.0,
        zero_ref_abs_tol=1.0,
        default_last="2026-11-24",
        default_status="COMPLIANT",
    ),
    "tur": CalibrationSpec(
        key="tur",
        name="Turbidity / TSS",
        sched="Monthly",
        max_dev="±20%",
        mode="pct",
        tolerance=20.0,
        zero_ref_abs_tol=1.0,
        default_last="2026-11-12",
        default_status="COMPLIANT",
    ),
    "tds": CalibrationSpec(
        key="tds",
        name="TDS / Conductivity",
        sched="Monthly",
        max_dev="±10%",
        mode="pct",
        tolerance=10.0,
        zero_ref_abs_tol=5.0,
        default_last="2026-11-12",
        default_status="COMPLIANT",
    ),
    "do": CalibrationSpec(
        key="do",
        name="Dissolved O₂",
        sched="Fortnightly",
        max_dev="±0.50 mg/L",
        mode="abs",
        tolerance=0.50,
        zero_ref_abs_tol=0.50,
        default_last="2026-11-24",
        default_status="COMPLIANT",
    ),
    "orp": CalibrationSpec(
        key="orp",
        name="ORP Probe",
        sched="Monthly",
        max_dev="±25 mV",
        mode="abs",
        tolerance=25.0,
        zero_ref_abs_tol=25.0,
        default_last="2026-11-12",
        default_status="COMPLIANT",
    ),
    "chl": CalibrationSpec(
        key="chl",
        name="Free Chlorine",
        sched="Fortnightly",
        max_dev="±0.10 mg/L",
        mode="abs",
        tolerance=0.10,
        zero_ref_abs_tol=0.10,
        default_last="2026-11-24",
        default_status="COMPLIANT",
    ),
    "flow": CalibrationSpec(
        key="flow",
        name="Flow Meter",
        sched="Quarterly",
        max_dev="±10%",
        mode="pct",
        tolerance=10.0,
        zero_ref_abs_tol=1.0,
        default_last="2026-10-15",
        default_status="COMPLIANT",
    ),
    "nabl": CalibrationSpec(
        key="nabl",
        name="Annual NABL Lab",
        sched="Annual",
        max_dev="ISO 17025",
        mode="pct",
        tolerance=10.0,
        zero_ref_abs_tol=0.20,
        default_last="2026-04-18",
        default_status="CERTIFIED",
    ),
}


RBAC_ROLES: Final[frozenset[str]] = frozenset({"operator", "auditor", "regulator"})

ROLE_ALIASES: Final[dict[str, str]] = {
    "operator": "operator",
    "plant operator": "operator",
    "auditor": "auditor",
    "nabl lab auditor": "auditor",
    "regulator": "regulator",
    "cpcb regulator": "regulator",
}

ROLE_DISPLAY_NAMES: Final[dict[str, str]] = {
    "operator": "Plant Operator",
    "auditor": "NABL Lab Auditor",
    "regulator": "CPCB Regulator",
}


def normalize_role(actor: str | None) -> str:
    """Normalize an actor string to one of RBAC_ROLES, or '' if unknown."""
    if not actor:
        return ""
    cleaned = actor.strip().lower()
    if cleaned in ROLE_ALIASES:
        return ROLE_ALIASES[cleaned]
    if "(" in cleaned:
        prefix = cleaned.split("(", 1)[0].strip()
        return ROLE_ALIASES.get(prefix, "")
    return ""
