---
title: "FC-106 Suction Priming Failure"
type: concept
lang: en
role: concept
layer: wiki
source_of_truth: canonical
tags: [pump, fault-code]
summary: "Synthetic fault code entry for FC-106."
entity_type: fault_code
entity_id: FC-106
applies_to:
  - PX-100
  - PX-200
negative_constraints:
  - "Do not tighten suction flange bolts beyond rated spec"
relations:
  - type: maps_to
    target: RG-208
    via_cause: suction_air_ingress
    note: "Check foot valve and strainer"
---
# FC-106 Suction Priming Failure

Pump fails to establish discharge head within 60 seconds. See [[RG-208 Suction Priming Recovery]].
