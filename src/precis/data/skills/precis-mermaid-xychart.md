---
id: precis-mermaid-xychart
family: mermaid
title: precis — xy chart / bar chart / line chart / plot / graph of values
summary: a mermaid xychart — a bar and/or line chart over an x-axis
answers:
  - how do I draw a bar or line chart of values over an x-axis?
applies-to: mermaid/put, mermaid/edit
tags: [orientation, drafting]
kinds: [mermaid]
status: active
---
An **xy chart** is a bar and/or line chart over an x-axis — a quantitative
plot of values. Reach for it when the user says "bar chart", "line chart",
"plot", or "graph of numbers". (For proportions/shares use a `pie` diagram;
it renders — see `precis-mermaid-help`.)

    xychart-beta
      title "Sales"
      x-axis [jan, feb, mar]
      y-axis "Revenue" 0 --> 100
      bar [30, 50, 80]
      line [20, 40, 70]

CRUD, bindings, the /mermaid canvas → `precis-mermaid-help`. Authoring craft →
`precis-mermaid`.
