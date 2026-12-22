"""Build the Milestone 2 clinical labeling file: the 53 vitals test readings (35 urgent, 18 normal).

These are the same 53 synthetic readings as the M2 Delivery Report (section 6 and appendix B).
Each reading is run through the app's real threshold rules (app/motors/vitals/logic.py), so the
"rule" columns always match the code. Re-run after any threshold change:

    cd backend && .venv/bin/python -m scripts.build_labeling_cases

Writes to reports/clinical_labeling/:
  vitals_labeling_cases_53.csv   physician file: reading, rule output, blank clinician columns
  vitals_labeling_key_53.csv     internal key: NEWS2/AHA reference label and outcome; do NOT send to physicians
  vitals_rule_thresholds.csv     app thresholds and the NEWS2/AHA reference criteria

Synthetic data only: no patient data.
"""

import csv
from pathlib import Path

from app.motors.vitals.logic import (
    check_blood_pressure,
    check_heart_rate,
    check_respiratory_rate,
    check_spo2,
)

OUT_DIR = Path(__file__).resolve().parent.parent / "reports" / "clinical_labeling"
URGENT_LEVELS = ("high", "critical")  # a reading counts as flagged at high or critical

# (vital, value, reference label) exactly as in the M2 Delivery Report, appendix B
CASES = (
    [("heart_rate", v, "Urgent") for v in (25, 30, 35, 38, 40, 131, 135, 140, 150, 160, 180, 200)]
    + [("heart_rate", v, "Normal") for v in (55, 60, 72, 83, 90)]
    + [("spo2", v, "Urgent") for v in (70, 80, 85, 88, 90, 91)]
    + [("spo2", v, "Normal") for v in (96, 97, 98, 99, 100)]
    + [("respiratory_rate", v, "Urgent") for v in (4, 6, 8, 25, 28, 30, 35, 40)]
    + [("respiratory_rate", v, "Normal") for v in (12, 14, 16, 18, 20)]
    + [("blood_pressure", v, "Urgent") for v in
       ((70, 40), (80, 50), (85, 55), (90, 60), (180, 100), (185, 110), (200, 115), (220, 130), (160, 120))]
    + [("blood_pressure", v, "Normal") for v in ((112, 72), (118, 76), (119, 79))]
)

VITAL_NAMES = {
    "heart_rate": ("Heart rate", "bpm"),
    "spo2": ("Oxygen saturation (SpO2)", "%"),
    "respiratory_rate": ("Respiratory rate", "breaths/min"),
    "blood_pressure": ("Blood pressure", "mmHg"),
}


def rule_level(vital, value):
    if vital == "heart_rate":
        return check_heart_rate(value)
    if vital == "spo2":
        return check_spo2(value)
    if vital == "respiratory_rate":
        return check_respiratory_rate(value)
    return check_blood_pressure(*value)


def main():
    urgent = sum(label == "Urgent" for _, _, label in CASES)
    assert len(CASES) == 53 and urgent == 35, (len(CASES), urgent)
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    physician_rows, key_rows = [], []
    for number, (vital, value, label) in enumerate(CASES, start=1):
        case_id = f"VS-{number:03d}"
        name, unit = VITAL_NAMES[vital]
        reading = f"{value[0]}/{value[1]}" if vital == "blood_pressure" else str(value)
        level = rule_level(vital, value)
        flagged = level in URGENT_LEVELS
        physician_rows.append({
            "case_id": case_id,
            "vital_sign": name,
            "reading": reading,
            "unit": unit,
            "rule_risk_level": level.capitalize(),
            "rule_flags_urgent": "Yes" if flagged else "No",
            "clinician_label (Urgent / Normal)": "",
            "clinician_comment": "",
        })
        key_rows.append({
            "case_id": case_id,
            "vital_sign": name,
            "reading": reading,
            "reference_label (NEWS2 / AHA)": label,
            "rule_risk_level": level.capitalize(),
            "outcome": ("Detected" if flagged else "Missed") if label == "Urgent"
            else ("False alarm" if flagged else "Correct"),
        })

    write_csv(OUT_DIR / "vitals_labeling_cases_53.csv", physician_rows)
    write_csv(OUT_DIR / "vitals_labeling_key_53.csv", key_rows)
    write_csv(OUT_DIR / "vitals_rule_thresholds.csv", THRESHOLDS)

    detected = sum(r["outcome"] == "Detected" for r in key_rows)
    false_alarms = sum(r["outcome"] == "False alarm" for r in key_rows)
    print(f"Wrote {len(physician_rows)} cases to {OUT_DIR}")
    print(f"Sensitivity {detected}/35 = {detected / 35:.1%}; false alarms {false_alarms}/18")
    for r in key_rows:
        if r["outcome"] in ("Missed", "False alarm"):
            print(f"  {r['outcome']}: {r['case_id']} {r['vital_sign']} {r['reading']} -> {r['rule_risk_level']}")


def write_csv(path, rows):
    # utf-8-sig so Excel opens it with the right encoding
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


# Kept in step with app/motors/vitals/logic.py by hand: update both together.
THRESHOLDS = [
    {"vital": "Heart rate (bpm)",
     "app_critical": "> 150 or < 40", "app_high": "121-150 or 40-49", "app_medium": "101-120", "app_low": "50-100",
     "reference_urgent (NEWS2 score 3)": "<= 40 or >= 131", "reference_normal (NEWS2 score 0)": "51-90"},
    {"vital": "SpO2 (%)",
     "app_critical": "< 88", "app_high": "88-91", "app_medium": "92-94", "app_low": ">= 95",
     "reference_urgent (NEWS2 score 3)": "<= 91 (scale 1)", "reference_normal (NEWS2 score 0)": ">= 96"},
    {"vital": "Respiratory rate (/min)",
     "app_critical": "> 30 or < 8", "app_high": "25-30", "app_medium": "21-24", "app_low": "8-20",
     "reference_urgent (NEWS2 score 3)": "<= 8 or >= 25", "reference_normal (NEWS2 score 0)": "12-20"},
    {"vital": "Blood pressure (mmHg)",
     "app_critical": "systolic >= 180 or diastolic >= 120", "app_high": "systolic 140-179 or diastolic 90-119",
     "app_medium": "systolic 130-139 or diastolic 80-89", "app_low": "systolic < 130 and diastolic < 80 (no low-BP limit)",
     "reference_urgent (NEWS2 score 3)": "systolic <= 90 (NEWS2) or >= 180/120 (AHA hypertensive crisis)",
     "reference_normal (NEWS2 score 0)": "AHA normal: < 120 and < 80"},
    {"vital": "Rule",
     "app_critical": "a reading is flagged urgent when the app returns High or Critical",
     "app_high": "", "app_medium": "", "app_low": "",
     "reference_urgent (NEWS2 score 3)": "Royal College of Physicians NEWS2 (2017); AHA/ACC 2017",
     "reference_normal (NEWS2 score 0)": ""},
]


if __name__ == "__main__":
    main()
