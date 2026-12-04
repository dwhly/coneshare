# G4 review, round 8 (confirming; scoped)
Round 7 (g4-r7.md) was CHANGES-REQUIRED with three MAJOR findings; fixed in HEAD, each failing-first. Report only new or still-open BLOCKER/MAJOR in `94d39fe6..HEAD`.
1. `verify_edge`: the effective config/cache rule's expression must be EXACTLY the host condition (no path/address narrowing); rate rules must be exactly host AND method AND path-prefix, with `ip.src` and a threshold no looser than the README. Regressions: narrowed config/cache rules, host-wide cache-enable then a /health-only bypass, a rate rule covering one address.
2. Mutation harness: a parsed detail starting with `transport ` is never an observed outcome (rejected before any designated failure counts).
3. Raw-path guards: `;` and backslash are observable through the file routes (`[^/]+` segments): vectors `/api/files/token/t;v=1/envelopeItem/i` and `/api/files/token/t\x/envelopeItem/i` added; per-guard mutations "no semicolon guard" and "no backslash guard" must fail exactly those labels. Only `//` is shown redundant.
Verdict first, under 200 words.
