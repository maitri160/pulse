# Labelling rule for clustering pairs

**same**: both articles are mainly about the same specific happening, including its direct
aftermath within a few days (reactions, analysis, explainers, follow-up reporting).
A reader would expect both under one story card.

**different**: they share only a topic, a person, or a long-running saga, but cover
different happenings (two different matches; a new attack in the same war; two separate
revelations in the same scandal). Shopping/deal roundups are a topic, not an event.

Columns: `label` (same/different), `labelled_by` (claude, or your name once you've checked
it), `needs_review` (1 = Claude was unsure), `note` (why, for the unsure ones).
Grey area: a saga that runs for weeks (Spain's election, the Nvidia/Huang affair). The rule
splits it into happenings; a looser rule would raise both precision and recall.
