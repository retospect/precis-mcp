"""``precis draft …`` — operations on the ``draft`` kind.

Subcommands:

* ``precis draft export <slug> [--out DIR] [--include-sources]`` — render a
  draft into a compilable LaTeX project (``main.tex`` + ``refs.bib`` + a copy
  of the standard ``preamble.tex``). The output is **disposable** — re-export
  from the draft, never hand-edit. Compile with ``latexmk -lualatex main.tex``
  (biber + makeglossaries run automatically). ``--include-sources`` bundles
  every cited paper/datasheet PDF the host holds and appends them as a
  ``pdfpages`` appendix (see ``precis.export.sources``).
  ``--audience external`` replaces internal record links with supplement
  references and writes ``supplement.zip`` next to the document.
  ``--pdf`` compiles the project, and ``--docx`` writes ``main.docx`` instead.
* ``precis draft papers <slug> [--out FILE]`` — zip the draft's cited
  paper/datasheet PDFs + a manifest.txt bibliography.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from precis.cli._common import resolve_dsn
from precis.export.latex import export_draft
from precis.export.sources import build_sources_zip
from precis.store import Store


def add_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("draft", help="Operate on draft documents (export, …).")
    dsub = p.add_subparsers(dest="draft_cmd", required=True)

    ex = dsub.add_parser(
        "export",
        help="Render a draft to LaTeX, PDF, or Word.",
        description=(
            "Resolve a draft's chunks into main.tex + refs.bib + a copy "
            "of the standard preamble. Cross-refs (dc), citations (§/paper:), "
            "and defined abbreviations are all resolved automatically. "
            "Use --docx to write a Word document instead. "
            "Output is disposable — re-export, don't hand-edit."
        ),
    )
    ex.add_argument("slug", help="Draft slug or numeric ref id.")
    ex.add_argument(
        "--audience",
        choices=("dev", "external"),
        default="dev",
        help="Reader audience: dev / collaborators (default), or external with a data supplement.",
    )
    ex.add_argument(
        "--out",
        default=None,
        help="Output directory. Default: ./export/<slug>/.",
    )
    ex.add_argument(
        "--format",
        choices=("tex",),
        default="tex",
        help="LaTeX project format. Use --docx for Word output.",
    )
    output = ex.add_mutually_exclusive_group()
    output.add_argument(
        "--pdf",
        action="store_true",
        help="Also compile the project to PDF with latexmk (biber + "
        "makeglossaries run automatically). No-op with a warning if "
        "latexmk isn't installed.",
    )
    output.add_argument(
        "--docx",
        action="store_true",
        help="Write main.docx with plain numbered citations.",
    )
    ex.add_argument(
        "--include-sources",
        action="store_true",
        help="Bundle every cited paper/datasheet PDF the host holds into "
        "sources/ and append them as a pdfpages appendix, so the compiled "
        "PDF is self-contained. Sources not on this host are listed as "
        "warnings.",
    )
    ex.add_argument(
        "--no-doi-links",
        action="store_true",
        help="Skip the doi hyperlink run normally appended after each "
        "in-text \\cite{...} mark. Default: on. Independent of "
        "--no-library-links.",
    )
    ex.add_argument(
        "--no-claim-appendix",
        action="store_true",
        help="Omit the closing 'Published claim artifacts' appendix. "
        "Default: included when cited claims have minted nanopubs.",
    )
    ex.add_argument(
        "--repeat-cites",
        action="store_true",
        help="Print every citation mark. Default: a mark naming the same "
        "references as the previous one in its paragraph is dropped.",
    )
    ex.add_argument(
        "--no-library-links",
        action="store_true",
        help="Skip the library-discovery-search hyperlink run normally "
        "appended after each in-text \\cite{...} mark. Default: on. "
        "Independent of --no-doi-links.",
    )
    ex.add_argument(
        "--bib-style",
        default=None,
        help="biblatex bibliography style: numeric-comp (default), "
        "chem-rsc (alias rsc), chem-acs (alias acs) or nature. Overrides "
        "the draft's meta.workspace.style.",
    )
    ex.add_argument(
        "--database-url",
        default=None,
        help="Override PRECIS_DATABASE_URL.",
    )

    pz = dsub.add_parser(
        "papers",
        help="Zip up a draft's cited paper/datasheet PDFs + a manifest.",
        description=(
            "Resolve a draft's cited sources (papers, patents, datasheets) to "
            "the PDFs this host holds and write them to a .zip alongside a "
            "manifest.txt bibliography. Sources the host can't locate are "
            "listed in the manifest."
        ),
    )
    pz.add_argument("slug", help="Draft slug or numeric ref id.")
    pz.add_argument(
        "--out",
        default=None,
        help="Output .zip path. Default: ./export/<slug>-papers.zip.",
    )
    pz.add_argument(
        "--database-url",
        default=None,
        help="Override PRECIS_DATABASE_URL.",
    )

    au = dsub.add_parser(
        "audio",
        help="Narrate a draft to audio (Kokoro TTS) — the voice-draft export.",
        description=(
            "Render a draft to an mp3 via the narration layer + Kokoro. Per-"
            "chunk meta.voice/lang route each segment to its narrator. Needs "
            "the [tts] extra + PRECIS_KOKORO_MODEL/VOICES + ffmpeg on this "
            "host. --publish drops it on the private podcast feed."
        ),
    )
    au.add_argument("slug", help="Draft slug or numeric ref id.")
    au.add_argument(
        "--out", default=None, help="Output .mp3. Default: ./export/<slug>.mp3."
    )
    au.add_argument(
        "--voice", default="af_heart", help="Default voice (chunk meta overrides)."
    )
    au.add_argument("--lang", default="en-us", help="Default language.")
    au.add_argument("--speed", type=float, default=1.0, help="Speaking rate (0.5–2.0).")
    au.add_argument(
        "--max-segments", type=int, default=None, help="Cap segments (preview)."
    )
    au.add_argument(
        "--publish", action="store_true", help="Publish to the podcast feed."
    )
    au.add_argument(
        "--podcast-dir", default=None, help="Feed dir (else PRECIS_PODCAST_DIR)."
    )
    au.add_argument(
        "--database-url", default=None, help="Override PRECIS_DATABASE_URL."
    )

    ao = dsub.add_parser(
        "audit-owners",
        help="Read-only: drafts with several live draft-of owners or a retired one.",
    )
    ao.add_argument(
        "--database-url", default=None, help="Override PRECIS_DATABASE_URL."
    )

    rm = dsub.add_parser(
        "remarkable",
        help="Export in reMarkable mode and send the PDF to the tablet.",
        description=(
            "Render a draft with the reMarkable-2 page geometry and every "
            "source citation as a self-contained footnote (human cite + "
            "bibliography number + the referenced chunk excerpt), compile the "
            "PDF, and upload it to the reMarkable cloud via the rmapi CLI. "
            "Needs rmapi on PATH and --user's own paired device (vault: "
            "REMARKABLE_RMAPI_CONFIG:<login>) — the credential is per-user "
            "only, so --user is required unless --dry-run. --dry-run compiles "
            "the PDF but skips the upload (prints its path)."
        ),
    )
    rm.add_argument("slug", help="Draft slug or numeric ref id.")
    rm.add_argument(
        "--folder", default="/Precis", help="Destination folder on the tablet."
    )
    rm.add_argument(
        "--out",
        default=None,
        help="Directory for the LaTeX project + PDF. Default: a temp dir.",
    )
    rm.add_argument(
        "--dry-run",
        action="store_true",
        help="Compile the reMarkable PDF but do not upload it.",
    )
    rm.add_argument(
        "--user",
        default=None,
        help=(
            "Web login whose /account device pairing to upload with "
            "(REMARKABLE_RMAPI_CONFIG:<login> in the vault). Required for an "
            "actual upload — the credential is per-user only, with no "
            "deployment-wide fallback; not needed with --dry-run."
        ),
    )
    rm.add_argument(
        "--database-url", default=None, help="Override PRECIS_DATABASE_URL."
    )


def run(args: argparse.Namespace) -> None:
    if args.draft_cmd == "export":
        _run_export(args)
        return
    if args.draft_cmd == "papers":
        _run_papers(args)
        return
    if args.draft_cmd == "audio":
        _run_audio(args)
        return
    if args.draft_cmd == "audit-owners":
        _run_audit_owners(args)
        return
    if args.draft_cmd == "remarkable":
        _run_remarkable(args)
        return
    print(f"draft: unknown subcommand {args.draft_cmd!r}", file=sys.stderr)
    sys.exit(2)


def _run_audit_owners(args: argparse.Namespace) -> None:
    store = Store.connect(resolve_dsn(args.database_url))
    try:
        found = store.drafts.draft_owner_audit()
    finally:
        store.close()
    for key, label in (
        ("multi_owner", "drafts with >1 live draft-of owner"),
        ("dangling", "drafts whose draft-of owner is retired"),
    ):
        ids = found[key]
        print(f"{label}: {len(ids)}" + (f" {ids}" if ids else ""))


def _run_audio(args: argparse.Namespace) -> None:
    import os
    import tempfile
    from datetime import UTC, datetime

    from precis import audio_feed
    from precis.draft.narrate import load_personal_lexicon, resolve_lexicon
    from precis.export.audio import export_audio
    from precis.tts.kokoro import KokoroSynth

    dsn = resolve_dsn(args.database_url)
    store = Store.connect(dsn)
    try:
        key: int | str = int(args.slug) if str(args.slug).isdigit() else args.slug
        ref = store.get_ref(kind="draft", id=key)
        if ref is None:
            print(f"draft audio: no draft {args.slug!r}", file=sys.stderr)
            sys.exit(2)
        # Two-level pronunciation lexicon: personal base (PRECIS_LEXICON_FILE)
        # under the draft's own meta.pronunciation overrides.
        lexicon = resolve_lexicon(ref, personal=load_personal_lexicon())
        out = (
            Path(args.out) if args.out else Path("export") / f"{ref.slug or ref.id}.mp3"
        )
        out.parent.mkdir(parents=True, exist_ok=True)
        synth = KokoroSynth(speed=args.speed)
        with tempfile.TemporaryDirectory() as td:
            wav = Path(td) / "narration.wav"
            res = export_audio(
                store,
                ref,
                target_path=wav,
                synth=synth,
                default_voice=args.voice,
                default_lang=args.lang,
                lexicon=lexicon,
                max_segments=args.max_segments,
            )
            # WAV → mp3 for the podcast enclosure (the one shared encode).
            from precis.tts.encode import encode_mp3

            encode_mp3(wav, out)
        print(
            f"draft audio: {res.segments} segments, {res.duration_s:.0f}s → {out}",
            file=sys.stderr,
        )
        if args.publish:
            pdir = args.podcast_dir or os.environ.get("PRECIS_PODCAST_DIR")
            if not pdir:
                print(
                    "draft audio: --publish needs --podcast-dir or PRECIS_PODCAST_DIR",
                    file=sys.stderr,
                )
                sys.exit(2)
            now = datetime.now(tz=UTC)
            title = (ref.title or str(ref.slug or ref.id)).splitlines()[0][:80]
            ep = audio_feed.publish_episode(
                pdir,
                out,
                episode_id=f"draft-{ref.id}-{now.strftime('%Y%m%d%H%M%S')}",
                title=f"📄 {title}",
                description=f"Narrated draft '{title}' ({res.segments} segments).",
                published_at=now,
                duration_seconds=int(res.duration_s),
                source="draft",
            )
            print(f"draft audio: published episode {ep.id}", file=sys.stderr)
    finally:
        store.close()


def _run_export(args: argparse.Namespace) -> None:
    if args.docx and (args.include_sources or args.bib_style is not None):
        print(
            "draft export: --include-sources and --bib-style require LaTeX output.",
            file=sys.stderr,
        )
        sys.exit(2)
    dsn = resolve_dsn(args.database_url)
    store = Store.connect(dsn)
    try:
        key: int | str = int(args.slug) if str(args.slug).isdigit() else args.slug
        ref = store.get_ref(kind="draft", id=key)
        if ref is None:
            print(f"draft export: no draft {args.slug!r}", file=sys.stderr)
            sys.exit(2)
        out = Path(args.out) if args.out else Path("export") / str(ref.slug or ref.id)
        if args.docx:
            from precis.export.docx import export_docx

            word = export_docx(
                store,
                ref,
                target_path=out / "main.docx",
                audience=args.audience,
                doi_links=not args.no_doi_links,
                library_links=not args.no_library_links,
                claim_appendix=not args.no_claim_appendix,
                repeat_cites=args.repeat_cites,
                record_override=True,
            )
            for warning in word.warnings:
                print(f"draft export: {warning}", file=sys.stderr)
            if args.audience == "external":
                print(
                    f"draft export: data supplement {out / 'supplement.zip'}",
                    file=sys.stderr,
                )
            print(f"draft export: wrote {word.path}", file=sys.stderr)
            return
        result = export_draft(
            store,
            ref,
            target_dir=out,
            audience=args.audience,
            include_sources=args.include_sources,
            doi_links=not args.no_doi_links,
            library_links=not args.no_library_links,
            claim_appendix=not args.no_claim_appendix,
            repeat_cites=args.repeat_cites,
            bib_style=args.bib_style,
            record_override=True,
        )
        if args.pdf:
            from precis.draft.lint import verbatim_claim_reuse_advisory

            if advisory := verbatim_claim_reuse_advisory(store, ref.id):
                print(f"draft export: {advisory}", file=sys.stderr)
    finally:
        store.close()

    if args.include_sources and result.source_bundle is not None:
        b = result.source_bundle
        print(
            f"draft export: bundled {len(b.present)}/{len(b.entries)} cited "
            f"source PDF(s) into {out / 'sources'}.",
            file=sys.stderr,
        )

    for w in result.warnings:
        print(f"draft export: {w}", file=sys.stderr)
    if args.audience == "external":
        print(
            f"draft export: data supplement {out / 'supplement.zip'}", file=sys.stderr
        )
    print(
        f"draft export: wrote {result.main_tex}, {result.bib} "
        f"({len(result.cited_slugs)} citation(s), "
        f"{len(result.acronyms)} acronym(s)).",
        file=sys.stderr,
    )

    if not args.pdf:
        print(
            f"draft export: compile with  latexmk -lualatex -cd {result.main_tex}",
            file=sys.stderr,
        )
        return

    from precis.export.compile import compile_pdf

    res = compile_pdf(result.main_tex.parent)
    if res.skipped:
        print(
            "draft export: --pdf requested but latexmk isn't installed; "
            "wrote the .tex project only.",
            file=sys.stderr,
        )
        sys.exit(3)
    if not res.ok:
        print(
            f"draft export: latexmk FAILED (exit {res.returncode}). "
            f"Last log lines:\n{res.log_tail}",
            file=sys.stderr,
        )
        sys.exit(3)
    print(f"draft export: compiled {res.pdf}", file=sys.stderr)


def _run_remarkable(args: argparse.Namespace) -> None:
    import tempfile

    from precis.export.compile import compile_pdf
    from precis.export.remarkable import remarkable_configured, send_pdf

    dsn = resolve_dsn(args.database_url)
    store = Store.connect(dsn)
    try:
        key: int | str = int(args.slug) if str(args.slug).isdigit() else args.slug
        ref = store.get_ref(kind="draft", id=key)
        if ref is None:
            print(f"draft remarkable: no draft {args.slug!r}", file=sys.stderr)
            sys.exit(2)
        if not args.dry_run and not args.user:
            print(
                "draft remarkable: --user is required to upload (the "
                "credential is per-user only — pair a device at /account, "
                "or use --dry-run to skip the upload).",
                file=sys.stderr,
            )
            sys.exit(3)
        if not args.dry_run and not remarkable_configured(store, login=args.user):
            print(
                f"draft remarkable: no reMarkable device paired for "
                f"{args.user!r} — pair one at /account.",
                file=sys.stderr,
            )
            sys.exit(3)
        out = Path(args.out) if args.out else Path(tempfile.mkdtemp(prefix="rm-send-"))
        title = (ref.title or str(ref.slug or ref.id)).splitlines()[0][:120]
        result = export_draft(
            store,
            ref,
            target_dir=out,
            remarkable=True,
            record_override=not args.dry_run,
            record_lint=not args.dry_run,
        )
        for w in result.warnings:
            print(f"draft remarkable: {w}", file=sys.stderr)
        cres = compile_pdf(result.main_tex.parent)
        if cres.skipped or not cres.ok or cres.pdf is None:
            detail = "latexmk isn't installed" if cres.skipped else cres.log_tail
            print(f"draft remarkable: PDF compile failed — {detail}", file=sys.stderr)
            sys.exit(3)
        print(f"draft remarkable: compiled {cres.pdf}", file=sys.stderr)
        if args.dry_run:
            print("draft remarkable: --dry-run, not uploading.", file=sys.stderr)
            return
        sres = send_pdf(
            cres.pdf,
            folder=args.folder,
            display_name=title,
            store=store,
            login=args.user,
        )
        if not sres.ok:
            print(
                f"draft remarkable: upload FAILED — {sres.error}\n{sres.output}",
                file=sys.stderr,
            )
            sys.exit(3)
        print(
            f"draft remarkable: sent {sres.name!r} → reMarkable {sres.folder}.",
            file=sys.stderr,
        )
    finally:
        store.close()


def _run_papers(args: argparse.Namespace) -> None:
    dsn = resolve_dsn(args.database_url)
    store = Store.connect(dsn)
    try:
        key: int | str = int(args.slug) if str(args.slug).isdigit() else args.slug
        ref = store.get_ref(kind="draft", id=key)
        if ref is None:
            print(f"draft papers: no draft {args.slug!r}", file=sys.stderr)
            sys.exit(2)
        out = (
            Path(args.out)
            if args.out
            else Path("export") / f"{ref.slug or ref.id}-papers.zip"
        )
        result = build_sources_zip(store, ref, out)
    finally:
        store.close()

    b = result.bundle
    for e in b.missing:
        print(f"draft papers: not bundled — {e.slug}: {e.reason}", file=sys.stderr)
    print(
        f"draft papers: wrote {result.path} "
        f"({len(b.present)}/{len(b.entries)} cited source PDF(s) + manifest).",
        file=sys.stderr,
    )


__all__ = ["add_parser", "run"]
