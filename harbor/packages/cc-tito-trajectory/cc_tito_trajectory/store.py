"""The shared CUA trajectory store and JSONL export implementation."""

import json
import uuid
import logging
from datetime import datetime
from typing import List, Dict, Any, Optional

from .messages import message_content_to_prefix_str, messages_match_for_prefix

logger = logging.getLogger(__name__)


def _count_segments(arr):
    if not arr:
        return 0
    count = 1
    for i in range(1, len(arr)):
        if arr[i] != arr[i - 1]:
            count += 1
    return count


def _append_routed_experts_ref(
    current: Optional[Dict[str, Any]],
    update: Dict[str, Any],
) -> Dict[str, Any]:
    """Append one request's chained ref to the agent's cross-request ref."""
    if current is None:
        return update
    if current["key_prefix"] != update["key_prefix"]:
        raise ValueError(
            "Cannot append routed-experts refs with different key prefixes"
        )
    return {
        **current,
        "shape": list(update["shape"]),
        "parts": [*current["parts"], *update["parts"]],
    }


class AgentTrajectory:
    def __init__(
        self, agent_id: str = None, input_tools: Optional[List[Dict[str, Any]]] = None
    ):
        self.agent_id = agent_id or str(uuid.uuid4())
        self.messages: List[
            Dict[str, Any]
        ] = []  # Full conversation history (OpenAI format)
        self.prompt_token_ids: List[int] = []  # Per-turn input token IDs
        self.response_token_ids: List[int] = []  # Per-turn output token IDs
        self.response_mask: List[int] = []
        self.response_logprobs: List[float] = []  # Per-token log probabilities
        self.routed_experts_ref: Optional[Dict[str, Any]] = None
        self.image_data: List[str] = []
        self.multimodal_feature_records: Optional[Dict[str, Any]] = None
        self.token_usage_list = []
        self.sglang_request_metrics: List[Dict[str, Any]] = []

        self.create_time = datetime.now().isoformat()
        self.update_time = ""
        self.finish_time = ""
        self.tools = input_tools
        self.is_fresh = True

        # Bypass mode stashes the reconstructed assistant response here instead of
        # appending it to the matchable `messages` (LiteLLM may rewrite it before
        # the client sees it). It is folded back in only at JSONL export time.
        self.pending_response: Optional[Dict[str, Any]] = None

    def matches_prefix(self, incoming_messages: List[Dict[str, Any]]) -> bool:
        """Return True if self.messages is a non-empty prefix of incoming_messages.

        Matching keeps the historical role/content-only semantics.
        """
        if not self.messages:
            logger.info(
                "PREFIX_CHECK agent=%s: no stored messages, skip", self.agent_id[:8]
            )
            return False
        if len(self.messages) > len(incoming_messages):
            logger.info(
                "PREFIX_CHECK agent=%s: stored=%d > incoming=%d, skip",
                self.agent_id[:8],
                len(self.messages),
                len(incoming_messages),
            )
            return False

        for i, (stored, incoming) in enumerate(zip(self.messages, incoming_messages)):
            if not messages_match_for_prefix(stored, incoming):
                s_role = stored.get("role", "")
                i_role = incoming.get("role", "")
                if s_role != i_role:
                    logger.info(
                        "PREFIX_CHECK agent=%s: msg[%d] role mismatch stored=%s incoming=%s",
                        self.agent_id[:8],
                        i,
                        s_role,
                        i_role,
                    )
                else:
                    s_content = message_content_to_prefix_str(stored.get("content"))
                    i_content = message_content_to_prefix_str(incoming.get("content"))
                    diff_pos = next(
                        (
                            j
                            for j in range(min(len(s_content), len(i_content)))
                            if s_content[j] != i_content[j]
                        ),
                        min(len(s_content), len(i_content)),
                    )
                    window = 80
                    logger.info(
                        "PREFIX_CHECK agent=%s: msg[%d] content mismatch at char %d "
                        "(stored_len=%d, incoming_len=%d). "
                        "stored[%d:%d]=%s incoming[%d:%d]=%s",
                        self.agent_id[:8],
                        i,
                        diff_pos,
                        len(s_content),
                        len(i_content),
                        max(0, diff_pos - window),
                        diff_pos + window,
                        repr(s_content[max(0, diff_pos - window) : diff_pos + window]),
                        max(0, diff_pos - window),
                        diff_pos + window,
                        repr(i_content[max(0, diff_pos - window) : diff_pos + window]),
                    )
                return False
        logger.info(
            "PREFIX_CHECK agent=%s: MATCH (stored=%d, incoming=%d)",
            self.agent_id[:8],
            len(self.messages),
            len(incoming_messages),
        )
        return True

    def append_turn(
        self,
        full_messages: List[Dict[str, Any]],
        response_message: Dict[str, Any],
        input_ids: List[int],
        output_ids: List[int],
        tool_ids: List[int] = [],
        tokenizer=None,
        output_logprobs: Optional[List[float]] = None,
        routed_experts_ref: Optional[Dict[str, Any]] = None,
        image_data: Optional[List[str]] = None,
        multimodal_feature_records: Optional[Dict[str, Any]] = None,
        token_usage: Optional[Dict[str, Any]] = None,
        request_metadata: Optional[Dict[str, Any]] = None,
    ):
        """Append a new turn: update messages to full history + response, record token IDs."""
        if routed_experts_ref is not None:
            self.routed_experts_ref = _append_routed_experts_ref(
                self.routed_experts_ref,
                routed_experts_ref,
            )

        if self.prompt_token_ids and tool_ids:
            # Tool tokens do not have token mismatch issue
            self.response_token_ids.extend(tool_ids)
            self.response_mask.extend([1] * len(tool_ids))
            self.response_logprobs.extend([0.0] * len(tool_ids))
        else:
            self.prompt_token_ids.extend(input_ids)

        full_messages_list = list(full_messages)
        self.messages = (
            self.messages
            + full_messages_list[len(self.messages) :]
            + [response_message]
        )
        # self.validate_messages()

        if token_usage:
            self.token_usage_list.append(token_usage)

        self.response_token_ids.extend(output_ids)
        self.response_mask.extend([0] * len(output_ids))
        self.response_logprobs.extend(
            output_logprobs if output_logprobs else [0.0] * len(output_ids)
        )
        if image_data is not None:
            self.image_data = list(image_data)
        if multimodal_feature_records is not None:
            self.multimodal_feature_records = dict(multimodal_feature_records)
        if request_metadata:
            metric = dict(request_metadata)
            metric.setdefault(
                "request_index_in_sample", len(self.sglang_request_metrics)
            )
            self.sglang_request_metrics.append(metric)
        self.update_time = datetime.now().isoformat()
        self.is_fresh = False

    def validate_messages(self):
        out = []
        for i, msg in enumerate(self.messages):
            role = msg.get("role", "")
            if role != "user":
                out.append(msg)
                continue

            content = msg.get("content", [])
            if isinstance(content, list):
                if len(out) > 0 and out[-1].get("role", "") == "user":
                    out[-1]["content"] += content
                else:
                    out.append(msg)
            elif isinstance(content, str):
                msg["content"] = [{"type": "text", "text": content}]
                if len(out) > 0 and out[-1].get("role", "") == "user":
                    out[-1]["content"] += msg["content"]
                else:
                    out.append(msg)
            else:
                logger.error(
                    f"Invalid input content type: {type(content)=} -- {content=}"
                )
        self.messages = out

    def to_sample_dict(self) -> Dict[str, Any]:
        """Return Slime Sample training data.

        Flips response_mask (0=model, 1=tool) to loss_mask (1=model, 0=tool).
        """
        loss_mask = [1 - m for m in self.response_mask]
        tokens = self.prompt_token_ids + self.response_token_ids
        ret = {
            "tokens": tokens,
            "response_length": len(self.response_token_ids),
            "loss_mask": loss_mask,
            "rollout_log_probs": list(self.response_logprobs),
        }
        if self.sglang_request_metrics:
            request_metrics = [
                {
                    **metric,
                    "request_index_in_sample": metric.get(
                        "request_index_in_sample", idx
                    ),
                }
                for idx, metric in enumerate(self.sglang_request_metrics)
            ]
            # Keep aggregate/selection rows compact. Detailed scheduler timing can
            # contain many decode segments and is already retained in lifecycle.
            selected_metrics = [
                {key: value for key, value in metric.items() if key != "timing"}
                for metric in request_metrics
            ]
            ret["metadata"] = {
                "num_sglang_requests": len(request_metrics),
                "sglang_request_selected": selected_metrics,
                "sglang_request_lifecycle": [
                    dict(metric) for metric in request_metrics
                ],
            }
        if self.routed_experts_ref is not None:
            shape = self.routed_experts_ref.get("shape")
            if not shape:
                raise ValueError(
                    f"Invalid routed_experts_storage_ref for agent={self.agent_id}: missing shape"
                )
            routed_tokens = int(shape[0])
            expected_tokens = len(tokens) - 1
            if routed_tokens != expected_tokens:
                raise ValueError(
                    "Invalid routed_experts_storage_ref shape for "
                    f"agent={self.agent_id}: routed_tokens={routed_tokens} "
                    f"expected={expected_tokens} total_tokens={len(tokens)}"
                )
            ret["routed_experts_storage_ref"] = self.routed_experts_ref
        if self.image_data:
            feature_records = (self.multimodal_feature_records or {}).get("image_data")
            if not isinstance(feature_records, list) or len(feature_records) != len(
                self.image_data
            ):
                raise ValueError(
                    "Invalid multimodal_feature_records for "
                    f"agent={self.agent_id}: images={len(self.image_data)} "
                    f"records={len(feature_records) if isinstance(feature_records, list) else 0}"
                )
            ret["multimodal_train_inputs"] = {
                "image_data": list(self.image_data),
                "image_feature_records": list(feature_records),
            }
        return ret

    def to_jsonl_dict(self) -> Dict[str, Any]:
        """For JSONL export: agent_id + messages only, no token IDs."""
        self.finish_time = datetime.now().isoformat()
        # Fold the bypass-mode response back in for export without mutating the
        # matchable `messages` used for multi-turn prefix matching.
        export_messages = self.messages
        if self.pending_response is not None:
            export_messages = list(self.messages) + [self.pending_response]

        if self.prompt_token_ids and self.response_token_ids:
            num_turns = _count_segments(self.response_mask)
            retdata = {
                "agent_id": self.agent_id,
                "messages": export_messages,
                "metadata": {
                    "num_turns": num_turns,
                    "total_prompt_tokens": len(self.prompt_token_ids),
                    "total_obs_tokens": sum(self.response_mask),
                    "total_resp_tokens": len(self.response_token_ids)
                    - sum(self.response_mask),
                    "total_agent_tokens": len(self.response_token_ids),
                    "total_tokens": len(self.prompt_token_ids)
                    + len(self.response_token_ids),
                    "num_sglang_requests": len(self.sglang_request_metrics),
                    "create_time": self.create_time,
                    "update_time": self.update_time,
                    "finish_time": self.finish_time,
                },
            }
        elif self.token_usage_list:
            num_turns = len(
                [u for u in export_messages if u.get("role", "") == "assistant"]
            )
            total_prompt_tokens = max(
                [u.get("prompt_tokens", 0) for u in self.token_usage_list]
            )
            total_completion_tokens = sum(
                [u.get("completion_tokens", 0) for u in self.token_usage_list]
            )
            total_tokens = self.token_usage_list[-1].get("total_tokens", 0)
            retdata = {
                "agent_id": self.agent_id,
                "messages": export_messages,
                "metadata": {
                    "num_turns": num_turns,
                    "total_prompt_tokens": total_prompt_tokens,
                    "total_completion_tokens": total_completion_tokens,
                    "total_tokens": total_tokens,
                    "create_time": self.create_time,
                    "update_time": self.update_time,
                    "finish_time": self.finish_time,
                },
            }
        else:
            num_turns = len(
                [u for u in export_messages if u.get("role", "") == "assistant"]
            )
            retdata = {
                "agent_id": self.agent_id,
                "messages": export_messages,
                "metadata": {
                    "num_turns": num_turns,
                    "create_time": self.create_time,
                    "update_time": self.update_time,
                    "finish_time": self.finish_time,
                },
            }

        if self.tools:
            retdata["tools"] = self.tools
        self.is_fresh = False
        return retdata

    def to_parquet_dict(self, tokenizer=None) -> Dict[str, Any]:
        """For parquet export: agent_id + messages + token IDs (as JSON strings)."""
        retdata = {
            "agent_id": self.agent_id,
            "prompt_token_ids": self.prompt_token_ids,
            "response_token_ids": self.response_token_ids,
            "response_mask": self.response_mask,
        }
        if tokenizer:
            prompt_text = tokenizer.decode(
                self.prompt_token_ids, skip_special_tokens=False
            )
            response_text = tokenizer.decode(
                self.response_token_ids, skip_special_tokens=False
            )
            retdata["prompt_text"] = prompt_text
            retdata["response_text"] = response_text
        self.is_fresh = False
        return retdata


class TrajectoryStore:
    def __init__(self, traj_id: str = None):
        self.traj_id = traj_id or str(uuid.uuid4())
        self.agents: List[AgentTrajectory] = []
        self._active_agent_request_ids: Dict[str, str] = {}
        self._active_agent_request_counts: Dict[str, int] = {}

    def begin_active_agent_request(self, request_id: str, agent_id: str) -> None:
        old_agent_id = self._active_agent_request_ids.get(request_id)
        if old_agent_id == agent_id:
            return
        if old_agent_id is not None:
            self._decrement_active_agent_request(old_agent_id)
        self._active_agent_request_ids[request_id] = agent_id
        self._active_agent_request_counts[agent_id] = (
            self._active_agent_request_counts.get(agent_id, 0) + 1
        )

    def clear_active_agent_request(self, request_id: str) -> None:
        agent_id = self._active_agent_request_ids.pop(request_id, None)
        if agent_id is not None:
            self._decrement_active_agent_request(agent_id)

    def has_active_agent_request(self, agent_id: str) -> bool:
        return self._active_agent_request_counts.get(agent_id, 0) > 0

    def _decrement_active_agent_request(self, agent_id: str) -> None:
        count = self._active_agent_request_counts.get(agent_id, 0)
        if count <= 1:
            self._active_agent_request_counts.pop(agent_id, None)
        else:
            self._active_agent_request_counts[agent_id] = count - 1

    def find_or_create_agent(
        self,
        incoming_messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        agent_id: Optional[str] = None,
        force_new_agent: bool = False,
    ) -> AgentTrajectory:
        """Find a matching agent, or create one with an optional preselected id."""
        incoming_roles = [m.get("role", "?") for m in incoming_messages]
        logger.info(
            "FIND_AGENT traj=%s: incoming %d msgs, roles=%s, existing_agents=%d",
            self.traj_id[:8],
            len(incoming_messages),
            incoming_roles,
            len(self.agents),
        )
        if not force_new_agent:
            for agent in self.agents:
                if agent.matches_prefix(incoming_messages):
                    return agent

        new_agent = AgentTrajectory(agent_id=agent_id, input_tools=tools)
        self.agents.append(new_agent)
        logger.info(
            "traj %s: created new agent %s (total agents: %d)",
            self.traj_id,
            new_agent.agent_id,
            len(self.agents),
        )
        return new_agent

    def get_agent(
        self,
        incoming_messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> AgentTrajectory:
        """Find an agent whose messages are a prefix of incoming_messages, or create a new one."""
        for agent in self.agents:
            if agent.matches_prefix(incoming_messages):
                return agent
        return None

    def save_jsonl(self, path: str):
        """Export to JSONL: one line per agent, messages only, ordered."""
        with open(path, "w", encoding="utf-8") as f:
            for agent in self.agents:
                f.write(json.dumps(agent.to_jsonl_dict(), ensure_ascii=False) + "\n")

    def save_parquet(self, path: str, tokenizer=None):
        """Export to parquet: one row per agent, with messages and token IDs, ordered."""
        import pandas as pd

        rows = [agent.to_parquet_dict(tokenizer) for agent in self.agents]
        if rows:
            df = pd.DataFrame(rows)
            df.to_parquet(path, index=False)
