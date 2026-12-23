from evals.gold_set import CASES
from evals.run_evals import compute_metrics, run_case


def test_gold_set_is_perfect():
    results = [run_case(c) for c in CASES]
    metrics = compute_metrics(results)
    assert metrics["cases"] == len(CASES) >= 10
    assert metrics["decision_accuracy"] == 1.0
    assert metrics["payable_accuracy"] == 1.0
    assert metrics["field_extraction_accuracy"] == 1.0
    assert metrics["fraud_detection"]["f1"] == 1.0
    for r in results:
        assert r["actual_payable"] >= 0
        assert r["actual_decision"] in ("approve", "partial", "reject", "query")
