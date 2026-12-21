---
title: "FC-103 Impeller Cavitation Noise"
type: concept
lang: en
role: concept
layer: wiki
source_of_truth: canonical
tags: [pump, fault-code]
summary: "Synthetic fault code entry for FC-103."
entity_type: fault_code
entity_id: FC-103
applies_to:
  - PX-100
negative_constraints:
  - "Do not install PX-200 high-flow impeller on PX-100 volute"
relations:
  - type: maps_to
    target: RG-209
    via_cause: low_npsh
    note: "PX-100 impeller procedure"
---
# FC-103 Impeller Cavitation Noise

Gravel-like acoustic signature in the suction casing. See [[RG-209 PX-100 Impeller Swap]].
