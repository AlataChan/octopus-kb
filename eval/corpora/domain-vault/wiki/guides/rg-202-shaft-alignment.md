---
title: "RG-202 Shaft Alignment Check"
type: concept
lang: en
role: concept
layer: wiki
source_of_truth: canonical
tags: [pump, repair-guide]
summary: "Synthetic repair guide RG-202 for drive_shaft."
entity_type: repair_guide
entity_id: RG-202
component: drive_shaft
fault_mode: shaft_misalignment
has_diagram: true
torque_nm: 28.5
variant: standard
applies_to:
  - PX-100
  - PX-200
negative_constraints:
  - "Do not shim soft-foot bases without torque verification"
relations:
  - type: sub_guide
    target: RG-203
    condition: "radial play > 0.08 mm"
    via_cause: bearing_wear
    note: "Level-2 sub-guide"
  - type: references_spec
    target: SP-303
    note: "Runout tolerance"
---
# RG-202 Shaft Alignment Check

Dial-indicator alignment procedure. Escalates to [[RG-203 Bearing Replacement]].
