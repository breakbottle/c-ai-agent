"""Root agent bootstrap."""

import gc
import hashlib
import json
import re
import subprocess
from datetime import UTC, datetime
from typing import Any
from urllib import error, request
from uuid import uuid4

from controller.agent_entry import start as start_agent_entry
from controller.controller import BaseController
from controller.runtime_reconcile import RuntimeReconciler

class Agent:
    """Thin runtime shell that delegates initialization to the controller."""

    def __init__(self, controller: BaseController | None = None) -> None:
        self.controller = controller or BaseController()
        self.runtime_context: dict[str, Any] | None = None
        self.prompt_instructions: dict[str, str | None] = {}
        self.runtime_log_path = self.controller.root_path / "controller" / "runtime.jsonl"
        self.run_id: str | None = None
        self.known_file_paths: set[str] = set()
        self.known_file_records: dict[str, dict[str, Any]] = {}
        self.read_file_paths: set[str] = set()
        self.inspected_mcp_servers: set[str] = set()
        self.mcp_tool_cache: dict[str, list[dict[str, Any]]] = {}
        self.should_reconcile = True
        self.model_used_in_run = False

    def init(self) -> dict[str, Any]:
        """Initialize the agent by delegating context assembly to the controller."""
        self.runtime_context = self.controller.init()
        self.prompt_instructions = self.controller.load_prompt_instructions(self.controller.load_config())
        self._prime_known_file_paths()
        return self.runtime_context

    def startup(self) -> str:
        """Build the full ordered prompt payload for debugging or direct model use."""
        if self.runtime_context is None:
            self.init()
        return start_agent_entry(self.runtime_context or {}, self.prompt_instructions)

    def invoke_model(self, prompt: str) -> str:
        """Send the prepared prompt to the selected configured model."""
        if self.runtime_context is None:
            self.init()

        model_config = self.controller.load_config().get("model", {})
        provider = model_config.get("provider")
        endpoint = model_config.get("endpoint")
        selection = model_config.get("selection")

        if provider != "ollama":
            response = f"Model provider `{provider}` is not supported yet."
            self._log_model_event("error", selection, provider, endpoint, prompt, response)
            return response

        if not endpoint or not selection:
            response = "Model endpoint or selection is not configured."
            self._log_model_event("error", selection, provider, endpoint, prompt, response)
            return response

        self.model_used_in_run = True
        payload = {
            "model": selection,
            "prompt": prompt,
            "stream": False,
        }

        body = json.dumps(payload).encode("utf-8")
        http_request = request.Request(
            endpoint,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )

        try:
            with request.urlopen(http_request, timeout=120) as response:
                data = json.loads(response.read().decode("utf-8"))
        except error.URLError as exc:
            reason = getattr(exc, "reason", exc)
            response_text = (
                "Unable to reach the configured local model endpoint. "
                f"Start the model service and retry. Details: {reason}"
            )
            self._log_model_event("error", selection, provider, endpoint, prompt, response_text)
            return response_text
        except TimeoutError:
            response_text = "The model request timed out before a response was returned."
            self._log_model_event("error", selection, provider, endpoint, prompt, response_text)
            return response_text

        response_text = data.get("response", "").strip() or "The model returned an empty response."
        self._log_model_event("success", selection, provider, endpoint, prompt, response_text)
        return response_text

    def run(self, max_turns: int = 4) -> str:
        """Run the controller-owned workflow for each active task snapshot."""
        if self.runtime_context is None:
            self.init()

        active_tasks = self._extract_active_task_requests()
        if not active_tasks:
            idle_message = "No active task is available right now."
            self.should_reconcile = False
            self.run_id = uuid4().hex
            self.model_used_in_run = False
            self._log_runtime_event(
                {
                    "event": "run_start",
                    "status": "success",
                    "task_request": None,
                    "max_turns": 0,
                    "workflow": "idle_no_active_task",
                }
            )
            self._log_runtime_event(
                {
                    "event": "run_complete",
                    "status": "success",
                    "turn": 0,
                    "resolved": False,
                    "reason": "no_active_task",
                    "task_request": None,
                    "final_response": idle_message,
                }
            )
            return idle_message

        task_responses: list[str] = []
        total_tasks = len(active_tasks)
        self.model_used_in_run = False
        for index, task_request in enumerate(active_tasks, start=1):
            if self.runtime_context is None:
                self.init()
            self._focus_runtime_on_task(task_request)
            response = self._run_single_task_workflow(task_request, max_turns)
            if total_tasks > 1:
                task_responses.append(f"Task {index}: {task_request}\n{response}")
            else:
                task_responses.append(response)
            if index < total_tasks:
                self._prepare_next_task_workflow()

        return "\n\n".join(task_responses)

    def _run_single_task_workflow(self, task_request: str, max_turns: int) -> str:
        self.run_id = uuid4().hex
        self.should_reconcile = True
        self._prime_known_file_paths()
        self._log_runtime_event(
            {
                "event": "run_start",
                "status": "success",
                "task_request": task_request,
                "max_turns": max_turns,
                "workflow": "controller_micro_runs",
            }
        )

        question_context = self._run_question_normalizer(task_request)
        task_policy = self._task_policy_for_question(question_context["question"])
        evidence = self._build_initial_evidence()
        candidate_answer = self._run_candidate_answer(question_context, evidence)
        action_history: list[dict[str, Any]] = []
        latest_answer_state: dict[str, Any] = {
            "answered": False,
            "blocker": "a grounded answer has not been produced yet",
            "follow_up_question": question_context["question"],
            "candidate_answer": candidate_answer.get("candidate_answer", ""),
        }

        initial_answer = self._attempt_grounded_answer(
            question_context,
            candidate_answer,
            evidence,
            action_turn=0,
        )
        if initial_answer.get("answered") is True:
            final_response = self._format_resolved_answer(initial_answer)
            self._log_runtime_event(
                {
                    "event": "run_complete",
                    "status": "success",
                    "turn": 0,
                    "resolved": True,
                    "reason": "task_completed",
                    "task_request": task_request,
                    "validation_state": initial_answer.get("validation_state", "supported"),
                    "validation_gap": initial_answer.get("validation_gap", ""),
                    "final_response": final_response,
                }
            )
            return final_response
        latest_answer_state = initial_answer

        executed_turns = 0
        for action_turn in range(1, max_turns + 1):
            action, selection_reason = self._select_next_action(
                question_context=question_context,
                candidate_answer=candidate_answer,
                evidence=evidence,
                action_history=action_history,
                latest_answer_state=latest_answer_state,
                action_turn=action_turn,
            )
            if action is None:
                blocker = selection_reason or latest_answer_state.get(
                    "blocker",
                    "no additional grounded controller action was available",
                )
                latest_answer_state = {
                    "answered": False,
                    "blocker": blocker,
                    "follow_up_question": latest_answer_state.get("follow_up_question")
                    or question_context["question"],
                    "candidate_answer": latest_answer_state.get("candidate_answer")
                    or candidate_answer.get("candidate_answer", ""),
                }
                break

            action_results = self._execute_actions([action], action_turn)
            executed_turns = action_turn
            self._record_execution_state(action_results)
            evidence = self._append_action_evidence(evidence, action_results)
            action_history.append(
                {
                    "turn": action_turn,
                    "action": action,
                    "selection_reason": selection_reason,
                    "results": action_results,
                }
            )

            latest_answer_state = self._attempt_grounded_answer(
                question_context=question_context,
                candidate_answer=candidate_answer,
                evidence=evidence,
                action_turn=action_turn,
            )
            if latest_answer_state.get("answered") is True:
                final_response = self._format_resolved_answer(latest_answer_state)
                self._log_runtime_event(
                    {
                        "event": "run_complete",
                        "status": "success",
                        "turn": action_turn,
                        "resolved": True,
                        "reason": "task_completed",
                        "task_request": task_request,
                        "validation_state": latest_answer_state.get("validation_state", "supported"),
                        "validation_gap": latest_answer_state.get("validation_gap", ""),
                        "final_response": final_response,
                    }
                )
                return final_response

        turns_used = executed_turns if executed_turns > 0 else 0
        unresolved_message = self._build_unresolved_exit_message(
            turns=turns_used,
            blocker=str(
                latest_answer_state.get("blocker")
                or "all available grounded controller actions were exhausted before a final answer was verified"
            ),
            follow_up_question=str(
                latest_answer_state.get("follow_up_question") or question_context["question"]
            ),
            candidate_answer=str(latest_answer_state.get("candidate_answer") or ""),
        )
        self._log_runtime_event(
                {
                    "event": "run_complete",
                    "status": "warning",
                    "turn": turns_used,
                    "resolved": False,
                    "reason": "workflow_exhausted",
                    "task_request": task_request,
                    "blocker": str(
                        latest_answer_state.get("blocker")
                        or "all available grounded controller actions were exhausted before a final answer was verified"
                    ),
                    "follow_up_question": str(
                        latest_answer_state.get("follow_up_question") or question_context["question"]
                    ),
                    "candidate_answer": str(latest_answer_state.get("candidate_answer") or ""),
                    "final_response": unresolved_message,
                }
        )
        return unresolved_message

    def _prepare_next_task_workflow(self) -> None:
        self._reconcile_runtime_to_memory()
        self.runtime_context = self.controller.init()
        self._prime_known_file_paths()
        self.run_id = None
        self.should_reconcile = True
        self.inspected_mcp_servers = set()

    def cleanup(self) -> None:
        """Release request-scoped runtime data before process exit."""
        if self.model_used_in_run:
            self._cleanup_model_runtime()
        self._reconcile_runtime_to_memory()
        self.runtime_context = None
        self.prompt_instructions = {}
        self.run_id = None
        self.known_file_paths = set()
        self.known_file_records = {}
        self.read_file_paths = set()
        self.inspected_mcp_servers = set()
        self.mcp_tool_cache = {}
        self.should_reconcile = True
        self.model_used_in_run = False
        gc.collect()

    def _run_question_normalizer(self, task_request: str) -> dict[str, str]:
        existing_questions = self._existing_unresolved_questions()
        original_request_question = self._build_follow_up_question(task_request)
        schema = {
            "question": "string ending with ?",
            "success_criteria": "string",
            "evidence_needed": "string",
        }
        payload = self._run_json_step(
            step_name="question_normalizer",
            instruction_key="question_normalizer_instructions",
            schema=schema,
            context={
                "task_request": task_request,
                "existing_unresolved_questions": existing_questions,
            },
            validator=self._validate_question_normalizer_output,
            fallback={
                "question": original_request_question,
                "success_criteria": f"Find a grounded answer to: {task_request}",
                "evidence_needed": "Use controller-visible evidence and tool results only.",
            },
        )
        normalized_question = self._preserve_question_target(task_request, payload["question"].strip())
        return {
            "question": normalized_question,
            "success_criteria": payload["success_criteria"].strip(),
            "evidence_needed": payload["evidence_needed"].strip(),
            "original_request_question": original_request_question,
        }

    def _run_candidate_answer(
        self,
        question_context: dict[str, str],
        evidence: list[dict[str, Any]],
    ) -> dict[str, Any]:
        schema = {
            "candidate_answer": "string",
            "confidence": "low|medium|high",
            "claims_to_validate": "array of strings",
            "knowledge_gaps": "array of strings",
        }
        return self._run_json_step(
            step_name="candidate_answer",
            instruction_key="candidate_answer_instructions",
            schema=schema,
            context={
                "question": question_context["question"],
                "success_criteria": question_context["success_criteria"],
                "evidence_needed": question_context["evidence_needed"],
                "task_policy": self._task_policy_for_question(question_context["question"]),
                "validation_order": self._build_validation_order(question_context["question"]),
                "evidence": self._build_evidence_snapshot(evidence),
            },
            validator=self._validate_candidate_answer_output,
            fallback={
                "candidate_answer": "",
                "confidence": "low",
                "claims_to_validate": [],
                "knowledge_gaps": [],
            },
            turn=0,
        )

    def _select_next_action(
        self,
        question_context: dict[str, str],
        candidate_answer: dict[str, Any],
        evidence: list[dict[str, Any]],
        action_history: list[dict[str, Any]],
        latest_answer_state: dict[str, Any],
        action_turn: int,
    ) -> tuple[dict[str, Any] | None, str]:
        selector_payload = self._run_action_selector(
            question_context=question_context,
            candidate_answer=candidate_answer,
            evidence=evidence,
            action_history=action_history,
            latest_answer_state=latest_answer_state,
            action_turn=action_turn,
            correction_message=None,
        )
        action = self._normalize_selector_action(selector_payload.get("action"))
        validation_message = self._validate_solver_action(action, question_context)
        if action is not None and validation_message is not None:
            selector_payload = self._run_action_selector(
                question_context=question_context,
                candidate_answer=candidate_answer,
                evidence=evidence,
                action_history=action_history,
                latest_answer_state=latest_answer_state,
                action_turn=action_turn,
                correction_message=validation_message,
            )
            action = self._normalize_selector_action(selector_payload.get("action"))
            validation_message = self._validate_solver_action(action, question_context)

        if action is not None and validation_message is None:
            return action, str(selector_payload.get("reason") or "Selected by the action selector.")

        fallback_action = self._deterministic_fallback_action(action_history, question_context)
        if fallback_action is not None:
            self._log_runtime_event(
                {
                    "event": "action_fallback",
                    "status": "warning",
                    "turn": action_turn,
                    "message": validation_message or selector_payload.get("reason"),
                    "action": fallback_action,
                }
            )
            return fallback_action, "Selected by controller fallback after the action selector could not provide a usable action."

        reason = str(
            validation_message
            or selector_payload.get("reason")
            or "No additional grounded controller action was available."
        )
        if self._is_harness_reason(reason):
            blocker = str(
                latest_answer_state.get("blocker")
                or "the available evidence is still insufficient for a grounded answer"
            )
            return None, blocker
        if any(token in reason.lower() for token in {"validated", "sufficient"}):
            blocker = str(
                latest_answer_state.get("blocker")
                or "the available evidence is still insufficient for a grounded answer"
            )
            return None, blocker
        return None, reason

    def _run_action_selector(
        self,
        question_context: dict[str, str],
        candidate_answer: dict[str, Any],
        evidence: list[dict[str, Any]],
        action_history: list[dict[str, Any]],
        latest_answer_state: dict[str, Any],
        action_turn: int,
        correction_message: str | None,
    ) -> dict[str, Any]:
        solve_capabilities = self._get_solver_capability_contracts()
        schema = {
            "needs_action": "boolean",
            "reason": "string",
            "action": {
                "capability": "string or null",
                "method": "string or null",
                "arguments": "object or null",
            },
        }
        context = {
            "question": question_context["question"],
            "success_criteria": question_context["success_criteria"],
            "evidence_needed": question_context["evidence_needed"],
            "task_policy": self._task_policy_for_question(question_context["question"]),
            "candidate_answer": candidate_answer.get("candidate_answer", ""),
            "candidate_confidence": candidate_answer.get("confidence", "low"),
            "claims_to_validate": candidate_answer.get("claims_to_validate", []),
            "knowledge_gaps": candidate_answer.get("knowledge_gaps", []),
            "current_blocker": latest_answer_state.get("blocker", ""),
            "validation_order": self._build_validation_order(question_context["question"]),
            "known_file_paths": sorted(self.known_file_paths),
            "known_file_summaries": self._known_file_summaries(),
            "unread_known_file_paths": sorted(self.known_file_paths - self.read_file_paths),
            "available_mcp_servers": self._relevant_mcp_servers(question_context["question"]),
            "cached_mcp_tool_summaries": self._cached_mcp_tool_summaries(),
            "allowed_capabilities": solve_capabilities,
            "action_history": self._compact_action_history(action_history),
            "evidence": self._build_evidence_snapshot(evidence),
        }
        if correction_message:
            context["correction_message"] = correction_message

        return self._run_json_step(
            step_name="action_selector",
            instruction_key="action_selector_instructions",
            schema=schema,
            context=context,
            validator=self._validate_action_selector_output,
            fallback={
                "needs_action": False,
                "reason": "The action selector did not produce a valid controller action.",
                "action": None,
            },
            turn=action_turn,
        )

    def _normalize_selector_action(self, action: Any) -> dict[str, Any] | None:
        if action in (None, {}):
            return None
        if not isinstance(action, dict):
            return action
        capability = action.get("capability")
        method = action.get("method")
        arguments = action.get("arguments")
        if capability in (None, "") and method in (None, "") and arguments in (None, {}, ""):
            return None
        return action

    def _attempt_grounded_answer(
        self,
        question_context: dict[str, str],
        candidate_answer: dict[str, Any],
        evidence: list[dict[str, Any]],
        action_turn: int,
    ) -> dict[str, Any]:
        evidence_snapshot = self._build_evidence_snapshot(evidence)
        synthesized = self._run_answer_synthesizer(
            question_context,
            candidate_answer,
            evidence_snapshot,
            action_turn,
        )
        if synthesized.get("can_answer") is not True:
            return {
                "answered": False,
                "blocker": synthesized.get("missing_information")
                or "the available evidence is still insufficient for a grounded answer",
                "follow_up_question": question_context["question"],
                "candidate_answer": candidate_answer.get("candidate_answer", ""),
            }

        grounding_message = self._validate_grounded_answer(
            question_context=question_context,
            synthesized=synthesized,
            evidence_snapshot=evidence_snapshot,
        )
        if grounding_message is not None:
            return {
                "answered": False,
                "blocker": grounding_message,
                "follow_up_question": question_context["question"],
                "candidate_answer": candidate_answer.get("candidate_answer", ""),
            }

        verified = self._run_answer_verifier(
            question_context,
            candidate_answer,
            evidence_snapshot,
            synthesized,
            action_turn,
        )
        verifier_outcome = self._normalized_verifier_outcome(verified)
        if verifier_outcome in {"supported", "inferred"}:
            verifier_grounding_message = self._validate_verified_answer(
                question_context=question_context,
                synthesized=synthesized,
                verified=verified,
                evidence_snapshot=evidence_snapshot,
            )
            if verifier_grounding_message is not None:
                return {
                    "answered": False,
                    "blocker": verifier_grounding_message,
                    "follow_up_question": verified.get("follow_up_question") or question_context["question"],
                    "candidate_answer": candidate_answer.get("candidate_answer", ""),
                }
            return {
                "answered": True,
                "answer": synthesized["answer"].strip(),
                "grounding": synthesized.get("grounding", "").strip(),
                "validation_state": verifier_outcome,
                "validation_gap": str(verified.get("validation_gap") or "").strip(),
            }

        return {
            "answered": False,
            "blocker": verified.get("reason")
            or "the synthesized answer was not supported by the available evidence",
            "follow_up_question": verified.get("follow_up_question") or question_context["question"],
            "candidate_answer": candidate_answer.get("candidate_answer", ""),
        }

    def _run_answer_synthesizer(
        self,
        question_context: dict[str, str],
        candidate_answer: dict[str, Any],
        evidence_snapshot: list[dict[str, Any]],
        action_turn: int,
    ) -> dict[str, Any]:
        schema = {
            "can_answer": "boolean",
            "answer": "string",
            "grounding": "string",
            "evidence_refs": "array of evidence ref strings",
            "missing_information": "string",
        }
        return self._run_json_step(
            step_name="answer_synthesizer",
            instruction_key="answer_synthesizer_instructions",
            schema=schema,
            context={
                "question": question_context["question"],
                "success_criteria": question_context["success_criteria"],
                "evidence_needed": question_context["evidence_needed"],
                "task_policy": self._task_policy_for_question(question_context["question"]),
                "candidate_answer": candidate_answer.get("candidate_answer", ""),
                "candidate_confidence": candidate_answer.get("confidence", "low"),
                "claims_to_validate": candidate_answer.get("claims_to_validate", []),
                "evidence": evidence_snapshot,
            },
            validator=self._validate_answer_synthesizer_output,
            fallback={
                "can_answer": False,
                "answer": "",
                "grounding": "",
                "evidence_refs": [],
                "missing_information": "The answer synthesizer could not produce a grounded answer from the available evidence.",
            },
            turn=action_turn,
        )

    def _run_answer_verifier(
        self,
        question_context: dict[str, str],
        candidate_answer: dict[str, Any],
        evidence_snapshot: list[dict[str, Any]],
        synthesized: dict[str, Any],
        action_turn: int,
    ) -> dict[str, Any]:
        schema = {
            "outcome": "supported|inferred|unsupported",
            "reason": "string",
            "verified_evidence_refs": "array of evidence ref strings",
            "follow_up_question": "string or empty",
            "validation_gap": "string or empty",
        }
        fallback_follow_up = question_context["question"]
        return self._run_json_step(
            step_name="answer_verifier",
            instruction_key="answer_verifier_instructions",
            schema=schema,
            context={
                "question": question_context["question"],
                "task_policy": self._task_policy_for_question(question_context["question"]),
                "candidate_answer": candidate_answer.get("candidate_answer", ""),
                "answer": synthesized["answer"],
                "grounding": synthesized.get("grounding", ""),
                "evidence_refs": synthesized.get("evidence_refs", []),
                "evidence": evidence_snapshot,
            },
            validator=self._validate_answer_verifier_output,
            fallback={
                "outcome": "unsupported",
                "reason": "The answer verifier could not confirm that the answer was grounded enough to return.",
                "verified_evidence_refs": [],
                "follow_up_question": fallback_follow_up,
                "validation_gap": "",
            },
            turn=action_turn,
        )

    def _run_json_step(
        self,
        step_name: str,
        instruction_key: str,
        schema: dict[str, Any],
        context: dict[str, Any],
        validator,
        fallback: dict[str, Any],
        turn: int | None = None,
    ) -> dict[str, Any]:
        prompt = self._build_json_step_prompt(instruction_key, schema, context)
        raw_response = self.invoke_model(prompt)
        parsed = self._coerce_json_object(raw_response)
        validation_message = validator(parsed)

        if validation_message is not None:
            repaired = self._attempt_json_repair(
                step_name=step_name,
                schema=schema,
                raw_response=raw_response,
                validation_message=validation_message,
                validator=validator,
                turn=turn,
            )
            if repaired is not None:
                parsed = repaired
                validation_message = validator(parsed)

        if validation_message is None and isinstance(parsed, dict):
            self._log_runtime_event(
                {
                    "event": step_name,
                    "status": "success",
                    "turn": turn,
                    "output_preview": self._preview_text(json.dumps(parsed)),
                }
            )
            return parsed

        self._log_runtime_event(
            {
                "event": step_name,
                "status": "warning",
                "turn": turn,
                "message": validation_message or f"{step_name} fell back to a safe default.",
                "output_preview": self._preview_text(raw_response),
            }
        )
        return fallback

    def _attempt_json_repair(
        self,
        step_name: str,
        schema: dict[str, Any],
        raw_response: str,
        validation_message: str,
        validator,
        turn: int | None = None,
    ) -> dict[str, Any] | None:
        self._log_runtime_event(
            {
                "event": "json_repair",
                "status": "info",
                "turn": turn,
                "step_name": step_name,
                "message": validation_message,
            }
        )
        repair_prompt = self._build_json_repair_prompt(step_name, schema, raw_response, validation_message)
        repaired_raw_response = self.invoke_model(repair_prompt)
        repaired = self._coerce_json_object(repaired_raw_response)
        repaired_validation = validator(repaired)
        self._log_runtime_event(
            {
                "event": "json_repair",
                "status": "success" if repaired_validation is None else "error",
                "turn": turn,
                "step_name": step_name,
                "response_preview": self._preview_text(repaired_raw_response),
            }
        )
        if repaired_validation is None and isinstance(repaired, dict):
            return repaired
        return None

    def _build_json_step_prompt(
        self,
        instruction_key: str,
        schema: dict[str, Any],
        context: dict[str, Any],
    ) -> str:
        base_instructions = (self.prompt_instructions.get("model_instructions") or "").strip()
        instructions = (self.prompt_instructions.get(instruction_key) or "").strip()
        prompt_parts = [
            base_instructions,
            instructions,
            "Return JSON only using this exact schema description:",
            json.dumps(schema, indent=2),
            "Context:",
            json.dumps(context, indent=2),
        ]
        return "\n\n".join(part for part in prompt_parts if part)

    def _build_json_repair_prompt(
        self,
        step_name: str,
        schema: dict[str, Any],
        raw_response: str,
        validation_message: str,
    ) -> str:
        instructions = (self.prompt_instructions.get("json_repair_instructions") or "").strip()
        prompt_parts = [
            instructions,
            f"Workflow step: {step_name}",
            "Repair the model output into valid JSON using this exact schema description:",
            json.dumps(schema, indent=2),
            f"Validation message: {validation_message}",
            "Original response to repair:",
            raw_response,
        ]
        return "\n\n".join(part for part in prompt_parts if part)

    def _execute_actions(self, actions: list[dict[str, Any]], turn: int) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for index, action in enumerate(actions, start=1):
            capability = action.get("capability")
            method = action.get("method")
            arguments = action.get("arguments", {})
            if arguments is None:
                arguments = {}
            if not isinstance(capability, str) or not isinstance(method, str) or not isinstance(arguments, dict):
                result = {"ok": False, "error": "Invalid action shape."}
            else:
                result = self.controller.execute_capability(capability, method, arguments)

            self._log_runtime_event(
                {
                    "event": "capability_execution",
                    "turn": turn,
                    "index": index,
                    "capability": capability,
                    "method": method,
                    "arguments": arguments,
                    "result": result,
                }
            )
            results.append({"action": action, "result": result})
        return results

    def _record_execution_state(self, action_results: list[dict[str, Any]]) -> None:
        for item in action_results:
            action = item.get("action", {})
            result = item.get("result", {})
            if result.get("ok") is not True:
                continue

            capability = action.get("capability")
            method = action.get("method")
            arguments = action.get("arguments", {})
            if capability == "file_rag" and method == "get_file_content":
                path = (result.get("file") or {}).get("path")
                if isinstance(path, str) and path.strip():
                    self.read_file_paths.add(path)
            if capability == "file_rag" and method == "list_files":
                self._update_known_file_paths_from_action_results([item])
            if capability == "mcp_client" and method == "list_tools":
                server = arguments.get("server")
                if isinstance(server, str) and server.strip():
                    self.inspected_mcp_servers.add(server)
                    tools = result.get("tools")
                    if isinstance(tools, list):
                        self.mcp_tool_cache[server] = [
                            tool for tool in tools if isinstance(tool, dict)
                        ]
            self._update_known_file_paths_from_action_results([item])

    def _build_initial_evidence(self) -> list[dict[str, Any]]:
        evidence: list[dict[str, Any]] = []
        if self.runtime_context is None:
            return evidence

        for capability in self.runtime_context.get("capabilities", []):
            if capability.get("name") != "file_rag":
                continue
            for method in capability.get("methods", []):
                if method.get("name") != "files_loaded_into_context":
                    continue
                returns = method.get("returns", {})
                files = returns.get("files", [])
                evidence.append(
                    {
                        "type": "startup_file_context",
                        "info": returns.get("info"),
                        "files": files,
                    }
                )
                for file_record in files:
                    path = file_record.get("path")
                    content = file_record.get("content")
                    if isinstance(path, str) and path.strip():
                        self.known_file_paths.add(path)
                        if isinstance(content, str) and content.strip():
                            self.read_file_paths.add(path)
        return evidence

    def _append_action_evidence(
        self,
        evidence: list[dict[str, Any]],
        action_results: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        updated = list(evidence)
        for item in action_results:
            updated.append(
                {
                    "type": "action_result",
                    "action": item.get("action"),
                    "result": item.get("result"),
                }
            )
        return updated

    def _build_evidence_snapshot(self, evidence: list[dict[str, Any]], limit: int = 12) -> list[dict[str, Any]]:
        snapshot: list[dict[str, Any]] = []
        recent_evidence = evidence[-limit:]
        for evidence_item in recent_evidence:
            if evidence_item.get("type") == "startup_file_context":
                for file_record in evidence_item.get("files", []):
                    path = file_record.get("path")
                    if not isinstance(path, str) or not path.strip():
                        continue
                    content = file_record.get("content")
                    snapshot.append(
                        {
                            "ref": f"file:{path}",
                            "type": "controller_file",
                            "path": path,
                            "name": file_record.get("name"),
                            "priority": file_record.get("priority"),
                            "summary": file_record.get("summary"),
                            "content_excerpt": self._excerpt_text(content if isinstance(content, str) else ""),
                            "has_content": isinstance(content, str) and bool(content.strip()),
                        }
                    )
                continue

            if evidence_item.get("type") == "action_result":
                action = evidence_item.get("action", {})
                result = evidence_item.get("result", {})
                capability = action.get("capability")
                method = action.get("method")
                ref = f"action:{capability}.{method}:{len(snapshot) + 1}"
                if capability == "file_rag" and method == "get_file_content" and result.get("ok") is True:
                    file_record = result.get("file", {})
                    path = file_record.get("path")
                    snapshot.append(
                        {
                            "ref": ref,
                            "type": "controller_file",
                            "path": path,
                            "name": file_record.get("name"),
                            "capability": capability,
                            "method": method,
                            "summary": file_record.get("summary"),
                            "content_excerpt": self._excerpt_text(file_record.get("content", "")),
                            "has_content": True,
                        }
                    )
                    continue
                snapshot.append(
                    {
                        "ref": ref,
                        "type": "action_result",
                        "capability": capability,
                        "method": method,
                        "ok": result.get("ok"),
                        "summary": self._result_summary(result),
                    }
                )
        return snapshot

    def _compact_action_history(self, action_history: list[dict[str, Any]]) -> list[dict[str, Any]]:
        compact: list[dict[str, Any]] = []
        for item in action_history[-10:]:
            results = item.get("results") or []
            result_summary = []
            for result_item in results:
                action = result_item.get("action", {})
                result = result_item.get("result", {})
                result_summary.append(
                    {
                        "capability": action.get("capability"),
                        "method": action.get("method"),
                        "ok": result.get("ok"),
                        "error": result.get("error"),
                    }
                )
            compact.append(
                {
                    "turn": item.get("turn"),
                    "selection_reason": item.get("selection_reason"),
                    "action": item.get("action"),
                    "results": result_summary,
                }
            )
        return compact

    def _get_solver_capability_contracts(self) -> dict[str, dict[str, Any]]:
        contracts = self.controller.get_enabled_capability_contracts()
        filtered: dict[str, dict[str, Any]] = {}
        for name, contract in contracts.items():
            if name in {"memory_manager", "hello_world"}:
                continue
            contract_copy = json.loads(json.dumps(contract))
            if name == "mcp_client":
                contract_copy["methods"] = [
                    method
                    for method in contract_copy.get("methods", [])
                    if method.get("name") == "list_tools"
                ]
                if not contract_copy["methods"]:
                    continue
            filtered[name] = contract_copy
        return filtered

    def _validate_solver_action(
        self,
        action: dict[str, Any] | None,
        question_context: dict[str, str],
    ) -> str | None:
        if action is None:
            return None
        if not isinstance(action, dict):
            return "The selected action must be an object."

        capability = action.get("capability")
        method = action.get("method")
        arguments = action.get("arguments")

        if not isinstance(capability, str) or not isinstance(method, str):
            return "The selected action must include string capability and method values."
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return "The selected action arguments must be an object."

        capability_contracts = self._get_solver_capability_contracts()
        capability_contract = capability_contracts.get(capability)
        if capability_contract is None:
            available = ", ".join(sorted(capability_contracts))
            return f"Capability `{capability}` is not allowed in the solve workflow. Use one of: {available}."

        method_contract = next(
            (
                item
                for item in capability_contract.get("methods", [])
                if isinstance(item, dict) and item.get("name") == method
            ),
            None,
        )
        if method_contract is None:
            valid_methods = ", ".join(
                item.get("name")
                for item in capability_contract.get("methods", [])
                if isinstance(item, dict) and isinstance(item.get("name"), str)
            )
            return f"Method `{capability}.{method}` is not allowed. Use one of: {valid_methods}."

        for parameter_name, parameter_spec in (method_contract.get("parameters") or {}).items():
            if not isinstance(parameter_spec, dict):
                continue
            if parameter_spec.get("required") is not True:
                continue
            value = arguments.get(parameter_name)
            if value is None or (isinstance(value, str) and not value.strip()):
                return f"`{capability}.{method}` requires parameter `{parameter_name}`."

        if capability == "file_rag" and method == "get_file_content":
            path = arguments.get("path")
            if not isinstance(path, str) or not path.strip():
                return "file_rag.get_file_content requires a non-empty path argument."
            if path not in self.known_file_paths:
                if self.known_file_paths:
                    return (
                        f"File path `{path}` is not a known discovered controller file. "
                        f"Use one of: {', '.join(sorted(self.known_file_paths))}."
                    )
                return "No controller file paths are known yet. Request file_rag.list_files first."
            if path in self.read_file_paths:
                return f"File `{path}` has already been read in this workflow. Choose a different next action."

        if capability == "mcp_client" and method == "list_tools":
            if self._is_internal_controller_question(question_context["question"]):
                return (
                    "Do not use MCP for internal controller-policy questions. "
                    "Use startup policy docs and local controller files first."
                )
            relevant_servers = set(self._relevant_mcp_servers(question_context["question"]))
            server = arguments.get("server")
            configured_servers = set(self.controller.get_configured_mcp_servers())
            if not isinstance(server, str) or not server.strip():
                return "mcp_client.list_tools requires a configured server name."
            if server not in configured_servers:
                return f"MCP server `{server}` is not configured. Use one of: {', '.join(sorted(configured_servers))}."
            if server not in relevant_servers:
                if relevant_servers:
                    return (
                        f"MCP server `{server}` is not relevant for this task. "
                        f"Use one of: {', '.join(sorted(relevant_servers))}."
                    )
                return "No configured MCP server is relevant to this task."
            if server in self.inspected_mcp_servers:
                return f"MCP server `{server}` has already been inspected in this workflow. Choose a different next action."

        return None

    def _deterministic_fallback_action(
        self,
        action_history: list[dict[str, Any]],
        question_context: dict[str, str],
    ) -> dict[str, Any] | None:
        if self._question_allows_local_file_rag(question_context["question"]):
            unread_files = self._rank_unread_file_paths(question_context["question"])
            if unread_files:
                return {
                    "capability": "file_rag",
                    "method": "get_file_content",
                    "arguments": {"path": unread_files[0]},
                }

            listed_files_already = any(
                item.get("action", {}).get("capability") == "file_rag"
                and item.get("action", {}).get("method") == "list_files"
                for item in action_history
            )
            if "file_rag" in self._get_solver_capability_contracts() and not listed_files_already:
                return {
                    "capability": "file_rag",
                    "method": "list_files",
                    "arguments": {"limit": 20},
                }

        if self._is_internal_controller_question(question_context["question"]):
            return None

        for server in self._relevant_mcp_servers(question_context["question"]):
            if server in self.inspected_mcp_servers:
                continue
            if "mcp_client" in self._get_solver_capability_contracts():
                return {
                    "capability": "mcp_client",
                    "method": "list_tools",
                    "arguments": {"server": server},
                }

        return None

    def _rank_unread_file_paths(self, question: str) -> list[str]:
        unread_files = sorted(self.known_file_paths - self.read_file_paths)
        if not unread_files:
            return []

        question_terms = set(self._significant_terms(question))

        def score(path: str) -> tuple[int, str]:
            record = self.known_file_records.get(path, {})
            haystack = " ".join(
                [
                    path.lower(),
                    str(record.get("name") or "").lower(),
                    str(record.get("summary") or "").lower(),
                ]
            )
            matches = sum(1 for term in question_terms if term in haystack)
            if "init.mcp-server-offerings" in path.lower():
                matches += 1
            return (-matches, path)

        return [path for _, path in sorted(score(path) for path in unread_files)]

    def _existing_unresolved_questions(self) -> list[str]:
        if self.runtime_context is None:
            return []
        unresolved = ((self.runtime_context.get("memory") or {}).get("unresolved")) or []
        questions: list[str] = []
        for record in unresolved:
            follow_up = record.get("follow_up")
            if not isinstance(follow_up, dict):
                continue
            question = follow_up.get("question")
            if isinstance(question, str) and question.strip():
                questions.append(question.strip())
        return questions

    def _validate_question_normalizer_output(self, payload: Any) -> str | None:
        if not isinstance(payload, dict):
            return "The question normalizer must return a JSON object."
        question = payload.get("question")
        success_criteria = payload.get("success_criteria")
        evidence_needed = payload.get("evidence_needed")
        if not isinstance(question, str) or not question.strip():
            return "The question normalizer must provide a non-empty question."
        if not question.strip().endswith("?"):
            return "The normalized question must end with a question mark."
        if question.strip().count("?") != 1:
            return "The normalized question must contain exactly one question."
        if not isinstance(success_criteria, str) or not success_criteria.strip():
            return "The question normalizer must provide non-empty success criteria."
        if not isinstance(evidence_needed, str) or not evidence_needed.strip():
            return "The question normalizer must describe the needed evidence."
        return None

    def _validate_candidate_answer_output(self, payload: Any) -> str | None:
        if not isinstance(payload, dict):
            return "The candidate answer step must return a JSON object."
        candidate_answer = payload.get("candidate_answer")
        confidence = payload.get("confidence")
        claims_to_validate = payload.get("claims_to_validate")
        knowledge_gaps = payload.get("knowledge_gaps")
        if not isinstance(candidate_answer, str):
            return "The candidate answer step must provide a candidate_answer string."
        if confidence not in {"low", "medium", "high"}:
            return "The candidate answer step confidence must be one of: low, medium, high."
        if not isinstance(claims_to_validate, list) or not all(
            isinstance(item, str) and item.strip() for item in claims_to_validate
        ):
            return "The candidate answer step must provide a claims_to_validate array of strings."
        if not isinstance(knowledge_gaps, list) or not all(
            isinstance(item, str) and item.strip() for item in knowledge_gaps
        ):
            return "The candidate answer step must provide a knowledge_gaps array of strings."
        return None

    def _validate_action_selector_output(self, payload: Any) -> str | None:
        if not isinstance(payload, dict):
            return "The action selector must return a JSON object."
        needs_action = payload.get("needs_action")
        reason = payload.get("reason")
        action = payload.get("action")
        if not isinstance(needs_action, bool):
            return "The action selector must provide a boolean needs_action value."
        if not isinstance(reason, str) or not reason.strip():
            return "The action selector must explain its choice in reason."
        if needs_action is True and not isinstance(action, dict):
            return "The action selector must provide one action object when needs_action is true."
        if needs_action is False and action not in (None, {}):
            if isinstance(action, dict):
                capability = action.get("capability")
                method = action.get("method")
                arguments = action.get("arguments")
                if capability in (None, "") and method in (None, "") and arguments in (None, {}, ""):
                    return None
            return "The action selector must not provide an action when needs_action is false."
        return None

    def _validate_answer_synthesizer_output(self, payload: Any) -> str | None:
        if not isinstance(payload, dict):
            return "The answer synthesizer must return a JSON object."
        can_answer = payload.get("can_answer")
        answer = payload.get("answer")
        grounding = payload.get("grounding")
        evidence_refs = payload.get("evidence_refs")
        missing_information = payload.get("missing_information")
        if not isinstance(can_answer, bool):
            return "The answer synthesizer must provide a boolean can_answer value."
        if not isinstance(answer, str):
            return "The answer synthesizer must provide an answer string."
        if not isinstance(grounding, str):
            return "The answer synthesizer must provide a grounding string."
        if not isinstance(evidence_refs, list):
            return "The answer synthesizer must provide an evidence_refs array."
        if not isinstance(missing_information, str):
            return "The answer synthesizer must provide a missing_information string."
        if can_answer is True and not answer.strip():
            return "When can_answer is true, the answer synthesizer must provide a non-empty answer."
        if can_answer is True:
            if not grounding.strip():
                return "When can_answer is true, the answer synthesizer must provide non-empty grounding."
            if not evidence_refs:
                return "When can_answer is true, the answer synthesizer must cite evidence_refs."
            if not all(isinstance(ref, str) and ref.strip() for ref in evidence_refs):
                return "The answer synthesizer evidence_refs must contain non-empty strings."
        return None

    def _validate_answer_verifier_output(self, payload: Any) -> str | None:
        if not isinstance(payload, dict):
            return "The answer verifier must return a JSON object."
        outcome = self._normalized_verifier_outcome(payload)
        reason = payload.get("reason")
        verified_evidence_refs = payload.get("verified_evidence_refs")
        follow_up_question = payload.get("follow_up_question")
        validation_gap = payload.get("validation_gap", "")
        if outcome is None:
            return "The answer verifier must provide outcome as supported, inferred, or unsupported."
        if not isinstance(reason, str) or not reason.strip():
            return "The answer verifier must explain its decision in reason."
        if not isinstance(verified_evidence_refs, list):
            return "The answer verifier must provide a verified_evidence_refs array."
        if not isinstance(validation_gap, str):
            return "The answer verifier validation_gap must be a string."
        if outcome == "unsupported":
            if not isinstance(follow_up_question, str) or not follow_up_question.strip():
                return "When supported is false, the answer verifier must provide a follow-up question."
            if not follow_up_question.strip().endswith("?"):
                return "The follow-up question must end with a question mark."
        if outcome in {"supported", "inferred"}:
            if not verified_evidence_refs:
                return "When supported is true, the answer verifier must provide verified_evidence_refs."
            if not all(isinstance(ref, str) and ref.strip() for ref in verified_evidence_refs):
                return "The answer verifier verified_evidence_refs must contain non-empty strings."
        return None

    def _normalized_verifier_outcome(self, payload: Any) -> str | None:
        if not isinstance(payload, dict):
            return None
        outcome = payload.get("outcome")
        if isinstance(outcome, str) and outcome in {"supported", "inferred", "unsupported"}:
            return outcome
        supported = payload.get("supported")
        if supported is True:
            return "supported"
        if supported is False:
            return "unsupported"
        return None

    def _validate_grounded_answer(
        self,
        question_context: dict[str, str],
        synthesized: dict[str, Any],
        evidence_snapshot: list[dict[str, Any]],
    ) -> str | None:
        cited_items = self._resolve_evidence_refs(
            evidence_snapshot,
            synthesized.get("evidence_refs", []),
        )
        if not cited_items:
            return "The synthesized answer did not cite usable evidence from the workflow."

        evidence_text = self._combine_evidence_text(cited_items)
        question_terms = self._significant_terms(question_context["question"])
        if question_terms:
            matched_question_terms = [term for term in question_terms if term in evidence_text]
            if len(matched_question_terms) < min(2, len(question_terms)):
                return "The cited evidence does not contain enough of the task's key terms to support the answer."

        answer_shape_message = self._validate_answer_shape(
            question_context["question"],
            synthesized.get("answer", ""),
        )
        if answer_shape_message is not None:
            return answer_shape_message
        return None

    def _validate_verified_answer(
        self,
        question_context: dict[str, str],
        synthesized: dict[str, Any],
        verified: dict[str, Any],
        evidence_snapshot: list[dict[str, Any]],
    ) -> str | None:
        cited_refs = synthesized.get("evidence_refs", [])
        verified_refs = verified.get("verified_evidence_refs", [])
        if not set(verified_refs).issubset(set(cited_refs)):
            return "The verifier approved evidence references that were not cited by the synthesized answer."

        verified_items = self._resolve_evidence_refs(evidence_snapshot, verified_refs)
        if not verified_items:
            return "The verifier did not confirm any usable evidence for the answer."

        evidence_text = self._combine_evidence_text(verified_items)
        question_terms = self._significant_terms(question_context["question"])
        if question_terms and not any(term in evidence_text for term in question_terms):
            return "The verifier-approved evidence does not mention the task's core terms."

        answer_shape_message = self._validate_answer_shape(
            question_context["question"],
            synthesized.get("answer", ""),
        )
        if answer_shape_message is not None:
            return answer_shape_message
        return None

    def _resolve_evidence_refs(
        self,
        evidence_snapshot: list[dict[str, Any]],
        refs: list[Any],
    ) -> list[dict[str, Any]]:
        ref_map = {
            item["ref"]: item
            for item in evidence_snapshot
            if isinstance(item, dict) and isinstance(item.get("ref"), str)
        }
        resolved: list[dict[str, Any]] = []
        for ref in refs:
            if not isinstance(ref, str):
                continue
            item = ref_map.get(ref)
            if item is not None:
                resolved.append(item)
        return resolved

    def _combine_evidence_text(self, evidence_items: list[dict[str, Any]]) -> str:
        parts: list[str] = []
        for item in evidence_items:
            for key in ("content_excerpt", "summary", "path", "method", "capability"):
                value = item.get(key)
                if isinstance(value, str) and value.strip():
                    parts.append(value.lower())
        return " ".join(parts)

    def _significant_terms(self, text: str) -> list[str]:
        stopwords = {
            "the",
            "and",
            "for",
            "with",
            "that",
            "this",
            "they",
            "them",
            "what",
            "when",
            "where",
            "which",
            "into",
            "from",
            "your",
            "their",
            "have",
            "will",
            "would",
            "could",
            "should",
            "about",
            "find",
            "out",
            "read",
            "reading",
            "use",
            "used",
            "using",
            "purpose",
            "purposes",
            "through",
            "available",
            "current",
            "need",
            "needed",
            "answer",
            "task",
            "file",
            "files",
            "understand",
            "understanding",
        }
        tokens = []
        normalized_text = text.lower().replace("dockerfiles", "dockerfile")
        for raw_token in normalized_text.split():
            token = "".join(char for char in raw_token if char.isalnum())
            if not token or token in stopwords:
                continue
            if len(token) < 2 and token != "ai":
                continue
            tokens.append(token)
        ordered: list[str] = []
        for token in tokens:
            if token not in ordered:
                ordered.append(token)
        return ordered[:8]

    def _cleanup_model_runtime(self) -> None:
        """Stop the configured model runtime after the workflow finishes when enabled."""
        model_config = self.controller.load_config().get("model", {})
        cleanup_config = model_config.get("cleanup", {})

        if cleanup_config.get("after_response") is not True:
            return

        command = cleanup_config.get("command")
        fallback_command = cleanup_config.get("fallback_command")

        if command:
            result = subprocess.run(command, capture_output=True, text=True, check=False)
            if result.returncode == 0:
                self._log_runtime_event(
                    {
                        "event": "model_cleanup",
                        "status": "success",
                        "command": command,
                        "stdout_preview": self._preview_text(result.stdout),
                        "stderr_preview": self._preview_text(result.stderr),
                    }
                )
                return

        if fallback_command:
            result = subprocess.run(fallback_command, capture_output=True, text=True, check=False)
            self._log_runtime_event(
                {
                    "event": "model_cleanup",
                    "status": "success" if result.returncode == 0 else "error",
                    "command": fallback_command,
                    "stdout_preview": self._preview_text(result.stdout),
                    "stderr_preview": self._preview_text(result.stderr),
                }
            )

    def _log_runtime_event(self, event: dict[str, Any]) -> None:
        """Append a runtime event to the local runtime log."""
        self.runtime_log_path.parent.mkdir(parents=True, exist_ok=True)
        level = event.get("level")
        if level is None:
            status = str(event.get("status", "")).lower()
            if status == "error":
                level = "ERROR"
            elif status in {"warning", "warn"}:
                level = "WARN"
            else:
                level = "INFO"
        record = {
            "timestamp": datetime.now(tz=UTC).isoformat().replace("+00:00", "Z"),
            "level": level,
            **event,
        }
        if self.run_id:
            record["run_id"] = self.run_id
        with self.runtime_log_path.open("a", encoding="utf-8") as runtime_file:
            runtime_file.write(json.dumps(record) + "\n")

    def _log_model_event(
        self,
        status: str,
        selection: str | None,
        provider: str | None,
        endpoint: str | None,
        prompt: str,
        response: str,
    ) -> None:
        self._log_runtime_event(
            {
                "event": "model_invoke",
                "status": status,
                "model": selection,
                "provider": provider,
                "endpoint": endpoint,
                "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
                "prompt_chars": len(prompt),
                "prompt_preview": self._preview_text(prompt),
                "response_chars": len(response),
                "response_preview": self._preview_text(response),
            }
        )

    def _extract_current_task_request(self) -> str | None:
        active_tasks = self._extract_active_task_requests()
        return active_tasks[0] if active_tasks else None

    def _extract_active_task_requests(self) -> list[str]:
        if self.runtime_context is None:
            return []
        current_work = (((self.runtime_context.get("identity") or {}).get("current_work")) or {}).get("content", "")
        tasks: list[str] = []
        for line in current_work.splitlines():
            cleaned = line.strip()
            if cleaned.startswith("- [ ] "):
                task = cleaned[6:].strip()
            elif cleaned.startswith("- "):
                task = cleaned[2:].strip()
            else:
                task = ""
            if task:
                tasks.append(task)
        return tasks

    def _focus_runtime_on_task(self, task_request: str) -> None:
        if self.runtime_context is None:
            return
        identity = self.runtime_context.setdefault("identity", {})
        current_work = identity.setdefault("current_work", {})
        if isinstance(current_work, dict):
            current_work["content"] = f"- {task_request}\n"

    def _build_unresolved_exit_message(
        self,
        turns: int,
        blocker: str,
        follow_up_question: str,
        candidate_answer: str = "",
    ) -> str:
        request = (self._extract_current_task_request() or "the active task").rstrip(".")
        message = (
            f'I was not able to complete "{request}" after {turns} action turns. '
            f"I was blocked because {blocker}. "
        )
        if candidate_answer.strip():
            message += f"I suspected that {candidate_answer.strip()} but could not validate it. "
        message += f"The unresolved question is: {follow_up_question}"
        return message

    def _format_resolved_answer(self, answer_state: dict[str, Any]) -> str:
        answer = str(answer_state.get("answer") or "").strip()
        validation_state = str(answer_state.get("validation_state") or "supported")
        validation_gap = str(answer_state.get("validation_gap") or "").strip()
        if validation_state == "inferred" and validation_gap:
            return f"{answer}\n\nValidation gap: {validation_gap}"
        return answer

    def _build_follow_up_question(self, request: str) -> str:
        cleaned = request.strip().rstrip(".")
        lower = cleaned.lower()
        replacements = {
            "find out how ": "How ",
            "find out what ": "What ",
            "research how ": "How ",
            "research what ": "What ",
            "determine how ": "How ",
            "determine what ": "What ",
        }
        for prefix, replacement in replacements.items():
            if lower.startswith(prefix):
                cleaned = replacement + cleaned[len(prefix) :]
                break
        if not cleaned.endswith("?"):
            if cleaned[:1].islower():
                cleaned = cleaned[:1].upper() + cleaned[1:]
            if cleaned.lower().startswith(("how ", "what ", "why ", "when ", "where ", "which ", "who ")):
                cleaned = f"{cleaned}?"
            else:
                cleaned = f"What is needed to complete this request: {cleaned}?"
        return self._sanitize_question_text(cleaned)

    def _sanitize_question_text(self, question: str) -> str:
        cleaned = " ".join(question.replace("¿", "?").replace("¡", "!").split()).strip()
        cleaned = re.sub(r"[?]+", "?", cleaned)
        cleaned = re.sub(r"[!]+", "!", cleaned)
        cleaned = cleaned.strip()
        if not cleaned:
            return "What needs to be done?"

        stem = cleaned.rstrip("?.! ")
        repaired = self._repair_question_phrasing(stem)
        if repaired[:1].islower():
            repaired = repaired[:1].upper() + repaired[1:]
        return f"{repaired}?"

    def _repair_question_phrasing(self, stem: str) -> str:
        match = re.match(r"(?i)what was (.+?) founded$", stem)
        if match:
            return f"When was {match.group(1).strip()} founded"

        match = re.match(r"(?i)what was (.+?) established$", stem)
        if match:
            return f"When was {match.group(1).strip()} established"

        match = re.match(r"(?i)what month does (.+?) happens$", stem)
        if match:
            return f"What month does {match.group(1).strip()} happen"

        return stem

    def _question_target_prefix(self, value: str) -> str:
        normalized = " ".join(value.lower().split()).strip()
        prefixes = (
            "what month",
            "which month",
            "what year",
            "which year",
            "what day",
            "which day",
            "what date",
            "which date",
            "what time",
            "which time",
            "how many",
            "how much",
            "how",
            "why",
            "when",
            "where",
            "who",
            "which",
            "what",
        )
        for prefix in prefixes:
            if normalized.startswith(prefix):
                return prefix
        return ""

    def _preserve_question_target(self, task_request: str, normalized_question: str) -> str:
        original_question = self._build_follow_up_question(task_request)
        normalized_question = self._sanitize_question_text(normalized_question)
        expected_prefix = self._question_target_prefix(original_question)
        actual_prefix = self._question_target_prefix(normalized_question)
        if expected_prefix and actual_prefix and expected_prefix != actual_prefix:
            return original_question
        if expected_prefix and not actual_prefix:
            return original_question

        request_terms = set(self._significant_terms(task_request))
        normalized_terms = set(self._significant_terms(normalized_question))
        if request_terms and normalized_terms:
            required_overlap = max(1, min(2, len(request_terms)))
            if len(request_terms & normalized_terms) < required_overlap:
                return original_question
        return normalized_question

    def _preview_text(self, value: str | None, limit: int = 400) -> str:
        if not value:
            return ""
        normalized = " ".join(value.split())
        return normalized[:limit]

    def _excerpt_text(self, value: str | None, limit: int = 600) -> str:
        return self._preview_text(value, limit=limit)

    def _task_policy_for_question(self, question: str) -> dict[str, Any]:
        relevant_mcp_servers = self._relevant_mcp_servers(question)
        allow_local_files = self._question_allows_local_file_rag(question)
        category = "world_fact"
        if self._is_internal_controller_question(question):
            category = "internal_controller"
        elif self._is_local_project_question(question):
            category = "project_local"
        elif self._has_specific_mcp_match(question):
            category = "provider_specific"

        return {
            "category": category,
            "self_knowledge_hypothesis_allowed": True,
            "must_validate_before_delivery": True,
            "allow_local_controller_files": allow_local_files,
            "allowed_mcp_servers": relevant_mcp_servers,
            "answer_requirements": self._answer_requirements_for_question(question),
        }

    def _has_specific_mcp_match(self, question: str) -> bool:
        if self._is_internal_controller_question(question):
            return False
        catalog = self.controller.get_configured_mcp_server_catalog()
        return any(self._mcp_server_relevance_score(question, server) > 0 for server in catalog)

    def _answer_requirements_for_question(self, question: str) -> dict[str, Any]:
        normalized = question.lower()
        requirements: dict[str, Any] = {
            "must_answer_directly": True,
        }
        if normalized.startswith(("what month", "which month")):
            requirements["must_include"] = "month_name"
        elif normalized.startswith(("what year", "which year")):
            requirements["must_include"] = "year_value"

        if "define " in normalized or normalized.startswith("define"):
            requirements["must_define"] = True
        if "example" in normalized:
            requirements["must_include_example"] = True
        return requirements

    def _validate_answer_shape(self, question: str, answer: str) -> str | None:
        if not isinstance(answer, str) or not answer.strip():
            return "The final answer must be non-empty."
        cleaned = answer.strip()
        lower = cleaned.lower()
        if cleaned.endswith("?"):
            return "The final answer must answer the task directly, not restate it as a question."

        requirements = self._answer_requirements_for_question(question)
        if requirements.get("must_include") == "month_name":
            months = {
                "january",
                "february",
                "march",
                "april",
                "may",
                "june",
                "july",
                "august",
                "september",
                "october",
                "november",
                "december",
            }
            if not any(month in lower for month in months):
                return "The final answer must include a month name to satisfy the task."
        if requirements.get("must_include") == "year_value":
            if not any(char.isdigit() for char in cleaned):
                return "The final answer must include a year value to satisfy the task."
        if requirements.get("must_define") is True:
            if " is " not in lower and " refers to " not in lower and " means " not in lower:
                return "The final answer must include a direct definition."
        if requirements.get("must_include_example") is True:
            if "for example" not in lower and "example" not in lower and "e.g." not in lower:
                return "The final answer must include an explicit example."
        return None

    def _build_validation_order(self, question: str) -> list[str]:
        policy = self._task_policy_for_question(question)
        order = [
            "review relevant memory first",
            "use model knowledge only as a hypothesis that still requires validation",
            "review startup-loaded controller files already present in context before taking actions",
        ]
        if policy["allow_local_controller_files"]:
            order.extend(
                [
                    "if startup-loaded files are insufficient, use file_rag on discovered controller files",
                    "if needed, use file_rag.list_files once to discover additional controller files",
                ]
            )
        relevant_mcp_servers = policy["allowed_mcp_servers"]
        if relevant_mcp_servers:
            order.append("use the startup MCP offerings index before live MCP discovery")
            order.append("use mcp_client.list_tools only after local controller evidence is still insufficient")
        order.append("if no available evidence validates the answer after bounded attempts, stop cleanly with an unresolved result")
        return order

    def _is_internal_controller_question(self, question: str) -> bool:
        normalized = question.lower()
        keywords = {
            "current-tasks",
            "current tasks",
            "memory record",
            "memory records",
            "reconcile",
            "reconciliation",
            "cleanup",
            "controller",
            "capability",
            "capabilities",
            "manifest",
            "runtime log",
            "runtime",
        }
        return any(keyword in normalized for keyword in keywords)

    def _question_allows_local_file_rag(self, question: str) -> bool:
        return True

    def _is_local_project_question(self, question: str) -> bool:
        normalized = question.lower()
        local_keywords = {
            "agent",
            "agents",
            "project",
            "repo",
            "repository",
            "controller",
            "memory",
            "capability",
            "capabilities",
            "docker",
            "dockerfile",
            "identity",
            "current-tasks",
            "current task",
            "model",
            "runtime",
        }
        return any(keyword in normalized for keyword in local_keywords)

    def _relevant_mcp_servers(self, question: str) -> list[str]:
        if self._is_internal_controller_question(question):
            return []
        catalog = self.controller.get_configured_mcp_server_catalog()
        scored: list[tuple[int, str]] = []
        for server in catalog:
            score = self._mcp_server_relevance_score(question, server)
            scored.append((score, server["name"]))
        scored.sort(key=lambda item: (-item[0], item[1]))
        return [name for _, name in scored]

    def _result_summary(self, result: dict[str, Any]) -> str:
        if not isinstance(result, dict):
            return ""
        for key in ("message", "error"):
            value = result.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        if result.get("ok") is True:
            return "The controller action completed successfully."
        return "The controller action did not complete successfully."

    def _is_harness_reason(self, reason: str) -> bool:
        normalized = reason.lower()
        patterns = (
            "no malformed data found",
            "model output is malformed",
            "action selector did not produce a valid controller action",
            "answer synthesizer could not produce a grounded answer",
            "answer verifier could not confirm",
        )
        return any(pattern in normalized for pattern in patterns)

    def _coerce_json_object(self, raw_response: str) -> dict[str, Any] | None:
        cleaned = raw_response.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.strip("`")
            if cleaned.startswith("json"):
                cleaned = cleaned[4:].strip()

        candidates = [cleaned]
        first_brace = cleaned.find("{")
        last_brace = cleaned.rfind("}")
        if first_brace != -1 and last_brace != -1 and last_brace > first_brace:
            candidates.append(cleaned[first_brace : last_brace + 1])

        for candidate in candidates:
            try:
                parsed = json.loads(candidate)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                return parsed
        return None

    def _prime_known_file_paths(self) -> None:
        self.known_file_paths = set()
        self.known_file_records = {}
        self.read_file_paths = set()
        if self.runtime_context is None:
            return
        for capability in self.runtime_context.get("capabilities", []):
            if capability.get("name") != "file_rag":
                continue
            for method in capability.get("methods", []):
                if method.get("name") != "files_loaded_into_context":
                    continue
                returns = method.get("returns", {})
                for file_record in returns.get("files", []):
                    path = file_record.get("path")
                    content = file_record.get("content")
                    if isinstance(path, str) and path.strip():
                        self.known_file_paths.add(path)
                        self.known_file_records[path] = dict(file_record)
                        if isinstance(content, str) and content.strip():
                            self.read_file_paths.add(path)

    def _update_known_file_paths_from_action_results(self, action_results: list[dict[str, Any]]) -> None:
        for item in action_results:
            action = item.get("action", {})
            result = item.get("result", {})
            if action.get("capability") != "file_rag" or result.get("ok") is not True:
                continue
            if action.get("method") == "list_files":
                for file_record in result.get("files", []):
                    path = file_record.get("path")
                    if isinstance(path, str) and path.strip():
                        self.known_file_paths.add(path)
                        self.known_file_records[path] = dict(file_record)
            elif action.get("method") == "get_file_content":
                file_record = result.get("file", {})
                path = file_record.get("path")
                if isinstance(path, str) and path.strip():
                    self.known_file_paths.add(path)
                    self.known_file_records[path] = dict(file_record)
                    self.read_file_paths.add(path)

    def _known_file_summaries(self) -> list[dict[str, Any]]:
        summaries: list[dict[str, Any]] = []
        for path in sorted(self.known_file_paths):
            record = self.known_file_records.get(path, {})
            summaries.append(
                {
                    "path": path,
                    "name": record.get("name"),
                    "priority": record.get("priority"),
                    "summary": record.get("summary"),
                    "has_content": path in self.read_file_paths,
                }
            )
        return summaries

    def _cached_mcp_tool_summaries(self) -> dict[str, list[dict[str, str]]]:
        return {
            server: [
                {
                    "name": str(tool.get("name") or ""),
                    "description": str(tool.get("description") or ""),
                }
                for tool in tools[:12]
                if isinstance(tool, dict)
            ]
            for server, tools in self.mcp_tool_cache.items()
        }

    def _mcp_server_relevance_score(self, question: str, server: dict[str, Any]) -> int:
        question_terms = set(self._significant_terms(question))
        haystack_parts = [
            str(server.get("name") or ""),
            str(server.get("description") or ""),
        ]
        for tool in self.mcp_tool_cache.get(server["name"], []):
            haystack_parts.append(str(tool.get("name") or ""))
            haystack_parts.append(str(tool.get("description") or ""))
        haystack = " ".join(part.lower() for part in haystack_parts if part).strip()
        if not haystack:
            return 0
        matches = sum(1 for term in question_terms if term in haystack)
        if "general question" in haystack or "full knowledge" in haystack:
            matches += 1
        return matches

    def _reconcile_runtime_to_memory(self) -> None:
        if not self.should_reconcile or not self.run_id or self.runtime_context is None:
            return
        reconciler = RuntimeReconciler(controller=self.controller, runtime_log_path=self.runtime_log_path)
        reconciler.reconcile_run(self.run_id, self.runtime_context)

def main() -> None:
    """Run the workflow, call the configured model, and print the response."""
    agent = Agent()
    try:
        print(agent.run())
    finally:
        agent.cleanup()

if __name__ == "__main__":
    main()
