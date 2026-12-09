# Local Markdown issue tracker

Keep each feature under `.scratch/<feature-slug>/`. Save the spec as `spec.md` and each ticket as `issues/<NN>-<slug>.md`, numbered from `01` in dependency order.

Record prerequisites in `Blocked by` and triage state in `Status`. Append discussion under `## Comments`. To fetch a ticket, read its referenced file.

For wayfinding, keep the map in `map.md` and record each child’s `Type`, `Status`, and `Blocked by` fields in its ticket. Claim the first open, unblocked ticket by number. On resolution, add an `## Answer`, set `Status: resolved`, and link the answer from the map.
