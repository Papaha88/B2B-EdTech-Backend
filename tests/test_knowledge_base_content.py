"""Page schema: normalisation, Markdown/HTML import, text and Markdown rendering."""

import json
import uuid
from pathlib import Path

from app.domains.knowledge_base.content import html, markdown, render
from app.domains.knowledge_base.content.schema import (
    JSON,
    Node,
    block_id,
    normalize_doc,
    top_blocks,
    walk,
)


def _types(doc: Node) -> list[str]:
    return [str(b.get("type")) for b in top_blocks(doc)]


def test_normalize_drops_unknown_and_unsafe_content() -> None:
    raw: JSON = {
        "type": "doc",
        "content": [
            {"type": "script", "content": [{"type": "text", "text": "x"}]},
            {
                "type": "paragraph",
                "attrs": {"id": "p1", "onclick": "evil()"},
                "content": [
                    {
                        "type": "text",
                        "text": "click",
                        "marks": [{"type": "link", "attrs": {"href": "javascript:alert(1)"}}],
                    },
                    {
                        "type": "text",
                        "text": "ok",
                        "marks": [{"type": "link", "attrs": {"href": "https://e.com"}}, {"type": "blink"}],
                    },
                ],
            },
            {"type": "paragraph", "attrs": {"id": "p1"}, "content": []},
            {"type": "image", "attrs": {"fileId": "not-a-uuid"}},
            {"type": "heading", "attrs": {"level": 9}, "content": [{"type": "text", "text": "H"}]},
        ],
    }
    doc = normalize_doc(raw)
    blocks = top_blocks(doc)
    assert _types(doc) == ["paragraph", "paragraph", "heading"]
    assert blocks[0]["attrs"] == {"id": "p1"}
    first = blocks[0]["content"]
    assert isinstance(first, list)
    assert first[0] == {"type": "text", "text": "click"}
    assert first[1] == {
        "type": "text",
        "text": "ok",
        "marks": [{"type": "link", "attrs": {"href": "https://e.com"}}],
    }
    assert block_id(blocks[1]) not in (None, "p1")  # a duplicate id is replaced
    assert blocks[2]["attrs"] == {"id": block_id(blocks[2]), "level": 2}


def test_normalize_garbage_gives_an_empty_page() -> None:
    doc = normalize_doc("nonsense")
    assert _types(doc) == ["paragraph"]
    assert block_id(top_blocks(doc)[0])


def test_markdown_import_covers_the_supported_syntax() -> None:
    target = str(uuid.uuid4())
    file_id = str(uuid.uuid4())
    text = f"""# Title

Intro with **bold**, *it*, ~~gone~~, `code` and [a link](https://example.com) and [bad](javascript:x).

- [ ] todo
- [x] done

1. one
2. two

> [!warning] Careful
> body

> [!toggle] More
> hidden text

| A | B |
|---|---|
| 1 | 2 |

```python
print(1)
```

See [[Регламент]] and [[doc:{target}|Other]] and [[Missing]].

![[doc:{target}|Card]]

![pic](kbfile:{file_id})

---
"""
    resolved = str(uuid.uuid4())
    doc = markdown.parse(text, lambda title: resolved if title == "Регламент" else None)
    assert _types(doc) == [
        "heading",
        "paragraph",
        "taskList",
        "orderedList",
        "callout",
        "details",
        "table",
        "codeBlock",
        "paragraph",
        "docLink",
        "image",
        "horizontalRule",
    ]
    nodes = walk(doc)
    mentions = [n["attrs"] for n in nodes if n.get("type") == "docMention"]
    assert [m["documentId"] for m in mentions if isinstance(m, dict)] == [resolved, target]
    texts = "".join(str(n.get("text")) for n in nodes if n.get("type") == "text")
    assert "[[Missing]]" in texts
    hrefs = [
        m["attrs"]["href"]
        for n in nodes
        for m in (n.get("marks") or [])
        if isinstance(m, dict) and m.get("type") == "link" and isinstance(m.get("attrs"), dict)
    ]
    assert hrefs == ["https://example.com"]
    tasks = [n for n in nodes if n.get("type") == "taskItem"]
    assert [t["attrs"]["checked"] for t in tasks if isinstance(t["attrs"], dict)] == [False, True]
    assert all(block_id(b) for b in top_blocks(doc))


def test_markdown_round_trip_keeps_structure() -> None:
    text = "## Plan\n\n- a\n- b\n\n> [!info]\n> note\n\n| x | y |\n| --- | --- |\n| 1 | 2 |"
    doc = markdown.parse(text)
    again = markdown.parse(render.markdown(doc))
    assert _types(again) == _types(doc) == ["heading", "bulletList", "callout", "table"]
    assert render.plain_text(again) == render.plain_text(doc)


def test_html_import_of_docx_like_markup() -> None:
    file_id = str(uuid.uuid4())
    doc = html.parse(
        "<h1>Doc</h1><p>Hello <strong>world</strong><br/>line</p>"
        "<ul><li>one<ul><li>nested</li></ul></li><li>two</li></ul>"
        f'<p><img src="kbfile:{file_id}" alt="chart"/></p>'
        "<table><tr><th>H</th></tr><tr><td><p>c</p></td></tr></table>"
        "<script>alert(1)</script>"
    )
    assert _types(doc) == ["heading", "paragraph", "bulletList", "image", "table"]
    assert "alert" not in render.plain_text(doc)
    assert render.plain_text(doc).startswith("Doc\n\nHello world\nline")


def test_blocks_with_ids_marks_every_top_block() -> None:
    doc = markdown.parse("a\n\nb")
    rendered = render.blocks_with_ids(doc)
    for block in top_blocks(doc):
        assert f"<!-- block:{block_id(block)} -->" in rendered


def test_golden_document_survives_normalisation() -> None:
    """The same document is checked against the editor schema in the frontend (kb-schema/golden.json)."""
    golden = json.loads((Path(__file__).parent / "fixtures" / "kb_golden.json").read_text())
    assert normalize_doc(golden) == golden


def test_callout_title_is_its_own_bold_line() -> None:
    callout = top_blocks(markdown.parse("> [!warning] Ограничение\n> Только Москва"))[0]
    assert callout["type"] == "callout"
    title, body = callout["content"]
    assert title["content"] == [{"type": "text", "text": "Ограничение", "marks": [{"type": "bold"}]}]
    assert body["content"] == [{"type": "text", "text": "Только Москва"}]
