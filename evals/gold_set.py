"""Synthetic gold set for the evaluation harness. All claims and identities are fictional."""

CASES = [
    dict(
        id="smart_approve_simple", plan="smart", policy_start="2024-01-01", si=500000,
        patient="Priya Sharma", adm="2025-06-01", dis="2025-06-02", dx="Acute Appendicitis",
        items=[("Room Charges", "room", "4000"), ("Doctor Consultation", "doctor", "2000"),
               ("Pharmacy Charges", "pharmacy", "1000")],
        total="7000", decision="approve", payable=7000, flags=[],
        fields=dict(patient_name="Priya Sharma", admission_date="2025-06-01", discharge_date="2025-06-02",
                    diagnosis="Acute Appendicitis", total_billed=7000),
    ),
    dict(
        id="smart_room_rent_proportionate", plan="smart", policy_start="2024-01-01", si=500000,
        patient="Priya Sharma", adm="2026-01-20", dis="2026-01-23", dx="Acute Appendicitis",
        items=[("Room Charges", "room", "18000", "3", "6000"), ("Doctor visit charges", "doctor", "5000"),
               ("Pharmacy Charges", "pharmacy", "4000"), ("Investigation Charges", "investigation", "3000"),
               ("Procedure Charges OT Charges", "procedure", "25000"), ("Admission kit", "other", "1000")],
        total="56000", decision="partial", payable=47000, flags=[],
        fields=dict(patient_name="Priya Sharma", admission_date="2026-01-20", discharge_date="2026-01-23",
                    diagnosis="Acute Appendicitis", total_billed=56000),
    ),
    dict(
        id="smart_initial_waiting_period", plan="smart", policy_start="2025-01-01", si=500000,
        patient="Priya Sharma", adm="2025-01-10", dis="2025-01-12", dx="Viral Fever",
        items=[("Doctor Consultation", "doctor", "5000")], total="5000",
        decision="reject", payable=0, flags=[],
    ),
    dict(
        id="smart_cataract_waiting_period", plan="smart", policy_start="2025-01-01", si=500000,
        patient="Ramesh Iyer", adm="2025-06-01", dis="2025-06-02", dx="Cataract right eye",
        items=[("Procedure Charges", "procedure", "30000")], total="30000",
        decision="reject", payable=0, flags=[],
    ),
    dict(
        id="smart_cataract_sub_limit", plan="smart", policy_start="2022-01-01", si=500000,
        patient="Ramesh Iyer", adm="2025-06-01", dis="2025-06-02", dx="Cataract right eye",
        items=[("Procedure Charges", "procedure", "50000"), ("Pharmacy Charges", "pharmacy", "2000")],
        total="52000", decision="partial", payable=40000, flags=[],
    ),
    dict(
        id="family_no_copay", plan="family", policy_start="2022-01-01", si=300000,
        patient="Anita Desai", adm="2025-06-01", dis="2025-06-02", dx="Gastroenteritis",
        items=[("Doctor visit charges", "doctor", "10000")], total="10000",
        decision="approve", payable=10000, flags=[],
    ),
    dict(
        id="senior_room_and_copay", plan="senior", policy_start="2022-01-01", si=1000000,
        patient="Mohan Rao", adm="2025-06-01", dis="2025-06-02", dx="Pneumonia",
        items=[("Room Charges", "room", "8000"), ("Doctor visit charges", "doctor", "2000")],
        total="10000", decision="partial", payable=5000, flags=[],
    ),
]

CASES += [
    dict(
        id="smart_sum_insured_cap", plan="smart", policy_start="2022-01-01", si=10000,
        patient="Priya Sharma", adm="2025-06-01", dis="2025-06-02", dx="Dengue Fever",
        items=[("Doctor Consultation", "doctor", "15000")], total="15000",
        decision="partial", payable=10000, flags=[],
    ),
    dict(
        id="smart_missing_information", plan="smart", policy_start="2024-01-01", si=500000,
        patient=None, adm=None, dis=None, dx=None, items=[], total=None,
        decision="query", payable=0, flags=["MISSING_CRITICAL_FIELDS"],
    ),
    dict(
        id="smart_daycare_copay", plan="smart", policy_start="2022-01-01", si=500000,
        patient="Priya Sharma", adm="2025-06-01", dis="2025-06-01", dx="Cataract right eye",
        items=[("Room Charges", "room", "12000"), ("Procedure Charges", "procedure", "3000")],
        total="15000", claim_type="daycare", decision="partial", payable=13500, flags=[],
    ),
    dict(
        id="family_daycare_copay", plan="family", policy_start="2022-01-01", si=500000,
        patient="Anita Desai", adm="2025-06-01", dis="2025-06-01", dx="Cataract right eye",
        items=[("Procedure Charges", "procedure", "10000")],
        total="10000", claim_type="daycare", decision="partial", payable=9000, flags=[],
    ),
    dict(
        id="senior_daycare_copay", plan="senior", policy_start="2022-01-01", si=500000,
        patient="Mohan Rao", adm="2025-06-01", dis="2025-06-01", dx="Cataract right eye",
        items=[("Procedure Charges", "procedure", "10000")],
        total="10000", claim_type="daycare", decision="partial", payable=9000, flags=[],
    ),
    dict(
        id="fraud_duplicate_document", plan="smart", policy_start="2024-01-01", si=500000,
        patient="Priya Sharma", adm="2025-06-01", dis="2025-06-02", dx="Acute Appendicitis",
        items=[("Room Charges", "room", "4000"), ("Doctor Consultation", "doctor", "2000"),
               ("Pharmacy Charges", "pharmacy", "1000")], total="7000",
        docs=[{"document_id": 1, "filename": "bill.pdf", "sha256": "a" * 64},
              {"document_id": 2, "filename": "bill-copy.pdf", "sha256": "a" * 64}],
        decision="approve", payable=7000, flags=["DUPLICATE_DOCUMENT_IN_CLAIM"],
    ),
    dict(
        id="fraud_total_mismatch", plan="smart", policy_start="2024-01-01", si=500000,
        patient="Priya Sharma", adm="2025-06-01", dis="2025-06-02", dx="Acute Appendicitis",
        items=[("Doctor visit charges", "doctor", "5000"), ("Pharmacy", "pharmacy", "3000")],
        total="8000", stated_total="20000", decision="query", payable=8000, flags=["TOTAL_MISMATCH"],
    ),
    dict(
        id="fraud_cross_claim_duplicate_high_risk", plan="smart", policy_start="2024-01-01", si=500000,
        patient="Priya Sharma", adm="2025-06-01", dis="2025-06-02", dx="Acute Appendicitis",
        items=[("Room Charges", "room", "4000"), ("Doctor Consultation", "doctor", "2000"),
               ("Pharmacy Charges", "pharmacy", "1000")], total="7000",
        prev_matches=[{"sha256": "b" * 64, "other_claim_id": "CLM-OLD", "filename": "bill.pdf"}],
        decision="query", payable=7000, flags=["DUPLICATE_BILL_CROSS_CLAIM"],
    ),
    dict(
        id="polarity_patient_name_mismatch", plan="smart", policy_start="2024-01-01", si=500000,
        patient="Priya Sharma", adm="2025-06-01", dis="2025-06-02", dx="Acute Appendicitis",
        items=[("Doctor Consultation", "doctor", "5000")], total="5000",
        name_conflicts=[{"value": "Priya Sharma", "source_document": "a.pdf"},
                        {"value": "Rahul Verma", "source_document": "b.pdf"}],
        decision="query", payable=5000, flags=["PATIENT_NAME_MISMATCH"],
    ),
]

CASES.append(
    dict(
        id="senior_cataract_bilateral_per_eye", plan="senior", policy_start="2022-01-01", si=500000,
        patient="Mohan Rao", adm="2025-06-01", dis="2025-06-02", dx="Cataract both eyes",
        items=[("Procedure Charges", "procedure", "70000")], total="70000",
        decision="partial", payable=48000, flags=[],
    )
)
