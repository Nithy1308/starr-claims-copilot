#!/usr/bin/env python3
"""Smoke-test the SOAP core sandbox (Login + GetPolicy, optional SubmitClaimDecision).

Usage:
    python scripts/soap_smoke.py --policy POL-123
    python scripts/soap_smoke.py --claim DEMO-1 --decision query --amount 0 --submit
"""
from __future__ import annotations

import argparse
import sys
from decimal import Decimal

sys.path.insert(0, ".")

from app.db import init_db
from app.soap_adapter import SoapAdapter, SoapError


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--policy", help="Policy number to fetch via GetPolicy")
    parser.add_argument("--claim", help="Claim id for SubmitClaimDecision/GetClaimStatus")
    parser.add_argument("--decision", default="query", choices=["approve", "partial", "reject", "query"])
    parser.add_argument("--amount", default="0", help="Payable amount")
    parser.add_argument("--remarks", default="Smoke test from Starr Claims Copilot")
    parser.add_argument("--submit", action="store_true", help="Actually call SubmitClaimDecision")
    args = parser.parse_args()

    init_db()
    adapter = SoapAdapter()
    try:
        if args.policy:
            policy = adapter.get_policy(args.policy, claim_id=args.claim)
            print("GetPolicy OK:", policy.policy_number, policy.plan, policy.member_name,
                  policy.first_policy_start_date, policy.sum_insured)
        if args.submit and args.claim:
            ack = adapter.submit_claim_decision(
                claim_id=args.claim, decision=args.decision,
                payable_amount=Decimal(args.amount), remarks=args.remarks,
            )
            print("SubmitClaimDecision OK:", ack.reference_number, ack.status)
        if args.claim:
            status = adapter.get_claim_status(args.claim)
            print("GetClaimStatus:", status.status, status.reference_number, status.payable_amount)
    except SoapError as exc:
        print(f"SOAP error: {exc.code} - {exc.faultstring or exc}")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
