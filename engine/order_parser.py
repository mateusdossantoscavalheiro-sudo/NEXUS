"""
NEXUS — Standardized .txt Customer Order Parser & Validator (Contract v1 & v2)
  - v1 (single-process): SKU, RECIPE_CODE, QUANTITY
  - v2 (multi-process):  ITEMS=SKU:RECIPE_CODE:QTY, SKU:RECIPE_CODE:QTY, ...

Enforces <= 64 KB UTF-8 plain text, ignores '#' comments, sanitizes strings,
and checks SKU / recipe allowlists matching the PRAXIS catalog.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import re
from typing import Iterable

from engine.db import DEFAULT_ITEMS_SEED, VALID_RECIPES

MAX_ORDER_FILE_BYTES = 64 * 1024  # 64 KB
MAX_MULTI_ITEMS = 10

ORDER_ID_RE = re.compile(r"^[A-Z0-9\-]{4,32}$")
SKU_RE = re.compile(r"^[A-Z0-9\-]{3,32}$")
CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

VALID_SPLIT_POLICIES = {"AUTO", "SINGLE", "FORCE_SPLIT"}
ALLOWED_KEYS = {
    "ORDER_ID",
    "CUSTOMER",
    "SKU",
    "RECIPE_CODE",
    "QUANTITY",
    "ITEMS",
    "PRIORITY",
    "DUE_DATE",
    "SPLIT_POLICY",
    "MAX_REWORK_CYCLES",
    "NOTES",
}
BASE_REQUIRED_KEYS = {"ORDER_ID", "CUSTOMER", "DUE_DATE"}
V1_ONLY_KEYS = {"SKU", "RECIPE_CODE", "QUANTITY"}
DEFAULT_VALID_SKUS = {sku for sku, _, _ in DEFAULT_ITEMS_SEED}


class OrderValidationError(ValueError):
    """Raised when an uploaded .txt customer order violates the NEXUS v1/v2 contract."""

    def __init__(self, message: str, errors: list[str] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.errors = errors or [message]


@dataclass(frozen=True)
class OrderLineItem:
    sku: str
    recipe_code: str
    quantity: int

    def to_dict(self) -> dict[str, object]:
        return {
            "sku": self.sku,
            "recipe_code": self.recipe_code,
            "quantity": self.quantity,
        }


@dataclass(frozen=True)
class ParsedOrder:
    order_id: str
    customer: str
    sku: str
    recipe_code: str
    quantity: int
    priority: int
    due_date: str
    split_policy: str
    max_rework_cycles: int
    notes: str
    raw_txt_content: str
    contract_version: int = 1
    items: tuple[OrderLineItem, ...] = ()

    def __post_init__(self) -> None:
        if not self.items:
            object.__setattr__(
                self,
                "items",
                (OrderLineItem(sku=self.sku, recipe_code=self.recipe_code, quantity=self.quantity),),
            )

    def to_dict(self) -> dict[str, object]:
        return {
            "contract_version": self.contract_version,
            "order_id": self.order_id,
            "customer": self.customer,
            "sku": self.sku,
            "recipe_code": self.recipe_code,
            "quantity": self.quantity,
            "items": [i.to_dict() for i in self.items],
            "priority": self.priority,
            "due_date": self.due_date,
            "split_policy": self.split_policy,
            "max_rework_cycles": self.max_rework_cycles,
            "notes": self.notes,
        }


def _sanitize_text(value: str) -> str:
    cleaned = CONTROL_CHARS_RE.sub("", value)
    return " ".join(cleaned.strip().split())


def _parse_strict_int(raw: str, field_name: str, min_val: int, max_val: int) -> int:
    if not re.fullmatch(r"-?\d+", raw.strip()):
        raise ValueError(f"{field_name} must be an integer between {min_val} and {max_val}.")
    num = int(raw.strip())
    if not (min_val <= num <= max_val):
        raise ValueError(f"{field_name} must be between {min_val} and {max_val} (got {num}).")
    return num


def _parse_utc_iso8601(raw: str) -> str:
    candidate = raw.strip()
    if not candidate:
        raise ValueError("DUE_DATE cannot be empty.")
    iso_str = candidate[:-1] + "+00:00" if candidate.endswith("Z") else candidate
    try:
        dt = datetime.fromisoformat(iso_str)
    except ValueError as exc:
        raise ValueError("DUE_DATE must be a valid ISO-8601 UTC timestamp (e.g. 2026-12-30T18:00:00Z).") from exc
    if dt.tzinfo is None:
        raise ValueError("DUE_DATE must include a UTC timezone suffix ('Z' or '+00:00').")
    if dt.utcoffset().total_seconds() != 0:
        raise ValueError("DUE_DATE must be expressed in UTC ('Z' or '+00:00').")
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_items_v2(
    raw_items: str,
    allowed_skus: set[str],
    allowed_recipes: set[str],
    errors: list[str],
) -> list[OrderLineItem]:
    entries = [e.strip() for e in raw_items.split(",") if e.strip()]
    if not entries:
        errors.append("ITEMS must contain at least one SKU:RECIPE_CODE:QTY entry.")
        return []
    if len(entries) > MAX_MULTI_ITEMS:
        errors.append(f"ITEMS supports at most {MAX_MULTI_ITEMS} entries.")
        return []

    parsed_items: list[OrderLineItem] = []
    seen_recipes: set[str] = set()
    allowed_list = ", ".join(sorted(allowed_recipes))

    for idx, entry in enumerate(entries, start=1):
        parts = [p.strip() for p in entry.split(":")]
        if len(parts) != 3:
            errors.append(f"ITEMS[{idx}]: expected SKU:RECIPE_CODE:QTY (got '{entry}').")
            continue
        sku_raw, recipe_raw, qty_raw = parts
        sku = sku_raw.upper()
        recipe = recipe_raw.upper()

        item_ok = True
        if not SKU_RE.fullmatch(sku) or sku not in allowed_skus:
            errors.append(f"ITEMS[{idx}]: SKU '{sku}' does not exist in active items catalog.")
            item_ok = False
        if recipe not in allowed_recipes:
            errors.append(f"ITEMS[{idx}]: RECIPE_CODE '{recipe}' is not valid. Allowed: {allowed_list}.")
            item_ok = False
        elif recipe in seen_recipes:
            errors.append(f"ITEMS[{idx}]: duplicate RECIPE_CODE '{recipe}' in ITEMS.")
            item_ok = False

        qty = 0
        try:
            qty = _parse_strict_int(qty_raw, f"ITEMS[{idx}].QTY", 1, 500)
        except ValueError as exc:
            errors.append(str(exc))
            item_ok = False

        if item_ok:
            seen_recipes.add(recipe)
            parsed_items.append(OrderLineItem(sku=sku, recipe_code=recipe, quantity=qty))

    return parsed_items


def parse_order_bytes(
    raw_bytes: bytes,
    *,
    valid_skus: Iterable[str] | None = None,
    valid_recipes: Iterable[str] | None = None,
) -> ParsedOrder:
    """Validates raw bytes from an uploaded .txt file (v1 or v2) and returns a ParsedOrder."""
    if not raw_bytes:
        raise OrderValidationError("Order file is empty.")
    if len(raw_bytes) > MAX_ORDER_FILE_BYTES:
        raise OrderValidationError(
            f"Order file exceeds maximum allowed size of {MAX_ORDER_FILE_BYTES // 1024} KB."
        )
    if b"\x00" in raw_bytes:
        raise OrderValidationError("Order file contains null bytes and is not valid plain text.")
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise OrderValidationError("Order file must be valid UTF-8 text.") from exc
    return parse_order_text(text, valid_skus=valid_skus, valid_recipes=valid_recipes)


def parse_order_text(
    text: str,
    *,
    valid_skus: Iterable[str] | None = None,
    valid_recipes: Iterable[str] | None = None,
) -> ParsedOrder:
    """Parses standardized KEY=VALUE order text (Contract v1 single or v2 multi-process)."""
    encoded_len = len(text.encode("utf-8"))
    if encoded_len == 0:
        raise OrderValidationError("Order text is empty.")
    if encoded_len > MAX_ORDER_FILE_BYTES:
        raise OrderValidationError(
            f"Order text exceeds maximum allowed size of {MAX_ORDER_FILE_BYTES // 1024} KB."
        )
    if "\x00" in text:
        raise OrderValidationError("Order text contains invalid null bytes.")

    allowed_skus = {s.upper() for s in (valid_skus if valid_skus is not None else DEFAULT_VALID_SKUS)}
    allowed_recipes = {
        r.upper() for r in (valid_recipes if valid_recipes is not None else VALID_RECIPES.keys())
    }

    kv: dict[str, str] = {}
    errors: list[str] = []

    for line_num, raw_line in enumerate(text.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "=" not in raw_line:
            errors.append(f"Line {line_num}: expected KEY=VALUE format.")
            continue
        key_raw, val_raw = raw_line.split("=", 1)
        key = key_raw.strip().upper()
        if key not in ALLOWED_KEYS:
            errors.append(f"Line {line_num}: unknown field '{key}'.")
            continue
        if key in kv:
            errors.append(f"Line {line_num}: duplicate field '{key}'.")
            continue
        kv[key] = val_raw

    for req_key in sorted(BASE_REQUIRED_KEYS):
        if req_key not in kv or not kv[req_key].strip():
            errors.append(f"Missing required field '{req_key}'.")

    is_v2 = "ITEMS" in kv
    if is_v2:
        mixed = sorted(k for k in V1_ONLY_KEYS if k in kv and kv[k].strip())
        if mixed:
            errors.append(
                f"Contract v2 ITEMS cannot be combined with single-process fields: {', '.join(mixed)}."
            )
        if not kv["ITEMS"].strip():
            errors.append("Missing required value for 'ITEMS'.")
    else:
        for req_key in sorted(V1_ONLY_KEYS):
            if req_key not in kv or not kv[req_key].strip():
                errors.append(f"Missing required field '{req_key}'.")

    if errors:
        raise OrderValidationError("Invalid order file.", errors=errors)

    # ORDER_ID
    order_id = kv["ORDER_ID"].strip().upper()
    if not ORDER_ID_RE.fullmatch(order_id):
        errors.append("ORDER_ID must match ^[A-Z0-9-]{4,32}$.")

    # CUSTOMER
    customer = _sanitize_text(kv["CUSTOMER"])
    if not (2 <= len(customer) <= 80):
        errors.append("CUSTOMER must be between 2 and 80 characters.")

    # Line items (v2 multi-process vs v1 single-process)
    items: list[OrderLineItem] = []
    if is_v2:
        items = _parse_items_v2(kv["ITEMS"], allowed_skus, allowed_recipes, errors)
        sku_summary = (
            items[0].sku if len(items) == 1 else "MULTI"
        )
        recipe_summary = (
            items[0].recipe_code if len(items) == 1 else ",".join(i.recipe_code for i in items)
        )
        total_quantity = sum(i.quantity for i in items)
        contract_version = 2
    else:
        sku = kv["SKU"].strip().upper()
        if not SKU_RE.fullmatch(sku):
            errors.append("SKU contains invalid characters.")
        elif sku not in allowed_skus:
            errors.append(f"SKU '{sku}' does not exist in active items catalog.")

        recipe_code = kv["RECIPE_CODE"].strip().upper()
        if recipe_code not in allowed_recipes:
            allowed_list = ", ".join(sorted(allowed_recipes))
            errors.append(f"RECIPE_CODE '{recipe_code}' is not valid. Allowed: {allowed_list}.")

        quantity = 0
        try:
            quantity = _parse_strict_int(kv["QUANTITY"], "QUANTITY", 1, 500)
        except ValueError as exc:
            errors.append(str(exc))

        items = [OrderLineItem(sku=sku, recipe_code=recipe_code, quantity=quantity)]
        sku_summary = sku
        recipe_summary = recipe_code
        total_quantity = quantity
        contract_version = 1

    # PRIORITY (optional, default 3)
    priority = 3
    if "PRIORITY" in kv and kv["PRIORITY"].strip():
        try:
            priority = _parse_strict_int(kv["PRIORITY"], "PRIORITY", 1, 5)
        except ValueError as exc:
            errors.append(str(exc))

    # DUE_DATE
    due_date = ""
    try:
        due_date = _parse_utc_iso8601(kv["DUE_DATE"])
    except ValueError as exc:
        errors.append(str(exc))

    # SPLIT_POLICY (optional, default AUTO)
    split_policy = "AUTO"
    if "SPLIT_POLICY" in kv and kv["SPLIT_POLICY"].strip():
        split_policy = kv["SPLIT_POLICY"].strip().upper()
        if split_policy not in VALID_SPLIT_POLICIES:
            errors.append(
                f"SPLIT_POLICY '{split_policy}' is invalid. Allowed: AUTO, SINGLE, FORCE_SPLIT."
            )

    # MAX_REWORK_CYCLES (optional, default 3)
    max_rework_cycles = 3
    if "MAX_REWORK_CYCLES" in kv and kv["MAX_REWORK_CYCLES"].strip():
        try:
            max_rework_cycles = _parse_strict_int(
                kv["MAX_REWORK_CYCLES"], "MAX_REWORK_CYCLES", 0, 5
            )
        except ValueError as exc:
            errors.append(str(exc))

    # NOTES (optional)
    notes = _sanitize_text(kv.get("NOTES", ""))
    if len(notes) > 500:
        errors.append("NOTES must not exceed 500 characters.")

    if errors:
        raise OrderValidationError("Order validation failed.", errors=errors)

    return ParsedOrder(
        order_id=order_id,
        customer=customer,
        sku=sku_summary,
        recipe_code=recipe_summary,
        quantity=total_quantity,
        priority=priority,
        due_date=due_date,
        split_policy=split_policy,
        max_rework_cycles=max_rework_cycles,
        notes=notes,
        raw_txt_content=text.strip(),
        contract_version=contract_version,
        items=tuple(items),
    )
