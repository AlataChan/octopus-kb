---
title: "RG-203 Bearing Replacement"
type: concept
lang: en
role: concept
layer: wiki
source_of_truth: canonical
tags: [pump, repair-guide]
summary: "Synthetic repair guide RG-203 for bearing."
entity_type: repair_guide
entity_id: RG-203
component: bearing
fault_mode: bearing_overheat
has_diagram: true
torque_nm: 40.0
variant: standard
applies_to:
  - PX-100
  - PX-200
negative_constraints:
  - "Do not hammer directly on bearing outer race"
relations:
  - type: sub_guide
    target: RG-204
    condition: "coupling elastomer cracked"
    via_cause: coupling_fatigue
    note: "Level-3 sub-guide"
  - type: references_spec
    target: SP-304
    note: "Bearing fit and grease fill"
---
# RG-203 Bearing Replacement

Remove and press-fit angular contact bearings. Concludes with [[RG-204 Coupling Calibration]].
