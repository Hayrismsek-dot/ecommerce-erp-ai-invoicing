import json
import sys
from decimal import Decimal
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from app.services.ai_guardrails import AIOrderAuditResult, DeterministicInvoiceValidator


def run_evaluation() -> int:
    dataset_path = Path(__file__).parent / "dataset.json"
    scenarios = json.loads(dataset_path.read_text(encoding="utf-8"))

    passed = 0
    total = len(scenarios)

    print(f"\nRunning Deterministic AI Guardrail Evaluation ({total} scenarios)...")
    print("-" * 68)

    for case in scenarios:
        case_id = case["id"]
        ai_audit = (
            AIOrderAuditResult.model_validate(case["ai_audit"])
            if case.get("ai_audit") is not None
            else None
        )

        try:
            result = DeterministicInvoiceValidator.validate_and_build_invoice(
                marketplace=case["marketplace"],
                external_order_id=case["order_id"],
                declared_order_total=Decimal(case["declared_total"]),
                raw_items=case["items"],
                ai_audit=ai_audit,
            )

            if "expected_error" in case:
                print(f"[FAIL] {case_id}: Expected error '{case['expected_error']}', but succeeded.")
                continue

            status_ok = result.audit_status == case["expected_status"]
            vat_ok = result.vat_total == Decimal(case["expected_vat"])

            if status_ok and vat_ok:
                passed += 1
                print(f"[PASS] {case_id} | {result.audit_status:<22} | VAT: {result.vat_total}")
            else:
                print(
                    f"[FAIL] {case_id} | Got ({result.audit_status}, VAT={result.vat_total}) "
                    f"!= Expected ({case['expected_status']}, VAT={case['expected_vat']})"
                )

        except ValueError as exc:
            if "expected_error" in case and case["expected_error"] in str(exc):
                passed += 1
                print(f"[PASS] {case_id} | Blocked as expected    | {exc}")
            else:
                print(f"[FAIL] {case_id} | Unexpected error: {exc}")

    accuracy = (passed / total) * 100
    print("-" * 68)
    print(f"Evaluation Score: {passed}/{total} ({accuracy:.1f}%)\n")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(run_evaluation())
