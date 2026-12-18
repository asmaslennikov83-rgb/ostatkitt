from __future__ import annotations

import re
import shutil
from pathlib import Path

from openpyxl import load_workbook

from .models import DistributionLine, RunSummary, Warehouse


BARCODE_HEADERS = {"код", "баркод", "штрихкод", "barcode", "шк"}
QTY_HEADERS = {"доступно", "наличие", "количество", "кол-во", "qty", "quantity", "остаток"}


def _norm(value) -> str:
    return str(value or "").strip().lower().replace("ё", "е")


def _iter_input_rows(path: Path):
    suffix = path.suffix.lower()
    if suffix == ".xlsx":
        wb = load_workbook(path, read_only=True, data_only=True)
        try:
            rows = list(wb.active.iter_rows(values_only=True))
        finally:
            wb.close()
        yield from rows
        return
    if suffix == ".xls":
        import xlrd
        wb = xlrd.open_workbook(path)
        ws = wb.sheet_by_index(0)
        for row in range(ws.nrows):
            yield [ws.cell_value(row, col) for col in range(ws.ncols)]
        return
    raise ValueError("Поддерживаются только файлы .xlsx и .xls")


def read_input_with_controls(path: Path) -> tuple[dict[str, int], set[str], set[str]]:
    rows = iter(_iter_input_rows(path))
    row_no = 0
    for row_no, row in enumerate(rows, 1):
        headers = [_norm(value) for value in row]
        report = ("код" in headers and "наименование" in headers
                  and ("доступно" in headers or "остаток" in headers))
        if report:
            barcode_col = headers.index("код")
            qty_col = headers.index("доступно" if "доступно" in headers else "остаток")
            break
        if row_no == 1:
            barcode_col = next((i for i, h in enumerate(headers) if h in BARCODE_HEADERS), None)
            qty_col = (headers.index("доступно") if "доступно" in headers else
                       next((i for i, h in enumerate(headers) if h in QTY_HEADERS), None))
            if barcode_col is not None and qty_col is not None:
                break
    else:
        if not row_no:
            raise ValueError("Файл пустой")
        raise ValueError("Не найдены колонки кода и количества. Для отчёта нужны «Код», «Наименование» и «Доступно» или «Остаток».")

    result: dict[str, int] = {}
    excluded: set[str] = set()
    zero_kits: set[str] = set()
    for values in rows:
        barcode_raw = values[barcode_col] if barcode_col < len(values) else None
        qty_raw = values[qty_col] if qty_col < len(values) else None
        if barcode_raw in (None, "") and qty_raw in (None, ""):
            continue
        barcode = str(barcode_raw or "").strip()
        if barcode.endswith(".0") and barcode[:-2].isdigit():
            barcode = barcode[:-2]
        if not barcode:
            continue
        # В отчёте названия групп занимают только колонку кода.
        # Числовой ШК с пустым остатком по-прежнему означает ноль.
        if report and not barcode.isdigit() and all(
            i == barcode_col or value is None or str(value).strip() == ""
            for i, value in enumerate(values)
        ):
            continue
        if str(qty_raw or "").strip() == "!":
            excluded.add(barcode)
            result.pop(barcode, None)
            zero_kits.discard(barcode)
            continue
        if barcode in excluded:
            continue
        if str(qty_raw or "").strip() == "%":
            zero_kits.add(barcode)
            result[barcode] = 0
            continue
        if barcode in zero_kits:
            continue
        try:
            qty = int(float(qty_raw or 0))
        except (TypeError, ValueError):
            raise ValueError(f"Некорректное количество для ШК {barcode}: {qty_raw}")
        if qty < 0:
            raise ValueError(f"Количество не может быть отрицательным: ШК {barcode}")
        result[barcode] = result.get(barcode, 0) + qty
    if not result and not excluded:
        raise ValueError("В файле нет строк с остатками")
    return result, excluded, zero_kits


def read_input_excel(path: Path) -> tuple[dict[str, int], set[str]]:
    stock, excluded, _zero_kits = read_input_with_controls(path)
    return stock, excluded


# Обратная совместимость для внутренних импортов старых версий.
def read_input_xlsx(path: Path) -> tuple[dict[str, int], set[str]]:
    return read_input_excel(path)


def safe_filename(value: str) -> str:
    value = re.sub(r'[<>:"/\\|?*]+', "_", value).strip().strip(".")
    return value[:140] or "warehouse"


def write_warehouse_files(
    template_path: Path,
    output_dir: Path,
    warehouses: list[Warehouse],
    lines: list[DistributionLine],
    all_barcodes_by_cabinet: dict[str, set[str]],
    output_barcode_by_cabinet: dict[str, dict[str, str]] | None = None,
) -> list[Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    files: list[Path] = []

    # Суммируем, а не перезаписываем: баркод комплекта теоретически может
    # одновременно присутствовать и как готовый физический товар во входном файле.
    by_wh: dict[tuple[str, int], dict[str, int]] = {}
    output_barcode_by_cabinet = output_barcode_by_cabinet or {}
    for line in lines:
        for key, qty in line.allocations.items():
            if qty > 0:
                cabinet_key, _warehouse_id = key
                # Несколько ШК одного chrtID никогда не должны одновременно
                # попадать в один файл. Перенаправляем любую аллокацию на
                # единственный выбранный выходной ШК этой товарной вариации.
                out_barcode = output_barcode_by_cabinet.get(cabinet_key, {}).get(
                    line.barcode, line.barcode
                )
                bucket = by_wh.setdefault(key, {})
                bucket[out_barcode] = bucket.get(out_barcode, 0) + int(qty)

    for wh in warehouses:
        allocated = by_wh.get((wh.cabinet_key, wh.warehouse_id), {})

        # WB не обнуляет позиции, отсутствующие в загружаемом файле.
        # Поэтому каждый файл склада содержит ВСЕ доступные баркоды кабинета:
        # распределённым ставим рассчитанный остаток, всем остальным — 0.
        catalog_barcodes = set(all_barcodes_by_cabinet.get(wh.cabinet_key, set()))
        all_rows = catalog_barcodes | set(allocated)

        filename = f"{safe_filename(wh.cabinet_name)} — {safe_filename(wh.name)}.xlsx"
        target = output_dir / filename
        shutil.copy2(template_path, target)
        wb = load_workbook(target)
        ws = wb.active
        ws.title = "Остатки"
        if ws.max_row > 1:
            ws.delete_rows(2, ws.max_row - 1)
        for barcode in sorted(all_rows):
            ws.append([barcode, int(allocated.get(barcode, 0))])
        wb.save(target)
        files.append(target)
    return files


def build_summary(
    lines: list[DistributionLine],
    output_files: int,
    no_sales: list[str],
    not_found: list[str],
    no_sales_kits: list[str],
    not_found_kits: list[str],
    physical_input_units: int,
    excluded_barcodes: set[str] | None = None,
) -> RunSummary:
    summary = RunSummary()
    single_lines = [x for x in lines if not x.is_kit]
    kit_lines = [x for x in lines if x.is_kit]
    summary.input_lines = len(single_lines)
    summary.input_units = physical_input_units
    summary.reserve_units = sum(x.reserve_qty for x in single_lines)
    summary.allocated_units = max(0, summary.input_units - summary.reserve_units)
    summary.output_units = sum(sum(x.allocations.values()) for x in lines)
    summary.kit_units = sum(sum(x.allocations.values()) for x in kit_lines)
    summary.kit_skus = sum(1 for x in kit_lines if sum(x.allocations.values()) > 0)
    summary.output_files = output_files
    summary.no_sales_barcodes = no_sales
    summary.not_found_barcodes = not_found
    summary.no_sales_kit_barcodes = no_sales_kits
    summary.not_found_kit_barcodes = not_found_kits
    summary.excluded_barcodes = sorted(excluded_barcodes or set())
    return summary
