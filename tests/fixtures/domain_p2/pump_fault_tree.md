---
title: "Pump Vibration Fault Tree"
type: entity
lang: en
role: entity
layer: wiki
summary: "Synthetic fault tree for pump vibration diagnostics across PX-100 and PX-200."
tags: [pump, diagnostics]
aliases:
  - "Vibration Fault Tree"
entity_type: fault_tree
entity_id: FT-501
---
# Pump Vibration Fault Tree

Diagnostic checklist for pump vibration symptoms.

<!-- octopus:tree -->

| ID | Level 1 | Level 2 | Level 3 | Standard | Condition | Scope | Extra Notes |
|---|---|---|---|---|---|---|---|
| R1 | Bearing Wear | Inner Race | Spalling | runout <= 0.05 mm | hot run | PX-100 | check `a|b` gauge |
| R2 | Bearing Wear | Inner Race | Spalling | runout <= 0.08 mm | hot run | PX-200 | wider clearance |
| R3 | Bearing Wear | Outer Race |  | temp <= 75 C | steady |  | universal check |
| R4 | Seal Leakage | Face Wear | Carbon Ring | leak <= 2 drops/min | cold start | PX100 | inspect \| record |
| R5 | Seal Leakage | Secondary O-Ring |  | zero visible seep | pressurized | PX-200 | replace kit |
| R6 | Alignment | Coupling Offset |  | offset <= 0.04 mm | ambient |  | laser tool |
