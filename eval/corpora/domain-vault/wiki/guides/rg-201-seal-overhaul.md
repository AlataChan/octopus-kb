---
title: "RG-201 Mechanical Seal Overhaul"
type: concept
lang: en
role: concept
layer: wiki
source_of_truth: canonical
tags: [pump, repair-guide]
summary: "Synthetic repair guide RG-201 for mechanical_seal."
entity_type: repair_guide
entity_id: RG-201
component: mechanical_seal
fault_mode: seal_leakage
has_diagram: true
torque_nm: 32.0
variant: standard
applies_to:
  - PX-100
  - PX-200
negative_constraints:
  - "Do not touch lapped ceramic faces with bare fingers"
relations:
  - type: sub_guide
    target: RG-202
    condition: "shaft runout > 0.05 mm"
    via_cause: misalignment
    note: "Level-1 sub-guide"
  - type: references_spec
    target: SP-301
    note: "Flange bolt torque"
  - type: references_spec
    target: SP-302
    note: "Seal spring compression"
---
# RG-201 Mechanical Seal Overhaul

Full cartridge seal replacement procedure. Continues to [[RG-202 Shaft Alignment Check]].
