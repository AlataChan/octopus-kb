---
title: "FC-101 Mechanical Seal Leakage"
type: concept
lang: en
role: concept
layer: wiki
source_of_truth: canonical
tags: [pump, fault-code]
summary: "Synthetic fault code entry for FC-101."
entity_type: fault_code
entity_id: FC-101
applies_to:
  - PX-100
  - PX-200
negative_constraints:
  - "Do not operate pump dry when FC-101 is active"
relations:
  - type: maps_to
    target: RG-201
    condition: "drip rate > 10 drops/min"
    via_cause: worn_carbon_face
    note: "Primary overhaul guide"
---
# FC-101 Mechanical Seal Leakage

Excessive discharge from the mechanical seal drain port. See [[RG-201 Mechanical Seal Overhaul]].
