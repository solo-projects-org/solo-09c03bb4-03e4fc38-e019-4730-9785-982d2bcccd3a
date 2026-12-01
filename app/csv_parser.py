"""CSV 解析与单行校验（磅单、核定总量两套格式）。

兼容 UTF-8（含 BOM）与中文 Windows 常见的 GBK 编码；
表头同时接受中文与英文列名。
"""
from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass

MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")

WAYBILL_HEADER_MAP = {
    "票号": "ticket_no",
    "转运站": "station",
    "月份": "month",
    "来源区": "source_district",
    "净重": "net_kg",
    "净重(千克)": "net_kg",
    "净重（千克）": "net_kg",
    "ticket_no": "ticket_no",
    "ticket": "ticket_no",
    "station": "station",
    "month": "month",
    "source_district": "source_district",
    "district": "source_district",
    "net_kg": "net_kg",
    "net": "net_kg",
}

TOTAL_HEADER_MAP = {
    "转运站": "station",
    "月份": "month",
    "核定总量": "total_net_kg",
    "核定总量(千克)": "total_net_kg",
    "核定总量（千克）": "total_net_kg",
    "总净重": "total_net_kg",
    "station": "station",
    "month": "month",
    "total_net_kg": "total_net_kg",
    "total": "total_net_kg",
}


class CsvError(ValueError):
    """CSV 结构性错误（编码、表头、空文件等）。"""


@dataclass(frozen=True)
class WaybillRow:
    ticket_no: str
    station: str
    month: str
    source_district: str
    net_kg: int


@dataclass(frozen=True)
class TotalRow:
    station: str
    month: str
    total_net_kg: int


def _decode(raw: bytes) -> str:
    for enc in ("utf-8-sig", "gbk", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    raise CsvError("文件编码无法识别，请使用 UTF-8 或 GBK")


def _read_dicts(raw: bytes):
    text = _decode(raw)
    reader = csv.reader(io.StringIO(text))
    rows = [r for r in reader if any(cell.strip() for cell in r)]
    if not rows:
        raise CsvError("CSV 文件为空")
    header = [h.strip() for h in rows[0]]
    return header, rows[1:]


def _require_columns(header, mapping, required: set[str]):
    mapped = []
    for h in header:
        key = mapping.get(h)
        if key is None:
            raise CsvError(f"无法识别的表头列：{h}")
        mapped.append(key)
    missing = required - set(mapped)
    if missing:
        raise CsvError("缺少必需列：" + "、".join(sorted(missing)))
    return mapped


def _parse_nonneg_int(value: str, field: str, line_no: int) -> int:
    value = value.strip()
    if not re.fullmatch(r"\d+", value):
        raise CsvError(f"第 {line_no} 行：{field}必须是非负整数千克，实际为 {value!r}")
    return int(value)


def _validate_month(month: str, line_no: int) -> str:
    month = month.strip()
    if not MONTH_RE.fullmatch(month):
        raise CsvError(f"第 {line_no} 行：月份格式应为 YYYY-MM，实际为 {month!r}")
    return month


def _require_text(value: str, field: str, line_no: int) -> str:
    value = value.strip()
    if not value:
        raise CsvError(f"第 {line_no} 行：{field}不能为空")
    return value


def parse_waybills(raw: bytes) -> list[WaybillRow]:
    header, body = _read_dicts(raw)
    cols = _require_columns(
        header, WAYBILL_HEADER_MAP,
        {"ticket_no", "station", "month", "source_district", "net_kg"},
    )
    result: list[WaybillRow] = []
    for i, raw_row in enumerate(body, start=2):  # 含表头的物理行号
        if len(raw_row) < len(cols):
            raw_row = raw_row + [""] * (len(cols) - len(raw_row))
        rec = {key: raw_row[idx].strip() for idx, key in enumerate(cols)}
        result.append(
            WaybillRow(
                ticket_no=_require_text(rec["ticket_no"], "票号", i),
                station=_require_text(rec["station"], "转运站", i),
                month=_validate_month(rec["month"], i),
                source_district=_require_text(rec["source_district"], "来源区", i),
                net_kg=_parse_nonneg_int(rec["net_kg"], "净重", i),
            )
        )
    if not result:
        raise CsvError("CSV 中没有任何数据行")
    return result


def parse_totals(raw: bytes) -> list[TotalRow]:
    header, body = _read_dicts(raw)
    cols = _require_columns(
        header, TOTAL_HEADER_MAP, {"station", "month", "total_net_kg"}
    )
    result: list[TotalRow] = []
    for i, raw_row in enumerate(body, start=2):
        if len(raw_row) < len(cols):
            raw_row = raw_row + [""] * (len(cols) - len(raw_row))
        rec = {key: raw_row[idx].strip() for idx, key in enumerate(cols)}
        result.append(
            TotalRow(
                station=_require_text(rec["station"], "转运站", i),
                month=_validate_month(rec["month"], i),
                total_net_kg=_parse_nonneg_int(
                    rec["total_net_kg"], "核定总量", i
                ),
            )
        )
    if not result:
        raise CsvError("CSV 中没有任何数据行")
    return result
