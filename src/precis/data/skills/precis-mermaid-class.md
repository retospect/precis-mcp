---
id: precis-mermaid-class
family: mermaid
title: precis — class diagram / UML / object model / type hierarchy / inheritance
summary: a mermaid class diagram — UML classes, fields, methods, and inheritance
answers:
  - how do I draw a UML class diagram or object model?
  - how do I show inheritance between classes in mermaid?
applies-to: mermaid/put, mermaid/edit
tags: [orientation, drafting]
kinds: [mermaid]
status: active
---
A **class diagram** is UML: classes with fields and methods, and the
relations between them (inheritance, composition, association). Reach for it
when the user says "class diagram", "UML", "object model", "type hierarchy",
or "inheritance".

    classDiagram
      class Animal {
        +String name
        +eat()
      }
      Animal <|-- Dog

CRUD, bindings, the /mermaid canvas → `precis-mermaid-help`. Authoring craft →
`precis-mermaid`.
