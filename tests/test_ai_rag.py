"""Knowledge-base search for the assistant (docs/AGENTS.md §24): chunking, indexing
lifecycle, tenant/role isolation and verifiable sources.

Qdrant runs in its in-memory mode (real filter semantics, no server) and the
embedder is the local lexical one.
"""

from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import func, select

from app.ai.models import AiChunk, AiIndexState, AiIndexTask
from app.ai.preflight import prepare_scenario
from app.ai.rag.access import resolve_scope
from app.ai.rag.chunking import chunk_text, estimate_tokens, render_block, render_document
from app.ai.rag.embeddings import HashEmbedder, set_embedder
from app.ai.rag.indexer import process_index_tasks, reconcile_lesson
from app.ai.rag.retrieval import search
from app.ai.rag.store import QdrantStore, set_vector_store
from app.ai.scenarios import ActionType
from app.api.errors import NotFoundError
from app.lessons.models import Lesson
from app.lessons.service import add_block, create_lesson, delete_lesson, publish_lesson
from app.users.models import User

from tests.test_ai_scenarios import (
    _assign,
    _done,
    _employee,
    _events,
    _lesson,
    _patch_db,
    _prep_kwargs,
    _run,
)

DIM = 256


@pytest.fixture
async def rag():
    from qdrant_client import AsyncQdrantClient

    store = QdrantStore(AsyncQdrantClient(location=":memory:"), "test", DIM)
    embedder = HashEmbedder(DIM)
    set_vector_store(store)
    set_embedder(embedder)
    yield store, embedder
    set_vector_store(None)
    set_embedder(None)


async def _points(store: QdrantStore) -> int:
    await store.ensure()
    return (await store._client.count(store.collection, exact=True)).count


async def _index(store, embedder, *lessons):
    for lesson in lessons:
        await reconcile_lesson(lesson_id=lesson.id, store=store, embedder=embedder)


async def _chunk_texts(session, lesson_id) -> list[str]:
    rows = await session.execute(select(AiChunk.text).where(AiChunk.lesson_id == lesson_id))
    return list(rows.scalars())


async def _draft_lesson(session, organization, admin, title, text):
    lesson = await create_lesson(
        session, organization_id=organization.id, actor_id=admin.id, title=title
    )
    await session.flush()
    await add_block(
        session, organization_id=organization.id, actor_id=admin.id,
        lesson_id=lesson.id, block_type="text", payload={"content": f"<p>{text}</p>"},
    )
    return lesson


async def _admin(session, organization, name="Boss"):
    user = User(
        organization_id=organization.id, email=f"{name.lower()}-{uuid.uuid4().hex[:6]}@t.local",
        first_name=name, last_name="Admin", status="active", role_code="admin",
    )
    session.add(user)
    await session.flush()
    return user


# --------------------------------------------------------------------------
# Chunking and rendering (no DB)
# --------------------------------------------------------------------------


def _long_text(sentences: int) -> str:
    return " ".join(
        f"Sentence number {i} explains safety rule {i} with several useful words for the reader."
        for i in range(sentences)
    )


class TestChunking:
    def test_short_text_is_one_chunk(self):
        assert chunk_text("One short lesson.") == ["One short lesson."]
        assert chunk_text("") == []

    def test_chunks_are_500_to_800_tokens_and_overlap_100(self):
        text = _long_text(400)
        chunks = chunk_text(text, target=650, overlap=100)
        assert len(chunks) >= 3
        sizes = [estimate_tokens(c) for c in chunks]
        assert all(s <= 800 for s in sizes), sizes
        assert all(s >= 500 for s in sizes[:-1]), sizes  # only the last one may be short
        for before, after in zip(chunks, chunks[1:]):
            # the next chunk starts with text repeated from the end of the previous one
            head = after.split(". ")[0]
            assert head in before
            carried = 0
            for sentence in after.split(". "):
                if sentence in before:
                    carried += estimate_tokens(sentence)
                else:
                    break
            assert 0 < carried <= 110

    def test_nothing_is_lost(self):
        text = _long_text(300)
        joined = " ".join(chunk_text(text))
        for i in range(300):
            assert f"Sentence number {i} explains" in joined

    def test_text_without_punctuation_is_still_split(self):
        chunks = chunk_text("word " * 4000)
        assert len(chunks) > 3 and all(estimate_tokens(c) <= 800 for c in chunks)


class TestRendering:
    def test_answer_keys_never_appear(self):
        single = render_block(
            "question_single",
            {"prompt": "Which?", "options": {"a": "Red", "b": "Green"}, "correct_option_key": "b"},
        )
        multi = render_block(
            "question_multiple",
            {"prompt": "Pick", "options": {"a": "x", "b": "y"}, "correct_option_keys": ["a"]},
        )
        match = render_block(
            "question_matching",
            {
                "prompt": "Match",
                "left_items": [{"key": "l1", "label": "Cat"}, {"key": "l2", "label": "Dog"}],
                "right_items": [{"key": "r1", "label": "Woof"}, {"key": "r2", "label": "Meow"}],
                "correct_pairs": {"l1": "r2", "l2": "r1"},
            },
        )
        for text in (single, multi, match):
            assert "correct" not in text.lower() and "r2" not in text and "l1" not in text
        assert "Red" in single and "Green" in single  # options are readable, the key is not
        assert match.index("Meow") < match.index("Woof")  # right side sorted, not in pair order

    def test_video_contributes_nothing_but_title_and_description_do(self):
        assert render_block("video_link", {"url": "https://youtu.be/x"}) == ""
        doc = render_document(
            title="Safety", description="Basics",
            blocks=[("video_link", {"url": "https://youtu.be/x"}), ("text", {"content": "<p>Body</p>"})],
        )
        assert doc == "Safety\n\nBasics\n\nBody"
        assert "youtu" not in doc


# --------------------------------------------------------------------------
# Who can read what
# --------------------------------------------------------------------------


class TestScope:
    async def test_employee_sees_only_published_assigned_own_company_lessons(
        self, session, organization, other_organization, admin
    ):
        emp = await _employee(session, organization)
        mine, mv = await _lesson(session, organization, admin, title="Mine")
        unassigned, _ = await _lesson(session, organization, admin, title="Unassigned")
        revoked, rv = await _lesson(session, organization, admin, title="Revoked")
        draft = await _draft_lesson(session, organization, admin, "Draft", "secret draft")
        await _assign(session, organization, admin, emp, mine, mv)
        await _assign(session, organization, admin, emp, revoked, rv, status="revoked")

        other_admin = await _admin(session, other_organization)
        foreign, fv = await _lesson(session, other_organization, other_admin, title="Foreign")
        # even a (mis)configured assignment to another company's lesson is out of scope
        await _assign(session, organization, admin, emp, foreign, fv)

        scope = await resolve_scope(session, organization_id=organization.id, user_id=emp.id)
        assert not scope.is_admin
        assert scope.versions == {mine.id: mv.id}
        assert scope.titles == {mine.id: "Mine"}
        assert unassigned.id not in scope.versions and draft.id not in scope.versions

    async def test_employee_keeps_the_pinned_version_after_a_newer_one_is_published(
        self, session, organization, admin
    ):
        emp = await _employee(session, organization)
        lesson, v1 = await _lesson(session, organization, admin)
        await _assign(session, organization, admin, emp, lesson, v1)
        await add_block(
            session, organization_id=organization.id, actor_id=admin.id, lesson_id=lesson.id,
            block_type="text", payload={"content": "<p>New material</p>"},
        )
        v2 = await publish_lesson(
            session, organization_id=organization.id, actor_id=admin.id, lesson_id=lesson.id
        )
        scope = await resolve_scope(session, organization_id=organization.id, user_id=emp.id)
        assert scope.versions == {lesson.id: v1.id} and v2.id != v1.id
        assert scope.version_status[v1.id] == "archived"

    async def test_admin_sees_own_company_including_drafts_and_prefers_the_draft(
        self, session, organization, other_organization, admin
    ):
        published, pv = await _lesson(session, organization, admin, title="Published")
        edited, ev = await _lesson(session, organization, admin, title="Edited")
        await add_block(  # editing a published lesson creates a newer draft
            session, organization_id=organization.id, actor_id=admin.id, lesson_id=edited.id,
            block_type="text", payload={"content": "<p>work in progress</p>"},
        )
        draft = await _draft_lesson(session, organization, admin, "Brand new", "unpublished")
        other_admin = await _admin(session, other_organization)
        foreign, _ = await _lesson(session, other_organization, other_admin, title="Foreign")

        scope = await resolve_scope(session, organization_id=organization.id, user_id=admin.id)
        assert scope.is_admin
        assert set(scope.versions) == {published.id, edited.id, draft.id}
        assert foreign.id not in scope.versions
        assert scope.versions[published.id] == pv.id
        assert scope.versions[edited.id] != ev.id
        assert scope.version_status[scope.versions[edited.id]] == "draft"

    async def test_inactive_or_foreign_user_gets_an_empty_scope(
        self, session, organization, other_organization, admin
    ):
        lesson, _ = await _lesson(session, organization, admin)
        outsider = await _admin(session, other_organization)
        scope = await resolve_scope(session, organization_id=organization.id, user_id=outsider.id)
        assert scope.versions == {}
        admin.status = "blocked"
        await session.flush()
        scope = await resolve_scope(session, organization_id=organization.id, user_id=admin.id)
        assert scope.versions == {}


# --------------------------------------------------------------------------
# Indexing lifecycle
# --------------------------------------------------------------------------


class TestIndexing:
    async def test_indexes_published_and_draft_versions_once(
        self, monkeypatch, session, organization, admin, rag
    ):
        store, embedder = rag
        _patch_db(monkeypatch, session)
        lesson, version = await _lesson(session, organization, admin)
        await add_block(
            session, organization_id=organization.id, actor_id=admin.id, lesson_id=lesson.id,
            block_type="text", payload={"content": "<p>draft only paragraph</p>"},
        )
        first = await reconcile_lesson(lesson_id=lesson.id, store=store, embedder=embedder)
        assert first["indexed"] == 2
        states = (await session.execute(select(AiIndexState).where(AiIndexState.lesson_id == lesson.id))).scalars().all()
        assert len(states) == 2
        rows = (await session.execute(select(func.count()).select_from(AiChunk).where(AiChunk.lesson_id == lesson.id))).scalar_one()
        assert rows >= 2 and await _points(store) == rows

        again = await reconcile_lesson(lesson_id=lesson.id, store=store, embedder=embedder)
        assert again["indexed"] == 0 and again["unchanged"] == 2

        texts = " ".join(await _chunk_texts(session, lesson.id))
        assert "Fire exits are marked" in texts and "draft only paragraph" in texts
        assert "Evacuation" in texts  # definition card
        assert "SECRET-QUESTION" in texts  # the question is searchable …
        assert "correct" not in texts.lower()  # … its answer key is not

    async def test_changed_content_is_reindexed_and_unchanged_is_not(
        self, monkeypatch, session, organization, admin, rag
    ):
        store, embedder = rag
        _patch_db(monkeypatch, session)
        lesson = await _draft_lesson(session, organization, admin, "Draft", "first wording")
        await _index(store, embedder, lesson)
        before = set(await _chunk_texts(session, lesson.id))
        await add_block(
            session, organization_id=organization.id, actor_id=admin.id, lesson_id=lesson.id,
            block_type="text", payload={"content": "<p>second wording</p>"},
        )
        stats = await reconcile_lesson(lesson_id=lesson.id, store=store, embedder=embedder)
        assert stats["indexed"] == 1
        after = " ".join(await _chunk_texts(session, lesson.id))
        assert "second wording" in after and "second wording" not in " ".join(before)
        assert await _points(store) == len(await _chunk_texts(session, lesson.id))  # no leftovers

    async def test_old_version_lives_while_pinned_and_goes_when_revoked(
        self, monkeypatch, session, organization, admin, rag
    ):
        store, embedder = rag
        _patch_db(monkeypatch, session)
        emp = await _employee(session, organization)
        lesson, v1 = await _lesson(session, organization, admin)
        assignment = await _assign(session, organization, admin, emp, lesson, v1)
        await add_block(
            session, organization_id=organization.id, actor_id=admin.id, lesson_id=lesson.id,
            block_type="text", payload={"content": "<p>version two text</p>"},
        )
        v2 = await publish_lesson(
            session, organization_id=organization.id, actor_id=admin.id, lesson_id=lesson.id
        )
        await _index(store, embedder, lesson)

        async def versions_with_chunks():
            return set(
                (await session.execute(select(AiChunk.lesson_version_id).where(AiChunk.lesson_id == lesson.id))).scalars()
            )

        assert await versions_with_chunks() == {v1.id, v2.id}  # employee still reads v1

        assignment.status = "revoked"
        await session.flush()
        await _index(store, embedder, lesson)
        assert await versions_with_chunks() == {v2.id}
        assert await _points(store) == len(await _chunk_texts(session, lesson.id))
        assert (await session.get(AiIndexState, v1.id)) is None

    async def test_deleting_a_lesson_removes_its_vectors(
        self, monkeypatch, session, organization, admin, rag
    ):
        store, embedder = rag
        _patch_db(monkeypatch, session)
        keep, _ = await _lesson(session, organization, admin, title="Keep")
        gone, _ = await _lesson(session, organization, admin, title="Gone")
        await _index(store, embedder, keep, gone)
        total = await _points(store)
        mine = len(await _chunk_texts(session, gone.id))
        assert 0 < mine < total

        await delete_lesson(
            session, organization_id=organization.id, actor_id=admin.id, lesson_id=gone.id
        )
        await session.flush()
        await reconcile_lesson(lesson_id=gone.id, store=store, embedder=embedder)
        assert await _points(store) == total - mine
        assert await _chunk_texts(session, gone.id) == []

    async def test_switching_embedding_model_forces_a_reindex(
        self, monkeypatch, session, organization, admin, rag
    ):
        store, embedder = rag
        _patch_db(monkeypatch, session)
        lesson, _ = await _lesson(session, organization, admin)
        await _index(store, embedder, lesson)
        other = HashEmbedder(DIM)
        other.signature = "hash:other"
        stats = await reconcile_lesson(lesson_id=lesson.id, store=store, embedder=other)
        assert stats["indexed"] == 1 and stats["unchanged"] == 0


class TestIndexQueue:
    async def test_changes_queue_one_task_per_lesson(
        self, monkeypatch, session, organization, admin, rag
    ):
        from app.assignments.service import create_assignments, revoke_assignment

        emp = await _employee(session, organization)
        lesson, version = await _lesson(session, organization, admin)  # create + 3 blocks + publish
        tasks = (await session.execute(select(AiIndexTask).where(AiIndexTask.lesson_id == lesson.id))).scalars().all()
        assert len(tasks) == 1 and tasks[0].status == "pending"  # bursts coalesce

        await session.execute(AiIndexTask.__table__.delete())
        created = await create_assignments(
            session, organization_id=organization.id, actor_id=admin.id, lesson_id=lesson.id,
            employee_ids=[emp.id], department_ids=[], due_at=None, is_required=True,
        )
        assert (await session.execute(select(func.count()).select_from(AiIndexTask))).scalar_one() == 1
        await session.execute(AiIndexTask.__table__.delete())
        await revoke_assignment(
            session, organization_id=organization.id, actor_id=admin.id, assignment_id=created[0].id
        )
        task = (await session.execute(select(AiIndexTask))).scalar_one()
        assert task.lesson_id == lesson.id and task.reason == "assignment.revoked"

    async def test_nothing_is_queued_when_search_is_disabled(self, session, organization, admin):
        lesson, _ = await _lesson(session, organization, admin)
        assert (await session.execute(select(func.count()).select_from(AiIndexTask))).scalar_one() == 0

    async def test_worker_indexes_pending_tasks_and_clears_them(
        self, monkeypatch, session, organization, admin, rag
    ):
        store, embedder = rag
        _patch_db(monkeypatch, session)
        lesson, _ = await _lesson(session, organization, admin)
        handled = await process_index_tasks(store=store, embedder=embedder, debounce=0)
        assert handled == 1
        assert (await session.execute(select(func.count()).select_from(AiIndexTask))).scalar_one() == 0
        assert len(await _chunk_texts(session, lesson.id)) > 0
        assert await process_index_tasks(store=store, embedder=embedder, debounce=0) == 0

    async def test_failures_are_retried_then_marked_failed(
        self, monkeypatch, session, organization, admin, rag
    ):
        store, _ = rag
        _patch_db(monkeypatch, session)
        await _lesson(session, organization, admin)

        class Broken(HashEmbedder):
            async def embed(self, texts):
                raise RuntimeError("embedding service down")

        for attempt in range(1, 6):
            await process_index_tasks(store=store, embedder=Broken(DIM), debounce=0)
            task = (await session.execute(select(AiIndexTask))).scalar_one()
            await session.refresh(task)
            assert task.attempts == attempt
        assert task.status == "failed" and "embedding service down" in task.last_error
        assert await process_index_tasks(store=store, embedder=HashEmbedder(DIM), debounce=0) == 0


# --------------------------------------------------------------------------
# Isolation of search
# --------------------------------------------------------------------------


class LeakyStore(QdrantStore):
    """A broken vector store that ignores every filter: the database re-check must hold."""

    async def search(self, vector, *, organization_id, lesson_ids, version_ids, limit):
        await self.ensure()
        result = await self._client.query_points(self.collection, query=vector, limit=50)
        import uuid as _uuid

        return [(_uuid.UUID(str(p.id)), float(p.score)) for p in result.points]


class TestSearchIsolation:
    async def _world(self, session, organization, other_organization, admin):
        emp = await _employee(session, organization)
        mine, mv = await _lesson(
            session, organization, admin, title="Evacuation A",
            texts=["<p>Evacuation plan: assemble at the NORTH gate.</p>"],
        )
        unassigned, _ = await _lesson(
            session, organization, admin, title="Payroll",
            texts=["<p>Evacuation payroll secret: UNASSIGNED-SECRET.</p>"],
        )
        draft = await _draft_lesson(
            session, organization, admin, "Draft", "Evacuation draft secret: DRAFT-SECRET."
        )
        other_admin = await _admin(session, other_organization)
        foreign, fv = await _lesson(
            session, other_organization, other_admin, title="Evacuation B",
            texts=["<p>Evacuation plan: assemble at the SOUTH-B gate. FOREIGN-SECRET.</p>"],
        )
        foreign_emp = await _employee(session, other_organization, "Foreigner")
        await _assign(session, other_organization, other_admin, foreign_emp, foreign, fv)
        await _assign(session, organization, admin, emp, mine, mv)
        return emp, mine, unassigned, draft, foreign, foreign_emp, other_admin

    @pytest.mark.parametrize("leaky", [False, True])
    async def test_employee_search_never_leaves_company_assignments_or_publication(
        self, monkeypatch, session, organization, other_organization, admin, rag, leaky
    ):
        store, embedder = rag
        _patch_db(monkeypatch, session)
        emp, mine, unassigned, draft, foreign, *_ = await self._world(
            session, organization, other_organization, admin
        )
        await _index(store, embedder, mine, unassigned, draft, foreign)
        used = LeakyStore(store._client, store.collection, DIM) if leaky else store

        scope = await resolve_scope(session, organization_id=organization.id, user_id=emp.id)
        hits = await search(
            session, scope=scope, query="evacuation plan gate secret", store=used,
            embedder=embedder, limit=10, min_score=0.0,
        )
        assert hits and {h.lesson_id for h in hits} == {mine.id}
        blob = " ".join(h.text for h in hits)
        for secret in ("SOUTH-B", "FOREIGN-SECRET", "UNASSIGNED-SECRET", "DRAFT-SECRET"):
            assert secret not in blob

    @pytest.mark.parametrize("leaky", [False, True])
    async def test_admin_search_covers_own_drafts_but_never_another_company(
        self, monkeypatch, session, organization, other_organization, admin, rag, leaky
    ):
        store, embedder = rag
        _patch_db(monkeypatch, session)
        _emp, mine, unassigned, draft, foreign, *_ = await self._world(
            session, organization, other_organization, admin
        )
        await _index(store, embedder, mine, unassigned, draft, foreign)
        used = LeakyStore(store._client, store.collection, DIM) if leaky else store

        scope = await resolve_scope(session, organization_id=organization.id, user_id=admin.id)
        hits = await search(
            session, scope=scope, query="evacuation secret gate", store=used,
            embedder=embedder, limit=10, min_score=0.0,
        )
        assert {h.lesson_id for h in hits} == {mine.id, unassigned.id, draft.id}
        blob = " ".join(h.text for h in hits)
        assert "DRAFT-SECRET" in blob and "UNASSIGNED-SECRET" in blob
        assert "FOREIGN-SECRET" not in blob and "SOUTH-B" not in blob

    async def test_the_other_company_gets_only_its_own_data(
        self, monkeypatch, session, organization, other_organization, admin, rag
    ):
        store, embedder = rag
        _patch_db(monkeypatch, session)
        _emp, mine, unassigned, draft, foreign, foreign_emp, other_admin = await self._world(
            session, organization, other_organization, admin
        )
        await _index(store, embedder, mine, unassigned, draft, foreign)
        for user in (foreign_emp, other_admin):
            scope = await resolve_scope(session, organization_id=other_organization.id, user_id=user.id)
            hits = await search(
                session, scope=scope, query="evacuation plan gate secret", store=store,
                embedder=embedder, limit=10, min_score=0.0,
            )
            assert {h.lesson_id for h in hits} == {foreign.id}

    async def test_a_scope_that_is_empty_never_searches(self, session, organization, rag):
        store, embedder = rag
        scope = await resolve_scope(session, organization_id=organization.id, user_id=uuid.uuid4())
        assert await search(
            session, scope=scope, query="anything", store=store, embedder=embedder, limit=5, min_score=0
        ) == []
        assert await store.search(
            [0.0] * DIM, organization_id=organization.id, lesson_ids=[], version_ids=[], limit=5
        ) == []

    async def test_stale_draft_chunks_are_not_served_before_the_reindex(
        self, monkeypatch, session, organization, admin, rag
    ):
        store, embedder = rag
        _patch_db(monkeypatch, session)
        draft = await _draft_lesson(session, organization, admin, "Draft", "original wording zebra")
        await _index(store, embedder, draft)
        scope = await resolve_scope(session, organization_id=organization.id, user_id=admin.id)
        args = dict(scope=scope, query="zebra wording", store=store, embedder=embedder, limit=5, min_score=0.0)
        assert await search(session, **args)

        await add_block(  # the author edits; the index has not caught up yet
            session, organization_id=organization.id, actor_id=admin.id, lesson_id=draft.id,
            block_type="text", payload={"content": "<p>replacement text</p>"},
        )
        assert await search(session, **args) == []
        await _index(store, embedder, draft)
        hits = await search(session, **args)
        assert hits and "replacement text" in " ".join(h.text for h in hits)

    async def test_orphan_vectors_without_rows_are_ignored(
        self, monkeypatch, session, organization, admin, rag
    ):
        store, embedder = rag
        _patch_db(monkeypatch, session)
        lesson, _ = await _lesson(session, organization, admin)
        await _index(store, embedder, lesson)
        await session.execute(AiChunk.__table__.delete())  # rows gone, points remain
        scope = await resolve_scope(session, organization_id=organization.id, user_id=admin.id)
        assert await search(
            session, scope=scope, query="fire exits green signs", store=store, embedder=embedder,
            limit=5, min_score=0.0,
        ) == []

    async def test_cross_company_lesson_id_is_rejected_before_the_stream(
        self, session, organization, other_organization, admin
    ):
        other_admin = await _admin(session, other_organization)
        foreign, _ = await _lesson(session, other_organization, other_admin)
        emp = await _employee(session, organization)
        for user in (emp, admin):
            with pytest.raises(NotFoundError):
                await prepare_scenario(
                    session, user=user,
                    **_prep_kwargs(action_type=ActionType.LESSON_QA, prompt="q", lesson_id=foreign.id),
                )


# --------------------------------------------------------------------------
# Answers with sources
# --------------------------------------------------------------------------


class TestAnswers:
    async def _qa(self, monkeypatch, session, user, prompt, replies, **kw):
        ctx = await prepare_scenario(
            session, user=user, **_prep_kwargs(action_type=ActionType.LESSON_QA, prompt=prompt, **kw)
        )
        return await _run(monkeypatch, session, user=user, ctx=ctx, prompt=prompt, replies=replies)

    async def test_answer_over_assigned_lessons_returns_valid_sources_without_keys(
        self, monkeypatch, session, organization, admin, rag
    ):
        store, embedder = rag
        _patch_db(monkeypatch, session)
        emp = await _employee(session, organization)
        exits, ev = await _lesson(
            session, organization, admin, title="Fire safety",
            texts=["<p>Fire exits are marked with green signs. Never block an exit.</p>"],
        )
        helmets, hv = await _lesson(
            session, organization, admin, title="Site rules", question=False,
            texts=["<p>Helmets must be worn on the construction site at all times.</p>"],
        )
        hidden, _ = await _lesson(
            session, organization, admin, title="Payroll", question=False,
            texts=["<p>Payroll helmets bonus UNASSIGNED-SECRET.</p>"],
        )
        await _assign(session, organization, admin, emp, exits, ev)
        await _assign(session, organization, admin, emp, helmets, hv)
        await _index(store, embedder, exits, helmets, hidden)

        events, client = await self._qa(
            monkeypatch, session, emp, "when must helmets be worn on the construction site?",
            ["Helmets must be worn at all times on site [1]."],
        )
        done = _done(events)
        prompt = client.calls[0]["messages"][0]["content"]
        assert "Helmets must be worn" in prompt and "UNASSIGNED-SECRET" not in prompt
        assert "correct" not in prompt.split("<sources>")[1].lower()

        result = done["result"]
        assert result["is_from_knowledge_base"] is True
        (source,) = result["sources"]
        assert source["lesson_id"] == str(helmets.id) and source["title"] == "Site rules"
        assert source["url"] == f"/lessons/{helmets.id}" and source["version_status"] == "published"
        assert [e["data"] for e in events if e["event"] == "sources"]  # sent as its own event too
        assert str(hidden.id) not in json.dumps(result)

    async def test_the_open_lesson_comes_first_and_is_rights_checked(
        self, monkeypatch, session, organization, admin, rag
    ):
        store, embedder = rag
        _patch_db(monkeypatch, session)
        emp = await _employee(session, organization)
        opened, ov = await _lesson(session, organization, admin, title="Open", texts=["<p>Open lesson text.</p>"])
        other, otv = await _lesson(
            session, organization, admin, title="Other", question=False,
            texts=["<p>Open questions are discussed in the other lesson too.</p>"],
        )
        await _assign(session, organization, admin, emp, opened, ov)
        await _assign(session, organization, admin, emp, other, otv)
        await _index(store, embedder, opened, other)

        events, client = await self._qa(
            monkeypatch, session, emp, "open questions discussed", ["Both [2] and [1]."],
            lesson_id=opened.id,
        )
        prompt = client.calls[0]["messages"][0]["content"]
        assert prompt.index('id="1" title="Open"') < prompt.index('id="2" title="Other"')
        sources = _done(events)["result"]["sources"]
        assert [s["title"] for s in sources] == ["Other", "Open"]  # in order of citation

    async def test_admin_gets_drafts_labelled_as_such(
        self, monkeypatch, session, organization, admin, rag
    ):
        store, embedder = rag
        _patch_db(monkeypatch, session)
        draft = await _draft_lesson(session, organization, admin, "Upcoming", "Quarterly audit schedule details")
        await _index(store, embedder, draft)
        events, client = await self._qa(
            monkeypatch, session, admin, "quarterly audit schedule", ["Audit is planned [1]."]
        )
        prompt = client.calls[0]["messages"][0]["content"]
        assert 'status="draft"' in prompt and "Quarterly audit schedule details" in prompt
        (source,) = _done(events)["result"]["sources"]
        assert source["version_status"] == "draft" and source["lesson_id"] == str(draft.id)

    async def test_employee_never_gets_a_draft_or_another_company(
        self, monkeypatch, session, organization, other_organization, admin, rag
    ):
        store, embedder = rag
        _patch_db(monkeypatch, session)
        emp = await _employee(session, organization)
        draft = await _draft_lesson(session, organization, admin, "Upcoming", "Quarterly audit DRAFT-SECRET")
        other_admin = await _admin(session, other_organization)
        foreign, _ = await _lesson(
            session, other_organization, other_admin, texts=["<p>Quarterly audit FOREIGN-SECRET</p>"]
        )
        await _index(store, embedder, draft, foreign)
        events, client = await self._qa(
            monkeypatch, session, emp, "quarterly audit", ["Audits are periodic reviews."]
        )
        # nothing readable: the model gets no material at all and the answer is flagged as general
        assert "SECRET" not in json.dumps(client.calls) and "<sources>" not in json.dumps(client.calls)
        result = _done(events)["result"]
        assert result["origin"] == "general_knowledge" and result["sources"] == []
        assert "SECRET" not in json.dumps(events)

    async def test_revoking_access_takes_effect_immediately_in_search_and_history(
        self, monkeypatch, session, organization, admin, rag
    ):
        store, embedder = rag
        _patch_db(monkeypatch, session)
        emp = await _employee(session, organization)
        lesson, version = await _lesson(
            session, organization, admin, title="Vault", question=False,
            texts=["<p>The vault combination procedure is described here.</p>"],
        )
        assignment = await _assign(session, organization, admin, emp, lesson, version)
        await _index(store, embedder, lesson)
        events, _ = await self._qa(
            monkeypatch, session, emp, "vault combination procedure", ["Described in the lesson [1]."]
        )
        assert _done(events)["result"]["is_from_knowledge_base"] is True
        conversation_id = uuid.UUID(_done(events)["conversation_id"])

        assignment.status = "revoked"  # no re-index has run yet
        await session.flush()

        events, client = await self._qa(
            monkeypatch, session, emp, "vault combination procedure", ["Vaults vary by model."]
        )
        assert "described here" not in json.dumps(client.calls)  # the lesson text is gone
        result = _done(events)["result"]
        assert result["sources"] == [] and result["origin"] == "general_knowledge"

        # the earlier answer was built on the revoked lesson: it is not replayed either
        events, client = await self._qa(
            monkeypatch, session, emp, "tell me more about that", ["Sorry, no details."],
            conversation_id=conversation_id,
        )
        assert [m["role"] for m in client.calls[0]["messages"]] == ["system", "user"]
        assert "described in the lesson" not in json.dumps(client.calls).lower()

    async def test_updated_lesson_content_is_what_the_next_answer_uses(
        self, monkeypatch, session, organization, admin, rag
    ):
        store, embedder = rag
        _patch_db(monkeypatch, session)
        draft = await _draft_lesson(session, organization, admin, "Policy", "Parking is allowed on level one")
        await _index(store, embedder, draft)
        await add_block(
            session, organization_id=organization.id, actor_id=admin.id, lesson_id=draft.id,
            block_type="text", payload={"content": "<p>Parking moved to level minus two</p>"},
        )
        await _index(store, embedder, draft)
        _, client = await self._qa(
            monkeypatch, session, admin, "where is parking allowed", ["Level minus two [1]."]
        )
        prompt = client.calls[0]["messages"][0]["content"]
        assert "level minus two" in prompt

    async def test_search_failure_falls_back_to_the_open_lesson(
        self, monkeypatch, session, organization, admin, rag
    ):
        store, embedder = rag
        _patch_db(monkeypatch, session)
        emp = await _employee(session, organization)
        lesson, version = await _lesson(session, organization, admin, title="Open")
        await _assign(session, organization, admin, emp, lesson, version)

        async def boom(*a, **kw):
            raise RuntimeError("vector store down")

        monkeypatch.setattr(store, "search", boom)
        events, _ = await self._qa(
            monkeypatch, session, emp, "where are exits", ["Green signs [1]."], lesson_id=lesson.id
        )
        result = _done(events)["result"]
        assert result["is_from_knowledge_base"] is True and result["sources"][0]["title"] == "Open"

    async def test_what_was_sent_to_the_model_is_recorded_by_id(
        self, monkeypatch, session, organization, admin, rag
    ):
        from app.ai.models import AiSession
        from app.events.models import OutboxEvent

        store, embedder = rag
        _patch_db(monkeypatch, session)
        emp = await _employee(session, organization)
        lesson, version = await _lesson(session, organization, admin)
        await _assign(session, organization, admin, emp, lesson, version)
        events, _ = await self._qa(
            monkeypatch, session, emp, "exits", ["Green [1]."], lesson_id=lesson.id
        )
        row = await session.get(AiSession, uuid.UUID(_done(events)["session_id"]))
        assert row.sources == [str(lesson.id)]
        completed = (
            await session.execute(
                select(OutboxEvent).where(
                    OutboxEvent.event_type == "ai.session.completed",
                    OutboxEvent.aggregate_id == row.id,
                )
            )
        ).scalar_one()
        assert completed.payload["source_lessons"] == [str(lesson.id)]
        assert "Green" not in json.dumps(completed.payload)  # ids only, never text
