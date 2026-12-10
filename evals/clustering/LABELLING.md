# Labelling rule for clustering pairs

**same**: both articles report the same specific happening: the same attack, verdict,
announcement, death, vote or match, including live updates and explainers about that
happening itself. A reader would expect both under one story card.

**different**: anything else, even when closely linked:
- a reaction or consequence of the happening (the market falling on the news; a
  resignation after an election defeat; a lawsuit after a rehiring);
- an earlier or later step (an announced visit vs the visit; a court order vs the later
  ruling);
- a different angle or a separate revelation in the same saga (Spain's election, the
  Nvidia/Huang affair);
- general analysis vs one specific event; shopping/deal roundups (a topic, not an event).

The rule is deliberately strict (set by the user's spot-check on 2026-12-09): it matches
"one story card per happening", the unit the LLM summary describes.

Columns: `label` (same/different), `labelled_by` (claude, or your name once you've checked
it), `needs_review` (1 = Claude was unsure), `note` (why, for the unsure ones).
