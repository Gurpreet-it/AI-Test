"""Load per-product DeepEval test cases from Excel workbooks."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List

from openpyxl import load_workbook

from ..models import MaxAITestCase

CASE_COLUMNS = ("question", "expected_answer", "expected_context", "metadata")
PRODUCTS = ("campaign", "interact", "journey", "deliver", "offer")


def load_product_cases(product: str, directory: Path | None = None) -> List[MaxAITestCase]:
    workbook_path = (directory or Path(__file__).parent) / f"{product}.xlsx"
    workbook = load_workbook(workbook_path, read_only=True, data_only=True)
    try:
        sheet = workbook.active
        rows = sheet.iter_rows(values_only=True)
        headers = tuple(next(rows, ()))
        if headers != CASE_COLUMNS:
            raise ValueError(f"{workbook_path}: expected columns {CASE_COLUMNS}, got {headers}")

        cases = []
        for row_number, row in enumerate(rows, start=2):
            if not any(value is not None for value in row):
                continue
            question, expected_answer, context_text, metadata_text = row
            if not isinstance(question, str) or not question.strip():
                raise ValueError(f"{workbook_path}: row {row_number} needs a question")
            try:
                context = json.loads(context_text) if context_text else []
                metadata = json.loads(metadata_text) if metadata_text else {}
            except (TypeError, json.JSONDecodeError) as error:
                raise ValueError(f"{workbook_path}: invalid JSON in row {row_number}") from error
            if not isinstance(context, list) or not all(isinstance(item, str) for item in context):
                raise ValueError(f"{workbook_path}: row {row_number} expected_context must be a JSON list of strings")
            if not isinstance(metadata, dict) or metadata.get("category") != product:
                raise ValueError(f"{workbook_path}: row {row_number} metadata.category must be {product!r}")
            cases.append(MaxAITestCase(
                question=question,
                expected_answer=expected_answer,
                expected_context=context,
                metadata=metadata,
            ))
        return cases
    finally:
        workbook.close()

def load_all_cases() -> Dict[str, List[MaxAITestCase]]:
    return {product: load_product_cases(product) for product in PRODUCTS}


TEST_CASES_BY_PRODUCT: Dict[str, List[MaxAITestCase]] = load_all_cases()
TEST_CASES: List[MaxAITestCase] = [
    case for cases in TEST_CASES_BY_PRODUCT.values() for case in cases
]

__all__ = [
    "MaxAITestCase",
    "TEST_CASES",
    "TEST_CASES_BY_PRODUCT",
    "load_all_cases",
    "load_product_cases",
]
