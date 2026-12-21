---
title: "FC-104 High-Flow Impeller Cavitation"
type: concept
lang: en
role: concept
layer: wiki
source_of_truth: canonical
tags: [pump, fault-code]
summary: "Synthetic fault code entry for FC-104."
entity_type: fault_code
entity_id: FC-104
applies_to:
  - PX-200
negative_constraints:
  - "Do not substitute PX-100 narrow impeller on PX-200 shaft"
relations:
  - type: maps_to
    target: RG-210
    via_cause: suction_restriction
    note: "PX-200 impeller procedure"
---
# FC-104 High-Flow Impeller Cavitation

Cavitation under peak PX-200 flow demand. See [[RG-210 PX-200 Impeller Swap]].
