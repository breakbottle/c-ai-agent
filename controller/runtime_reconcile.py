"""Reconcile a completed runtime run into live memory records."""

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .controller import BaseController

class RuntimeReconciler:
    """Create live memory records from the most recent runtime events for a run."""

    def __init__(self, controller: BaseController, runtime_log_path: Path) -> None:
        self.controller = controller
        self.runtime_log_path = runtime_log_path

    def reconcile_run(self, run_id: str, runtime_context: dict[str, Any]) -> dict[str, Any]:
        """Persist a memory record from runtime events unless memory was already updated."""
        events = self._read_run_events(run_id)
        if not events:
            return {"ok": False, "error": f"No runtime events were found for run `{run_id}`."}

        payload = self._build_memory_payload(events, runtime_context)
        if payload is None:
            result = {
                "ok": True,
                "skipped": True,
                "reason": "no_active_task",
                "run_id": run_id,
            }
            self._log_reconcile_event(run_id, result)
            return result
        completed_tasks = self._completed_task_candidates(payload)

        if self._has_successful_memory_action(events):
            parent_resolution = self._resolve_parent_follow_up_records(payload)
            task_sync = self.controller.sync_current_tasks_with_memory(completed_tasks=completed_tasks)
            result = {
                "ok": True,
                "skipped": True,
                "reason": "memory_already_updated",
                "run_id": run_id,
                "parent_resolution": parent_resolution,
                "task_sync": task_sync,
            }
            self._log_reconcile_event(run_id, result)
            return result

        matching_record = self._find_matching_unresolved_record(payload)
        if matching_record is not None:
            update_payload = self._build_update_payload(matching_record, payload)
            update_result = self.controller.update_mem(matching_record["key"], payload=update_payload)
            reconcile_result = {
                "ok": update_result.get("ok", False),
                "skipped": False,
                "updated_existing": True,
                "run_id": run_id,
                "key": matching_record["key"],
                "reason": "runtime_reconciled" if update_result.get("ok") else update_result.get("error"),
            }
            if update_result.get("ok"):
                reconcile_result["parent_resolution"] = self._resolve_parent_follow_up_records(payload)
                reconcile_result["task_sync"] = self.controller.sync_current_tasks_with_memory(
                    completed_tasks=completed_tasks
                )
            self._log_reconcile_event(run_id, reconcile_result)
            return reconcile_result

        add_result = self.controller.add_mem(payload)
        if add_result.get("ok") is not True and add_result.get("existing_key"):
            existing_key = add_result["existing_key"]
            update_payload = self._build_update_payload(
                next(
                    record
                    for record in self.controller._read_jsonl(self.controller._primary_memory_log_path())
                    if record.get("key") == existing_key
                ),
                payload,
            )
            update_result = self.controller.update_mem(existing_key, payload=update_payload)
            reconcile_result = {
                "ok": update_result.get("ok", False),
                "skipped": False,
                "updated_existing": True,
                "run_id": run_id,
                "key": existing_key,
                "reason": "runtime_reconciled" if update_result.get("ok") else update_result.get("error"),
            }
            if update_result.get("ok"):
                reconcile_result["parent_resolution"] = self._resolve_parent_follow_up_records(payload)
                reconcile_result["task_sync"] = self.controller.sync_current_tasks_with_memory(
                    completed_tasks=completed_tasks
                )
            self._log_reconcile_event(run_id, reconcile_result)
            return reconcile_result

        reconcile_result = {
            "ok": add_result.get("ok", False),
            "skipped": False,
            "updated_existing": False,
            "run_id": run_id,
            "key": add_result.get("key"),
            "reason": "runtime_reconciled" if add_result.get("ok") else add_result.get("error"),
        }
        if add_result.get("ok"):
            reconcile_result["parent_resolution"] = self._resolve_parent_follow_up_records(payload)
            reconcile_result["task_sync"] = self.controller.sync_current_tasks_with_memory(
                completed_tasks=completed_tasks
            )
        self._log_reconcile_event(run_id, reconcile_result)
        return reconcile_result

    def _read_run_events(self, run_id: str) -> list[dict[str, Any]]:
        if not self.runtime_log_path.exists():
            return []
        events: list[dict[str, Any]] = []
        with self.runtime_log_path.open("r", encoding="utf-8") as runtime_file:
            for line in runtime_file:
                if not line.strip():
                    continue
                record = json.loads(line)
                if record.get("run_id") == run_id:
                    events.append(record)
        return events

    def _has_successful_memory_action(self, events: list[dict[str, Any]]) -> bool:
        for event in events:
            if event.get("event") != "capability_execution":
                continue
            if event.get("capability") != "memory_manager":
                continue
            result = event.get("result") or {}
            if isinstance(result, dict) and result.get("ok") is True:
                return True
        return False

    def _build_memory_payload(
        self, events: list[dict[str, Any]], runtime_context: dict[str, Any]
    ) -> dict[str, Any] | None:
        run_complete = self._latest_event(events, "run_complete")
        request = self._extract_current_task_request(runtime_context)
        if not request:
            return None
        resolved = bool((run_complete or {}).get("resolved"))
        final_response = str((run_complete or {}).get("final_response") or "").strip() or None
        turns = int((run_complete or {}).get("turn") or 0)
        attempts = self._build_follow_up_attempts(events)
        follow_up_question = str((run_complete or {}).get("follow_up_question") or "").strip() or self._build_follow_up_question(request)
        validation_state = str((run_complete or {}).get("validation_state") or ("supported" if resolved else "unsupported"))
        validation_gap = str((run_complete or {}).get("validation_gap") or "").strip() or None

        if resolved:
            return {
                "request": request,
                "outcome": final_response,
                "resolved": True,
                "resolution_reason": (
                    "The task completed during the run and the final response was reconciled "
                    "from runtime events after cleanup."
                ),
                "mood": "confident",
                "summary": self._build_summary(request, final_response, resolved=True, turns=turns),
                "validation_state": validation_state,
                "validation_gap": validation_gap,
                "follow_up": None,
            }

        blocker = str((run_complete or {}).get("reason") or "the task was not completed during the run").replace(
            "_", " "
        )
        return {
            "request": request,
            "outcome": final_response,
            "resolved": False,
            "resolution_reason": None,
            "mood": self._infer_mood(events),
            "summary": self._build_summary(request, final_response, resolved=False, turns=turns),
            "validation_state": validation_state,
            "validation_gap": validation_gap,
            "follow_up": {
                "question": follow_up_question,
                "attempts": attempts or [self._default_attempt(blocker)],
            },
        }

    def _build_follow_up_attempts(self, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        attempts: list[dict[str, Any]] = []
        for event in events:
            event_name = event.get("event")
            timestamp = event.get("timestamp")
            if event_name == "capability_execution":
                capability = event.get("capability")
                method = event.get("method")
                result_payload = event.get("result") or {}
                result_text = "success" if result_payload.get("ok") is True else "error"
                notes = self._compact_result_notes(result_payload)
                attempts.append(
                    {
                        "timestamp": timestamp,
                        "action": f"Executed {capability}.{method}.",
                        "result": result_text,
                        "notes": notes,
                    }
                )
            elif event_name == "response_parse" and event.get("status") == "error":
                attempts.append(
                    {
                        "timestamp": timestamp,
                        "action": "Parsed the model response into controller JSON.",
                        "result": "error",
                        "notes": "The model response could not be parsed into the expected JSON action shape.",
                    }
                )
            elif event_name in {"action_enforcement", "memory_enforcement"}:
                attempts.append(
                    {
                        "timestamp": timestamp,
                        "action": "Validated the model response against controller rules.",
                        "result": "incomplete",
                        "notes": str(event.get("message") or "The run required another corrective turn."),
                    }
                )
            elif event_name == "model_invoke" and event.get("status") == "error":
                attempts.append(
                    {
                        "timestamp": timestamp,
                        "action": "Invoked the configured model.",
                        "result": "error",
                        "notes": str(event.get("response_preview") or "The model invocation failed."),
                    }
                )
        return attempts

    def _find_matching_unresolved_record(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        question = ((payload.get("follow_up") or {}).get("question")) if isinstance(payload.get("follow_up"), dict) else None
        request = payload.get("request")
        normalized_question = self._normalize_match_text(question)
        normalized_request = self._normalize_match_text(request)
        records = self.controller._read_jsonl(self.controller._primary_memory_log_path())

        for record in reversed(records):
            if record.get("record_type") != "standard" or record.get("resolved") is not False:
                continue
            existing_question = None
            if isinstance(record.get("follow_up"), dict):
                existing_question = record["follow_up"].get("question")

            if normalized_question and self._normalize_match_text(existing_question) == normalized_question:
                return record
            if normalized_request and self._normalize_match_text(record.get("request")) == normalized_request:
                return record
        return None

    def _build_update_payload(self, existing_record: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        update_payload = {
            "outcome": payload.get("outcome"),
            "resolved": payload.get("resolved"),
            "resolution_reason": payload.get("resolution_reason"),
            "mood": payload.get("mood"),
            "summary": payload.get("summary"),
            "validation_state": payload.get("validation_state"),
            "validation_gap": payload.get("validation_gap"),
        }

        if payload.get("resolved") is True:
            update_payload["follow_up"] = None
            return update_payload

        existing_attempts = []
        if isinstance(existing_record.get("follow_up"), dict):
            existing_attempts = list(existing_record["follow_up"].get("attempts") or [])
        new_attempts = []
        if isinstance(payload.get("follow_up"), dict):
            new_attempts = list(payload["follow_up"].get("attempts") or [])

        update_payload["follow_up"] = {
            "question": (payload.get("follow_up") or {}).get("question"),
            "attempts": existing_attempts + new_attempts,
        }
        return update_payload

    def _compact_result_notes(self, result_payload: dict[str, Any]) -> str:
        for key in ("message", "error"):
            value = result_payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        if result_payload.get("ok") is True:
            summary_keys = [
                key for key in ("tools_count", "files_count", "key", "action", "server") if key in result_payload
            ]
            if summary_keys:
                return ", ".join(f"{key}={result_payload[key]}" for key in summary_keys)
            return "The controller action completed successfully."
        return "The controller action did not complete successfully."

    def _completed_task_candidates(self, payload: dict[str, Any]) -> list[str]:
        if payload.get("resolved") is not True:
            return []
        request = payload.get("request")
        if not isinstance(request, str) or not request.strip():
            return []
        return [request.strip(), self._build_follow_up_question(request)]

    def _resolve_parent_follow_up_records(self, payload: dict[str, Any]) -> dict[str, Any]:
        if payload.get("resolved") is not True:
            return {"ok": True, "updated_keys": []}

        request = payload.get("request")
        if not isinstance(request, str) or not request.strip():
            return {"ok": True, "updated_keys": []}

        normalized_request = self._normalize_match_text(request)
        if not normalized_request:
            return {"ok": True, "updated_keys": []}

        records = self.controller._read_jsonl(self.controller._primary_memory_log_path())
        updated_keys: list[str] = []

        for record in records:
            if record.get("record_type") != "standard" or record.get("resolved") is not False:
                continue
            follow_up = record.get("follow_up")
            if not isinstance(follow_up, dict):
                continue
            question = follow_up.get("question")
            if self._normalize_match_text(question if isinstance(question, str) else None) != normalized_request:
                continue

            resolution_summary = self._build_parent_resolution_summary(record, payload)
            update_result = self.controller.update_mem(
                record["key"],
                payload={
                    "outcome": payload.get("outcome"),
                    "resolved": True,
                    "resolution_reason": (
                        "The unresolved follow-up question was completed by a later run and "
                        "the parent memory record was closed automatically."
                    ),
                    "mood": "confident",
                    "summary": resolution_summary,
                    "follow_up": follow_up,
                },
            )
            if update_result.get("ok") is True:
                updated_keys.append(record["key"])

        return {"ok": True, "updated_keys": updated_keys}

    def _build_parent_resolution_summary(
        self,
        parent_record: dict[str, Any],
        resolved_payload: dict[str, Any],
    ) -> str:
        request = str(parent_record.get("request") or "").strip()
        outcome = str(resolved_payload.get("outcome") or "").strip()
        if outcome:
            summary = (
                f'{request} was completed after resolving its follow-up question. '
                f"Follow-up resolution: {outcome}"
            )
        else:
            summary = f"{request} was completed after resolving its follow-up question."
        return " ".join(summary.split())[:280]

    def _build_summary(
        self, request: str, final_response: str | None, resolved: bool, turns: int
    ) -> str:
        if resolved and final_response:
            response_line = " ".join(final_response.split())
            return response_line[:280]
        if resolved:
            return f'Completed "{request}" and reconciled the result from runtime events.'
        if turns > 0:
            return f'Could not complete "{request}" after {turns} turns. The run was reconciled from runtime events.'
        return f'Could not complete "{request}". The run was reconciled from runtime events.'

    def _infer_mood(self, events: list[dict[str, Any]]) -> str:
        if any(event.get("status") == "error" for event in events):
            return "blocked"
        if any(event.get("status") in {"warning", "warn"} for event in events):
            return "uncertain"
        return "uncertain"

    def _extract_current_task_request(self, runtime_context: dict[str, Any]) -> str | None:
        current_work = (((runtime_context.get("identity") or {}).get("current_work")) or {}).get("content", "")
        for line in current_work.splitlines():
            cleaned = line.strip()
            if cleaned.startswith("- [ ] "):
                return cleaned[6:].strip()
            if cleaned.startswith("- "):
                return cleaned[2:].strip()
        return None

    def _normalize_match_text(self, value: str | None) -> str:
        if not isinstance(value, str):
            return ""
        normalized = " ".join(value.lower().split()).strip()
        return normalized.rstrip("?.!")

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
        if cleaned[:1].islower():
            cleaned = cleaned[:1].upper() + cleaned[1:]
        if not cleaned.endswith("?"):
            if cleaned.lower().startswith(("how ", "what ", "why ", "when ", "where ", "which ", "who ")):
                cleaned = f"{cleaned}?"
            else:
                cleaned = f"What is needed to complete this request: {cleaned}?"
        return self._sanitize_question_text(cleaned)

    def _sanitize_question_text(self, question: str) -> str:
        cleaned = " ".join(question.replace("¿", "?").replace("¡", "!").split()).strip()
        cleaned = re.sub(r"[?]+", "?", cleaned)
        cleaned = re.sub(r"[!]+", "!", cleaned)
        stem = cleaned.rstrip("?.! ")
        stem = self._repair_question_phrasing(stem)
        if stem[:1].islower():
            stem = stem[:1].upper() + stem[1:]
        return f"{stem}?"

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

    def _default_attempt(self, blocker: str) -> dict[str, Any]:
        return {
            "action": "Reconciled the completed runtime log into live memory.",
            "result": "incomplete",
            "notes": blocker,
        }

    def _latest_event(self, events: list[dict[str, Any]], event_name: str) -> dict[str, Any] | None:
        matching = [event for event in events if event.get("event") == event_name]
        return matching[-1] if matching else None

    def _log_reconcile_event(self, run_id: str, result: dict[str, Any]) -> None:
        record = {
            "timestamp": datetime.now(tz=UTC).isoformat().replace("+00:00", "Z"),
            "level": "INFO" if result.get("ok") else "ERROR",
            "event": "runtime_reconcile",
            "status": "success" if result.get("ok") else "error",
            "run_id": run_id,
            **result,
        }
        with self.runtime_log_path.open("a", encoding="utf-8") as runtime_file:
            runtime_file.write(json.dumps(record) + "\n")
