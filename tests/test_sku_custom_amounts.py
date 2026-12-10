"""Unit and integration tests for per-SKU custom units and pack amounts."""

from __future__ import annotations

import asyncio
import sys
import tempfile
import types
import unittest
from pathlib import Path
from typing import Any

# Ensure the lightweight HA mock modules from test_flaschenpost are initialized first.
_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))
import test_flaschenpost as _base_tests  # noqa: F401

from custom_components.flaschenpost.api import (
    FlaschenpostApiClient,
    apply_sku_custom_amounts,
    custom_units_match,
    normalize_sku_custom_unit,
    resolve_product_pack_amount,
)
from custom_components.flaschenpost.const import (
    UNIT_TYPE_CUSTOM_PREFIX,
    UNIT_TYPE_PACK,
    UNIT_TYPE_UNIT,
    UNIT_TYPE_VOLUME_ML,
    UNIT_TYPE_WEIGHT_G,
)
from custom_components.flaschenpost.shopping_list import (
    FlaschenpostShoppingListManager,
    ShoppingListItem,
    build_preview_spec,
    estimate_candidate_pack_plan,
    format_shopping_spec_summary,
    parse_shopping_item_spec,
)
from custom_components.flaschenpost.storage import FlaschenpostSqliteStorage
from custom_components.flaschenpost.websocket_api import (
    ws_delete_sku_custom_amount,
    ws_get_sku_custom_amounts,
    ws_set_sku_custom_amount,
)


def _make_cannelloni_catalog() -> list[dict[str, Any]]:
    """Return sample Cannelloni SKUs without pack piece counts in API metadata."""
    return [
        {
            "article_id": 55100,
            "name": "Barilla Cannelloni",
            "description": "250g",
            "package_weight_g": 250.0,
            "package_volume_ml": None,
            "price_eur": 2.49,
            "price_per_kg_eur": 9.96,
            "price_per_liter_eur": None,
            "is_available": True,
            "is_crate": False,
            "categories": ["Kochen & Vorrat", "Nudeln"],
            "category_slugs": ["kochen-vorrat", "nudeln"],
        },
        {
            "article_id": 55101,
            "name": "De Cecco Cannelloni",
            "description": "250g",
            "package_weight_g": 250.0,
            "package_volume_ml": None,
            "price_eur": 2.99,
            "price_per_kg_eur": 11.96,
            "price_per_liter_eur": None,
            "is_available": True,
            "is_crate": False,
            "categories": ["Kochen & Vorrat", "Nudeln"],
            "category_slugs": ["kochen-vorrat", "nudeln"],
        },
        {
            "article_id": 55102,
            "name": "NoName Cannelloni",
            "description": "250g",
            "package_weight_g": 250.0,
            "package_volume_ml": None,
            "price_eur": 1.99,
            "price_per_kg_eur": 7.96,
            "price_per_liter_eur": None,
            "is_available": True,
            "is_crate": False,
            "categories": ["Kochen & Vorrat", "Nudeln"],
            "category_slugs": ["kochen-vorrat", "nudeln"],
        },
    ]


class TestSkuCustomAmounts(unittest.TestCase):
    """Tests for SKU custom units, pack amounts, resolver, storage, and WS API."""

    def test_unit_normalization_and_singular_plural_matching(self) -> None:
        """Verify unit normalization and German singular/plural matching."""
        self.assertEqual(normalize_sku_custom_unit("Stück"), ("unit", "Stück", 1.0))
        self.assertEqual(normalize_sku_custom_unit("stk"), ("unit", "Stück", 1.0))
        self.assertEqual(normalize_sku_custom_unit("x"), ("unit", "Stück", 1.0))
        self.assertEqual(normalize_sku_custom_unit("g"), (UNIT_TYPE_WEIGHT_G, "g", 1.0))
        self.assertEqual(
            normalize_sku_custom_unit("kg"), (UNIT_TYPE_WEIGHT_G, "kg", 1000.0)
        )
        self.assertEqual(
            normalize_sku_custom_unit("ml"), (UNIT_TYPE_VOLUME_ML, "ml", 1.0)
        )
        self.assertEqual(
            normalize_sku_custom_unit("L"), (UNIT_TYPE_VOLUME_ML, "L", 1000.0)
        )
        self.assertEqual(
            normalize_sku_custom_unit("Röhren"),
            ("custom:röhren", "Röhren", 1.0),
        )
        self.assertEqual(
            normalize_sku_custom_unit("  Scheiben  "),
            ("custom:scheiben", "Scheiben", 1.0),
        )

        with self.assertRaises(ValueError):
            normalize_sku_custom_unit("   ")

        # German singular <-> plural matching
        self.assertTrue(custom_units_match("custom:röhren", "custom:röhre"))
        self.assertTrue(custom_units_match("Röhre", "Röhren"))
        self.assertTrue(custom_units_match("Scheibe", "Scheiben"))
        self.assertTrue(custom_units_match("Portion", "Portionen"))
        self.assertTrue(custom_units_match("Rolle", "Rollen"))
        self.assertTrue(custom_units_match("Ei", "Eier"))
        self.assertTrue(custom_units_match("Beutel", "Beutel"))
        self.assertFalse(custom_units_match("Röhren", "Scheiben"))
        self.assertFalse(custom_units_match("Portionen", "Rollen"))

    def test_apply_and_resolve_product_pack_amount(self) -> None:
        """Verify enrichment and resolution across Stück, custom, Packung, weight, and volume."""
        base_product = {
            "article_id": 55100,
            "name": "Barilla Cannelloni",
            "price_eur": 2.40,
            "package_weight_g": None,
            "package_volume_ml": None,
            "price_per_kg_eur": None,
            "price_per_liter_eur": None,
        }
        entries = [
            {
                "id": 1,
                "article_id": 55100,
                "unit_normalized": "unit",
                "unit": "Stück",
                "amount": 8.0,
            },
            {
                "id": 2,
                "article_id": 55100,
                "unit_normalized": "custom:röhren",
                "unit": "Röhren",
                "amount": 8.0,
            },
            {
                "id": 3,
                "article_id": 55100,
                "unit_normalized": UNIT_TYPE_WEIGHT_G,
                "unit": "g",
                "amount": 400.0,
            },
            {
                "id": 4,
                "article_id": 55100,
                "unit_normalized": UNIT_TYPE_VOLUME_ML,
                "unit": "L",
                "amount": 0.5,
            },
        ]

        enriched = apply_sku_custom_amounts(base_product, entries)
        self.assertEqual(enriched["package_weight_g"], 400.0)
        self.assertEqual(enriched["price_per_kg_eur"], 6.0)
        self.assertEqual(enriched["package_volume_ml"], 500.0)
        self.assertEqual(enriched["price_per_liter_eur"], 4.8)
        self.assertEqual(len(enriched["custom_amounts"]), 4)

        # Bare Stück uses the configured Stück entry
        self.assertEqual(
            resolve_product_pack_amount(enriched, UNIT_TYPE_UNIT),
            (8.0, "Stück"),
        )
        # Custom unit matches singular or plural
        self.assertEqual(
            resolve_product_pack_amount(enriched, f"{UNIT_TYPE_CUSTOM_PREFIX}röhre"),
            (8.0, "Röhren"),
        )
        # Unmatched custom unit returns (None, None)
        self.assertEqual(
            resolve_product_pack_amount(enriched, f"{UNIT_TYPE_CUSTOM_PREFIX}scheiben"),
            (None, None),
        )
        # Packung always stays 1 pack per pack
        self.assertEqual(
            resolve_product_pack_amount(enriched, UNIT_TYPE_PACK),
            (1.0, "Packung"),
        )
        # Weight and volume use overridden fields
        self.assertEqual(
            resolve_product_pack_amount(enriched, UNIT_TYPE_WEIGHT_G),
            (400.0, "g"),
        )
        self.assertEqual(
            resolve_product_pack_amount(enriched, UNIT_TYPE_VOLUME_ML),
            (500.0, "ml"),
        )

        # Fallback: SKU has ONLY a single custom unit ("8 Röhren"), no "Stück" entry
        enriched_single = apply_sku_custom_amounts(
            base_product,
            [
                {
                    "id": 10,
                    "article_id": 55100,
                    "unit_normalized": "custom:röhren",
                    "unit": "Röhren",
                    "amount": 8.0,
                }
            ],
        )
        self.assertEqual(
            resolve_product_pack_amount(enriched_single, UNIT_TYPE_UNIT),
            (8.0, "Röhren"),
        )

        # Weight-only override must NOT change bare piece count (remains 1/pack)
        enriched_weight_only = apply_sku_custom_amounts(
            base_product,
            [
                {
                    "id": 11,
                    "article_id": 55100,
                    "unit_normalized": UNIT_TYPE_WEIGHT_G,
                    "unit": "g",
                    "amount": 500.0,
                }
            ],
        )
        self.assertEqual(
            resolve_product_pack_amount(enriched_weight_only, UNIT_TYPE_UNIT),
            (1.0, "x"),
        )

    def test_resolver_cannelloni_and_weight_override_scenarios(self) -> None:
        """Verify FlaschenpostApiClient.async_resolve_item_for_cart with custom SKU amounts."""

        async def _run() -> None:
            client = FlaschenpostApiClient(email="test@example.com", password="pw")
            catalog = [*_make_cannelloni_catalog(), {"article_id": 55200, "name": "Spezial Gewürzmix", "description": "Beutel", "package_weight_g": None, "package_volume_ml": None, "price_eur": 2.0, "price_per_kg_eur": None, "price_per_liter_eur": None, "is_available": True, "is_crate": False, "categories": ["Gewürze"], "category_slugs": ["gewuerze"]}]

            async def _fake_search(query: str, **kwargs: Any) -> list[dict[str, Any]]:
                ql = query.lower()
                return [
                    client._apply_sku_custom_amounts(dict(p))
                    for p in catalog
                    if ql in p["name"].lower()
                ]

            async def _fake_by_ids(
                article_ids: list[int], **kwargs: Any
            ) -> list[dict[str, Any]]:
                id_set = {int(a) for a in article_ids}
                return [
                    client._apply_sku_custom_amounts(dict(p))
                    for p in catalog
                    if p["article_id"] in id_set
                ]

            client.async_search_products = _fake_search  # type: ignore[method-assign]
            client.async_get_products_by_article_ids = _fake_by_ids  # type: ignore[method-assign]

            client.set_sku_custom_amounts(
                {
                    55100: [
                        {
                            "id": 1,
                            "article_id": 55100,
                            "unit_normalized": "unit",
                            "unit": "Stück",
                            "amount": 8.0,
                        },
                        {
                            "id": 2,
                            "article_id": 55100,
                            "unit_normalized": "custom:röhren",
                            "unit": "Röhren",
                            "amount": 8.0,
                        },
                    ],
                    55101: [
                        {
                            "id": 3,
                            "article_id": 55101,
                            "unit_normalized": "unit",
                            "unit": "Stück",
                            "amount": 12.0,
                        }
                    ],
                    55200: [
                        {
                            "id": 4,
                            "article_id": 55200,
                            "unit_normalized": UNIT_TYPE_WEIGHT_G,
                            "unit": "g",
                            "amount": 500.0,
                        }
                    ],
                }
            )

            # 1. "16 Cannelloni" -> Barilla (8/pack) needs 2 packs = 4.98€
            #    (beats De Cecco 2 packs = 5.98€ and NoName 16 packs = 31.84€!)
            res_16 = await client.async_resolve_item_for_cart(
                "Cannelloni",
                unit_type=UNIT_TYPE_UNIT,
                target_amount_base=16.0,
            )
            self.assertIsNotNone(res_16)
            assert res_16 is not None
            self.assertEqual(res_16["article_id"], 55100)
            self.assertEqual(res_16["quantity"], 2)
            self.assertEqual(res_16["delivered_amount_base"], 16.0)
            self.assertEqual(res_16["delivered_unit"], "Stück")
            self.assertEqual(res_16["line_total_eur"], 4.98)

            # 2. "20 Cannelloni" -> De Cecco (12/pack) needs 2 packs (24 pcs, 5.98€)
            #    beats Barilla (8/pack) needing 3 packs (24 pcs, 7.47€)!
            res_20 = await client.async_resolve_item_for_cart(
                "Cannelloni",
                unit_type=UNIT_TYPE_UNIT,
                target_amount_base=20.0,
            )
            self.assertIsNotNone(res_20)
            assert res_20 is not None
            self.assertEqual(res_20["article_id"], 55101)
            self.assertEqual(res_20["quantity"], 2)
            self.assertEqual(res_20["delivered_amount_base"], 24.0)
            self.assertEqual(res_20["line_total_eur"], 5.98)

            # 3. Custom unit "16 Röhren Cannelloni" & singular "16 Röhre Cannelloni"
            for unit_key in ("custom:röhren", "custom:röhre"):
                res_custom = await client.async_resolve_item_for_cart(
                    "Cannelloni",
                    unit_type=unit_key,
                    target_amount_base=16.0,
                )
                self.assertIsNotNone(res_custom)
                assert res_custom is not None
                self.assertEqual(res_custom["article_id"], 55100)
                self.assertEqual(res_custom["quantity"], 2)
                self.assertEqual(res_custom["delivered_amount_base"], 16.0)
                self.assertEqual(res_custom["delivered_unit"], "Röhren")

            # 4. Explicit "2 Packungen Cannelloni" ignores custom piece count
            res_pack = await client.async_resolve_item_for_cart(
                "Cannelloni",
                unit_type=UNIT_TYPE_PACK,
                target_amount_base=2.0,
            )
            self.assertIsNotNone(res_pack)
            assert res_pack is not None
            self.assertEqual(res_pack["quantity"], 2)
            self.assertEqual(res_pack["delivered_amount_base"], 2.0)
            self.assertEqual(res_pack["delivered_unit"], "Packung")

            # 5. Pinned SKU #55100 with "16 Cannelloni" resolves to 2 packs
            res_pinned = await client.async_resolve_item_for_cart(
                "Cannelloni",
                unit_type=UNIT_TYPE_UNIT,
                target_amount_base=16.0,
                article_id=55100,
            )
            self.assertIsNotNone(res_pinned)
            assert res_pinned is not None
            self.assertEqual(res_pinned["article_id"], 55100)
            self.assertEqual(res_pinned["quantity"], 2)
            self.assertEqual(res_pinned["delivered_amount_base"], 16.0)

            # 6. Pinned SKU #55100 with "2 Packungen" stays 2 packs
            res_pinned_pack = await client.async_resolve_item_for_cart(
                "Cannelloni",
                unit_type=UNIT_TYPE_PACK,
                target_amount_base=2.0,
                article_id=55100,
            )
            self.assertIsNotNone(res_pinned_pack)
            assert res_pinned_pack is not None
            self.assertEqual(res_pinned_pack["quantity"], 2)
            self.assertEqual(res_pinned_pack["delivered_unit"], "Packung")

            # 7. Weight override (500 g) enables 1kg resolution -> 2 packs
            res_weight = await client.async_resolve_item_for_cart(
                "Gewürzmix",
                unit_type=UNIT_TYPE_WEIGHT_G,
                target_amount_base=1000.0,
            )
            self.assertIsNotNone(res_weight)
            assert res_weight is not None
            self.assertEqual(res_weight["article_id"], 55200)
            self.assertEqual(res_weight["quantity"], 2)
            self.assertEqual(res_weight["delivered_amount_base"], 1000.0)
            self.assertEqual(res_weight["product"]["package_weight_g"], 500.0)
            self.assertEqual(res_weight["product"]["price_per_kg_eur"], 4.0)

            await client.async_close()

        asyncio.run(_run())

    def test_parsing_formatting_and_candidate_pack_plan(self) -> None:
        """Verify shopping list syntax for Packung and custom units plus candidate preview math."""
        known_units = ["Röhren", "Scheiben"]

        # 1. Packung syntax
        spec_pack = parse_shopping_item_spec(
            "2 Packungen Cannelloni", custom_units=known_units
        )
        self.assertEqual(spec_pack.unit_type, UNIT_TYPE_PACK)
        self.assertEqual(spec_pack.target_amount_base, 2.0)
        self.assertEqual(spec_pack.query, "Cannelloni")
        self.assertEqual(
            format_shopping_spec_summary(spec_pack), "2 Packungen Cannelloni"
        )

        # 2. Custom unit (plural & singular)
        spec_plural = parse_shopping_item_spec(
            "16 Röhren Cannelloni", custom_units=known_units
        )
        self.assertEqual(spec_plural.unit_type, "custom:röhren")
        self.assertEqual(spec_plural.target_amount_base, 16.0)
        self.assertEqual(spec_plural.query, "Cannelloni")
        self.assertEqual(
            format_shopping_spec_summary(spec_plural), "16 Röhren Cannelloni"
        )

        spec_singular = parse_shopping_item_spec(
            "16 Röhre Cannelloni", custom_units=known_units
        )
        self.assertEqual(spec_singular.unit_type, "custom:röhren")
        self.assertEqual(spec_singular.target_amount_base, 16.0)
        self.assertEqual(spec_singular.query, "Cannelloni")

        # 3. Preview builder with custom unit prefix
        preview_spec = build_preview_spec(
            "Cannelloni",
            amount_prefix="16 Röhren",
            custom_units=known_units,
        )
        self.assertEqual(preview_spec.unit_type, "custom:röhren")
        self.assertEqual(preview_spec.target_amount_base, 16.0)
        self.assertEqual(preview_spec.query, "Cannelloni")

        # 4. ShoppingListItem.from_dict preserves custom unit type
        item = ShoppingListItem.from_dict(
            {
                "uid": "u-1",
                "summary": "16 Röhren Cannelloni",
                "unit_type": "custom:röhren",
                "target_amount_base": 16.0,
            }
        )
        self.assertEqual(item.unit_type, "custom:röhren")
        self.assertEqual(item.query, "Cannelloni")
        self.assertEqual(item.target_amount_base, 16.0)

        # 5. Candidate pack plan uses custom SKU amounts
        enriched = apply_sku_custom_amounts(
            _make_cannelloni_catalog()[0],
            [
                {
                    "id": 1,
                    "article_id": 55100,
                    "unit_normalized": "custom:röhren",
                    "unit": "Röhren",
                    "amount": 8.0,
                }
            ],
        )
        plan = estimate_candidate_pack_plan(spec_plural, enriched)
        self.assertTrue(plan["custom_unit_matched"])
        self.assertEqual(plan["custom_per_pack"], 8.0)
        self.assertEqual(plan["custom_unit_label"], "Röhren")
        self.assertEqual(plan["packs"], 2)
        self.assertEqual(plan["line_total_eur"], 4.98)
        self.assertEqual(plan["delivered_amount"], "16 Röhren")

    def test_sqlite_persistence_preview_and_multi_list_merge(self) -> None:
        """Verify SQLite persistence, client cache reload, preview search, and cart sync merge."""

        async def _run() -> None:
            catalog = _make_cannelloni_catalog()

            def _make_client() -> FlaschenpostApiClient:
                c = FlaschenpostApiClient(email="test@example.com", password="pw")
                c.cart_positions_calls = []  # type: ignore[attr-defined]

                async def _fake_search(query: str, **kwargs: Any) -> list[dict[str, Any]]:
                    ql = query.lower()
                    return [
                        c._apply_sku_custom_amounts(dict(p))
                        for p in catalog
                        if ql in p["name"].lower()
                    ]

                async def _fake_by_ids(
                    article_ids: list[int], **kwargs: Any
                ) -> list[dict[str, Any]]:
                    id_set = {int(a) for a in article_ids}
                    return [
                        c._apply_sku_custom_amounts(dict(p))
                        for p in catalog
                        if p["article_id"] in id_set
                    ]

                async def _fake_get_cart() -> dict[str, Any]:
                    return {"lineItems": []}

                async def _fake_cart_positions(
                    positions: list[dict[str, int]], **kwargs: Any
                ) -> dict[str, Any]:
                    c.cart_positions_calls.append(positions)  # type: ignore[attr-defined]
                    return {"positions": positions}

                c.async_get_cart = _fake_get_cart  # type: ignore[method-assign]
                c.async_search_products = _fake_search  # type: ignore[method-assign]
                c.async_get_products_by_article_ids = _fake_by_ids  # type: ignore[method-assign]
                c.async_set_cart_positions = _fake_cart_positions  # type: ignore[method-assign]
                return c

            with tempfile.TemporaryDirectory() as tmp_dir:
                db_path = Path(tmp_dir) / "flaschenpost.db"
                storage = FlaschenpostSqliteStorage(str(db_path))
                await storage.async_init()

                client1 = _make_client()
                mgr1 = FlaschenpostShoppingListManager(client=client1, storage=storage)
                await mgr1.async_load()

                # Save & upsert custom amount
                entry = await mgr1.async_set_sku_custom_amount(
                    article_id=55100,
                    amount=6,
                    unit="Röhren",
                    product_name="Barilla Cannelloni",
                )
                self.assertEqual(entry["unit_normalized"], "custom:röhren")
                self.assertEqual(entry["amount"], 6.0)

                # Upsert updates the same (article_id, unit_normalized) row to 8
                updated = await mgr1.async_set_sku_custom_amount(
                    article_id=55100,
                    amount=8,
                    unit="Röhren",
                    product_name="Barilla Cannelloni",
                )
                self.assertEqual(updated["amount"], 8.0)
                all_rows = await mgr1.async_get_sku_custom_amounts()
                self.assertEqual(len(all_rows), 1)

                # Reload into a brand-new manager & client from the same SQLite DB
                client2 = _make_client()
                mgr2 = FlaschenpostShoppingListManager(client=client2, storage=storage)
                await mgr2.async_load()

                self.assertEqual(mgr2.get_known_custom_units(), ["Röhren"])

                # Preview search for "16 Cannelloni" resolves to 2 packs of #55100
                preview = await mgr2.async_preview_search(
                    "Cannelloni",
                    amount_prefix="16",
                )
                self.assertIsNotNone(preview["winner"])
                self.assertEqual(preview["winner"]["article_id"], 55100)
                self.assertEqual(preview["winner"]["quantity"], 2)
                self.assertEqual(preview["winner"]["delivered_amount"], "16 Röhren")
                cand_55100 = next(
                    c for c in preview["candidates"] if c["article_id"] == 55100
                )
                self.assertEqual(cand_55100["packs"], 2)
                self.assertEqual(cand_55100["custom_per_pack"], 8.0)
                self.assertEqual(cand_55100["custom_unit_label"], "Röhren")

                # Multi-list merge: List A ("8 Röhren Cannelloni") + List B ("16 Röhren Cannelloni")
                # -> combined 24 Röhren -> 3 packs of #55100!
                await mgr2.async_save_named_list("Rezept A", ["8 Röhren Cannelloni"])
                await mgr2.async_save_named_list("Rezept B", ["16 Röhren Cannelloni"])
                sync_res = await mgr2.async_add_lists_to_cart(
                    ["Rezept A", "Rezept B"],
                    clear_cart_first=False,
                    mark_completed=False,
                )
                self.assertEqual(len(sync_res["resolved_items"]), 1)
                self.assertEqual(sync_res["resolved_items"][0]["article_id"], 55100)
                self.assertEqual(sync_res["resolved_items"][0]["quantity_added"], 3)
                self.assertEqual(
                    sync_res["resolved_items"][0]["delivered_amount"], "24 Röhren"
                )

                # Delete by article_id + unit
                deleted = await mgr2.async_delete_sku_custom_amount(
                    article_id=55100, unit="Röhren"
                )
                self.assertTrue(deleted)
                self.assertEqual(await mgr2.async_get_sku_custom_amounts(), [])
                self.assertEqual(mgr2.get_known_custom_units(), [])

                await client1.async_close()
                await client2.async_close()

        asyncio.run(_run())

    def test_websocket_sku_custom_amount_commands(self) -> None:
        """Verify WebSocket API commands for SKU custom units & amounts."""

        class _MockConn:
            def __init__(self) -> None:
                self.results: dict[int, Any] = {}
                self.errors: dict[int, tuple[str, str]] = {}

            def send_result(self, msg_id: int, result: Any = None) -> None:
                self.results[msg_id] = result

            def send_error(self, msg_id: int, code: str, message: str) -> None:
                self.errors[msg_id] = (code, message)

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp_dir:
                db_path = Path(tmp_dir) / "flaschenpost.db"
                storage = FlaschenpostSqliteStorage(str(db_path))
                await storage.async_init()

                client = FlaschenpostApiClient(email="test@example.com", password="pw")
                mgr = FlaschenpostShoppingListManager(client=client, storage=storage)
                await mgr.async_load()
                coord = types.SimpleNamespace(client=client, shopping_list=mgr)
                mock_hass = types.SimpleNamespace(
                    data={"flaschenpost": {"entry_1": coord}}
                )
                conn = _MockConn()

                # 1. Set custom amount
                await ws_set_sku_custom_amount(
                    mock_hass,  # type: ignore[arg-type]
                    conn,  # type: ignore[arg-type]
                    {
                        "id": 1,
                        "type": "flaschenpost/set_sku_custom_amount",
                        "article_id": 55100,
                        "amount": 8,
                        "unit": "Röhren",
                        "product_name": "Barilla Cannelloni",
                    },
                )
                self.assertIn(1, conn.results)
                self.assertEqual(conn.results[1]["entry"]["amount"], 8.0)
                self.assertEqual(conn.results[1]["custom_units"], ["Röhren"])
                entry_id = conn.results[1]["entry"]["id"]

                # 2. Get custom amounts filtered by article_id
                await ws_get_sku_custom_amounts(
                    mock_hass,  # type: ignore[arg-type]
                    conn,  # type: ignore[arg-type]
                    {
                        "id": 2,
                        "type": "flaschenpost/get_sku_custom_amounts",
                        "article_id": 55100,
                    },
                )
                self.assertIn(2, conn.results)
                self.assertEqual(len(conn.results[2]["custom_amounts"]), 1)
                self.assertEqual(
                    conn.results[2]["custom_amounts"][0]["unit"], "Röhren"
                )

                # 3. Validation error on invalid amount (<= 0)
                await ws_set_sku_custom_amount(
                    mock_hass,  # type: ignore[arg-type]
                    conn,  # type: ignore[arg-type]
                    {
                        "id": 3,
                        "type": "flaschenpost/set_sku_custom_amount",
                        "article_id": 55100,
                        "amount": 0,
                        "unit": "Stück",
                    },
                )
                self.assertIn(3, conn.errors)

                # 4. Delete by entry_id (distinct from HA WebSocket msg["id"]!)
                await ws_delete_sku_custom_amount(
                    mock_hass,  # type: ignore[arg-type]
                    conn,  # type: ignore[arg-type]
                    {
                        "id": 4,
                        "type": "flaschenpost/delete_sku_custom_amount",
                        "entry_id": entry_id,
                    },
                )
                self.assertIn(4, conn.results)
                self.assertTrue(conn.results[4]["deleted"])
                self.assertEqual(conn.results[4]["custom_amounts"], [])
                self.assertEqual(conn.results[4]["custom_units"], [])

                # 5. Delete without entry_id or article_id returns invalid_input error
                await ws_delete_sku_custom_amount(
                    mock_hass,  # type: ignore[arg-type]
                    conn,  # type: ignore[arg-type]
                    {
                        "id": 5,
                        "type": "flaschenpost/delete_sku_custom_amount",
                    },
                )
                self.assertIn(5, conn.errors)
                self.assertEqual(conn.errors[5][0], "invalid_input")

                # 6. Frontend panel JS contains custom SKU amount UI & WS commands
                panel_js = (
                    Path(__file__).resolve().parents[1]
                    / "custom_components"
                    / "flaschenpost"
                    / "frontend"
                    / "flaschenpost-panel.js"
                ).read_text(encoding="utf-8")
                self.assertIn("flaschenpost/get_sku_custom_amounts", panel_js)
                self.assertIn("flaschenpost/set_sku_custom_amount", panel_js)
                self.assertIn("flaschenpost/delete_sku_custom_amount", panel_js)
                self.assertIn("entry_id: Number(entryId)", panel_js)
                self.assertIn("SKU-Einheiten", panel_js)

                await client.async_close()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
