# Copyright (c) 2026, BrainWise and contributors
"""Tests for safe technical backports on posnext_promotions:
- apply_offers lets frappe.PermissionError through unchanged and unlogged (D-R3-06).
- get_offers logs and re-raises on error instead of returning [] (D-R4-01).
"""

from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from posnext_promotions.api.apply_offers import apply_offers
from posnext_promotions.api.offers import get_offers


class TestSafeTechBackports(FrappeTestCase):
	def test_apply_offers_reraises_permission_error_unlogged(self):
		with (
			patch("posnext_promotions.api.apply_offers.frappe.get_doc", side_effect=frappe.PermissionError("denied")),
			patch("posnext_promotions.api.apply_offers.frappe.log_error") as mock_log,
		):
			with self.assertRaises(frappe.PermissionError):
				apply_offers({"pos_profile": "Test Profile", "items": [{"item_code": "ITEM-1", "qty": 1, "rate": 100}]})
			mock_log.assert_not_called()

	def test_get_offers_reraises_instead_of_returning_empty_list(self):
		with (
			patch("posnext_promotions.api.offers.frappe.get_doc", side_effect=RuntimeError("db down")),
			patch("posnext_promotions.api.offers.frappe.log_error") as mock_log,
		):
			with self.assertRaises(RuntimeError):
				get_offers("Test Profile")
			mock_log.assert_called_once()
