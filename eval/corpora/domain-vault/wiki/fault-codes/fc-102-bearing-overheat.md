---
title: "FC-102 Bearing Housing Overheat"
type: concept
lang: en
role: concept
layer: wiki
source_of_truth: canonical
tags: [pump, fault-code]
summary: "Synthetic fault code entry for FC-102."
entity_type: fault_code
entity_id: FC-102
applies_to:
  - PX-100
  - PX-200
negative_constraints:
  - "Do not inject cold water onto a hot bearing housing"
relations:
  - type: maps_to
    target: RG-203
    condition: "housing temp > 85 C"
    via_cause: lubrication_starvation
    note: "Inspect bearing cage"
---
# FC-102 Bearing Housing Overheat

Bearing housing exceeds normal thermal threshold. See [[RG-203 Bearing Replacement]].
