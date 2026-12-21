---
title: "FC-105 Motor Thermal Overload Trip"
type: concept
lang: en
role: concept
layer: wiki
source_of_truth: canonical
tags: [pump, fault-code]
summary: "Synthetic fault code entry for FC-105."
entity_type: fault_code
entity_id: FC-105
applies_to:
  - PX-100
  - PX-200
negative_constraints:
  - "Do not bypass thermal overload relay during diagnosis"
relations:
  - type: maps_to
    target: RG-211
    condition: "standard impeller trim"
    via_cause: overcurrent
    note: "Standard motor check"
---
# FC-105 Motor Thermal Overload Trip

Motor breaker opens after sustained overload. See [[RG-211 Thermal Trip Standard Check]].
