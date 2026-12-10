"""Unit and service tests for catalog SQLite cache, get_products, resolve_items, and extended services."""

from __future__ import annotations

import asyncio
import importlib.util
import re
import sys
import tempfile
import types
import unittest
from pathlib import Path
from typing import Any

# Ensure lightweight HA mock modules from test_flaschenpost are initialized first.
_TESTS_DIR = Path(__file__).resolve().parent
_ROOT = _TESTS_DIR.parent
_PKG_DIR = _ROOT / "custom_components" / "flaschenpost"
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))
import test_flaschenpost as _base_tests  # noqa: F401
from homeassistant.exceptions import ServiceValidationError

from custom_components.flaschenpost.api import (
    FlaschenpostApiClient,
    compact_product_summary,
    extract_catalog_subcategories,
)
from custom_components.flaschenpost.const import (
    DOMAIN,
    SERVICE_GET_CATALOG,
    SERVICE_GET_PRODUCTS,
    SERVICE_RESOLVE_ITEMS,
    SERVICE_SAVE_SHOPPING_LIST,
    SERVICE_SEARCH_PRODUCTS,
    SORT_PRICE_PER_KG,
    UNIT_TYPE_CRATE,
    UNIT_TYPE_CUSTOM_PREFIX,
    UNIT_TYPE_UNIT,
    UNIT_TYPE_VOLUME_ML,
    UNIT_TYPE_WEIGHT_G,
)
from custom_components.flaschenpost.shopping_list import (
    FlaschenpostShoppingListManager,
    parse_item_input_to_spec,
)
from custom_components.flaschenpost.storage import FlaschenpostSqliteStorage


def _load_init_module() -> types.ModuleType:
    """Load custom_components/flaschenpost/__init__.py with lightweight HA stubs."""
    ha_const = sys.modules.get("homeassistant.const")
    if ha_const is None:
        ha_const = types.ModuleType("homeassistant.const")
        sys.modules["homeassistant.const"] = ha_const
    if not hasattr(ha_const, "Platform"):
        class Platform:
            SENSOR = "sensor"
            BINARY_SENSOR = "binary_sensor"
            TODO = "todo"
            BUTTON = "button"
            EVENT = "event"

        ha_const.Platform = Platform  # type: ignore[attr-defined]

    ha_core = sys.modules["homeassistant.core"]
    if not hasattr(ha_core, "ServiceCall"):
        class ServiceCall:
            def __init__(self, data: dict[str, Any]) -> None:
                self.data = data

        ha_core.ServiceCall = ServiceCall  # type: ignore[attr-defined]
    if not hasattr(ha_core, "ServiceResponse"):
        ha_core.ServiceResponse = dict  # type: ignore[attr-defined]
    if not hasattr(ha_core, "SupportsResponse"):
        class SupportsResponse:
            NONE = "none"
            OPTIONAL = "optional"
            ONLY = "only"

        ha_core.SupportsResponse = SupportsResponse  # type: ignore[attr-defined]

    ha_helpers = sys.modules["homeassistant.helpers"]
    if "homeassistant.helpers.config_validation" not in sys.modules:
        ha_cv = types.ModuleType("homeassistant.helpers.config_validation")
        ha_cv.string = str  # type: ignore[attr-defined]
        ha_cv.boolean = bool  # type: ignore[attr-defined]
        ha_cv.positive_int = int  # type: ignore[attr-defined]
        ha_helpers.config_validation = ha_cv  # type: ignore[attr-defined]
        sys.modules["homeassistant.helpers.config_validation"] = ha_cv

    spec = importlib.util.spec_from_file_location(
        "custom_components.flaschenpost",
        _PKG_DIR / "__init__.py",
        submodule_search_locations=[str(_PKG_DIR)],
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _sample_category_tree() -> list[dict[str, Any]]:
    return [
        {
            "external_id": "cat-kochen",
            "name": "Kochen & Vorrat",
            "slug": "kochen-vorrat",
            "subcategories": [
                {
                    "external_id": "sub-reis",
                    "name": "Reis & Getreide",
                    "slug": "reis-getreide",
                    "subcategories": [],
                },
                {
                    "external_id": "sub-nudeln",
                    "name": "Nudeln",
                    "slug": "nudeln",
                    "subcategories": [],
                },
            ],
        },
        {
            "external_id": "cat-bier",
            "name": "Bier",
            "slug": "bier",
            "subcategories": [
                {
                    "external_id": "sub-pils",
                    "name": "Pils",
                    "slug": "pils",
                    "subcategories": [],
                }
            ],
        },
        {
            "external_id": "cat-obst",
            "name": "Obst & Gemüse",
            "slug": "obst-gemuese",
            "subcategories": [],
        },
    ]


def _make_product(
    article_id: int,
    name: str,
    *,
    price_eur: float = 1.99,
    description: str = "500g",
    package_weight_g: float | None = 500.0,
    package_volume_ml: float | None = None,
    package_unit_count: int | None = None,
    is_available: bool = True,
    is_crate: bool = False,
    categories: list[str] | None = None,
    category_slugs: list[str] | None = None,
    price_tiers: list[dict[str, Any]] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    prod: dict[str, Any] = {
        "article_id": article_id,
        "name": name,
        "description": description,
        "price_eur": price_eur,
        "price_per_unit_eur": price_eur,
        "price_per_kg_eur": round(price_eur / (package_weight_g / 1000.0), 2)
        if package_weight_g
        else None,
        "price_per_liter_eur": round(price_eur / (package_volume_ml / 1000.0), 2)
        if package_volume_ml
        else None,
        "package_weight_g": package_weight_g,
        "package_volume_ml": package_volume_ml,
        "package_unit_count": package_unit_count,
        "is_available": is_available,
        "is_crate": is_crate,
        "categories": categories or ["Kochen & Vorrat", "Reis & Getreide"],
        "category_slugs": category_slugs or ["kochen-vorrat", "reis-getreide"],
        "price_tiers": price_tiers or [],
        "image_url": f"https://img.example/{article_id}.png",
        "product_url": f"https://www.flaschenpost.de/p/{article_id}",
        "raw_bloated_metadata": {"should_not_appear_in_compact": True},
    }
    if extra:
        prod.update(extra)
    return prod


class _FakeCatalogClient:
    """Mock client supporting category tree, per-subcategory fetch, batch hydration, and resolution."""

    def __init__(
        self,
        *,
        warehouse_id: int = 42,
        tree: list[dict[str, Any]] | None = None,
        sub_products: dict[str, list[dict[str, Any]]] | None = None,
    ) -> None:
        self.warehouse_id = warehouse_id
        self._tree = tree if tree is not None else _sample_category_tree()
        self._sub_products: dict[str, list[dict[str, Any]]] = (
            sub_products
            if sub_products is not None
            else {
                "sub-reis": [
                    _make_product(
                        1001,
                        "Milchreis Klassik",
                        price_eur=1.49,
                        description="500g",
                        package_weight_g=500.0,
                        categories=["Kochen & Vorrat", "Reis & Getreide"],
                        category_slugs=["kochen-vorrat", "reis-getreide"],
                    ),
                    _make_product(
                        1002,
                        "Basmati Reis Ausverkauft",
                        price_eur=2.99,
                        description="1kg",
                        package_weight_g=1000.0,
                        is_available=False,
                        categories=["Kochen & Vorrat", "Reis & Getreide"],
                        category_slugs=["kochen-vorrat", "reis-getreide"],
                    ),
                ],
                "sub-nudeln": [
                    _make_product(
                        2001,
                        "Barilla Cannelloni",
                        price_eur=2.49,
                        description="250g",
                        package_weight_g=250.0,
                        categories=["Kochen & Vorrat", "Nudeln"],
                        category_slugs=["kochen-vorrat", "nudeln"],
                        price_tiers=[{"min_qty": 3, "unit_price_eur": 1.99}],
                    ),
                ],
                "sub-pils": [
                    _make_product(
                        3001,
                        "Krombacher Pils",
                        price_eur=16.99,
                        description="20 x 0,5L",
                        package_weight_g=None,
                        package_volume_ml=10000.0,
                        is_crate=True,
                        categories=["Bier", "Pils"],
                        category_slugs=["bier", "pils"],
                    ),
                ],
                "cat-obst": [
                    _make_product(
                        4001,
                        "Bio Karotten",
                        price_eur=1.79,
                        description="1kg",
                        package_weight_g=1000.0,
                        categories=["Obst & Gemüse"],
                        category_slugs=["obst-gemuese"],
                    ),
                ],
            }
        )
        self._sku_custom_amounts: dict[int, list[dict[str, Any]]] = {}
        self.category_calls = 0
        self.subcategory_fetches: list[str] = []
        self.hydration_calls: list[list[int]] = []
        self.search_calls: list[dict[str, Any]] = []
        self.cart_mutations = 0

    def set_sku_custom_amounts(self, mapping: dict[int, list[dict[str, Any]]]) -> None:
        self._sku_custom_amounts = dict(mapping)

    async def async_ensure_warehouse_id(self, warehouse_id: int | None = None) -> int:
        return int(warehouse_id or self.warehouse_id)

    async def async_get_categories(
        self, warehouse_id: int | None = None, *, force_refresh: bool = False
    ) -> list[dict[str, Any]]:
        self.category_calls += 1
        return list(self._tree)

    async def async_fetch_subcategory_products(
        self,
        subcategory_id: str,
        warehouse_id: int | None = None,
        *,
        apply_custom_amounts: bool = True,
    ) -> list[dict[str, Any]]:
        self.subcategory_fetches.append(str(subcategory_id))
        return [dict(p) for p in self._sub_products.get(str(subcategory_id), [])]

    async def async_get_products_by_article_ids(
        self, article_ids: list[int], warehouse_id: int | None = None
    ) -> list[dict[str, Any]]:
        self.hydration_calls.append(list(article_ids))
        by_id: dict[int, dict[str, Any]] = {}
        for prods in self._sub_products.values():
            for p in prods:
                by_id[int(p["article_id"])] = dict(p)
        return [by_id[aid] for aid in article_ids if aid in by_id]

    async def async_search_products(self, query: str = "", **kwargs: Any) -> list[dict[str, Any]]:
        self.search_calls.append({"query": query, **kwargs})
        all_prods: dict[int, dict[str, Any]] = {}
        for prods in self._sub_products.values():
            for p in prods:
                all_prods[int(p["article_id"])] = dict(p)
        only_avail = kwargs.get("only_available", True)
        neg = [k.lower() for k in (kwargs.get("negative_keywords") or [])]
        cat = (kwargs.get("category") or "").lower()
        q = query.strip().lower()
        out: list[dict[str, Any]] = []
        for p in all_prods.values():
            if only_avail and not p.get("is_available", True):
                continue
            hay = f"{p['name']} {p.get('description', '')}".lower()
            if q and q not in hay:
                continue
            if neg and any(k in hay for k in neg):
                continue
            if cat:
                cats = [c.lower() for c in (p.get("categories") or [])]
                if not any(cat in c for c in cats):
                    continue
            out.append(p)
        return out[: int(kwargs.get("limit", 10))]

    async def async_set_cart_positions(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.cart_mutations += 1
        return {}


class TestCatalogAndServices(unittest.TestCase):
    """Tests for SQLite catalog cache, get_products, resolve_items, and extended services."""

    def test_extract_catalog_subcategories_and_compact_summary(self) -> None:
        tree = _sample_category_tree()

        all_subs = extract_catalog_subcategories(tree)
        self.assertEqual(
            [s["subcategory_id"] for s in all_subs],
            ["sub-reis", "sub-nudeln", "sub-pils", "cat-obst"],
        )

        # Include by top-level category name
        kochen_only = extract_catalog_subcategories(tree, categories=["Kochen & Vorrat"])
        self.assertEqual(
            [s["subcategory_id"] for s in kochen_only],
            ["sub-reis", "sub-nudeln"],
        )

        # Include by hierarchical path with :: or >
        reis_only = extract_catalog_subcategories(
            tree, categories=["Kochen & Vorrat::Reis & Getreide"]
        )
        self.assertEqual([s["subcategory_id"] for s in reis_only], ["sub-reis"])

        nudeln_only = extract_catalog_subcategories(
            tree, categories=["Kochen & Vorrat > Nudeln"]
        )
        self.assertEqual([s["subcategory_id"] for s in nudeln_only], ["sub-nudeln"])

        # Exclude whole branch ("Bier") and specific leaf ("Nudeln")
        filtered = extract_catalog_subcategories(
            tree, exclude_subcategories=["Bier", "Nudeln"]
        )
        self.assertEqual(
            [s["subcategory_id"] for s in filtered],
            ["sub-reis", "cat-obst"],
        )

        # Explicit subcategory_ids
        by_id = extract_catalog_subcategories(tree, subcategory_ids=["sub-pils", "sub-reis"])
        self.assertEqual(
            [s["subcategory_id"] for s in by_id],
            ["sub-reis", "sub-pils"],
        )

        # compact_product_summary strips bloated fields and keeps key card fields
        prod = _make_product(
            1001,
            "Milchreis Klassik",
            extra={"custom_amounts": [{"unit": "Beutel", "amount": 4.0}]},
        )
        compact = compact_product_summary(prod)
        self.assertEqual(compact["article_id"], 1001)
        self.assertEqual(compact["category_slugs"], ["kochen-vorrat", "reis-getreide"])
        self.assertEqual(compact["custom_amounts"], [{"unit": "Beutel", "amount": 4.0}])
        self.assertNotIn("raw_bloated_metadata", compact)

    def test_api_client_batch_get_products_chunked_and_variant_aware(self) -> None:
        async def _run() -> None:
            client = FlaschenpostApiClient(email="a@b.de", password="pw")
            client._warehouse_id = 77
            client._client_ready = asyncio.Event()
            client._client_ready.set()

            batches_seen: list[list[int]] = []

            async def _fake_request(
                method: str,
                path: str,
                params: Any = None,
                json_body: Any = None,
                **kwargs: Any,
            ) -> list[dict[str, Any]]:
                aids = [int(x) for x in str(params["article_ids"]).split(",") if x]
                batches_seen.append(aids)
                results = []
                for aid in aids:
                    if aid == 99999:
                        continue
                    if aid == 5002:
                        # Return as a non-master variant inside product 5001!
                        results.append(
                            {
                                "id": "p-5001",
                                "name": {"de": "Mineralwasser"},
                                "masterVariant": {
                                    "sku": "5001",
                                    "price": {"value": {"centAmount": 499}},
                                    "attributes": [
                                        {
                                            "name": "PriceFields",
                                            "value": '{"Price": 499, "ArticleStatus": "A"}',
                                        },
                                        {"name": "ArticleDescription", "value": "6 x 1L"},
                                    ],
                                },
                                "variants": [
                                    {
                                        "sku": "5002",
                                        "price": {"value": {"centAmount": 899}},
                                        "attributes": [
                                            {
                                                "name": "PriceFields",
                                                "value": '{"Price": 899, "ArticleStatus": "A"}',
                                            },
                                            {"name": "ArticleDescription", "value": "12 x 1L"},
                                        ],
                                    }
                                ],
                            }
                        )
                    else:
                        results.append(
                            {
                                "id": f"p-{aid}",
                                "name": {"de": f"Produkt {aid}"},
                                "masterVariant": {
                                    "sku": str(aid),
                                    "price": {"value": {"centAmount": 199}},
                                    "attributes": [
                                        {
                                            "name": "PriceFields",
                                            "value": '{"Price": 199, "ArticleStatus": "A"}',
                                        }
                                    ],
                                },
                            }
                        )
                return results

            client._request = _fake_request  # type: ignore[assignment]

            # 115 unique IDs + 5 duplicates + 1 missing ID + 1 non-master variant
            req_ids = [*list(range(1, 114)), 5002, 99999, 1, 2, 3, 4, 5]
            products = await client.async_get_products_by_article_ids(req_ids)
            await client.async_close()

            # 115 unique IDs -> 3 chunks: 50, 50, 15
            self.assertEqual([len(b) for b in batches_seen], [50, 50, 15])
            returned_ids = [p["article_id"] for p in products]
            self.assertEqual(len(returned_ids), 114)
            self.assertIn(5002, returned_ids)
            self.assertNotIn(99999, returned_ids)
            variant_prod = next(p for p in products if p["article_id"] == 5002)
            self.assertEqual(variant_prod["price_eur"], 8.99)
            self.assertEqual(variant_prod["description"], "12 x 1L")

        asyncio.run(_run())

    def test_sqlite_catalog_cache_persistence_filtering_refresh_and_custom_amounts(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmpdir:
                db_path = Path(tmpdir) / "flaschenpost.db"
                storage = FlaschenpostSqliteStorage(str(db_path))
                await storage.async_init()
                client = _FakeCatalogClient()
                mgr = FlaschenpostShoppingListManager(client=client, storage=storage)  # type: ignore[arg-type]
                await mgr.async_load()

                # 1. Cold fetch of "Kochen & Vorrat" only (2 subcategories)
                res1 = await mgr.async_get_catalog(categories=["Kochen & Vorrat"])
                self.assertFalse(res1["from_cache"])
                self.assertEqual(res1["warehouse_id"], 42)
                self.assertEqual(res1["subcategories_synced"], 2)
                self.assertEqual(res1["subcategories_refreshed"], 2)
                self.assertEqual(client.category_calls, 1)
                self.assertEqual(set(client.subcategory_fetches), {"sub-reis", "sub-nudeln"})
                self.assertEqual({p["article_id"] for p in res1["products"]}, {1001, 1002, 2001})
                # Default compact=True strips raw_bloated_metadata
                self.assertNotIn("raw_bloated_metadata", res1["products"][0])

                # 2. Second identical call -> 100% SQLite cache hit (0 new API calls)
                res2 = await mgr.async_get_catalog(
                    categories=["Kochen & Vorrat"],
                    only_available=True,
                    compact=False,
                )
                self.assertTrue(res2["from_cache"])
                self.assertEqual(res2["subcategories_refreshed"], 0)
                self.assertEqual(client.category_calls, 1)
                self.assertEqual(len(client.subcategory_fetches), 2)
                # only_available=True excludes 1002
                self.assertEqual({p["article_id"] for p in res2["products"]}, {1001, 2001})
                # compact=False preserves full raw fields
                self.assertIn("raw_bloated_metadata", res2["products"][0])

                # 3. Partial refresh: now ask for everything excluding Bier -> only cat-obst fetched!
                res3 = await mgr.async_get_catalog(exclude_subcategories=["Bier"])
                self.assertFalse(res3["from_cache"])
                self.assertEqual(res3["subcategories_synced"], 3)
                self.assertEqual(res3["subcategories_refreshed"], 1)
                self.assertEqual(client.subcategory_fetches[-1], "cat-obst")
                self.assertEqual(
                    {p["article_id"] for p in res3["products"]},
                    {1001, 1002, 2001, 4001},
                )

                # 4. Simulate Home Assistant restart: brand-new storage + manager + fresh client
                storage_after_restart = FlaschenpostSqliteStorage(str(db_path))
                await storage_after_restart.async_init()
                fresh_client = _FakeCatalogClient()
                mgr_restarted = FlaschenpostShoppingListManager(
                    client=fresh_client, storage=storage_after_restart  # type: ignore[arg-type]
                )
                await mgr_restarted.async_load()

                res_restart = await mgr_restarted.async_get_catalog(
                    exclude_subcategories=["Bier"]
                )
                self.assertTrue(res_restart["from_cache"])
                self.assertEqual(fresh_client.category_calls, 0)
                self.assertEqual(fresh_client.subcategory_fetches, [])
                self.assertEqual(
                    {p["article_id"] for p in res_restart["products"]},
                    {1001, 1002, 2001, 4001},
                )

                # 5. Live sku_custom_amounts immediately overlaid on cached catalog without re-sync
                await mgr_restarted.async_set_sku_custom_amount(
                    article_id=2001,
                    amount=8,
                    unit="Röhren",
                    product_name="Barilla Cannelloni",
                )
                res_custom = await mgr_restarted.async_get_catalog(
                    subcategory_ids=["sub-nudeln"]
                )
                self.assertTrue(res_custom["from_cache"])
                self.assertEqual(fresh_client.subcategory_fetches, [])
                cannelloni = res_custom["products"][0]
                self.assertEqual(cannelloni["article_id"], 2001)
                self.assertEqual(cannelloni["custom_amounts"][0]["unit"], "Röhren")
                self.assertEqual(cannelloni["custom_amounts"][0]["amount"], 8.0)

                # 6. force_refresh prunes delisted products while keeping other subcategories intact
                fresh_client._sub_products["sub-reis"] = [
                    _make_product(1001, "Milchreis Klassik", price_eur=1.59)
                ]  # 1002 delisted!
                res_refresh = await mgr_restarted.async_get_catalog(
                    subcategory_ids=["sub-reis"], force_refresh=True
                )
                self.assertFalse(res_refresh["from_cache"])
                self.assertEqual(
                    [p["article_id"] for p in res_refresh["products"]], [1001]
                )
                self.assertEqual(res_refresh["products"][0]["price_eur"], 1.59)

                # Verify 1002 was pruned from SQLite, while 2001 (in sub-nudeln) is still cached!
                res_all_cached = await mgr_restarted.async_get_catalog(
                    exclude_subcategories=["Bier"]
                )
                self.assertTrue(res_all_cached["from_cache"])
                self.assertEqual(
                    {p["article_id"] for p in res_all_cached["products"]},
                    {1001, 2001, 4001},
                )

                # 7. max_age_hours=0 forces TTL expiry refresh
                res_ttl = await mgr_restarted.async_get_catalog(
                    subcategory_ids=["sub-nudeln"], max_age_hours=0.0
                )
                self.assertFalse(res_ttl["from_cache"])
                self.assertEqual(res_ttl["subcategories_refreshed"], 1)

        asyncio.run(_run())

    def test_get_products_updates_sqlite_cache_and_reports_missing_ids(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmpdir:
                db_path = Path(tmpdir) / "flaschenpost.db"
                storage = FlaschenpostSqliteStorage(str(db_path))
                await storage.async_init()
                client = _FakeCatalogClient()
                mgr = FlaschenpostShoppingListManager(client=client, storage=storage)  # type: ignore[arg-type]
                await mgr.async_load()

                # Warm catalog cache
                await mgr.async_get_catalog(subcategory_ids=["sub-nudeln"])
                await mgr.async_set_sku_custom_amount(2001, 8, "Röhren")

                # Price changes live at Flaschenpost
                client._sub_products["sub-nudeln"][0]["price_eur"] = 2.79

                res = await mgr.async_get_products([2001, 999999, 2001], compact=True)
                self.assertEqual(res["warehouse_id"], 42)
                self.assertEqual(res["count"], 1)
                self.assertEqual(res["missing_ids"], [999999])
                self.assertEqual(res["products"][0]["article_id"], 2001)
                self.assertEqual(res["products"][0]["price_eur"], 2.79)
                self.assertEqual(res["products"][0]["custom_amounts"][0]["unit"], "Röhren")
                self.assertNotIn("raw_bloated_metadata", res["products"][0])

                # Cached catalog row in SQLite should now reflect updated price 2.79!
                cached = await mgr.async_get_catalog(subcategory_ids=["sub-nudeln"])
                self.assertTrue(cached["from_cache"])
                self.assertEqual(cached["products"][0]["price_eur"], 2.79)

        asyncio.run(_run())

    def test_resolve_items_dry_run_with_tiers_custom_units_and_alternatives(self) -> None:
        async def _run() -> None:
            client = FlaschenpostApiClient(email="a@b.de", password="pw")
            client._warehouse_id = 42

            catalog = [
                _make_product(
                    1001,
                    "Milchreis Klassik",
                    price_eur=1.49,
                    description="500g",
                    package_weight_g=500.0,
                    categories=["Kochen & Vorrat", "Reis & Getreide"],
                ),
                _make_product(
                    1005,
                    "Milchreis Bio",
                    price_eur=2.19,
                    description="500g",
                    package_weight_g=500.0,
                    categories=["Kochen & Vorrat", "Reis & Getreide"],
                ),
                _make_product(
                    2001,
                    "Barilla Cannelloni",
                    price_eur=2.49,
                    description="250g",
                    package_weight_g=250.0,
                    categories=["Kochen & Vorrat", "Nudeln"],
                    price_tiers=[{"min_qty": 3, "unit_price_eur": 1.99}],
                ),
            ]
            cart_calls = 0

            async def _fake_search(query: str = "", **kwargs: Any) -> list[dict[str, Any]]:
                q = query.strip().lower()
                neg = [k.lower() for k in (kwargs.get("negative_keywords") or [])]
                out = []
                for p in catalog:
                    hay = f"{p['name']} {p['description']}".lower()
                    if q and q not in hay:
                        continue
                    if neg and any(k in hay for k in neg):
                        continue
                    out.append(dict(p))
                return out

            async def _fake_by_ids(
                article_ids: list[int], warehouse_id: int | None = None
            ) -> list[dict[str, Any]]:
                by_id = {p["article_id"]: dict(p) for p in catalog}
                return [by_id[a] for a in article_ids if a in by_id]

            async def _fake_cart(*args: Any, **kwargs: Any) -> dict[str, Any]:
                nonlocal cart_calls
                cart_calls += 1
                return {}

            client.async_search_products = _fake_search  # type: ignore[assignment]
            client.async_get_products_by_article_ids = _fake_by_ids  # type: ignore[assignment]
            client.async_set_cart_positions = _fake_cart  # type: ignore[assignment]

            mgr = FlaschenpostShoppingListManager(client=client)
            await mgr.async_set_sku_custom_amount(2001, 8, "Röhren", "Barilla Cannelloni")

            res = await mgr.async_resolve_items(
                [
                    "1kg Reis & Getreide::Milchreis !bio",
                    {
                        "query": "Cannelloni",
                        "amount": 24,
                        "unit": "Röhren",
                        "article_id": 2001,
                    },
                    {"query": "Unauffindbare Zutat", "amount": 500, "unit": "g"},
                ],
                include_alternatives=True,
                alternatives_limit=3,
            )

            # Dry run: zero cart mutations!
            self.assertEqual(cart_calls, 0)
            self.assertEqual(res["warehouse_id"], 42)
            self.assertEqual(res["resolved_count"], 2)
            self.assertEqual(res["unresolved_count"], 1)
            self.assertEqual([it["index"] for it in res["items"]], [0, 1, 2])

            # Item 0: 1kg Milchreis !bio -> 2x #1001 = 2.98 EUR, Bio excluded from alternatives
            it0 = res["items"][0]
            self.assertEqual(it0["status"], "resolved")
            self.assertEqual(it0["article_id"], 1001)
            self.assertEqual(it0["packs"], 2)
            self.assertEqual(it0["line_total_eur"], 2.98)
            self.assertIn("alternatives", it0)
            self.assertEqual([a["article_id"] for a in it0["alternatives"]], [1001])

            # Item 1: 24 Röhren Cannelloni #2001 -> 3 packs (8 each) -> Mengenrabatt 1.99 EUR/pack = 5.97 EUR
            it1 = res["items"][1]
            self.assertEqual(it1["status"], "resolved")
            self.assertEqual(it1["article_id"], 2001)
            self.assertEqual(it1["packs"], 3)
            self.assertTrue(it1["tier_applied"])
            self.assertTrue(it1["custom_unit_matched"])
            self.assertEqual(it1["unit_price_eur"], 1.99)
            self.assertEqual(it1["line_total_eur"], 5.97)
            self.assertEqual(it1["delivered_amount"], "24 Röhren")

            # Item 2: Unresolved
            it2 = res["items"][2]
            self.assertEqual(it2["status"], "unresolved")
            self.assertEqual(it2["query"], "Unauffindbare Zutat")

            # Total estimated goods = 2.98 + 5.97 = 8.95 EUR
            self.assertEqual(res["estimated_goods_eur"], 8.95)

            await client.async_close()

        asyncio.run(_run())

    def test_structured_item_dicts_in_save_shopping_list(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmpdir:
                db_path = Path(tmpdir) / "flaschenpost.db"
                storage = FlaschenpostSqliteStorage(str(db_path))
                await storage.async_init()
                client = _FakeCatalogClient()
                mgr = FlaschenpostShoppingListManager(client=client, storage=storage)  # type: ignore[arg-type]
                await mgr.async_load()
                await mgr.async_set_sku_custom_amount(2001, 8, "Röhren")

                # Unit tests for parse_item_input_to_spec
                spec_w = parse_item_input_to_spec(
                    {
                        "query": "Puten Schnitzel",
                        "category": "Geflügel",
                        "amount": 1.5,
                        "unit": "kg",
                        "negative_keywords": ["paniert"],
                        "sort_by": SORT_PRICE_PER_KG,
                    }
                )
                self.assertEqual(spec_w.query, "Puten Schnitzel")
                self.assertEqual(spec_w.category, "Geflügel")
                self.assertEqual(spec_w.unit_type, UNIT_TYPE_WEIGHT_G)
                self.assertEqual(spec_w.target_amount_base, 1500.0)
                self.assertEqual(spec_w.negative_keywords, ["paniert"])
                self.assertEqual(spec_w.sort_by, SORT_PRICE_PER_KG)

                spec_v = parse_item_input_to_spec(
                    {"query": "Milch", "amount": 500, "unit": "ml"}
                )
                self.assertEqual(spec_v.unit_type, UNIT_TYPE_VOLUME_ML)
                self.assertEqual(spec_v.target_amount_base, 500.0)

                spec_c = parse_item_input_to_spec(
                    {"query": "Pepsi Zero", "amount": 2, "unit": "Kiste", "article_id": 1838}
                )
                self.assertEqual(spec_c.unit_type, UNIT_TYPE_CRATE)
                self.assertEqual(spec_c.explicit_article_id, 1838)

                spec_u = parse_item_input_to_spec(
                    {"query": "Gurke", "amount": 3, "unit": "Stück"}
                )
                self.assertEqual(spec_u.unit_type, UNIT_TYPE_UNIT)
                self.assertEqual(spec_u.target_amount_base, 3.0)

                spec_custom = parse_item_input_to_spec(
                    {"query": "Cannelloni", "amount": 16, "unit": "Röhren", "article_id": 2001},
                    custom_units=mgr.get_known_custom_units(),
                )
                self.assertEqual(spec_custom.unit_type, f"{UNIT_TYPE_CUSTOM_PREFIX}röhren")
                self.assertEqual(spec_custom.target_amount_base, 16.0)
                self.assertEqual(spec_custom.explicit_article_id, 2001)

                # Save mixed string + structured dicts to named list & verify SQLite round-trip
                saved = await mgr.async_save_named_list(
                    "Wochenplan",
                    [
                        "500g Reis & Getreide::Milchreis",
                        {
                            "query": "Naturjoghurt",
                            "category": "Joghurt",
                            "amount": 1,
                            "unit": "kg",
                            "negative_keywords": ["Erdbeere"],
                        },
                        {
                            "query": "Cannelloni",
                            "amount": 16,
                            "unit": "Röhren",
                            "article_id": 2001,
                        },
                    ],
                )
                self.assertEqual(len(saved), 3)
                self.assertEqual(saved[1].category, "Joghurt")
                self.assertEqual(saved[1].negative_keywords, ["erdbeere"])
                self.assertEqual(saved[1].unit_type, UNIT_TYPE_WEIGHT_G)
                self.assertEqual(saved[2].article_id, 2001)
                self.assertEqual(saved[2].unit_type, f"{UNIT_TYPE_CUSTOM_PREFIX}röhren")

                # Reload from SQLite
                storage2 = FlaschenpostSqliteStorage(str(db_path))
                await storage2.async_init()
                mgr2 = FlaschenpostShoppingListManager(client=client, storage=storage2)  # type: ignore[arg-type]
                await mgr2.async_load()
                reloaded = mgr2.get_list_items("Wochenplan")
                self.assertEqual(len(reloaded), 3)
                self.assertEqual(reloaded[1].category, "Joghurt")
                self.assertEqual(reloaded[1].negative_keywords, ["erdbeere"])
                self.assertEqual(reloaded[2].article_id, 2001)

        asyncio.run(_run())

    def test_service_registration_handlers_and_services_yaml_completeness(self) -> None:
        init_mod = _load_init_module()

        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmpdir:
                db_path = Path(tmpdir) / "flaschenpost.db"
                storage = FlaschenpostSqliteStorage(str(db_path))
                await storage.async_init()
                client = _FakeCatalogClient()
                mgr = FlaschenpostShoppingListManager(client=client, storage=storage)  # type: ignore[arg-type]
                await mgr.async_load()

                coord = types.SimpleNamespace(
                    client=client,
                    shopping_list=mgr,
                    config_entry=types.SimpleNamespace(options={}, data={}),
                    async_update_listeners=lambda: None,
                    async_request_refresh=lambda: asyncio.sleep(0),
                )

                registered: dict[str, tuple[Any, Any, Any]] = {}

                class _FakeServices:
                    def has_service(self, domain: str, name: str) -> bool:
                        return domain == DOMAIN and name in registered

                    def async_register(
                        self,
                        domain: str,
                        service: str,
                        service_func: Any,
                        schema: Any = None,
                        supports_response: Any = None,
                    ) -> None:
                        self.last_domain = domain
                        registered[service] = (service_func, schema, supports_response)

                hass = types.SimpleNamespace(
                    data={DOMAIN: {"entry-1": coord}},
                    services=_FakeServices(),
                )

                init_mod._async_register_services(hass)

                # 1. Exact match between registered services, ALL_SERVICES, and services.yaml!
                self.assertEqual(set(registered.keys()), set(init_mod.ALL_SERVICES))

                yaml_text = (_PKG_DIR / "services.yaml").read_text(encoding="utf-8")
                yaml_services = {
                    m.group(1)
                    for m in re.finditer(r"^([a-z0-9_]+):\s*$", yaml_text, re.MULTILINE)
                }
                self.assertEqual(yaml_services, set(init_mod.ALL_SERVICES))

                # 2. Coercion helpers
                self.assertEqual(init_mod._coerce_int_list([1, "2", 3]), [1, 2, 3])
                self.assertEqual(init_mod._coerce_int_list("10, 20\n30"), [10, 20, 30])
                with self.assertRaises(ValueError):
                    init_mod._coerce_int_list(["not-an-int"])

                coerced_entries = init_mod._coerce_item_entries(
                    ["500g Milch", {"query": "Eier", "amount": 10, "unit": "Stück"}]
                )
                self.assertEqual(len(coerced_entries), 2)
                self.assertIsInstance(coerced_entries[1], dict)

                ServiceCall = sys.modules["homeassistant.core"].ServiceCall

                # 3. search_products: category-only without query, negative_keywords, limit=150, warehouse_id
                search_fn = registered[SERVICE_SEARCH_PRODUCTS][0]
                s_res = await search_fn(
                    ServiceCall(
                        {
                            "query": "",
                            "category": "Reis & Getreide",
                            "negative_keywords": ["Basmati"],
                            "limit": 150,
                            "only_available": False,
                        }
                    )
                )
                self.assertEqual(s_res["warehouse_id"], 42)
                self.assertEqual([r["article_id"] for r in s_res["results"]], [1001])
                self.assertEqual(client.search_calls[-1]["limit"], 150)
                self.assertEqual(client.search_calls[-1]["negative_keywords"], ["Basmati"])

                # search_products raises ServiceValidationError when both query and category are empty
                with self.assertRaises(ServiceValidationError):
                    await search_fn(ServiceCall({"query": "   "}))

                # 4. get_catalog service handler
                cat_fn = registered[SERVICE_GET_CATALOG][0]
                c_res = await cat_fn(
                    ServiceCall(
                        {
                            "categories": ["Kochen & Vorrat"],
                            "only_available": True,
                            "compact": True,
                        }
                    )
                )
                self.assertEqual(c_res["warehouse_id"], 42)
                self.assertEqual(c_res["count"], 2)

                # 5. get_products service handler
                prod_fn = registered[SERVICE_GET_PRODUCTS][0]
                p_res = await prod_fn(
                    ServiceCall({"article_ids": [1001, 77777], "compact": True})
                )
                self.assertEqual(p_res["count"], 1)
                self.assertEqual(p_res["missing_ids"], [77777])

                # 6. save_shopping_list handler with structured dicts
                save_fn = registered[SERVICE_SAVE_SHOPPING_LIST][0]
                sv_res = await save_fn(
                    ServiceCall(
                        {
                            "name": "Mealplan",
                            "items": [
                                {
                                    "query": "Milchreis",
                                    "category": "Reis & Getreide",
                                    "amount": 500,
                                    "unit": "g",
                                }
                            ],
                        }
                    )
                )
                self.assertEqual(sv_res["item_count"], 1)
                self.assertEqual(sv_res["items"][0]["category"], "Reis & Getreide")

                # 7. resolve_items handler (ensure SupportsResponse.ONLY)
                res_fn, _, res_mode = registered[SERVICE_RESOLVE_ITEMS]
                self.assertEqual(
                    res_mode, sys.modules["homeassistant.core"].SupportsResponse.ONLY
                )
                # Stub async_resolve_item_for_cart on _FakeCatalogClient for handler smoke check
                async def _fake_resolve(query: str, **kwargs: Any) -> dict[str, Any] | None:
                    return {
                        "article_id": 1001,
                        "quantity": 1,
                        "unit_price_eur": 1.49,
                        "line_total_eur": 1.49,
                        "tier_applied": False,
                        "delivered_amount_base": 500.0,
                        "product": _make_product(1001, "Milchreis Klassik", price_eur=1.49),
                    }

                client.async_resolve_item_for_cart = _fake_resolve  # type: ignore[attr-defined]
                r_res = await res_fn(
                    ServiceCall(
                        {
                            "items": [{"query": "Milchreis", "amount": 500, "unit": "g"}],
                        }
                    )
                )
                self.assertEqual(r_res["resolved_count"], 1)
                self.assertEqual(r_res["estimated_goods_eur"], 1.49)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
