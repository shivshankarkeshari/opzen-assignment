"""Turn canonical document items into navigable, citable section context.

Ingestion builds these maps so retrieval hits can expand into their surrounding
sections, preserving conditions or exceptions that an isolated chunk may omit.
The agent uses outlines to plan where to read and item IDs to track evidence.
Batch boundaries remain explicit because extraction batches may split a section.
Callers must authorize revisions before loading or exposing their contents;
these helpers handle document structure, not permissions.
"""

from difflib import SequenceMatcher

from docling_core.types.doc import DoclingDocument
from docling_core.types.doc.items.text import SectionHeaderItem, TitleItem

from backend import storage


def build_map(batches: list[dict]) -> dict:
    """Build a section hierarchy and source-item lookup from stored Docling batches.

    Heading levels establish parent/child sections. Each section lists its own
    items and descendant items in reading order, while each item records its
    immediate owning section. Batch namespaces keep source IDs distinct, and
    page offsets map batch-local provenance back to original document pages.

    This lets a search hit identify a subsection and recover surrounding rules
    with source locators for citations. Multiple batches remain ``batch_bounded``:
    the map does not infer that a section ends at an extraction-batch boundary.
    """
    sections, items = [], {}
    for batch in batches:
        doc = DoclingDocument.model_validate(storage.get_json(batch["object_ref"]))
        namespace = batch["namespace"]
        stack = []
        root = {
            "section_id": f"{namespace}:root",
            "title": "Document",
            "parent_id": None,
            "item_ids": [],
            "boundary": "batch_bounded" if len(batches) > 1 else "complete",
        }
        sections.append(root)
        stack.append((-1, root))
        for item, _ in doc.iterate_items():
            if isinstance(item, (SectionHeaderItem, TitleItem)):
                level = item.level if isinstance(item, SectionHeaderItem) else 0
                while len(stack) > 1 and stack[-1][0] >= level:
                    stack.pop()
                section = {
                    "section_id": f"{namespace}:{item.self_ref}",
                    "title": item.text,
                    "parent_id": stack[-1][1]["section_id"],
                    "item_ids": [],
                    "boundary": "complete" if len(batches) == 1 else "batch_bounded",
                }
                sections.append(section)
                stack.append((level, section))
            text = getattr(item, "text", None)
            if text is None and hasattr(item, "export_to_markdown"):
                text = item.export_to_markdown(doc=doc)
            if not text or not text.strip():
                continue
            item_id = f"{namespace}:{item.self_ref}"
            sources = []
            for prov in item.prov or [None]:
                sources.append(
                    {
                        "source_item_ref": item_id,
                        "page_number": prov.page_no + batch["page_offset"] if prov else None,
                        "source_locator": {
                            "batch": namespace,
                            "item_ref": item.self_ref,
                            "page_offset": batch["page_offset"],
                            "provenance": prov.model_dump(mode="json") if prov else None,
                        },
                    }
                )
            items[item_id] = {
                "text": text,
                "sources": sources,
                "section_id": stack[-1][1]["section_id"],
            }
            for _, section in stack:
                section["item_ids"].append(item_id)
    return {"schema_version": 1, "sections": sections, "items": items}


def load_map(version: dict) -> dict:
    """Load the canonical section map for a caller-authorized document revision.

    Prefer the map referenced by the revision's artifact manifest. Older revisions
    without one derive a map from their retained extraction batches in memory.
    Both paths give the agent the same navigation/evidence structure without
    rewriting published chunks or their source references.
    """
    manifest = version["artifact_manifest"]
    if ref := manifest.get("section_map"):
        return storage.get_json(ref)
    # Legacy evidence is read through a derived map without rewriting published chunks.
    return build_map(manifest.get("batches", []))


def outline(section_map: dict) -> list[dict]:
    """Return section IDs, titles, parent links and boundary flags without body text.

    The planner can inspect this compact hierarchy to locate a relevant section
    or referenced subsection before spending its evidence budget on full text.
    Boundary flags also show where extraction limits may require further reading.
    """
    return [
        {k: row[k] for k in ("section_id", "title", "parent_id", "boundary")}
        for row in section_map["sections"]
    ]


def fetch(section_map: dict, section_id: str, max_chars: int = 16000) -> dict:
    """Read a section's canonical items, including descendants, within a text budget.

    Preserve reading order, item IDs and source locators so collected context can
    support exact citations. Stop before the first whole item that would exceed
    the character budget rather than cutting a rule or table mid-item. An unknown
    section ID raises ``ValueError``.

    Item counts expose how much was read. Coverage retains the section's boundary
    flag when all items fit, otherwise it is ``budget_limited``. The agent uses
    these signals to report gaps instead of assuming the context is complete.
    """
    section = next((s for s in section_map["sections"] if s["section_id"] == section_id), None)
    if section is None:
        raise ValueError("Section not found")
    rows, count = [], 0
    for item_id in section["item_ids"]:
        item = section_map["items"][item_id]
        if count + len(item["text"]) > max_chars:
            break
        rows.append({"item_id": item_id, **item})
        count += len(item["text"])
    complete = len(rows) == len(section["item_ids"])
    return {
        **section,
        "items": rows,
        "coverage": section["boundary"] if complete else "budget_limited",
        "examined_items": len(rows),
        "total_items": len(section["item_ids"]),
    }


def compare_maps(left: dict, right: dict) -> dict:
    """Locate text changes between two revision maps and retain their source IDs.

    Compare whitespace-normalized item sequences in reading order, returning
    insert/delete/replace operations with item IDs from each side. These pointers
    help the agent inspect and cite both revisions when explaining a change.

    Return at most 40 operations and flag omitted changes or uncertain batch
    boundaries. This is a deterministic text diff; semantic clause alignment,
    policy conflicts and authority/precedence require separate interpretation.
    """

    def ordered_items(mapping):
        """Collect each batch root's items once in document reading order.

        Parent sections already include descendant items, so walking every
        section would duplicate evidence and distort the revision comparison.
        """
        return [
            item_id
            for section in mapping["sections"]
            if section["parent_id"] is None
            for item_id in section["item_ids"]
        ]

    left_ids, right_ids = ordered_items(left), ordered_items(right)
    left_text = [" ".join(left["items"][key]["text"].split()) for key in left_ids]
    right_text = [" ".join(right["items"][key]["text"].split()) for key in right_ids]
    changes = [
        {"kind": kind, "left_item_ids": left_ids[a:b], "right_item_ids": right_ids[c:d]}
        for kind, a, b, c, d in SequenceMatcher(
            None, left_text, right_text, autojunk=False
        ).get_opcodes()
        if kind != "equal"
    ]
    return {
        "method": "deterministic reading-order text diff",
        "changes": changes[:40],
        "changes_limited": len(changes) > 40,
        "boundary_certain": all(
            s["boundary"] == "complete" for s in [*left["sections"], *right["sections"]]
        ),
    }
