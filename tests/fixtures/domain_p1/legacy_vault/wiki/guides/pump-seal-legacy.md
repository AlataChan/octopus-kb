---
title: "Pump Seal Legacy"
type: concept
lang: en
role: concept
layer: wiki
source_of_truth: canonical
tags:
  - pump
summary: "Legacy seal repair page containing domain keys without a domain schema."
aliases:
  - "Seal Guide Legacy"
related_entities:
  - "Pump Bearing Legacy"
entity_type: repair_guide
entity_id: RG-LEG-01
component: mechanical_seal
variant: standard
applies_to:
  - PX-100
  - PX-200
negative_constraints:
  - "Do not reuse scored seal faces"
relations:
  - type: sub_guide
    target: RG-LEG-02
    condition: "bearing play exceeds 0.1 mm"
    via_cause: shaft_runout
    note: "Inspect bearing before reassembly"
  - type: references_spec
    target: SP-LEG-01
    note: "Torque table"
---
# Pump Seal Legacy

Inspect the seal housing and cross-check [[Pump Bearing Legacy]] and [[Pump Spec Legacy]].

![Seal Diagram](../../raw/assets/seal/diagram.png)

![[diagram.png]]
