"""An immutable attestation on a single content hash."""

from __future__ import annotations

import re
from typing import Any

from mcp_dispatch_pg import Content, Record

from precis.content import _relations, gate, seals
from precis.content.handler import ContentHandler
from precis.content.user_secret import refuse_tags
from precis.derive.policy import DerivePolicy
from precis.docstore.core import existing_seal, pin_seal
from precis.errors import BadInput, Conflict, Denied, NotFound
from precis.protocol import KindSpec, Response


class SealHandler(ContentHandler):
    """No generic write path. Retiring a seal requires the system writer."""

    type = "seal"
    code = "sl"
    derive_policy = DerivePolicy(vector=False, keyword=False, summary=False)
    spec = KindSpec(
        kind=type,
        title="Seal",
        description="A pinned witness on a memory revision.",
        uses_legacy_content=False,
        supports_get=True,
        supports_put=True,
        supports_search=True,
        supports_search_hits=True,
        views=ContentHandler.get_views,
        note_like=True,
        is_numeric=True,
        supports_chunk_selectors=False,
    )

    def _memory(self, content: Content, handle: int | str, digest: bytes) -> Record:
        rows = content.get(handle, mark=None, follow=False)
        if (
            not rows
            or rows[0].retired_at
            or not gate.readable(self._principal(), rows[0], door=self)
        ):
            raise NotFound(f"{handle} is absent", next="choose a live memory")
        row = rows[0]
        if row.type != "memory":
            raise BadInput("Seals attach to memories", next="use id=me<number>")
        if row.hash != digest:
            raise Conflict(
                "The memory changed",
                next="read view=meta and verify the current version",
            )
        gate.check_write(
            self._principal(),
            gate.Write("put", subjects=[row]),
            door=self,
            content=content,
        )
        return row

    def put(
        self,
        *,
        id: str | int | None = None,
        level: str | None = None,
        expect: str | None = None,
        model: str | None = None,
        vendor: str | None = None,
        text: str | None = None,
        **unsupported: Any,
    ) -> Response:
        """Pin the exact current revision. Robo seals require independent verification."""
        refuse_tags(unsupported.get("tags"), kind=self.type)
        self._refuse(unsupported)
        if (
            level not in ("human", "robo")
            or not isinstance(expect, str)
            or not re.fullmatch("[0-9a-fA-F]{64}", expect)
        ):
            raise BadInput(
                "A seal requires level and an exact 64-digit hash",
                next="read memory view=meta and pass expect and level=human or robo",
            )
        if any(
            value is not None and not isinstance(value, str)
            for value in (model, vendor, text)
        ):
            raise BadInput(
                "Invalid seal fields", next="pass strings for model, vendor and text"
            )
        handle = _relations._one(self, id, "id")
        digest = bytes.fromhex(expect)
        review = None
        if level == "robo":
            with self._request() as content:
                memory = self._memory(content, handle, digest)
                proof = seals.evidence(self, memory)
            review = seals.verify(memory, proof, getattr(self.hub, "store", None))
            if (vendor and vendor != review.vendor) or (
                model and model != review.model
            ):
                raise BadInput(
                    "Declared verifier does not match the review",
                    next="omit vendor and model",
                )
            vendor, model = review.vendor, review.model
        with self._request() as content:
            memory = self._memory(content, handle, digest)
            ids = (
                [memory.id]
                if review is None
                else sorted([memory.id, review.evidence.piece])
            )
            content.lock(ids, wait=True)
            memory = self._memory(content, memory.id, digest)
            if review and seals.evidence(self, memory) != review.evidence:
                raise Conflict(
                    "Evidence changed during verification",
                    next="read the current evidence and retry",
                )
            existing = existing_seal(content, memory.id, digest, level)
            if existing:
                witnesses = content.get(existing, follow=False, mark=None)
                if not witnesses or not gate.readable(
                    self._principal(), witnesses[0], door=self
                ):
                    raise Denied(
                        "The active witness is unavailable",
                        next="check the current access scope",
                    )
                return Response(body=f"Already sealed by sl{existing}", ref_id=existing)
            signer = "reto" if level == "human" else "worker"
            data: dict[str, Any] = {
                "level": level,
                "by": signer,
                "of_hash": digest.hex(),
            }
            if model:
                data["model"] = model
            if vendor:
                data["vendor"] = vendor
            seal = content.put(
                "seal",
                title=f"{level}-seal by {model or signer}",
                text=gate.masked(text),
                owner=memory.owner,
                data=gate.masked(data),
            )
            pin_seal(content, seal, memory)
            return Response(
                body=f"Sealed {memory.handle} with {seal.handle}", ref_id=seal.id
            )

    def tag(self, **kw: Any) -> Response:
        refuse_tags(kw.get("add"), kind=self.type)
        raise Denied("Seals are immutable", next="tag the memory instead")

    def edit(self, **kw: Any) -> Response:
        raise Denied(
            "Seals are immutable", next="edit the memory and seal the new revision"
        )

    def delete(self, **kw: Any) -> Response:
        if not self._system:
            raise Denied(
                "Seals cannot be retired", next="ask an administrator to review"
            )
        return super().delete(**kw)
