# Copyright (c) 2025, POS Next and contributors
# For license information, please see license.txt

"""
Offers API - Fetches and manages promotional offers and pricing rules for POS

This module provides a clean API for retrieving promotional offers from both
Promotional Schemes and standalone Pricing Rules.
"""

from dataclasses import asdict, dataclass
from typing import Dict, List, Optional

import frappe
from frappe import _
from frappe.query_builder import Order
from frappe.query_builder.functions import IfNull
from frappe.utils import cint, cstr, flt, getdate, nowdate
from frappe.utils.nestedset import get_ancestors_of

from posnext_promotions.promotions import ff_money
from posnext_promotions.promotions.schedule import SCHEDULE_FIELDS, to_client_payload as schedule_payload
from posnext_promotions.promotions.scope import (
	APPLY_ON_CHILD_DOCTYPE,
	SCOPE_PERCENTAGE_FIELD,
	get_item_group_with_descendants,
	get_scope_config,
)
from posnext_promotions.api.gwp import (
	PROMOTION_TYPE_GWP,
	calculate_gwp_discount_percentage,
	normalize_gwp_paid_qty_basis,
)
from posnext_promotions.api.gift_pool import PROMOTION_TYPE_GIFT_POOL
from posnext_promotions.api.security import ensure_desk_user, ensure_pos_user

# ============================================================================
# Constants
# ============================================================================


class DiscountType:
	"""Discount type constants"""

	PRICE = "Price"
	PRODUCT = "Product"


class ApplyOn:
	"""Apply on constants"""

	ITEM_CODE = "Item Code"
	ITEM_GROUP = "Item Group"
	BRAND = "Brand"
	TRANSACTION = "Transaction"


class OfferSource:
	"""Offer source constants"""

	PROMOTIONAL_SCHEME = "Promotional Scheme"
	PRICING_RULE = "Pricing Rule"


# ============================================================================
# Data Classes
# ============================================================================


@dataclass
class OfferEligibility:
	"""Eligibility criteria for an offer"""

	items: list[str]
	item_groups: list[str]
	brands: list[str]


@dataclass
class Offer:
	"""Structured offer data"""

	name: str
	title: str
	description: str
	apply_on: str
	offer: str
	auto: int
	coupon_based: int
	min_qty: float
	max_qty: float
	min_amt: float
	max_amt: float
	discount_type: str | None
	rate: float
	discount_amount: float
	discount_percentage: float
	apply_discount_on_price: str | None
	min_or_max_discount_qty_limit: int
	valid_from: str | None
	valid_upto: str | None
	source: str
	promotional_scheme: str | None
	promotional_scheme_id: str | None
	eligible_items: list[str]
	eligible_item_groups: list[str]
	eligible_brands: list[str]
	# Free item fields for product discounts
	free_item: str | None = None
	free_qty: float = 0
	free_item_uom: str | None = None
	same_item: int = 0  # 1 if free item should be same as purchased item
	is_recursive: int = 0  # 1 if offer applies recursively (e.g., buy 2 get 1 free for every 2)
	recurse_for: float = 0  # Give free item for every N quantity (used when is_recursive=1)
	apply_recursion_over: float = 0  # Qty for which recursion isn't applicable
	one_time_per_customer: int = 0  # 1 if each customer may redeem this offer only once
	promotion_type: str | None = None
	schedule: dict | None = None
	# Accumulative discounts. `accumulative_scopes` is a list of
	# {values: [...], discount_percentage: n} — one entry per scope row, with
	# item groups pre-expanded to descendants and template items to variants so
	# the offline engine can match by plain lookup instead of walking trees.
	# The line discount is the sum of every entry represented in the cart,
	# capped by `max_accumulated_discount_percentage`.
	accumulative_scope_field: str | None = None
	accumulative_scopes: list[dict] | None = None
	max_accumulated_discount_percentage: float = 0
	min_scopes_required: int = 1
	gwp_paid_qty_basis: str | None = None
	gift_pool_items: list[dict] | None = None

	def to_dict(self) -> dict:
		"""Convert to dictionary for API response"""
		return asdict(self)


# ============================================================================
# Database Query Helpers
# ============================================================================


class EligibilityFetcher:
	"""Fetches eligibility criteria for pricing rules/schemes in bulk"""

	@staticmethod
	def fetch_all(parent_names: list[str]) -> dict[str, OfferEligibility]:
		"""
		Fetch all eligibility criteria for given parent names

		Args:
			parent_names: List of pricing rule or scheme names

		Returns:
			Dict mapping parent name to OfferEligibility
		"""
		if not parent_names:
			return {}

		items_map = EligibilityFetcher._fetch_items(parent_names)
		item_groups_map = EligibilityFetcher._fetch_item_groups(parent_names)
		brands_map = EligibilityFetcher._fetch_brands(parent_names)

		# Combine all maps into OfferEligibility objects
		eligibility = {}
		for parent in parent_names:
			eligibility[parent] = OfferEligibility(
				items=items_map.get(parent, []),
				item_groups=item_groups_map.get(parent, []),
				brands=brands_map.get(parent, []),
			)

		return eligibility

	@staticmethod
	def _fetch_items(parent_names: list[str]) -> dict[str, list[str]]:
		"""
		Fetch item codes for given parents, expanding template items to include variants.

		When a pricing rule is created for a template item (has_variants=1), this method
		automatically includes all its variant items in the eligible items list.
		This ensures offers work correctly when variants are added to cart.
		"""
		results = frappe.db.sql(
			"""
			SELECT parent, item_code
			FROM `tabPricing Rule Item Code`
			WHERE parent IN %s
		""",
			[parent_names],
			as_dict=1,
		)

		if not results:
			return {}

		# Collect all unique item codes
		all_item_codes = list({row["item_code"] for row in results})

		# Find which items are templates (have variants)
		template_items = frappe.get_all(
			"Item", filters={"name": ["in", all_item_codes], "has_variants": 1}, pluck="name"
		)

		# Fetch variants for all template items in one query
		variants_map = {}
		if template_items:
			variants = frappe.get_all(
				"Item",
				filters={"variant_of": ["in", template_items], "disabled": 0},
				fields=["name", "variant_of"],
			)
			for variant in variants:
				variants_map.setdefault(variant["variant_of"], []).append(variant["name"])

		# Build items map, expanding templates to include their variants
		items_map = {}
		for row in results:
			parent = row["parent"]
			item_code = row["item_code"]

			items_map.setdefault(parent, []).append(item_code)

			# If this item is a template, also add all its variants
			if item_code in variants_map:
				items_map[parent].extend(variants_map[item_code])

		return items_map

	@staticmethod
	def _fetch_item_groups(parent_names: list[str]) -> dict[str, list[str]]:
		"""Fetch item groups for given parents, expanded to include descendants.

		Item groups match by lineage everywhere on the server — ERPNext's engine and
		``promotions/scope.py`` both treat a rule on ``Electronics`` as covering an
		item in ``Electronics > Phones``. The client, however, compares a cart line's
		``item_group`` against this list with a plain ``includes()``. Returning only
		the literal rows would make the client judge such an offer ineligible and
		never send it, even though the server would have applied it.
		"""
		results = frappe.db.sql(
			"""
			SELECT parent, item_group
			FROM `tabPricing Rule Item Group`
			WHERE parent IN %s
		""",
			[parent_names],
			as_dict=1,
		)

		groups_map: dict[str, list[str]] = {}
		for row in results:
			expanded = groups_map.setdefault(row["parent"], [])
			for group in get_item_group_with_descendants(row["item_group"]):
				if group not in expanded:
					expanded.append(group)
		return groups_map

	@staticmethod
	def _fetch_brands(parent_names: list[str]) -> dict[str, list[str]]:
		"""Fetch brands for given parents"""
		results = frappe.db.sql(
			"""
			SELECT parent, brand
			FROM `tabPricing Rule Brand`
			WHERE parent IN %s
		""",
			[parent_names],
			as_dict=1,
		)

		brands_map = {}
		for row in results:
			brands_map.setdefault(row["parent"], []).append(row["brand"])
		return brands_map


class AccumulativeFetcher:
	"""Fetches Accumulative config so the offline engine can reproduce it.

	Both scheme-generated and standalone offers are Pricing Rules, so one batch
	lookup keyed by rule name covers both. Scope values are expanded here — item
	groups to their descendants, template items to their variants — which keeps
	the client a plain lookup with no tree walking.
	"""

	MODE = "Accumulative"

	@staticmethod
	def fetch(rule_names: list[str]) -> dict[str, dict]:
		"""Return ``{rule_name: {field, scopes, cap, min_scopes}}`` for Accumulative rules."""
		if not rule_names:
			return {}
		if not frappe.db.has_column("Pricing Rule", "apply_discount_on_price"):
			return {}
		if not frappe.db.has_column("Pricing Rule", "min_scopes_required"):
			return {}

		rules = frappe.get_all(
			"Pricing Rule",
			filters={
				"name": ["in", rule_names],
				"apply_discount_on_price": AccumulativeFetcher.MODE,
			},
			fields=[
				"name",
				"apply_on",
				"max_accumulated_discount_percentage",
				"min_scopes_required",
			],
		)
		if not rules:
			return {}

		by_apply_on: dict[str, list[str]] = {}
		for rule in rules:
			if get_scope_config(rule.apply_on):
				by_apply_on.setdefault(rule.apply_on, []).append(rule.name)

		rows_by_rule = AccumulativeFetcher._fetch_scope_rows(by_apply_on)

		config = {}
		for rule in rules:
			scopes = rows_by_rule.get(rule.name)
			if not scopes:
				continue
			_, row_field = get_scope_config(rule.apply_on)
			config[rule.name] = {
				"field": row_field,
				"scopes": scopes,
				"cap": flt(rule.max_accumulated_discount_percentage),
				"min_scopes": max(cint(rule.min_scopes_required) or 1, 1),
			}
		return config

	@staticmethod
	def _fetch_scope_rows(by_apply_on: dict[str, list[str]]) -> dict[str, list[dict]]:
		rows_by_rule: dict[str, list[dict]] = {}

		for apply_on, names in by_apply_on.items():
			child_doctype = APPLY_ON_CHILD_DOCTYPE[apply_on]
			if not frappe.db.has_column(child_doctype, SCOPE_PERCENTAGE_FIELD):
				continue
			_, row_field = get_scope_config(apply_on)

			rows = frappe.get_all(
				child_doctype,
				filters={"parent": ["in", names], "parenttype": "Pricing Rule"},
				fields=["parent", row_field, SCOPE_PERCENTAGE_FIELD],
				order_by="idx asc",
			)

			for row in rows:
				percentage = flt(row.get(SCOPE_PERCENTAGE_FIELD))
				value = row.get(row_field)
				if percentage <= 0 or not value:
					continue
				rows_by_rule.setdefault(row["parent"], []).append(
					{
						"values": AccumulativeFetcher._expand(row_field, value),
						"discount_percentage": percentage,
					}
				)

		return rows_by_rule

	@staticmethod
	def _expand(row_field: str, value: str) -> list[str]:
		"""Every cart value this scope row covers."""
		if row_field == "item_group":
			return list(get_item_group_with_descendants(value))
		if row_field == "item_code":
			variants = frappe.get_all(
				"Item", filters={"variant_of": value, "disabled": 0}, pluck="name"
			)
			return [value, *variants]
		return [value]


class SlabFetcher:
	"""Fetches discount slabs for promotional schemes"""

	@staticmethod
	def fetch_price_slabs(scheme_names: list[str]) -> dict[str, dict]:
		"""Fetch first price discount slab for each scheme"""
		if not scheme_names:
			return {}

		# Optional POS Next custom columns — tolerate sites that have not migrated yet
		optional_cols = []
		if frappe.db.has_column("Promotional Scheme Price Discount", "apply_discount_on_price"):
			optional_cols.append("apply_discount_on_price")
		if frappe.db.has_column("Promotional Scheme Price Discount", "min_or_max_discount_qty_limit"):
			optional_cols.append("min_or_max_discount_qty_limit")
		optional_sql = (", " + ", ".join(optional_cols)) if optional_cols else ""

		results = frappe.db.sql(
			f"""
			SELECT
				name, parent, min_qty, max_qty, min_amount, max_amount,
				rate_or_discount, rate, discount_amount, discount_percentage,
				apply_multiple_pricing_rules{optional_sql}
			FROM `tabPromotional Scheme Price Discount`
			WHERE parent IN %s AND disable = 0
			ORDER BY parent, min_amount ASC, min_qty ASC
			""",
			[scheme_names],
			as_dict=1,
		)

		# Index each slab by its row name (matching Pricing Rule.promotional_scheme_id)
		# and also keep the first slab per parent as a fallback for legacy rules.
		slabs_map = {}
		for slab in results:
			if slab.get("name"):
				slabs_map[slab["name"]] = slab
			if slab["parent"] not in slabs_map:
				slabs_map[slab["parent"]] = slab

		return slabs_map

	@staticmethod
	def fetch_product_slabs(scheme_names: list[str]) -> dict[str, dict]:
		"""Fetch product discount slabs keyed by slab name and parent fallback"""
		if not scheme_names:
			return {}

		optional_cols = []
		if frappe.db.has_column("Promotional Scheme Product Discount", "gwp_paid_qty_basis"):
			optional_cols.append("gwp_paid_qty_basis")
		optional_sql = (", " + ", ".join(optional_cols)) if optional_cols else ""

		results = frappe.db.sql(
			f"""
			SELECT
				name, parent, min_qty, max_qty, min_amount, max_amount,
				apply_multiple_pricing_rules,
				free_item, free_qty, free_item_uom, same_item, is_recursive,
				recurse_for, apply_recursion_over{optional_sql}
			FROM `tabPromotional Scheme Product Discount`
			WHERE parent IN %s AND disable = 0
			ORDER BY parent, min_amount ASC, min_qty ASC
		""",
			[scheme_names],
			as_dict=1,
		)

		# Index each slab by its row name (matching Pricing Rule.promotional_scheme_id)
		# and also keep the first slab per parent as a fallback for legacy rules.
		slabs_map = {}
		for slab in results:
			if slab.get("name"):
				slabs_map[slab["name"]] = slab
			if slab["parent"] not in slabs_map:
				slabs_map[slab["parent"]] = slab

		return slabs_map


# ============================================================================
# Offer Builders
# ============================================================================


class OfferBuilder:
	"""Builds Offer objects from pricing rules and schemes"""

	@staticmethod
	def build_from_scheme_rule(rule: dict, slab: dict, eligibility: OfferEligibility) -> Offer:
		"""Build offer from promotional scheme pricing rule"""

		# Determine if auto-apply
		is_auto = 0
		if not rule.get("coupon_code_based"):
			if not slab.get("apply_multiple_pricing_rules"):
				is_auto = 1

		# Extract eligibility based on apply_on
		eligible_items = []
		eligible_item_groups = []
		eligible_brands = []

		if rule["apply_on"] == ApplyOn.ITEM_CODE:
			eligible_items = eligibility.items
		elif rule["apply_on"] == ApplyOn.ITEM_GROUP:
			eligible_item_groups = eligibility.item_groups
		elif rule["apply_on"] == ApplyOn.BRAND:
			eligible_brands = eligibility.brands

		# Determine offer type
		is_price_discount = rule.get("price_or_product_discount") == DiscountType.PRICE
		promotion_type = rule.get("promotion_type") or None
		kind = (
			OfferBuilder.price_fields(slab)
			if is_price_discount
			else OfferBuilder.product_fields(slab, promotion_type)
		)

		return Offer(
			name=rule["name"],
			title=rule.get("title") or rule.get("promotional_scheme") or rule["name"],
			description=rule.get("title") or rule.get("promotional_scheme") or "",
			apply_on=rule["apply_on"],
			auto=is_auto,
			coupon_based=1 if rule.get("coupon_code_based") else 0,
			min_qty=flt(slab.get("min_qty", 0)),
			max_qty=flt(slab.get("max_qty", 0)),
			min_amt=flt(slab.get("min_amount", 0)),
			max_amt=flt(slab.get("max_amount", 0)),
			valid_from=rule.get("valid_from"),
			valid_upto=rule.get("valid_upto"),
			source=OfferSource.PROMOTIONAL_SCHEME,
			promotional_scheme=rule.get("promotional_scheme"),
			promotional_scheme_id=rule.get("promotional_scheme_id"),
			eligible_items=eligible_items,
			eligible_item_groups=eligible_item_groups,
			eligible_brands=eligible_brands,
			one_time_per_customer=1 if rule.get("one_time_per_customer") else 0,
			promotion_type=promotion_type,
			**kind,
		)

	@staticmethod
	def price_fields(src: dict) -> dict:
		"""Offer fields of a Price rule, read from a scheme price slab or a standalone Pricing Rule."""
		return {
			"offer": "Item Price",
			"discount_type": src.get("rate_or_discount"),
			"rate": flt(src.get("rate", 0)),
			"discount_amount": flt(src.get("discount_amount", 0)),
			"discount_percentage": flt(src.get("discount_percentage", 0)),
			"apply_discount_on_price": src.get("apply_discount_on_price"),
			"min_or_max_discount_qty_limit": cint(src.get("min_or_max_discount_qty_limit", 0)),
		}

	@staticmethod
	def product_fields(src: dict, promotion_type: str | None) -> dict:
		"""Offer fields of a Product rule (free item), read from a scheme product slab or a
		standalone Pricing Rule — one shape, so the cart treats both the same online and offline."""
		free_qty = flt(src.get("free_qty", 0))
		is_recursive = 1 if src.get("is_recursive") else 0
		return {
			"offer": "Give Product",
			"discount_type": None,
			"rate": 0,
			"discount_amount": 0,
			"discount_percentage": (
				calculate_gwp_discount_percentage(free_qty, flt(src.get("min_qty", 0)))
				if promotion_type == PROMOTION_TYPE_GWP
				else 0
			),
			"apply_discount_on_price": None,
			"min_or_max_discount_qty_limit": 0,
			"free_item": src.get("free_item"),
			"free_qty": free_qty if free_qty > 0 else (1 if is_recursive else 0),
			"free_item_uom": src.get("free_item_uom"),
			"same_item": 1 if src.get("same_item") else 0,
			"is_recursive": is_recursive,
			"recurse_for": flt(src.get("recurse_for", 0)),
			"apply_recursion_over": flt(src.get("apply_recursion_over", 0)),
			"gwp_paid_qty_basis": (
				normalize_gwp_paid_qty_basis(src.get("gwp_paid_qty_basis"))
				if promotion_type == PROMOTION_TYPE_GWP
				else src.get("gwp_paid_qty_basis")
			),
		}

	@staticmethod
	def build_from_standalone_rule(rule: dict, eligibility: OfferEligibility) -> Offer:
		"""Build offer from standalone pricing rule"""

		# Standalone rules auto-apply unless coupon-based
		is_auto = 0 if rule.get("coupon_code_based") else 1

		# Extract eligibility based on apply_on
		eligible_items = []
		eligible_item_groups = []
		eligible_brands = []

		if rule["apply_on"] == ApplyOn.ITEM_CODE:
			eligible_items = eligibility.items
		elif rule["apply_on"] == ApplyOn.ITEM_GROUP:
			eligible_item_groups = eligibility.item_groups
		elif rule["apply_on"] == ApplyOn.BRAND:
			eligible_brands = eligibility.brands

		promotion_type = rule.get("promotion_type") or None
		kind = (
			OfferBuilder.product_fields(rule, promotion_type)
			if rule.get("price_or_product_discount") == DiscountType.PRODUCT
			else OfferBuilder.price_fields(rule)
		)

		return Offer(
			name=rule["name"],
			title=rule.get("title") or rule["name"],
			description=rule.get("title") or f"Pricing Rule: {rule['name']}",
			apply_on=rule["apply_on"],
			auto=is_auto,
			coupon_based=1 if rule.get("coupon_code_based") else 0,
			min_qty=flt(rule.get("min_qty", 0)),
			max_qty=flt(rule.get("max_qty", 0)),
			min_amt=flt(rule.get("min_amt", 0)),
			max_amt=flt(rule.get("max_amt", 0)),
			valid_from=rule.get("valid_from"),
			valid_upto=rule.get("valid_upto"),
			source=OfferSource.PRICING_RULE,
			promotional_scheme=None,
			promotional_scheme_id=None,
			eligible_items=eligible_items,
			eligible_item_groups=eligible_item_groups,
			eligible_brands=eligible_brands,
			one_time_per_customer=1 if rule.get("one_time_per_customer") else 0,
			promotion_type=promotion_type,
			**kind,
		)


# ============================================================================
# Main API Functions
# ============================================================================


@frappe.whitelist()
def get_offers(pos_profile: str) -> list[dict]:
	"""
	Fetch all auto-applicable offers for the POS profile

	Args:
		pos_profile: POS Profile name

	Returns:
		List of offer dictionaries
	"""
	ensure_pos_user(pos_profile)
	try:
		profile = frappe.get_doc("POS Profile", pos_profile)

		# Respect POS Profile's ignore_pricing_rule setting
		if profile.ignore_pricing_rule:
			return []

		date = nowdate()

		offers = []

		# Get offers from promotional schemes
		price_list = profile.get("selling_price_list")
		scheme_offers = _get_promotional_scheme_offers(
			profile.company, date, price_list=price_list, warehouse=profile.warehouse
		)
		offers.extend(scheme_offers)

		# Get standalone pricing rule offers
		standalone_offers = _get_standalone_pricing_rule_offers(
			profile.company, date, price_list=price_list, warehouse=profile.warehouse
		)
		offers.extend(standalone_offers)

		_attach_accumulative_config(offers)
		_attach_schedule(offers)
		_attach_gift_pool_config(offers)

		return [offer.to_dict() for offer in offers]

	except Exception as e:
		frappe.log_error(f"Error fetching offers: {e!s}", "Offers API")
		# Not answered as "no offers": the POS clears its offline offer cache on an empty
		# list, and keeps it when the request fails (D-R4-01 review I-2).
		raise


@frappe.whitelist()
def get_customer_one_time_redemptions(customer: str | None = None) -> list[str]:
	"""Return the Pricing Rule names a customer has already redeemed once.

	Used by the POS frontend to enforce one-time-per-customer offers OFFLINE:
	the cart caches this list when a customer is selected (while online) so the
	offline offer engine can mirror the server-side gate in ``apply_offers``.
	"""
	ensure_desk_user()
	if not customer or not frappe.db.table_exists("One Time Customer Offer Usage"):
		return []
	frappe.has_permission("Customer", "read", customer, throw=True)

	return frappe.get_all(
		"One Time Customer Offer Usage",
		filters={"customer": customer},
		pluck="pricing_rule",
	)


def _attach_accumulative_config(offers: list[Offer]) -> None:
	"""Stamp Accumulative scope data onto the offers that use it.

	Done as one batch pass over both offer sources rather than inside each
	builder, since scheme-generated and standalone offers are both Pricing Rules
	and share the same lookup.
	"""
	if not offers:
		return

	config = AccumulativeFetcher.fetch([offer.name for offer in offers])
	if not config:
		return

	for offer in offers:
		entry = config.get(offer.name)
		if not entry:
			continue
		offer.apply_discount_on_price = AccumulativeFetcher.MODE
		offer.accumulative_scope_field = entry["field"]
		offer.accumulative_scopes = entry["scopes"]
		offer.max_accumulated_discount_percentage = entry["cap"]
		offer.min_scopes_required = entry["min_scopes"]


def _attach_schedule(offers: list[Offer]) -> None:
	"""Stamp each offer's hour window so the cart can judge it without the server.

	Read from the generated Pricing Rule, which is what the engine gates on.
	"""
	if not offers:
		return
	if not frappe.db.has_column("Pricing Rule", SCHEDULE_FIELDS[0]):
		return

	windows = {
		row["name"]: row
		for row in frappe.get_all(
			"Pricing Rule",
			filters={"name": ["in", [offer.name for offer in offers]]},
			fields=["name", *SCHEDULE_FIELDS],
		)
	}
	for offer in offers:
		row = windows.get(offer.name)
		if row:
			offer.schedule = schedule_payload(row)


def _attach_gift_pool_config(offers: list[Offer]) -> None:
	"""Stamp ordered free-item pools onto Gift Pool offers for the POS cart."""
	scheme_names = [
		offer.promotional_scheme
		for offer in offers
		if offer.promotion_type == PROMOTION_TYPE_GIFT_POOL and offer.promotional_scheme
	]
	if not scheme_names:
		return
	if not frappe.db.exists("DocType", "POS Gift Pool Item"):
		return

	rows = frappe.get_all(
		"POS Gift Pool Item",
		filters={"parent": ["in", scheme_names], "parenttype": "Promotional Scheme"},
		fields=["parent", "item_group", "item_code", "item_name", "idx", "free_qty"]
		if frappe.db.has_column("POS Gift Pool Item", "free_qty")
		else ["parent", "item_group", "item_code", "item_name", "idx"],
		order_by="idx asc",
	)
	expanded_cache: dict[str, list[str]] = {}
	by_scheme: dict[str, list[dict]] = {}
	for row in rows:
		item_group = row.item_group
		if item_group not in expanded_cache:
			expanded_cache[item_group] = get_item_group_with_descendants(item_group)
		by_scheme.setdefault(row.parent, []).append(
			{
				"item_group": item_group,
				"item_code": row.item_code,
				"item_name": row.item_name,
				"free_qty": row.get("free_qty") or 1,
				"matching_item_groups": expanded_cache[item_group],
			}
		)
	for offer in offers:
		if offer.promotional_scheme in by_scheme:
			offer.gift_pool_items = by_scheme[offer.promotional_scheme]


def _product_price_list_condition(pr, price_list: str | None):
	"""Ruling 135: a Product rule priced for another price list is not this profile's offer
	(the offline cart cannot tell, so it must not get it). Rules without a price list,
	and Price rules, are listed as before.
	"""
	if not price_list:
		return None
	return (
		(pr.price_or_product_discount != DiscountType.PRODUCT)
		| (IfNull(pr.for_price_list, "") == "")
		| (pr.for_price_list == price_list)
	)


def _active_rule_conditions(
	pr, company: str, date: str, warehouse: str | None, price_list: str | None = None
):
	"""WHERE conditions shared by the offer queries: live, selling rules of the company that are
	valid today and that apply to a sale made from ``warehouse`` (and ``price_list`` for Product rules)."""
	cond = (
		(pr.disable == 0)
		& (pr.selling == 1)
		& (pr.company == company)
		& (pr.valid_from.isnull() | (pr.valid_from <= date))
		& (pr.valid_upto.isnull() | (pr.valid_upto >= date))
		& _warehouse_condition(pr, warehouse)
	)
	pl_cond = _product_price_list_condition(pr, price_list)
	return cond & pl_cond if pl_cond is not None else cond


def _warehouse_condition(pr, warehouse: str | None):
	"""Keep a Pricing Rule only if it can apply to a sale from ``warehouse``.

	Same rule ERPNext's pricing engine uses when the rule is applied: a rule without a warehouse
	applies everywhere; a rule with one applies to that warehouse and to every warehouse below it
	(a rule on a group covers its children), so the rule's warehouse must be the profile's
	warehouse or one of its parent groups. ERPNext itself never evaluates the warehouse of a
	Transaction-level rule, so apply_offers leaves those rules out for other warehouses too.
	"""
	# KCSC-TXN-WAREHOUSE: Transaction-level schemes are limited to their warehouse branch too
	unrestricted = IfNull(pr.warehouse, "") == ""
	allowed = [warehouse, *get_ancestors_of("Warehouse", warehouse)] if warehouse else []
	return unrestricted | pr.warehouse.isin(allowed) if allowed else unrestricted


def _get_promotional_scheme_offers(
	company: str, date: str, warehouse: str | None = None, price_list: str | None = None
) -> list[Offer]:
	"""Fetch offers from promotional schemes"""

	# Fetch pricing rules linked to promotional schemes
	pr = frappe.qb.DocType("Pricing Rule")
	pricing_rules = (
		frappe.qb.from_(pr)
		.select(
			pr.name,
			pr.title,
			pr.apply_on,
			pr.selling,
			pr.promotional_scheme,
			pr.promotional_scheme_id,
			pr.coupon_code_based,
			pr.one_time_per_customer,
			pr.price_or_product_discount,
			pr.priority,
			pr.valid_from,
			pr.valid_upto,
			pr.promotion_type,
		)
		.where(
			pr.promotional_scheme.isnotnull()
			& _active_rule_conditions(pr, company, date, warehouse, price_list=price_list)
		)
		.orderby(pr.priority, order=Order.desc)
		.orderby(pr.name)
	).run(as_dict=True)

	if not pricing_rules:
		return []

	# Get unique scheme names
	scheme_names = list({rule["promotional_scheme"] for rule in pricing_rules})

	# Fetch all slabs and eligibility in batch
	price_slabs = SlabFetcher.fetch_price_slabs(scheme_names)
	product_slabs = SlabFetcher.fetch_product_slabs(scheme_names)
	eligibility_map = EligibilityFetcher.fetch_all(scheme_names)

	# Build offers
	offers = []
	for rule in pricing_rules:
		scheme_name = rule["promotional_scheme"]
		slab_id = rule.get("promotional_scheme_id")

		# Get appropriate slab: match the exact slab row by promotional_scheme_id first,
		# falling back to the scheme's first slab for legacy rows without an id.
		if rule.get("price_or_product_discount") == DiscountType.PRICE:
			slab = (price_slabs.get(slab_id) if slab_id else None) or price_slabs.get(scheme_name)
		else:
			slab = (product_slabs.get(slab_id) if slab_id else None) or product_slabs.get(scheme_name)

		if not slab:
			continue

		eligibility = eligibility_map.get(scheme_name, OfferEligibility([], [], []))
		offer = OfferBuilder.build_from_scheme_rule(rule, slab, eligibility)
		offers.append(offer)

	return offers


def _get_standalone_pricing_rule_offers(
	company: str, date: str, warehouse: str | None = None, price_list: str | None = None
) -> list[Offer]:
	"""Fetch offers from standalone pricing rules"""

	# Fetch standalone pricing rules (not linked to schemes), Price and Product alike:
	# a Product rule (BXGY, free item, cart-total gift, GWP) reaches the cart as
	# "Give Product", the same shape as a Promotional Scheme product rule (D-17).
	pr = frappe.qb.DocType("Pricing Rule")
	select_fields = [
		pr.name,
		pr.title,
		pr.apply_on,
		pr.selling,
		pr.coupon_code_based,
		pr.one_time_per_customer,
		pr.price_or_product_discount,
		pr.rate_or_discount,
		pr.rate,
		pr.discount_amount,
		pr.discount_percentage,
		pr.apply_discount_on_price,
		pr.min_or_max_discount_qty_limit,
		pr.min_qty,
		pr.max_qty,
		pr.min_amt,
		pr.max_amt,
		pr.free_item,
		pr.free_qty,
		pr.free_item_uom,
		pr.same_item,
		pr.is_recursive,
		pr.recurse_for,
		pr.apply_recursion_over,
		pr.priority,
		pr.valid_from,
		pr.valid_upto,
		pr.promotion_type,
	]
	if frappe.db.has_column("Pricing Rule", "gwp_paid_qty_basis"):
		select_fields.append(pr.gwp_paid_qty_basis)
	pricing_rules = (
		frappe.qb.from_(pr)
		.select(*select_fields)
		.where(
			pr.promotional_scheme.isnull()
			& pr.price_or_product_discount.isin([DiscountType.PRICE, DiscountType.PRODUCT])
			& _active_rule_conditions(pr, company, date, warehouse, price_list=price_list)
		)
		.orderby(pr.priority, order=Order.desc)
		.orderby(pr.name)
	).run(as_dict=True)

	if not pricing_rules:
		return []

	# Get rule names
	rule_names = [rule["name"] for rule in pricing_rules]

	# Fetch eligibility in batch
	eligibility_map = EligibilityFetcher.fetch_all(rule_names)

	# Build offers
	offers = []
	for rule in pricing_rules:
		eligibility = eligibility_map.get(rule["name"], OfferEligibility([], [], []))
		offer = OfferBuilder.build_from_standalone_rule(rule, eligibility)
		offers.append(offer)

	return offers


def _first_rule_for_item(
	child_table: str, match, apply_on: str | None, company: str | None, qty: float, date: str, warehouse
):
	"""First live selling rule whose ``child_table`` row satisfies ``match`` and whose qty range holds
	``qty``. ``warehouse`` is applied only when given, so callers that never sent one behave as before."""
	pr = frappe.qb.DocType("Pricing Rule")
	child = frappe.qb.DocType(child_table)
	conditions = (
		match(child)
		& (pr.disable == 0)
		& (pr.selling == 1)
		& (IfNull(pr.coupon_code_based, 0) == 0)
		& (pr.valid_from.isnull() | (pr.valid_from <= date))
		& (pr.valid_upto.isnull() | (pr.valid_upto >= date))
		& ((IfNull(pr.min_qty, 0) == 0) | (pr.min_qty <= qty))
		& ((IfNull(pr.max_qty, 0) == 0) | (pr.max_qty >= qty))
	)
	if apply_on:
		conditions &= pr.apply_on == apply_on
	if company:
		conditions &= (IfNull(pr.company, "") == "") | (pr.company == company)
	if warehouse:
		conditions &= _warehouse_condition(pr, warehouse)
	rows = (
		frappe.qb.from_(pr)
		.inner_join(child)
		.on((child.parent == pr.name) & (child.parenttype == "Pricing Rule"))
		.select(pr.name, pr.promotional_scheme, pr.min_qty, pr.max_qty)
		.where(conditions)
		.limit(1)
	).run(as_dict=True)
	return rows[0] if rows else None


@frappe.whitelist()
def item_has_active_promotion(
	item_code: str, company: str | None = None, qty: float | None = None, warehouse: str | None = None
) -> dict:
	"""Check if an item currently qualifies for an active selling promotion.

	Locks manual discounts only when ``qty`` falls within a matching rule's
	min_qty / max_qty (e.g. Buy 2–5 Get 1). Qty outside that range does not lock.

	``warehouse`` is the warehouse the line is sold from: a rule restricted to another warehouse
	does not count, the same as in ``get_offers`` and when the offer is applied. Without it every
	warehouse's rules count (the behaviour before this argument existed).
	"""
	ensure_desk_user()
	if not item_code:
		return {"has_promotion": False}

	qty = flt(qty)
	# Without a qty we cannot know if thresholds are met — do not lock
	if qty <= 0:
		return {"has_promotion": False}

	date = nowdate()
	item = frappe.db.get_value("Item", item_code, ["item_group", "brand"], as_dict=1)

	# Direct item-code rules (includes rules generated from Promotional Schemes), then Item Group
	# rules, then Brand rules. The item-code lookup does not need the Item to exist.
	lookups = [
		("Pricing Rule Item Code", lambda c: c.item_code == item_code, None),
	]
	if item and item.item_group:
		lookups.append(
			(
				"Pricing Rule Item Group",
				lambda c: (c.item_group == item.item_group) | (c.item_group == "All Item Groups"),
				"Item Group",
			)
		)
	if item and item.brand:
		lookups.append(("Pricing Rule Brand", lambda c: c.brand == item.brand, "Brand"))

	for child_table, match, apply_on in lookups:
		rule = _first_rule_for_item(child_table, match, apply_on, company, qty, date, warehouse)
		if rule:
			return {
				"has_promotion": True,
				"pricing_rule": rule.name,
				"promotional_scheme": rule.promotional_scheme,
				"min_qty": rule.min_qty,
				"max_qty": rule.max_qty,
			}

	return {"has_promotion": False}


# ============================================================================
# Coupon Functions
# ============================================================================


@frappe.whitelist()
def get_active_coupons(customer: str | None = None, company: str | None = None) -> list[dict]:
	"""Get active gift card coupons for a customer"""
	ensure_desk_user()
	if not customer or not company:
		return []
	frappe.has_permission("Customer", "read", customer, throw=True)

	if not frappe.db.table_exists("POS Coupon"):
		return []

	coupons = frappe.get_all(
		"POS Coupon",
		filters={
			"company": company,
			"coupon_type": "Gift Card",
			"customer": customer,
			"used": 0,
		},
		fields=["name", "coupon_code", "coupon_name", "valid_from", "valid_upto"],
	)

	return coupons


@frappe.whitelist()
def validate_coupon(
	coupon_code: str,
	customer: str | None = None,
	company: str | None = None,
	items=None,
	pos_profile: str | None = None,
	taxes=None,
	target_doctype: str | None = None,
) -> dict:
	"""Validate a coupon code and optionally compute line-level discounts for cart items.

	PN-128: with ``items`` the coupon is only granted on lines where it is the
	single best discount (vs Friends & Family and existing promotions; tie →
	F&F). The response carries a ``best_discount`` explanation; a coupon that
	wins nothing returns ``valid: False`` with ``reason: better_discount_exists``.

	``pos_profile`` (optional): a profile with **Allow F&F** off takes F&F out of the
	comparison, so the coupon is never compared with (or suppressed by) F&F there.

	``taxes`` (optional, the cart's tax rows): which taxes are exclusive, for a "Grand
	Total" coupon; without them the POS Profile's tax template decides.

	``target_doctype`` (optional, default Sales Invoice): the document the coupon is for.
	On a Sales Order / Quotation F&F never applies, so it is not compared at all.
	"""
	ensure_desk_user()
	if pos_profile:
		ensure_pos_user(pos_profile)
	if customer:
		frappe.has_permission("Customer", "read", customer, throw=True)
	return _validate_coupon(
		coupon_code,
		customer,
		company,
		items=items,
		resolve_best=True,
		pos_profile=pos_profile,
		taxes=taxes,
		target_doctype=target_doctype,
	)


def _fnf_hint(customer, pos_profile=None) -> dict | None:
	"""Without cart items we cannot compare — tell the POS the customer has F&F."""
	from posnext_promotions.promotions.friends_and_family_eligibility import get_customer_eligibility

	eligibility = get_customer_eligibility(customer, pos_profile=pos_profile)
	if not eligibility.eligible:
		return None
	pct = flt(eligibility.program.discount_percentage)
	return {
		"eligible": True,
		"discount_percentage": pct,
		"message": _(
			"Customer has a {0}% Friends & Family discount. Only the better discount applies — "
			"they are never combined."
		).format(f"{pct:g}"),
		"message_ar": (
			f"العميل لديه خصم الأصدقاء والعائلة {pct:g}%. يتم تطبيق الخصم الأفضل فقط — "
			"لا يتم الجمع بين الخصمين."
		),
	}


def _validate_coupon(
	coupon_code,
	customer=None,
	company=None,
	items=None,
	resolve_best=True,
	pos_profile=None,
	taxes=None,
	target_doctype=None,
) -> dict:
	if not customer:
		return {"valid": False, "message": _("Customer is required")}
	if not company:
		return {"valid": False, "message": _("Company is required")}

	if not frappe.db.table_exists("POS Coupon"):
		return {"valid": False, "message": _("Coupons are not enabled")}

	import json

	from posnext_promotions.api.coupon_engine import (
		apply_coupon_to_items,
		check_coupon_code,
	)
	from posnext_promotions.promotions import ff_non_invoice
	from posnext_promotions.promotions.best_discount_coupon import resolve_coupon_best_discount

	if isinstance(items, str):
		items = json.loads(items) if items else None
	if isinstance(taxes, str):
		taxes = json.loads(taxes) if taxes else None

	result = check_coupon_code(coupon_code, customer=customer, company=company)
	if not result.get("valid") or not result.get("coupon"):
		return {"valid": False, "message": result.get("msg") or _("Invalid coupon code")}

	coupon = result["coupon"]
	coupon_dict = coupon.as_dict()

	response = {
		"valid": True,
		"coupon": coupon_dict,
		"line_updates": [],
		"eligible_item_codes": [],
		"total_discount": 0,
	}

	if items is None:
		hint = _fnf_hint(customer, pos_profile) if ff_non_invoice.ff_applies_to(target_doctype) else None
		if hint:
			response["friends_and_family"] = hint
		return response

	if resolve_best:
		apply_result = resolve_coupon_best_discount(
			coupon, items, customer=customer, pos_profile=pos_profile, taxes=taxes, doctype=target_doctype
		)
	else:
		apply_result = apply_coupon_to_items(coupon, items)
	if not apply_result.get("valid"):
		return {
			"valid": False,
			"message": apply_result.get("message") or _("No eligible items for this coupon"),
			"message_en": apply_result.get("message_en"),
			"message_ar": apply_result.get("message_ar"),
			"reason": apply_result.get("reason"),
			"coupon": coupon_dict,
			"line_updates": [],
			"eligible_item_codes": apply_result.get("eligible_item_codes") or [],
			"total_discount": 0,
			"best_discount": apply_result.get("best_discount"),
			"customer_message": apply_result.get("customer_message"),
			"kept_promotion_items": apply_result.get("kept_promotion_items") or [],
			"coupon_value": apply_result.get("coupon_value") or 0,
		}
	response.update(
		{
			"line_updates": apply_result.get("line_updates") or [],
			"eligible_item_codes": apply_result.get("eligible_item_codes") or [],
			"total_discount": apply_result.get("total_discount") or 0,
			"eligible_subtotal": apply_result.get("eligible_subtotal") or 0,
			"kept_promotion_items": apply_result.get("kept_promotion_items") or [],
			"message": apply_result.get("message"),
			"message_en": apply_result.get("message_en"),
			"message_ar": apply_result.get("message_ar"),
			"best_discount": apply_result.get("best_discount"),
			"customer_message": apply_result.get("customer_message"),
			"coupon_value": apply_result.get("coupon_value") or 0,
			"replaces_friends_and_family_on_cart": bool(apply_result.get("replaces_friends_and_family_on_cart")),
		}
	)


	return response


@frappe.whitelist()
@ff_money.in_cart_currency
def calculate_coupon_discount(
	coupon_code: str,
	invoice_data,
	customer: str | None = None,
	company: str | None = None,
	target_doctype: str | None = None,
):
	"""The coupon's order discount, decided by the same resolver as ``validate_coupon``.

	PN-128: :func:`best_discount_coupon.decide_coupon_vs_fnf` compares the coupon with
	F&F (lines offered without their F&F stamp) and the discounts already on the lines,
	as Friends and Family Settings' ``coupon_combination`` says (K1). Larger saving
	wins; tie → F&F. ``discount`` is what
	the coupon keeps; when it wins over F&F the response sets
	``suppress_friends_and_family`` so the POS drops the F&F line stamps (the invoice
	validate hook enforces the same rule server-side). ``line_updates`` are the lines
	the coupon won; ``granularity`` is always ``"line"``. ``invoice_data.taxes`` (optional)
	tells which taxes are exclusive for a "Grand Total" coupon. ``target_doctype``
	(default ``invoice_data.doctype``): on a Sales Order / Quotation F&F is no rival.
	"""
	ensure_desk_user()
	import json

	from posnext_promotions.promotions import best_discount as bd
	from posnext_promotions.promotions.best_discount_coupon import decide_coupon_vs_fnf

	if isinstance(invoice_data, str):
		invoice_data = json.loads(invoice_data or "{}")

	invoice = frappe._dict(invoice_data or {})
	company = company or invoice.get("company")
	customer = customer or invoice.get("customer")
	pos_profile = invoice.get("pos_profile")
	invoice.doctype = target_doctype or invoice.get("doctype")
	if pos_profile:
		ensure_pos_user(pos_profile)
	if customer:
		frappe.has_permission("Customer", "read", customer, throw=True)

	validation = _validate_coupon(
		coupon_code, customer, company, pos_profile=pos_profile, target_doctype=invoice.doctype
	)
	if not validation.get("valid"):
		return validation
	coupon_dict = validation.get("coupon") or {}
	coupon = frappe.get_doc("POS Coupon", coupon_dict.get("name"))

	decision = decide_coupon_vs_fnf(invoice, coupon, customer=customer, pos_profile=pos_profile)
	result = decision.result
	eligible_subtotal = flt(result.get("eligible_subtotal") or 0)
	gross = sum(bd.line_gross(i) for i in decision.items if not cint(i.get("is_free_item")))
	response = {
		"valid": bool(result.get("valid")) and decision.coupon_wins,
		"message": result.get("message"),
		"discount": flt(decision.kept_total, 6),
		"coupon_value": flt(decision.coupon_value, 6),
		"discount_type": coupon.discount_type,
		"discount_percentage": coupon.discount_percentage if coupon.discount_type == "Percentage" else None,
		"apply_on": coupon.apply_on,
		"eligible_subtotal": eligible_subtotal,
		"excluded_subtotal": max(gross - eligible_subtotal, 0.0),
		"coupon": coupon_dict,
		"granularity": bd.GRANULARITY_LINE,
		"line_updates": decision.kept,
	}
	if not result.get("valid"):
		response["discount"] = 0
		return response

	summary = decision.summary
	response["best_discount"] = summary
	if decision.rejection:
		response.update({"message_en": None, "message_ar": None, **decision.rejection, "discount": 0})
		return response
	if summary.get("suppressed"):
		response.update(
			{
				"message": summary["message"],
				"message_en": summary.get("message_en"),
				"message_ar": summary.get("message_ar"),
			}
		)
	if decision.fnf_lines:
		response["suppress_friends_and_family"] = True
	# "Better of the two for the whole cart" and the coupon won: F&F comes off every line,
	# not only the coupon's (the POS strips it from the whole cart).
	response["replaces_friends_and_family_on_cart"] = decision.replaces_fnf_on_cart
	return response


@frappe.whitelist()
def apply_offers(invoice_data, selected_offers=None):
	ensure_desk_user()
	from posnext_promotions.api.apply_offers import apply_offers as _apply_offers
	return _apply_offers(invoice_data, selected_offers=selected_offers)
