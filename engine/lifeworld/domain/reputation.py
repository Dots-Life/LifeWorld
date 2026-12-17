"""Reviews, social posts, complaints, and aggregate reputation."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from ..core.base_system import BaseSystem
from ..core.business_truth import (
    BusinessProjection,
    BusinessRecordContract,
    scalar_field,
    STATELESS_LIFECYCLE,
)
from ..core.events import CATEGORY_SYSTEM, Event
from ..kernel import CommandPlan, CommandRejected


class ReputationSystem(BaseSystem):
    """Single authority for entity reputation and user-generated social proof."""

    name = "reputation"
    business_records = (
        BusinessRecordContract(
            "reputation.post",
            "post_id",
            (
                scalar_field("post_id", "scalar.identifier"),
                scalar_field("topic", "scalar.text"),
            ),
            STATELESS_LIFECYCLE,
            (
                BusinessProjection(
                    "reputation.posts.search", "posts[]", ("post_id", "topic")
                ),
            ),
        ),
    )

    def __init__(self, ctx):
        super().__init__(ctx)
        self.reviews: dict[str, dict[str, Any]] = {}
        self.posts: dict[str, dict[str, Any]] = {}
        self._post_id = 0

    def register(self) -> None:
        self.ctx.bus.subscribe(
            "ReputationReviewSubmitted",
            self._on_review,
            subscriber_name=self.name,
            priority=20,
        )
        registry = self.ctx.kernel.registry
        registry.register_command("reputation.review.submit", self._plan_submit)
        registry.register_query("reputation.entity.read", self._query_entity)
        registry.register_query("reputation.reviews.search", self._query_reviews)
        registry.register_query("reputation.posts.search", self._query_posts)
        registry.register_query("reputation.post.read", self._query_post)

    def add_review(
        self,
        review_id: str,
        entity_ref: str,
        author_ref: str,
        rating: float,
        content: str,
        *,
        kind: str = "review",
        verified: bool = False,
        attributes: dict[str, Any] | None = None,
    ) -> None:
        self.reviews[review_id] = {
            "review_id": review_id,
            "entity_ref": entity_ref,
            "author_ref": author_ref,
            "rating": max(1.0, min(5.0, float(rating))),
            "content": content,
            "kind": kind,
            "verified": bool(verified),
            "attributes": deepcopy(attributes or {}),
            "created_at": self.ctx.clock.iso(),
        }

    def add_post(
        self,
        author: str,
        topic: str,
        content: str,
        tags: list[str] | None = None,
        images: list[str] | None = None,
        credibility_score: float = 0.8,
        kind: str = "note",
        likes: int = 0,
    ) -> dict[str, Any]:
        self._post_id += 1
        post = {
            "post_id": f"post_{self._post_id}",
            "author": author,
            "topic": topic,
            "content": content,
            "tags": list(tags or []),
            "images": list(images or []),
            "likes": int(likes),
            "credibility_score": float(credibility_score),
            "kind": kind,
            "at": self.ctx.clock.iso(),
        }
        self.posts[post["post_id"]] = post
        return post

    def search(self, topic: str, top_n: int = 10) -> list[dict[str, Any]]:
        hits = [
            post
            for post in self.posts.values()
            if (
                topic in post["topic"]
                or topic in post["tags"]
                or topic in post["content"]
            )
        ]
        return deepcopy(
            sorted(hits, key=lambda post: post["likes"], reverse=True)[:top_n]
        )

    def get_reviews(self, entity_topic: str, top_n: int = 5) -> list[dict[str, Any]]:
        social = self.search(entity_topic, top_n=top_n)
        if social:
            return social
        rows = [
            review
            for review in self.reviews.values()
            if review["entity_ref"] == entity_topic
        ]
        return deepcopy(rows[:top_n])

    def _plan_submit(self, command):
        payload = command.payload
        entity_ref = str(payload.get("entity_ref", "")).strip()
        content = str(payload.get("content", "")).strip()
        rating = float(payload.get("rating", 0))
        if not entity_ref or not content or not 1 <= rating <= 5:
            raise CommandRejected(
                "invalid_review", "entity, 1-5 rating, and content are required"
            )
        review_id = str(payload.get("review_id") or f"review-{command.command_id[:12]}")
        if review_id in self.reviews or review_id in self.posts:
            raise CommandRejected(
                "review_id_conflict", "review identity already exists"
            )
        value = {
            **dict(payload),
            "review_id": review_id,
            "entity_ref": entity_ref,
            "author_ref": command.actor_ref,
        }
        return CommandPlan(
            {"review_id": review_id, "status": "published"},
            (
                Event(
                    "ReputationReviewSubmitted",
                    value,
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(
                f"reputation:{entity_ref}",
                f"review:{review_id}",
                f"post:{review_id}",
            ),
        )

    def _on_review(self, event):
        payload = event.payload
        self.add_review(
            str(payload["review_id"]),
            str(payload["entity_ref"]),
            str(payload["author_ref"]),
            float(payload["rating"]),
            str(payload["content"]),
            kind=str(payload.get("kind", "review")),
            verified=bool(payload.get("verified", False)),
            attributes=dict(payload.get("attributes") or {}),
        )

        review_id = str(payload["review_id"])
        self.posts[review_id] = {
            "post_id": review_id,
            "review_id": review_id,
            "author": str(payload["author_ref"]),
            "topic": str(payload["entity_ref"]),
            "content": str(payload["content"]),
            "rating": float(payload["rating"]),
            "tags": [],
            "images": [],
            "likes": 0,
            "kind": str(payload.get("kind", "review")),
            "at": self.ctx.clock.iso(),
        }

    def summary(self, entity_ref):
        rows = [
            review
            for review in self.reviews.values()
            if review["entity_ref"] == entity_ref
        ]
        if not rows:
            return {"entity_ref": entity_ref, "rating": None, "review_count": 0}
        weighted = [
            (review["rating"], 1.25 if review["verified"] else 1.0) for review in rows
        ]
        return {
            "entity_ref": entity_ref,
            "rating": round(
                sum(rating * weight for rating, weight in weighted)
                / sum(weight for _, weight in weighted),
                2,
            ),
            "review_count": len(rows),
            "complaint_count": sum(review["kind"] == "complaint" for review in rows),
        }

    def _query_entity(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref, constraints
        return self.summary(str(payload.get("entity_ref", "")))

    def _query_reviews(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref, constraints
        entity_ref = str(payload.get("entity_ref", ""))
        return {
            "reviews": [
                deepcopy(review)
                for review in self.reviews.values()
                if not entity_ref or review["entity_ref"] == entity_ref
            ]
        }

    def _query_post(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref, constraints
        post = self.posts.get(str(payload.get("post_id", "")))
        return {"post": deepcopy(post) if post else None}

    def _query_posts(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref, constraints
        return {
            "posts": self.search(
                str(payload.get("topic", "")),
                max(1, min(100, int(payload.get("limit", 10)))),
            )
        }

    def snapshot(self):
        return {
            "reviews": deepcopy(self.reviews),
            "posts": deepcopy(self.posts),
            "post_id": self._post_id,
        }

    def restore(self, state):
        self.reviews = deepcopy(state.get("reviews", {}))
        self.posts = deepcopy(state.get("posts", {}))
        self._post_id = int(state.get("post_id", 0))
