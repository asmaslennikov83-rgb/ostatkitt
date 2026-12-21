from __future__ import annotations

import asyncio
import shutil
import zipfile
from collections import Counter
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp

from .config import Settings
from . import stock_trends
from .diagnostics import calculation_metadata, freeze_file, serialize_catalog, sku_diagnostics, write_archive_manifest
from .distributor import distribute_barcode
from .excel_io import build_summary, read_input_with_controls, write_warehouse_files
from .history import cleanup_history, make_run_dir, write_json
from .exclusions import create_exclusions_template, exclusions_count, read_exclusions, save_exclusions_template
from .kits import read_kits_excel
from .models import DistributionLine, KitDefinition, ProductVariant, Warehouse
from .inventory_priority import policy_roots, priority_rules, spread_floors, balanced_floors
from .split_kits import apply_split_rules, resolve_split_components
from .wb_api import WBClient, count_orders_by_variant_and_warehouse


def _kit_target_sets(possible_sets: int, sales_14d: int, warehouse_count: int, safety_stock_per_warehouse: int = 4) -> int:
    """Return how many kits should actually be built.

    Kits are capped by their 14-day demand. For presence, we aim for at least
    one kit per available FBS warehouse when components allow. The single-item
    safety stock (2..4 units) is replenished only *after* kits are formed, so it
    must not block kit creation. ``safety_stock_per_warehouse`` is kept in the
    signature for backward compatibility but does not multiply kit presence.
    """
    if possible_sets <= 0 or warehouse_count <= 0:
        return 0
    minimum_presence = int(warehouse_count)
    demand_target = max(int(sales_14d), minimum_presence)
    return min(int(possible_sets), demand_target)


def _build_sku_alias_groups(
    variants_by_cabinet: dict[str, dict[str, ProductVariant]],
) -> tuple[dict[str, str], dict[str, set[str]]]:
    """Group SKU aliases only when doing so does not conflate distinct WB variants.

    An alias relation observed in cabinet B must NOT merge two different chrtIDs
    from cabinet A. Otherwise separate physical stock entries can be summed and
    later routed under the wrong SKU. Such contradictory relations are left
    separate; each cabinet can still map its own SKUs to the same chrtID.
    """
    parent: dict[str, str] = {}
    members: dict[str, set[str]] = {}
    variant_ids: dict[str, dict[str, set[int]]] = {}

    def find(x: str) -> str:
        parent.setdefault(x, x)
        members.setdefault(x, {x})
        variant_ids.setdefault(x, {})
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    # Collect all cabinet-local identities before processing any alias edge.
    # This makes the result independent of the order returned by the WB API.
    seen_variants: set[tuple[str, int]] = set()
    variants: list[tuple[str, int, list[str]]] = []
    for cabinet_key, barcode_map in variants_by_cabinet.items():
        for variant in barcode_map.values():
            marker = (cabinet_key, variant.chrt_id)
            if marker in seen_variants:
                continue
            seen_variants.add(marker)
            skus = list(dict.fromkeys(str(sku).strip() for sku in variant.skus if str(sku).strip()))
            if not skus:
                continue
            variants.append((cabinet_key, variant.chrt_id, skus))
            for sku in skus:
                find(sku)
                variant_ids[sku].setdefault(cabinet_key, set()).add(variant.chrt_id)

    def union(a: str, b: str) -> bool:
        ra, rb = find(a), find(b)
        if ra == rb:
            return True
        combined = {key: set(ids) for key, ids in variant_ids[ra].items()}
        for key, ids in variant_ids[rb].items():
            combined.setdefault(key, set()).update(ids)
        # Distinct chrtIDs in the same cabinet are distinct saleable variants.
        if any(len(ids) > 1 for ids in combined.values()):
            return False
        if ra > rb:
            ra, rb = rb, ra
        parent[rb] = ra
        members[ra].update(members.pop(rb))
        variant_ids[ra] = combined
        variant_ids.pop(rb)
        return True

    for _cabinet_key, _chrt_id, skus in variants:
        first = skus[0]
        for sku in skus[1:]:
            union(first, sku)

    groups: dict[str, set[str]] = {}
    for sku in parent:
        root = find(sku)
        groups.setdefault(root, set()).add(sku)
    alias_root = {sku: root for root, skus in groups.items() for sku in skus}
    return alias_root, groups


def _expand_variants_for_aliases(
    actual_by_cabinet: dict[str, dict[str, ProductVariant]],
    groups: dict[str, set[str]],
) -> dict[str, dict[str, ProductVariant]]:
    """Allow any alias SKU to resolve to the cabinet's matching chrtID variant."""
    expanded: dict[str, dict[str, ProductVariant]] = {}
    for cabinet_key, actual in actual_by_cabinet.items():
        mapping = dict(actual)
        for members in groups.values():
            variant = next((actual[sku] for sku in members if sku in actual), None)
            if variant is None:
                continue
            for sku in members:
                mapping[sku] = variant
        expanded[cabinet_key] = mapping
    return expanded


def _normalize_stock_by_alias_group(
    stock: dict[str, int],
    excluded_barcodes: set[str],
    alias_root: dict[str, str],
) -> tuple[dict[str, int], set[str], dict[str, str], dict[str, list[str]]]:
    """Aggregate physical stock when several input SKUs represent one chrtID.

    If any alias in a group is marked `!`, the whole variation becomes manual.
    Returns normalized stock, excluded group roots, preferred input SKU per group,
    and a diagnostic mapping of merged input SKUs.
    """
    excluded_roots = {alias_root.get(sku, sku) for sku in excluded_barcodes}
    preferred: dict[str, str] = {}
    grouped_qty: dict[str, int] = {}
    grouped_inputs: dict[str, list[str]] = {}

    for sku, qty in stock.items():
        root = alias_root.get(sku, sku)
        if root in excluded_roots:
            continue
        preferred.setdefault(root, sku)
        grouped_qty[root] = grouped_qty.get(root, 0) + int(qty)
        grouped_inputs.setdefault(root, []).append(sku)

    normalized = {preferred[root]: qty for root, qty in grouped_qty.items()}
    return normalized, excluded_roots, preferred, grouped_inputs


def _build_output_sku_maps(
    actual_by_cabinet: dict[str, dict[str, ProductVariant]],
    groups: dict[str, set[str]],
    alias_root: dict[str, str],
    excluded_roots: set[str],
    preferred_input_by_root: dict[str, str],
    kit_barcodes: set[str],
) -> tuple[dict[str, set[str]], dict[str, dict[str, str]]]:
    """Choose one allowed output SKU for each cabinet-local chrtID.

    A variant may contain SKUs belonging to multiple *physical* alias groups
    when catalogs disagree across cabinets. All of those SKUs must still map
    to exactly one output SKU for this cabinet-local chrtID.
    """
    all_output: dict[str, set[str]] = {}
    canonical_map: dict[str, dict[str, str]] = {}

    for cabinet_key, actual in actual_by_cabinet.items():
        output_set: set[str] = set()
        alias_to_output: dict[str, str] = {}
        processed_chrt: set[int] = set()

        for variant in actual.values():
            if variant.chrt_id in processed_chrt:
                continue
            processed_chrt.add(variant.chrt_id)
            real_skus = [sku for sku in variant.skus if sku]
            if not real_skus:
                continue
            roots = {alias_root.get(sku, sku) for sku in real_skus}
            if roots & excluded_roots:
                continue

            preferred = next(
                (preferred_input_by_root.get(alias_root.get(sku, sku))
                 for sku in real_skus
                 if preferred_input_by_root.get(alias_root.get(sku, sku)) in real_skus),
                None,
            )
            if preferred not in real_skus:
                preferred = next((sku for sku in real_skus if sku in kit_barcodes), None)
            if preferred not in real_skus:
                preferred = sorted(real_skus)[0]

            output_set.add(preferred)
            aliases = set(real_skus)
            for root in roots:
                aliases.update(groups.get(root, set()))
            for alias in aliases:
                alias_to_output[alias] = preferred

        all_output[cabinet_key] = output_set
        canonical_map[cabinet_key] = alias_to_output

    return all_output, canonical_map


def _apply_cabinet_barcode_exclusions(
    actual_by_cabinet: dict[str, dict[str, ProductVariant]],
    excluded_by_cabinet: dict[str, set[str]],
) -> dict[str, dict[str, ProductVariant]]:
    """Remove forbidden output SKUs only in the selected cabinet.

    If a chrtID has another allowed SKU in that cabinet, the product variation
    remains available and physical stock may be routed to the allowed alias.
    If all real SKUs of the variation are forbidden, the variation disappears
    from calculations for that cabinet entirely.
    """
    filtered: dict[str, dict[str, ProductVariant]] = {}
    for cabinet_key, actual in actual_by_cabinet.items():
        forbidden = excluded_by_cabinet.get(cabinet_key, set())
        mapping: dict[str, ProductVariant] = {}
        seen: set[int] = set()
        for variant in actual.values():
            if variant.chrt_id in seen:
                continue
            seen.add(variant.chrt_id)
            allowed_skus = tuple(sku for sku in variant.skus if sku and sku not in forbidden)
            if not allowed_skus:
                continue
            allowed_variant = ProductVariant(
                cabinet_key=variant.cabinet_key,
                chrt_id=variant.chrt_id,
                nm_id=variant.nm_id,
                skus=allowed_skus,
            )
            for sku in allowed_skus:
                mapping[sku] = allowed_variant
        filtered[cabinet_key] = mapping
    return filtered


class DistributionService:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.template_path = settings.base_dir / "templates" / "stocks_template.xlsx"
        self.default_kits_path = settings.base_dir / "templates" / "kits_template.xlsx"
        self.default_exclusions_path = settings.base_dir / "templates" / "exclusions_template.xlsx"
        self.data_dir = settings.base_dir / "data"
        self.kits_path = self.data_dir / "kits_template.xlsx"
        self.exclusions_path = self.data_dir / "exclusions.xlsx"
        self.history_root = self.data_dir / "history"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        if not self.kits_path.exists() and self.default_kits_path.exists():
            shutil.copy2(self.default_kits_path, self.kits_path)
        if not self.exclusions_path.exists() and self.default_exclusions_path.exists():
            shutil.copy2(self.default_exclusions_path, self.exclusions_path)

    def kits_count(self) -> int:
        if not self.kits_path.exists():
            return 0
        return len(read_kits_excel(self.kits_path))

    def exclusions_download_path(self) -> Path:
        """Return a downloadable exclusions workbook, creating it if needed."""
        if self.exclusions_path.exists():
            return self.exclusions_path
        return create_exclusions_template(
            self.exclusions_path,
            tuple(c.seller_id for c in self.settings.cabinets),
        )

    def exclusions_count(self) -> tuple[int, int]:
        return exclusions_count(
            self.exclusions_path,
            tuple(c.key for c in self.settings.cabinets),
            tuple(c.seller_id for c in self.settings.cabinets),
        )

    def update_exclusions_template(self, input_path: Path) -> tuple[int, int]:
        return save_exclusions_template(
            input_path,
            self.exclusions_path,
            tuple(c.key for c in self.settings.cabinets),
            tuple(c.seller_id for c in self.settings.cabinets),
        )

    def update_kits_template(self, input_path: Path) -> int:
        kits = read_kits_excel(input_path)  # сначала валидируем
        tmp = self.kits_path.with_suffix(".tmp.xlsx")
        if input_path.suffix.lower() == ".xlsx":
            shutil.copy2(input_path, tmp)
        else:
            # Нормализуем старый XLS в XLSX для постоянного хранения.
            from openpyxl import Workbook
            import xlrd
            src = xlrd.open_workbook(input_path).sheet_by_index(0)
            wb = Workbook()
            ws = wb.active
            for r in range(src.nrows):
                ws.append([src.cell_value(r, c) for c in range(src.ncols)])
            wb.save(tmp)
        tmp.replace(self.kits_path)
        return len(kits)

    @staticmethod
    def _candidate_warehouses(
        barcode: str,
        warehouses: list[Warehouse],
        variants_by_cabinet: dict[str, dict[str, ProductVariant]],
    ) -> list[Warehouse]:
        return [
            wh for wh in warehouses
            if barcode in variants_by_cabinet.get(wh.cabinet_key, {})
        ]

    @staticmethod
    def _total_sales(
        barcode: str,
        warehouses: list[Warehouse],
        variants_by_cabinet: dict[str, dict[str, ProductVariant]],
        counts_by_cabinet: dict[str, dict[tuple[int, int], int]],
    ) -> int:
        total = 0
        for wh in warehouses:
            variant = variants_by_cabinet.get(wh.cabinet_key, {}).get(barcode)
            if variant:
                total += counts_by_cabinet.get(wh.cabinet_key, {}).get(
                    (variant.chrt_id, wh.warehouse_id), 0
                )
        return total

    @staticmethod
    def _resolve_component_stock_barcode(
        component_barcode: str,
        stock: dict[str, int],
        variants_by_cabinet: dict[str, dict[str, ProductVariant]],
    ) -> str:
        """Resolve an alternate WB SKU to the physical barcode present in input stock.

        Exact barcode always wins. If the kit template contains another SKU of the
        same WB size (chrtID), use the single physical SKU present in the input file.
        """
        if component_barcode in stock:
            return component_barcode

        for source_barcode in stock:
            for cabinet_key, barcode_map in variants_by_cabinet.items():
                component_variant = barcode_map.get(component_barcode)
                source_variant = barcode_map.get(source_barcode)
                if (
                    component_variant
                    and source_variant
                    and component_variant.chrt_id == source_variant.chrt_id
                ):
                    return source_barcode
        return component_barcode

    async def process(self, input_path: Path, user_id: int) -> dict:
        started_at = datetime.now(timezone.utc).isoformat()
        cleanup_history(self.history_root, self.settings.retention_days)
        run_dir = make_run_dir(self.history_root, user_id)
        input_copy = run_dir / f"input{input_path.suffix.lower()}"
        shutil.copy2(input_path, input_copy)
        output_dir = run_dir / "output"
        diagnostic_dir = run_dir / 'diagnostics'
        freeze_file(input_copy, diagnostic_dir, input_copy.name)
        kits_copy = freeze_file(self.kits_path, diagnostic_dir, 'kits_template.xlsx')
        exclusions_copy = freeze_file(self.exclusions_path, diagnostic_dir, 'exclusions.xlsx')
        stocks_template_copy = freeze_file(self.template_path, diagnostic_dir, 'stocks_template.xlsx')

        stock, excluded_barcodes, zero_kit_barcodes = read_input_with_controls(input_copy)
        input_stock = dict(stock)
        kits: list[KitDefinition] = read_kits_excel(kits_copy) if kits_copy.exists() else []
        template_kits = [asdict(kit) for kit in kits]
        cabinet_exclusions = read_exclusions(
            exclusions_copy,
            tuple(c.key for c in self.settings.cabinets),
            tuple(c.seller_id for c in self.settings.cabinets),
        )

        now = stock_trends.stamp(started_at)
        cabinet_labels = {c.key: c.name for c in self.settings.cabinets}
        previous, recent, warning = await asyncio.to_thread(
            stock_trends.history, self.settings.base_dir, cabinet_labels, now)
        events, notices = {}, []
        connector = aiohttp.TCPConnector(limit=20, ttl_dns_cache=300)
        async with aiohttp.ClientSession(connector=connector) as session:
            clients = [WBClient(c, session) for c in self.settings.cabinets]
            results = await asyncio.gather(*[
                asyncio.gather(
                    client.get_warehouses(),
                    client.get_orders(self.settings.lookback_days),
                    client.get_catalog_variants(),
                )
                for client in clients
            ])

            if recent:
                events, notices = await stock_trends.sellouts(recent, clients, results, now)

        warehouses: list[Warehouse] = []
        variants_by_cabinet: dict[str, dict[str, ProductVariant]] = {}
        counts_by_cabinet: dict[str, dict[tuple[int, int], int]] = {}
        diagnostic = {"cabinets": {}}
        order_snapshot = {}

        for cabinet, (whs, orders, catalog_tuple), client in zip(self.settings.cabinets, results, clients):
            by_barcode, by_chrt = catalog_tuple
            warehouses.extend(whs)
            variants_by_cabinet[cabinet.key] = by_barcode
            valid_ids = {w.warehouse_id for w in whs}
            counts = count_orders_by_variant_and_warehouse(orders, valid_ids)
            counts_by_cabinet[cabinet.key] = counts
            order_snapshot[cabinet.key] = [
                {key: order[key] for key in ('id', 'chrtId', 'warehouseId', 'createdAt', 'isCancel') if key in order}
                for order in orders
            ]
            diagnostic["cabinets"][cabinet.key] = {
                "name": cabinet.name,
                "warehouses": [{"id": w.warehouse_id, "name": w.name} for w in whs],
                "orders_14d": len(orders),
                "catalog_barcodes": len(by_barcode),
                "catalog_variants": len(by_chrt),
                "orders_counted": sum(counts.values()),
                "orders_ignored": len(orders) - sum(counts.values()),
                "orders_window": getattr(client, 'last_orders_query', {'exact_api_window_available': False}),
            }

        if not warehouses:
            raise RuntimeError("WB API не вернул ни одного FBS-склада ни в одном кабинете")

        # WB может иметь несколько ШК у одной товарной вариации (один chrtID).
        # Объединяем такие ШК в одну логическую сущность до любых расчётов.
        raw_actual_variants_by_cabinet = variants_by_cabinet
        # Alias relationships come from the raw WB catalog, so an excluded physical
        # barcode can still resolve to another allowed alias of the same chrtID.
        alias_root, alias_groups = _build_sku_alias_groups(raw_actual_variants_by_cabinet)
        # Diagnostic: a WB variant with SKUs from different physical alias groups
        # signals conflicting catalog relationships across seller accounts.
        # Such groups must never be pooled into one physical stock balance.
        conflicts = []
        seen_catalog_variants = set()
        for cabinet_key, catalog in raw_actual_variants_by_cabinet.items():
            for variant in catalog.values():
                marker = (cabinet_key, variant.chrt_id)
                if marker in seen_catalog_variants:
                    continue
                seen_catalog_variants.add(marker)
                roots = {alias_root.get(sku, sku) for sku in variant.skus}
                if len(roots) > 1:
                    conflicts.append({
                        "cabinet": cabinet_key,
                        "chrt_id": variant.chrt_id,
                        "skus": list(variant.skus),
                    })
        diagnostic["conflicting_alias_variants"] = conflicts
        actual_variants_by_cabinet = _apply_cabinet_barcode_exclusions(
            raw_actual_variants_by_cabinet, cabinet_exclusions
        )
        stock, excluded_roots, preferred_input_by_root, grouped_inputs = _normalize_stock_by_alias_group(
            stock, excluded_barcodes, alias_root
        )
        kits = apply_split_rules(kits, stock, alias_root, raw_actual_variants_by_cabinet)
        priority_roots, strict_roots = policy_roots(alias_root, raw_actual_variants_by_cabinet)
        kit_roots = {alias_root.get(kit.barcode, kit.barcode) for kit in kits}
        zero_kit_roots = {alias_root.get(sku, sku) for sku in zero_kit_barcodes} - excluded_roots
        unknown_zero_kits = zero_kit_roots - kit_roots
        if unknown_zero_kits:
            raise ValueError('Знак % указан для ШК, не найденных в шаблоне комплектов: '
                             + ', '.join(sorted(unknown_zero_kits)))
        for conflict in conflicts:
            roots = {alias_root.get(sku, sku) for sku in conflict['skus']}
            if roots & zero_kit_roots and roots - zero_kit_roots:
                raise ValueError(f"Нельзя применить %: противоречивые ШК у chrtID {conflict['chrt_id']} "
                                 f"в кабинете {conflict['cabinet']}")
        stock = {sku: 0 if alias_root.get(sku, sku) in zero_kit_roots else qty
                 for sku, qty in stock.items()}
        ready_kit_roots = {alias_root.get(sku, sku) for sku, qty in stock.items() if qty > 0} & kit_roots
        kits = resolve_split_components(kits, stock, alias_root, excluded_roots | zero_kit_roots)
        variants_by_cabinet = _expand_variants_for_aliases(actual_variants_by_cabinet, alias_groups)

        merged_input_aliases = {
            preferred_input_by_root[root]: skus
            for root, skus in grouped_inputs.items()
            if len(set(skus)) > 1
        }
        diagnostic["merged_input_aliases"] = merged_input_aliases
        diagnostic["cabinet_barcode_exclusions"] = {
            key: sorted(values) for key, values in cabinet_exclusions.items()
        }

        # Inventory is shared by singles and kits. Reserve only what is actually
        # allocated; a single unit may never be counted as both a kit and a single.
        remaining_stock = dict(stock)
        reserved_for_single: dict[str, int] = {sku: 0 for sku in stock}

        not_found: list[str] = []
        no_sales: list[str] = []
        for barcode, qty in stock.items():
            if qty <= 0:
                continue
            candidates = self._candidate_warehouses(barcode, warehouses, variants_by_cabinet)
            if not candidates:
                not_found.append(barcode)
            elif self._total_sales(barcode, warehouses, variants_by_cabinet, counts_by_cabinet) == 0:
                no_sales.append(barcode)

        # --- Фаза 2. Формируем комплекты из остатка после обязательного минимума. ---
        valid_kits: list[tuple[KitDefinition, Counter[str], int]] = []
        not_found_kits: list[str] = []
        no_sales_kits: list[str] = []

        for kit in kits:
            if alias_root.get(kit.barcode, kit.barcode) in ready_kit_roots | zero_kit_roots:
                continue
            # Если баркод комплекта помечен ! во входном файле, он полностью
            # ведётся вручную и бот не должен формировать/обнулять его.
            if alias_root.get(kit.barcode, kit.barcode) in excluded_roots:
                continue
            # Если любой компонент набора (включая альтернативный ШК того же
            # chrtID) помечен !, этот набор не формируем.
            if any(alias_root.get(component, component) in excluded_roots for component in kit.components):
                continue
            kit_candidates = self._candidate_warehouses(kit.barcode, warehouses, variants_by_cabinet)
            if not kit_candidates:
                not_found_kits.append(kit.barcode)
                continue

            sales = self._total_sales(kit.barcode, warehouses, variants_by_cabinet, counts_by_cabinet)
            if sales == 0:
                no_sales_kits.append(kit.barcode)

            resolved = [
                self._resolve_component_stock_barcode(component, stock, variants_by_cabinet)
                for component in kit.components
            ]
            component_counts = Counter(resolved)
            valid_kits.append((kit, component_counts, sales))

        # Phase 1: allocate the mandatory safety floor to singles and kits.
        # If a full floor is impossible, allocate whole units layer by layer;
        # never create a kit without all of its components.
        safety = 1
        kit_lines: list[DistributionLine] = []
        kit_report: list[dict] = []
        component_consumed: Counter[str] = Counter()
        kit_built: dict[str, int] = {kit.barcode: 0 for kit, _components, _sales in valid_kits}
        single_candidates = {
            sku: self._candidate_warehouses(sku, warehouses, variants_by_cabinet)
            for sku in stock
        }
        kit_candidates_by_sku = {
            kit.barcode: self._candidate_warehouses(kit.barcode, warehouses, variants_by_cabinet)
            for kit, _components, _sales in valid_kits
        }
        kit_component_by_sku = {kit.barcode: components for kit, components, _sales in valid_kits}
        kit_batch_size_by_sku = {kit.barcode: kit.output_per_batch for kit, _components, _sales in valid_kits}

        def demand(sku: str) -> int:
            return self._total_sales(sku, warehouses, variants_by_cabinet, counts_by_cabinet)

        single_demand = {sku: demand(sku) for sku in stock}
        special_floors = {}
        special_targets = {}
        special_plans = {}
        normal_floors = {}
        for sku in sorted(set(stock) | set(kit_candidates_by_sku)):
            root = alias_root.get(sku, sku)
            candidates = []
            for warehouse in self._candidate_warehouses(sku, warehouses, variants_by_cabinet):
                variant = variants_by_cabinet[warehouse.cabinet_key][sku]
                orders = counts_by_cabinet[warehouse.cabinet_key].get((variant.chrt_id, warehouse.warehouse_id), 0)
                candidates.append((warehouse, orders))
            if root not in priority_roots | strict_roots:
                normal_floors[sku] = balanced_floors(candidates, len(candidates))
                continue
            special_plans[sku] = (candidates, 3 if root in priority_roots else 1, root in strict_roots)
        special_floors = spread_floors(special_plans)
        for sku, floors in special_floors.items():
            candidates = special_plans[sku][0]
            special_targets[sku] = sum(max(orders, floors.get((warehouse.cabinet_key, warehouse.warehouse_id), 0))
                                       for warehouse, orders in candidates)
        kit_targets = {}
        for kit, _components, sales in valid_kits:
            if kit.barcode in special_targets:
                target = special_targets[kit.barcode]
                kit_targets[kit.barcode] = ((target + kit.output_per_batch - 1) // kit.output_per_batch
                                           * kit.output_per_batch)
            else:
                target = max(sales, len(normal_floors[kit.barcode]))
                kit_targets[kit.barcode] = ((target + kit.output_per_batch - 1) // kit.output_per_batch
                                           * kit.output_per_batch)

        def build_batches(sku: str, batches: int) -> None:
            kit_built[sku] += batches * kit_batch_size_by_sku[sku]
            for component, count in kit_component_by_sku[sku].items():
                remaining_stock[component] -= batches * count
                component_consumed[component] += batches * count

        priority_single_targets = {sku: len(special_floors[sku]) for sku in stock if sku in special_floors}
        priority_kits = [(kit, components, sales) for kit, components, sales in valid_kits
                         if kit.barcode in special_floors]
        kit_floor_targets = {kit.barcode: ((len(special_floors[kit.barcode]) + kit.output_per_batch - 1)
                                          // kit.output_per_batch * kit.output_per_batch)
                             for kit, _components, _sales in priority_kits}
        for sku in sorted(priority_single_targets, key=lambda sku: (alias_root.get(sku, sku) in strict_roots, sku)):
            additional = min(priority_single_targets[sku], remaining_stock[sku])
            reserved_for_single[sku] += additional
            remaining_stock[sku] -= additional
        for kit, components, sales in sorted(priority_kits, key=lambda row: (
                alias_root.get(row[0].barcode, row[0].barcode) in strict_roots, -row[2], row[0].row_number)):
            possible = min((remaining_stock.get(sku, 0) // count for sku, count in components.items()), default=0)
            batches = min(kit_floor_targets[kit.barcode] // kit.output_per_batch, possible)
            if batches:
                build_batches(kit.barcode, batches)
        assembly_policy = {
            **priority_rules(),
            'priority_targets': {**priority_single_targets,
                                 **kit_floor_targets},
            'protected_before_other_kits': {**{sku: reserved_for_single[sku] for sku in priority_single_targets},
                                          **{kit.barcode: kit_built[kit.barcode] for kit, _components, _sales in priority_kits}},
            'kit_requested_targets': kit_targets,
            'selected_warehouse_floors': {sku: {f'{key[0]}:{key[1]}': value for key, value in floors.items()}
                                          for sku, floors in special_floors.items()},
            'demand_targets_including_safety': special_targets,
            'general_safety': {'per_warehouse': 'dynamic_1_to_5_by_distributable_quantity_per_warehouse',
                               'max_difference_percent_of_smaller': 15,
                               'assembly_base_floor': 1},
        }
        assembly_policy['priority_shortfall'] = {
            sku: max(0, target - assembly_policy['protected_before_other_kits'].get(sku, 0))
            for sku, target in assembly_policy['priority_targets'].items()
        }

        # Alternate between singles and kits at each safety level. A kit's
        # minimum consumes its full BOM, including repeated component barcodes.
        for level in range(1, safety + 1):
            for sku in sorted(stock):
                if sku in special_floors:
                    continue
                required = min(len(normal_floors[sku]), stock[sku])
                additional = min(max(0, required - reserved_for_single[sku]), remaining_stock[sku])
                reserved_for_single[sku] += additional
                remaining_stock[sku] -= additional
            for kit, components, sales in sorted(valid_kits, key=lambda x: (-x[2], x[0].row_number)):
                if kit.barcode in special_floors:
                    continue
                desired = len(normal_floors[kit.barcode])
                missing = max(0, desired - kit_built[kit.barcode])
                possible = min((remaining_stock.get(sku, 0) // count for sku, count in components.items()), default=0)
                batches = min((missing + kit.output_per_batch - 1) // kit.output_per_batch, possible)
                if batches:
                    build_batches(kit.barcode, batches)

        # Phase 2: distribute the remaining physical components according to
        # actual 14-day demand in *component units*, not kit units. This gives
        # singles and kits proportional access to a shared component pool.
        # Multiple kits sharing components are handled by recomputing the pool
        # after each whole kit; tie breaks are deterministic.
        # Each iteration awards one additional sellable unit to the most
        # under-served demand stream, measured against its physical BOM cost.
        # A zero-sales kit gets only its safety allocation.
        while True:
            options: list[tuple[float, int, str, str]] = []
            for sku, qty in remaining_stock.items():
                if sku in special_targets and reserved_for_single[sku] >= special_targets[sku]:
                    continue
                if qty > 0 and single_candidates[sku] and single_demand[sku] > 0:
                    ratio = reserved_for_single[sku] / single_demand[sku]
                    options.append((ratio, 0, sku, 'single'))
            for kit, components, sales in valid_kits:
                if sales <= 0 or not components:
                    continue
                if all(remaining_stock.get(sku, 0) >= count for sku, count in components.items()):
                    # Do not build beyond the demand-based target except for
                    # the already guaranteed safety floor.
                    if kit_built[kit.barcode] < kit_targets[kit.barcode]:
                        ratio = kit_built[kit.barcode] / sales
                        options.append((ratio, 1, kit.barcode, 'kit'))
            if not options:
                break
            _ratio, _rank, sku, kind = min(options)
            if kind == 'single':
                remaining_stock[sku] -= 1
                reserved_for_single[sku] += 1
            else:
                build_batches(sku, 1)

        # Allocate the pre-built kits by their own warehouse demand, with a
        # per-warehouse floor of four when enough kits exist.
        for kit, components, sales in valid_kits:
            built_target = kit_built[kit.barcode]
            line = distribute_barcode(
                barcode=kit.barcode, quantity=built_target, warehouses=warehouses,
                barcode_variants_by_cabinet=variants_by_cabinet,
                order_counts_by_cabinet=counts_by_cabinet,
                threshold=max(self.settings.distribute_all_threshold, built_target),
                no_sales_target=self.settings.no_sales_target,
                safety_stock_per_warehouse=safety,
                strict_demand=alias_root.get(kit.barcode, kit.barcode) in strict_roots,
                warehouse_floors=special_floors.get(kit.barcode),
                balanced_safety=kit.barcode not in special_floors,
            )
            built = sum(line.allocations.values())
            line.source_qty = 0
            line.is_kit = True
            if built or line.reserve_qty:
                kit_lines.append(line)
            kit_report.append({
                'barcode': kit.barcode, 'name': kit.name, 'sales_14d': sales,
                'possible_before_distribution': built_target,
                'target_sets': built_target, 'built': built_target,
                'components': dict(components),
                'priority_class': ('hard_priority' if alias_root.get(kit.barcode, kit.barcode) in priority_roots
                                   else 'strict_demand' if alias_root.get(kit.barcode, kit.barcode) in strict_roots
                                   else 'normal'),
                'requested_sets': kit_targets[kit.barcode],
                'output_per_batch': kit.output_per_batch,
                'batches': built_target // kit.output_per_batch,
                'component_units_consumed': {sku: built_target // kit.output_per_batch * count
                                             for sku, count in components.items()},
                'allocations': {f'{k[0]}:{k[1]}': v for k, v in line.allocations.items() if v},
            })

        single_lines: list[DistributionLine] = []
        for barcode, original_qty in stock.items():
            qty = reserved_for_single[barcode] + remaining_stock[barcode]
            line = distribute_barcode(
                barcode=barcode, quantity=qty, warehouses=warehouses,
                barcode_variants_by_cabinet=variants_by_cabinet,
                order_counts_by_cabinet=counts_by_cabinet,
                threshold=(max(self.settings.distribute_all_threshold, qty)
                           if alias_root.get(barcode, barcode) in priority_roots
                           else self.settings.distribute_all_threshold),
                no_sales_target=self.settings.no_sales_target,
                safety_stock_per_warehouse=safety,
                strict_demand=alias_root.get(barcode, barcode) in strict_roots,
                warehouse_floors=special_floors.get(barcode),
                balanced_safety=barcode not in special_floors,
            )
            line.source_qty = original_qty
            single_lines.append(line)

        additions = stock_trends.augment(single_lines, kit_lines, kit_report, component_consumed, events) if events else []
        lines = single_lines + kit_lines
        totals = {cab: Counter() for cab in cabinet_labels}
        for line in lines:
            for (cab, wh), qty in line.allocations.items():
                if qty:
                    variant = variants_by_cabinet[cab][line.barcode]
                    totals[cab][str(variant.chrt_id)] += qty
        comparison = stock_trends.comparison(previous, totals, cabinet_labels)
        if warning:
            notices.append(warning)

        all_barcodes_by_cabinet, output_barcode_by_cabinet = _build_output_sku_maps(
            actual_by_cabinet=actual_variants_by_cabinet,
            groups=alias_groups,
            alias_root=alias_root,
            excluded_roots=excluded_roots,
            preferred_input_by_root=preferred_input_by_root,
            kit_barcodes={kit.barcode for kit in kits},
        )
        files = write_warehouse_files(
            stocks_template_copy,
            output_dir,
            warehouses,
            lines,
            all_barcodes_by_cabinet,
            output_barcode_by_cabinet=output_barcode_by_cabinet,
        )
        summary = build_summary(
            lines=lines,
            output_files=len(files),
            no_sales=no_sales,
            not_found=not_found,
            no_sales_kits=no_sales_kits,
            not_found_kits=not_found_kits,
            physical_input_units=sum(stock.values()),
            excluded_barcodes=excluded_barcodes,
        )

        report = {
            "stock_comparison": comparison,
            "sellout_history": {f'{c}:{w}:{i}': event for (c,w,i),event in events.items()},
            "sellout_additions": additions,
            "trend_warnings": notices,
            "input_lines": summary.input_lines,
            "input_units": summary.input_units,
            "allocated_physical_units": summary.allocated_units,
            "reserve_units": summary.reserve_units,
            "output_sku_units": summary.output_units,
            "kit_units": summary.kit_units,
            "kit_skus": summary.kit_skus,
            "output_files": summary.output_files,
            "no_sales_barcodes": no_sales,
            "not_found_barcodes": not_found,
            "no_sales_kit_barcodes": no_sales_kits,
            "not_found_kit_barcodes": not_found_kits,
            "excluded_barcodes": sorted(excluded_barcodes),
            "excluded_variant_groups": sorted(excluded_roots),
            "zero_kit_barcodes": sorted(zero_kit_barcodes),
            "zero_kit_variant_groups": sorted(zero_kit_roots),
            "ready_kit_barcodes": sorted(kit.barcode for kit in kits
                                         if alias_root.get(kit.barcode, kit.barcode) in ready_kit_roots),
            "cabinet_barcode_exclusions": {key: sorted(values) for key, values in cabinet_exclusions.items()},
            "merged_input_aliases": merged_input_aliases,
            "component_consumed_by_kits": dict(component_consumed),
            "assembly_policy": assembly_policy,
            "kits": kit_report,
            "allocations": [
                {
                    "barcode": line.barcode,
                    "is_kit": line.is_kit,
                    "source_qty": line.source_qty,
                    "reserve_qty": line.reserve_qty,
                    "allocations": {f"{k[0]}:{k[1]}": v for k, v in line.allocations.items() if v},
                    "distribution_details": line.distribution_details,
                }
                for line in lines
            ],
            "diagnostic": diagnostic,
        }
        metadata = calculation_metadata(self.settings, started_at)
        report['calculation'] = metadata
        report['sku_diagnostics'] = sku_diagnostics(
            set(input_stock) | set(excluded_barcodes) | {kit.barcode for kit in kits}
            | {sku for catalog in raw_actual_variants_by_cabinet.values() for sku in catalog},
            stock, alias_root, preferred_input_by_root, variants_by_cabinet, counts_by_cabinet,
            warehouses, output_barcode_by_cabinet, lines, excluded_roots, zero_kit_roots, ready_kit_roots,
            raw_actual_variants_by_cabinet,
        )
        snapshot = {
            'sellout_history': report['sellout_history'],
            'sellout_additions': additions,
            'stock_comparison': comparison,
            'calculation': metadata,
            'cabinets': [{'key': cabinet.key, 'name': cabinet.name, 'seller_id': cabinet.seller_id}
                         for cabinet in self.settings.cabinets],
            'warehouses': [asdict(warehouse) for warehouse in warehouses],
            'input_stock': input_stock, 'normalized_stock': stock,
            'manual_exclusions': sorted(excluded_barcodes), 'zero_kit_barcodes': sorted(zero_kit_barcodes),
            'template_kits': template_kits, 'effective_kits': [asdict(kit) for kit in kits],
            'assembly_policy': assembly_policy,
            'catalogs': serialize_catalog(raw_actual_variants_by_cabinet),
            'effective_variants_by_barcode': {key: {sku: asdict(variant) for sku, variant in catalog.items()}
                                               for key, catalog in variants_by_cabinet.items()},
            'orders': order_snapshot,
            'order_counts': {key: [{'chrt_id': chrt_id, 'warehouse_id': warehouse_id, 'count': count}
                                   for (chrt_id, warehouse_id), count in counts.items()]
                             for key, counts in counts_by_cabinet.items()},
            'alias_root': alias_root, 'alias_groups': {key: sorted(value) for key, value in alias_groups.items()},
            'output_barcodes': {key: sorted(value) for key, value in all_barcodes_by_cabinet.items()},
            'output_barcode_map': output_barcode_by_cabinet,
            'cabinet_exclusions': {key: sorted(value) for key, value in cabinet_exclusions.items()},
        }
        write_json(diagnostic_dir / 'calculation_snapshot.json', snapshot)
        write_json(run_dir / "report.json", report)
        write_archive_manifest(diagnostic_dir, files, run_dir / 'report.json')

        archive_date = datetime.now(timezone(timedelta(hours=3))).strftime('%d.%m.%Y')
        zip_path = run_dir / f"Распределение_FBS_{archive_date}.zip"
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for path in files:
                zf.write(path, arcname=path.name)
            zf.write(run_dir / "report.json", arcname="report.json")
            for path in sorted(diagnostic_dir.iterdir()):
                if path.is_file():
                    zf.write(path, arcname=f'diagnostics/{path.name}')

        return {
            "run_dir": run_dir,
            "files": files,
            "zip": zip_path,
            "summary": summary,
            "report": report,
        }
