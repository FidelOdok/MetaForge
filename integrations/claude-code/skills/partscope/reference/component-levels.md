# Component level and provenance (R1)

Two independent questions about what you are looking for. Answer both **once**, before
the first search, and write the answer down. Do not re-derive them later in the same
run.

That last rule is why this file exists. On 25 November 2026 the same battery-charger
block in one request was called an assembly in one pass and a specified part in the
next, minutes apart, and the second answer silently propagated into the results. The
level was being regenerated as prose each time instead of applied as a rule.

## Axis 1 — level (how integrated)

| Level | Name | Means | Electronics example |
| --- | --- | --- | --- |
| L0 | stock | raw material, cut to size at most | FR-4 sheet, copper foil |
| L1 | standard part | made to a published standard, interchangeable, many makers | 0603 resistor, M3 screw, 2.54 mm header |
| L2 | specified part | one function, chosen by part number, one maker | MAX98357A, a MOSFET, a crystal |
| L3 | assembly | several parts packaged together doing one job | DC-DC module, ESP32-WROOM |
| L4 | integrated unit | several functions, needs configuring to work | dev board, carrier board |
| L5 | subsystem | works standalone, delivers a capability | bought-in instrument, a complete keyboard |

The levels are ordinal and domain-neutral; only the example column is electronics. The
same six read across any domain — mechanical, for instance: bar stock, bearing, lead
screw, gearbox, actuator, robot arm. "Board" is not a rung, it is what electronics calls
level 4.

## Axis 2 — provenance (who has it)

- **catalogue** — a distributor stocks it. Findable by API, orderable today.
- **specialist** — real and buyable, but outside the broadline distributor network
  (key-switch retailers, textile and packaging suppliers, trade counters). A search that
  only reaches distributors reports it as "not found" when it is merely elsewhere. Name
  the supplier type; do not call it absent.
- **custom** — made for this design. There is nothing to search; it is a thing to
  design. `L4 custom` is a legitimate answer and means level 4, provenance custom.

The two axes are independent and every combination exists: an Adafruit breakout is
`L4 catalogue`, your own PCB is `L4 custom`.

## Picking the level

Apply in order; stop at the first that fires.

1. The user named a level ("use a module", "we want our own board") → that level.
2. Radio, or mains power → **L3 or above, pre-certified**, unless the user has stated a
   production volume that pays for certification.
3. Passives, fasteners, and anything made to a published standard → **L1**.
4. No stated volume, or the user said prototype → the **highest** level that meets the
   stated need. A prototype buys integration; production buys unit cost.
5. Otherwise → **L2**.

Then set provenance: **catalogue**, unless the part type is one the broadline
distributors do not carry (**specialist**), or nothing on the market meets a hard
requirement (**custom** — and then say so rather than searching on).

## What to do with the answer

- Write it into your plan before searching, as `L<n> <name>, <provenance>` — for example
  `L3 assembly, catalogue`.
- Search at that level. A distributor search pitched at the wrong level comes back with
  the right words and the wrong things: an L5 search term for an L1 key-switch need
  returned complete keyboards and accessories.
- **L5, and any provenance other than catalogue, is a reported gap, not a result.** The
  tools reach catalogue L1–L4. Say which level and provenance the need wants, which kind
  of supplier holds it, and stop. Never substitute a part at a different level and leave
  the substitution unsaid.
- Carry the same pair through the whole run, the final report included.
