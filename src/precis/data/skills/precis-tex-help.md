---
id: precis-tex-help
family: files
title: precis — read and edit LaTeX files
summary: LaTeX files — section-aware blocks, recursive TOC, literal-source edits against LaTeX syntax
answers:
  - how do I address a .tex file or one of its sections?
  - how do I see the section hierarchy across included .tex files?
  - how do I edit literal LaTeX source without breaking the surrounding structure?
  - how do I create a new .tex file?
applies-to: tex/get, tex/search, tex/put, tex/edit, tex/delete
status: active
tags: addressing, verbs
kinds: tex
---

# precis-tex-help — `.tex` files, section-aware

Project prose lives in the memory mesh: find the project hub with `search {"t": "memory", "tags": ["project:<slug>"]}`, then read its navigation links. Write linked memories or the bound draft; file kinds are import/export only. `meta.workspace` is the export home. Compile/export a draft only when requested. See [[precis-memory-help]] and [[precis-draft-help]].

For shared address grammar, write modes, and root config, read
`precis-files-help` first. This skill covers what's tex-specific:
section-aware blocks, the recursive `/toc`, and literal-source edits
against LaTeX syntax.

## What does a tex id look like?
## How do I address a .tex file or one of its parts?
## Path form vs slug — what's the difference?

```python
get {"path": "tex/get", "id": "chapters/intro.tex"}  # path form
get {"path": "tex/get", "id": "chapters--intro"}  # slug form (path / → --)
get {"path": "tex/get", "id": "chapters/intro.tex~3"}  # block by pos (output shows handle xc<id>; get {"path": "tex/get", "id": "xc<id>"} works too)
get {"path": "tex/get", "id": "chapters/intro.tex~kinetics"}  # block by name
get {"path": "tex/get", "id": "chapters/intro.tex~L42-58"}  # block by line range
get {"path": "tex/get", "id": "chapters/intro.tex/toc"}  # TOC view
get {"path": "tex/get", "id": "chapters/intro.tex/raw"}  # full source
get {"path": "tex/get"}  # index of all .tex files
```

**The `.tex` extension is load-bearing in path form.** `id='chapters/intro.tex'`
works; `id='chapters/intro'` (no extension) does **not** — the parser splits it
on the first `/` and treats the tail as a *view*, so you get
`unknown tex view 'intro'`. If you drop the extension, use the slug form
instead: `id='chapters--intro'` (every `/` becomes `--`).

Path form and slug form are interchangeable. Block selectors come in
two tracks: durable names (`~kinetics`) survive edits above; line
coordinates (`~L42-58`) follow IDE/grep output.

## What counts as a block?

A block boundary is created by either:

1. A blank line (paragraph break).
2. A sectioning command: `\part`, `\chapter`, `\section`,
   `\subsection`, `\subsubsection`, `\paragraph`, `\subparagraph`.

The sectioning command is its own one-line block, so a heading can be
edited without touching the body. Each block records its section
ancestry — search results render "hit in Methods > Kinetics".

```latex
\section{Methods}                ← block 0 (heading)

We measured \(k_{\text{cat}}\) using the protocol of \citep{Smith2020}.
                                  ← block 1 (paragraph)

\subsection{Kinetics}            ← block 2 (heading)

Fitting Michaelis–Menten gave \(K_M = 1.2\) mM.
                                  ← block 3 (paragraph, ancestry: Methods > Kinetics)
```

Source is preserved verbatim — no macro expansion, no environment
grouping. `\begin{equation}...\end{equation}` stays in one block only
if it has no internal blank lines. `\cite{...}` keys are opaque text;
for citation-graph navigation use the `paper` kind.

## Citations in a `.tex` file are literal source

A `.tex` file's `\cite{key}` / `\citep{key}` / `\citequote{...}` are
**ordinary LaTeX source** — you write, edit, and preserve them verbatim
like any other markup. `tex` never interprets or rewrites a cite
key. For citation-graph navigation (who cites a paper, what supports a
claim) work with `paper`, not by reading keys here.

This is a different layer from a **draft** (`draft`), the
chunk-native document a project *authors* into. There you never
hand-write `\cite{}`: you cite by the finding-hub handle `[fi<id>]`
and the export engine generates the `\cite` + bibliography. That model
is `precis-draft-help` / `precis-citation-help` — not this skill. Don't
import it here: editing a `.tex` file is editing literal LaTeX.

## Inspect a project's structure
## See the section hierarchy across included files
## What sections does main.tex contain?

```python
get {"path": "tex/get", "id": "main.tex", "view": "toc"}
get {"path": "tex/get", "id": "main.tex", "view": "outline"}  # headings only
get {"path": "tex/get", "id": "main.tex/toc"}  # path form
```

The TOC walks sections in source order. When it hits `\input{path}`
or `\include{path}`, it resolves the target relative to the parent's
directory, ingests it lazily, and inlines its sections at the right
indent. Cycles terminate with a `⇺` marker. Targets outside
`PRECIS_ROOT` show as `not found`. `\subfile{...}` is not followed.
A target whose file isn't on this machine still expands when a live
ref holds its stored blocks (ingested on another host, or since
deleted) — the marker reads `→ <slug> (stored — file not on disk)`.

```text
# TOC: main

- \section{Introduction}  (`xc12`)
  ⤷ \input{chapters/methods} → chapters--methods
    - \section{Methods}  (`xc15`)
      - \subsection{Kinetics}  (`xc16`)
  ⤷ \input{chapters/results} → chapters--results
    - \section{Results}  (`xc23`)
- \section{Conclusion}  (`xc31`)
```

Each backticked entry is the block's `xc<id>` **handle** — the canonical
address `get` and search print. Paste it to read that section.

Views: `toc` (sections + keywords, recursive across `\input`),
`outline` (headings only), `raw` (full source).

## Drill into part of a file with a sub-TOC

```python
get {"path": "tex/get", "id": "<slug>~Methods", "view": "toc"}  # TOC of one section
get {"path": "tex/get", "id": "<slug>~L100-300", "view": "toc"}  # TOC of a line range
```

Same shape as the file-level TOC, scoped to one section or range.

## Search across the project

```python
search {"t": "tex", "q": "activation energy"}
search {"t": "tex", "q": "kcat", "scope": "chapters--intro"}  # one file
search {"q": "activation energy"}  # cross-kind
```

Each hit row carries the block's `xc<id>` **handle**; order is the
relevance signal. Search mechanics: `precis-search-help`.

## Edit literal LaTeX source

`find=` is a literal substring match, so LaTeX control sequences
work directly.

```python
create {"path": "tex/edit", "id": "chapters/intro.tex", "mode": "find-replace", "find": "\\citep{Smith2020}", "text": "\\citep{Smith2020,Jones2021}"}
```

## Strip a single command without rewriting the paragraph

`text=''` is the canonical span-delete.

```python
create {"path": "tex/edit", "id": "chapters/intro.tex", "mode": "find-replace", "find": "\\todo{check this}", "text": ""}
```

## Create a new .tex file

**Inside a project workspace (the usual case) — use the `name=` form.**
Pass a **bare slug** (no directory, no extension, no `/`). The workspace
layout routes it to the right path for you (a `tex` section lands under
`tex/`), so you never compute paths. `mode=` defaults to `create` for the
`name=` form:

```python
create {"path": "tex/put", "name": "discussion", "text": "\\section{Discussion}\n\nOur results corroborate \\citet{Smith2020}, but extend the operating\nwindow from 5 to 25 bar."}
# read it back by slug (the layout prefix is part of the slug):
get {"path": "tex/get", "id": "tex--discussion"}
```

Common mistakes (all observed in prod):
- `name='tex/discussion'` → rejected. The layout **adds** the `tex/`
  prefix; pass just `name='discussion'`.
- `id='projects/<proj>/tex/discussion'` (extensionless path) → collapses to
  a bogus view/slug. Use `name=` inside a workspace; don't hand-build paths.
- `"mode": "find-replace"` on `tex/put` → refused: `tex/put` is **create-only**. To modify
  an existing file use `create {"path": "tex/edit", "id": "<id>", "mode": "find-replace"}`.

**Outside a workspace — explicit path form** (keep the `.tex` extension and
pass `mode='create'`):

```python
create {"path": "tex/put", "id": "chapters/discussion.tex", "text": "\\section{Discussion} ...", "mode": "create"}
```

## See also

- [[precis-files-help]] — shared address grammar, write modes
- [[precis-edit-help]] — find-replace + insert grammar
- [[precis-plaintext-help]] — block grammar tex extends
- [[precis-paper-help]] — citation-graph navigation
- [[precis-markdown-help]] — .md block grammar for prose notes
- [[precis-search-help]] — search mechanics

## Preview a deletion

`destroy {"path": "tex/delete", "id": "doc~L1-3", "dry_run": true}` previews the region and line count without writing. Omit the selector to preview the whole-file delete — a preview needs no confirmation:

```text
destroy {"path": "tex/delete", "id": "doc", "dry_run": true}
→ would delete file 'doc' and retire ref 42 (3 chunks)
```

`reason=` applies only to the whole-file delete — it is recorded on
the retired ref's `deleted` event. A region delete rewrites the file
and retires nothing, so `reason=` there is refused. A file with no
ingested ref retires nothing either — the ack names an unrecorded
`reason=`.
