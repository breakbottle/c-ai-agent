"""Base controller for the agent runtime."""

import ast
import importlib.util
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

try:
    from .mcp_client import MCPClient
except ImportError:
    from mcp_client import MCPClient

class BaseController:
    """Loads and governs the runtime context exposed to the agent."""

    def __init__(self, root_path: str | None = None) -> None:
        self.root_path = Path(root_path) if root_path else Path(__file__).resolve().parent.parent
        self.config_path = self.root_path / "config.json"

    def init(self) -> dict[str, Any]:
        """Build the initial runtime context for the agent."""
        self.sync_current_tasks_with_memory()
        self.ensure_mcp_server_index()
        config = self.load_config()
        return {
            **self.load_identity(config),
            **self.load_model(config),
            **self.load_memory(config),
            **self.load_capabilities(config),
        }

    def load_config(self) -> dict[str, Any]:
        """Read the root config file."""
        with self.config_path.open("r", encoding="utf-8") as config_file:
            return json.load(config_file)

    def load_identity(self, config: dict[str, Any]) -> dict[str, Any]:
        """Load all identity markdown content referenced by config.json."""
        identity_config = config.get("identity", {})
        identity_dir = self._resolve_path(identity_config["who_are_you"]).parent
        loaded_identity: dict[str, Any] = {}
        key_map = {
            "who-am-i": "who_am_i",
            "instruction": "objective",
            "current-tasks": "current_work",
        }

        for md_path in sorted(identity_dir.glob("*.md")):
            if md_path.name in {"identity.md", "model.md"} or md_path.name.startswith("_"):
                continue

            payload_key = key_map.get(md_path.stem, md_path.stem.replace("-", "_"))
            loaded_identity[payload_key] = {
                "content": self._read_text(md_path),
            }

        ordered_keys = ["who_am_i", "objective", "current_work"]
        identity_payload: dict[str, Any] = {}
        for key in ordered_keys:
            if key in loaded_identity:
                identity_payload[key] = loaded_identity[key]
        for key, value in loaded_identity.items():
            if key not in identity_payload:
                identity_payload[key] = value

        return {"identity": identity_payload}

    def load_prompt_instructions(self, config: dict[str, Any]) -> dict[str, str | None]:
        """Load hidden identity-owned prompt instructions for model invocation."""
        identity_config = config.get("identity", {})
        instructions: dict[str, str | None] = {}

        for key, path in identity_config.items():
            if not key.endswith("_instructions"):
                continue
            if not isinstance(path, str):
                continue
            instructions[key] = self._read_text(self._resolve_path(path))

        return instructions

    def load_memory(self, config: dict[str, Any]) -> dict[str, Any]:
        """Load the last configured number of standard memory records."""
        memory_config = config.get("memory", {})
        primary_log_path = self._resolve_path(memory_config["primary_log"])
        history_limit = memory_config.get("history_limit", 5)

        records = self._read_jsonl(primary_log_path)
        resolved_records = [record for record in records if record.get("resolved") is True]
        history = resolved_records[-history_limit:]
        unresolved = [record for record in records if record.get("resolved") is False]

        return {
            "memory": {
                "history": history,
                "unresolved": unresolved,
                "extended_memory": memory_config.get("extended_summary"),
                "archive": memory_config.get("archive_dir"),
            }
        }

    def load_model(self, config: dict[str, Any]) -> dict[str, Any]:
        """Load the selected model context for the agent."""
        model_config = config.get("model", {})
        selection = model_config.get("selection")
        model_note_path = model_config.get("info")
        summary = None

        if model_note_path:
            summary = {
                "content": self._read_text(self._resolve_path(model_note_path)),
            }

        return {
            "model": {
                "selected": selection,
                "summary": summary,
            }
        }

    def sync_current_tasks_with_memory(self, completed_tasks: list[str] | None = None) -> dict[str, Any]:
        """Keep current-tasks aligned with resolved and unresolved live memory."""
        try:
            tasks_path = self._current_tasks_path()
        except KeyError:
            return {"ok": False, "skipped": True, "reason": "identity_not_configured"}

        if not tasks_path.exists():
            return {"ok": False, "skipped": True, "reason": "current_tasks_missing"}

        records = self._read_jsonl(self._primary_memory_log_path())
        current_content = self._read_text(tasks_path)
        non_task_lines, existing_tasks = self._split_current_tasks(current_content)

        resolved_texts = {
            self._normalize_match_text(record.get("request"))
            for record in records
            if record.get("record_type") == "standard"
            and record.get("resolved") is True
            and isinstance(record.get("request"), str)
        }
        for task_text in completed_tasks or []:
            normalized = self._normalize_match_text(task_text)
            if normalized:
                resolved_texts.add(normalized)

        unresolved_questions: list[str] = []
        unresolved_by_normalized: dict[str, str] = {}
        seen_unresolved: set[str] = set()
        for record in records:
            if record.get("record_type") != "standard" or record.get("resolved") is not False:
                continue
            cleaned_question = None
            follow_up = record.get("follow_up")
            if not isinstance(follow_up, dict):
                continue
            question = follow_up.get("question")
            normalized = self._normalize_match_text(question if isinstance(question, str) else None)
            if not normalized or normalized in seen_unresolved:
                continue
            seen_unresolved.add(normalized)
            cleaned_question = self._sanitize_question_text(question.strip())
            unresolved_questions.append(cleaned_question)
            unresolved_by_normalized[normalized] = cleaned_question
            request_normalized = self._normalize_match_text(record.get("request"))
            if request_normalized and cleaned_question:
                unresolved_by_normalized[request_normalized] = cleaned_question

        final_tasks: list[str] = []
        seen_tasks: set[str] = set()
        removed_count = 0
        for task in existing_tasks:
            normalized = self._normalize_match_text(task)
            if not normalized:
                continue
            if normalized in resolved_texts:
                removed_count += 1
                continue
            if normalized in seen_tasks:
                continue
            preferred_task = unresolved_by_normalized.get(normalized) or task
            seen_tasks.add(normalized)
            preferred_normalized = self._normalize_match_text(preferred_task)
            if preferred_normalized:
                seen_tasks.add(preferred_normalized)
            final_tasks.append(preferred_task)

        added_count = 0
        for question in unresolved_questions:
            normalized = self._normalize_match_text(question)
            if not normalized or normalized in resolved_texts or normalized in seen_tasks:
                continue
            final_tasks.append(question)
            seen_tasks.add(normalized)
            added_count += 1

        updated_content = self._render_current_tasks(non_task_lines, final_tasks)
        changed = updated_content != current_content
        if changed:
            self._write_text(tasks_path, updated_content)

        return {
            "ok": True,
            "changed": changed,
            "removed_count": removed_count,
            "added_count": added_count,
            "tasks_count": len(final_tasks),
        }

    def load_capabilities(self, config: dict[str, Any]) -> dict[str, Any]:
        """Load the LLM-facing capability manifest for this agent."""
        controller_config = config.get("controller", {})
        manifest_path = self._resolve_path(controller_config["capabilities_manifest"])
        manifest = self._read_json(manifest_path)
        capabilities = []
        for capability in manifest.get("capabilities", []):
            if capability.get("enabled") is not True:
                continue
            capabilities.append(self._hydrate_capability_init_output(capability))
        return {"capabilities": capabilities}

    def get_enabled_capability_methods(self) -> dict[str, list[str]]:
        """Return enabled capability names mapped to their declared method names."""
        config = self.load_config()
        controller_config = config.get("controller", {})
        manifest_path = self._resolve_path(controller_config["capabilities_manifest"])
        manifest = self._read_json(manifest_path)
        enabled_methods: dict[str, list[str]] = {}
        for capability in manifest.get("capabilities", []):
            if capability.get("enabled") is not True:
                continue
            methods = capability.get("methods", [])
            enabled_methods[capability.get("name", "")] = [
                method.get("name")
                for method in methods
                if isinstance(method, dict) and isinstance(method.get("name"), str)
            ]
        return enabled_methods

    def get_enabled_capability_contracts(self) -> dict[str, dict[str, Any]]:
        """Return enabled capability manifest entries keyed by capability name."""
        config = self.load_config()
        controller_config = config.get("controller", {})
        manifest_path = self._resolve_path(controller_config["capabilities_manifest"])
        manifest = self._read_json(manifest_path)
        return {
            capability.get("name"): capability
            for capability in manifest.get("capabilities", [])
            if capability.get("enabled") is True and isinstance(capability.get("name"), str)
        }

    def get_configured_mcp_servers(self) -> list[str]:
        """Return configured MCP server names for internal workflow planning."""
        return [item["name"] for item in self.get_configured_mcp_server_catalog()]

    def get_configured_mcp_server_catalog(self) -> list[dict[str, Any]]:
        """Return configured MCP server metadata for planning and indexing."""
        config = self.load_config()
        controller_root = config.get("controller", {})
        controller_config_path = controller_root.get("config")
        if not isinstance(controller_config_path, str):
            return []
        controller_config = self._read_json(self._resolve_path(controller_config_path))
        mcp_config_path = ((controller_config.get("mcp") or {}).get("config_path"))
        if not isinstance(mcp_config_path, str):
            return []
        mcp_config = self._read_json(self._resolve_path(mcp_config_path))
        servers = mcp_config.get("servers", [])
        catalog: list[dict[str, Any]] = []
        for server in servers:
            if not isinstance(server, dict) or not isinstance(server.get("name"), str):
                continue
            catalog.append(
                {
                    "name": server["name"],
                    "transport": server.get("transport"),
                    "description": server.get("description", ""),
                    "url": server.get("url"),
                    "command": server.get("command"),
                }
            )
        return catalog

    def refresh_mcp_server_index(self) -> dict[str, Any]:
        """Generate or refresh the startup MCP offerings index file."""
        catalog = self.get_configured_mcp_server_catalog()
        files_root = self._controller_files_root()
        files_root.mkdir(parents=True, exist_ok=True)
        index_path = files_root / "init.mcp-server-offerings.md"

        server_sections: list[dict[str, Any]] = []
        for server in catalog:
            tools_result = self.list_mcp_tools(server["name"])
            section = {
                "name": server["name"],
                "transport": server.get("transport") or "unknown",
                "description": server.get("description") or "",
                "tools_count": 0,
                "tools": [],
                "status": "ok" if tools_result.get("ok") is True else "error",
                "error": tools_result.get("error"),
            }
            if tools_result.get("ok") is True:
                tools = tools_result.get("tools") or []
                section["tools_count"] = len(tools)
                section["tools"] = [
                    {
                        "name": tool.get("name"),
                        "description": tool.get("description", ""),
                    }
                    for tool in tools
                    if isinstance(tool, dict) and isinstance(tool.get("name"), str)
                ]
            server_sections.append(section)

        content = self._render_mcp_server_index(server_sections)
        self._write_text(index_path, content)
        return {
            "ok": True,
            "path": self._to_relative_root(index_path),
            "servers_count": len(server_sections),
            "servers": server_sections,
        }

    def ensure_mcp_server_index(self) -> dict[str, Any]:
        """Create the MCP offerings index when it does not exist or no longer matches config."""
        catalog = self.get_configured_mcp_server_catalog()
        if not catalog:
            return {"ok": True, "skipped": True, "reason": "no_configured_mcp_servers"}

        index_path = self._controller_files_root() / "init.mcp-server-offerings.md"
        if not index_path.exists():
            return self.refresh_mcp_server_index()

        current_content = self._read_text(index_path)
        configured_names = {item["name"] for item in catalog}
        if not all(name in current_content for name in configured_names):
            return self.refresh_mcp_server_index()
        return {"ok": True, "skipped": True, "reason": "mcp_index_current", "path": self._to_relative_root(index_path)}

    def execute_capability(
        self,
        capability_name: str,
        method_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute an enabled capability method through the controller."""
        capability = self._get_enabled_capability(capability_name)
        if capability is None:
            return {
                "ok": False,
                "error": f"Capability `{capability_name}` is not enabled or not found.",
            }

        if capability.get("type") == "controller_builtin":
            return self._execute_builtin_capability(capability, method_name, arguments or {})

        if capability.get("type") == "script_class":
            return self._execute_script_class_capability(capability, method_name, arguments or {})

        return {
            "ok": False,
            "error": f"Capability type `{capability.get('type')}` is not supported for execution.",
        }

    def add_mem(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Add a new live standard memory record to the primary log."""
        primary_log_path = self._primary_memory_log_path()

        try:
            record = self._normalize_standard_memory_record(payload)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

        duplicate = self._find_matching_unresolved_standard_record(record)
        if duplicate is not None:
            return {
                "ok": False,
                "error": "A matching unresolved live memory record already exists. Use update_mem instead.",
                "existing_key": duplicate["key"],
            }

        with primary_log_path.open("a", encoding="utf-8") as jsonl_file:
            jsonl_file.write(json.dumps(record) + "\n")

        return {
            "ok": True,
            "action": "add_mem",
            "key": record["key"],
            "record": record,
        }

    def update_mem(
        self,
        key: str,
        payload: dict[str, Any] | None = None,
        follow_up_attempt: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Update an existing live standard memory record in the primary log."""
        primary_log_path = self._primary_memory_log_path()
        records = self._read_jsonl(primary_log_path)

        target_index = next((index for index, record in enumerate(records) if record.get("key") == key), None)
        if target_index is None:
            return {"ok": False, "error": f"Memory record `{key}` was not found.", "key": key}

        existing = records[target_index]
        if existing.get("record_type") != "standard":
            return {
                "ok": False,
                "error": "Only live standard memory records can be updated by the controller.",
                "key": key,
            }

        candidate = json.loads(json.dumps(existing))
        for field, value in (payload or {}).items():
            if field == "key":
                continue
            candidate[field] = value

        if follow_up_attempt is not None:
            follow_up = candidate.get("follow_up")
            if not isinstance(follow_up, dict):
                return {
                    "ok": False,
                    "error": "A follow_up question must exist before follow_up attempts can be added.",
                    "key": key,
                }
            follow_up.setdefault("attempts", [])
            follow_up["attempts"].append(self._normalize_follow_up_attempt(follow_up_attempt))

        try:
            updated_record = self._normalize_standard_memory_record(candidate, existing_key=key)
        except ValueError as exc:
            return {"ok": False, "error": str(exc), "key": key}

        records[target_index] = updated_record
        self._write_jsonl(primary_log_path, records)

        return {
            "ok": True,
            "action": "update_mem",
            "key": key,
            "record": updated_record,
        }

    def list_files(self, pattern: str | None = None, limit: int = 50) -> dict[str, Any]:
        """List approved controller files with metadata only."""
        controller_config = self._read_json(
            self._resolve_path(self.load_config()["controller"]["config"])
        )
        files_root = self._resolve_path(controller_config["rag"]["files_root"])
        entries: list[dict[str, Any]] = []

        for path in sorted(files_root.rglob("*")):
            if not path.is_file():
                continue
            if pattern and pattern not in path.name:
                continue
            entries.append(self._build_file_record(path, include_content=False))

        return {
            "ok": True,
            "files_count": len(entries[:limit]),
            "files": entries[:limit],
        }

    def get_file_content(self, path: str) -> dict[str, Any]:
        """Read content from an approved controller file."""
        controller_config = self._read_json(
            self._resolve_path(self.load_config()["controller"]["config"])
        )
        files_root = self._resolve_path(controller_config["rag"]["files_root"]).resolve()
        target = (self.root_path / path[2:]).resolve() if path.startswith("./") else (files_root / path).resolve()

        if files_root not in target.parents and target != files_root:
            return {"ok": False, "error": "Requested path is outside the approved controller files root."}

        if not target.exists() or not target.is_file():
            return {"ok": False, "error": f"File not found: {path}"}

        return {
            "ok": True,
            "file": self._build_file_record(target, include_content=True),
        }

    def call_mcp_server(
        self, server: str, method: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Validate and prepare an MCP server call through the controller."""
        controller_config = self._read_json(
            self._resolve_path(self.load_config()["controller"]["config"])
        )
        mcp_config = self._read_json(self._resolve_path(controller_config["mcp"]["config_path"]))
        servers = mcp_config.get("servers", [])
        server_config = next((item for item in servers if item.get("name") == server), None)

        if not server_config:
            return {
                "ok": False,
                "error": f"MCP server `{server}` is not configured.",
                "server": server,
                "method": method,
            }

        return {
            "ok": True,
            "server": server,
            "method": method,
            "params": params or {},
            "status": "validated",
            "message": "MCP server call validated by controller. Execution transport is not implemented yet.",
        }

    def list_mcp_tools(self, server: str) -> dict[str, Any]:
        """List available tools for a configured MCP server."""
        controller_config = self._read_json(
            self._resolve_path(self.load_config()["controller"]["config"])
        )
        mcp_config = self._read_json(self._resolve_path(controller_config["mcp"]["config_path"]))
        servers = mcp_config.get("servers", [])
        server_config = next((item for item in servers if item.get("name") == server), None)

        if not server_config:
            return {
                "ok": False,
                "error": f"MCP server `{server}` is not configured.",
                "server": server,
                "tools": [],
                "tools_count": 0,
            }

        tools = MCPClient().list_tools(server_config)
        return {
            "ok": True,
            "server": server,
            "tools_count": len(tools),
            "tools": tools,
        }

    def build_capability_manifest_entry(self, script_path: str) -> dict[str, Any]:
        """Inspect a Python file and generate a capability manifest template."""
        resolved_path = self._resolve_path(script_path)
        source = self._read_text(resolved_path)
        metadata = self._extract_capability_metadata(source)
        module = ast.parse(source)
        relative_path = self._to_relative_root(resolved_path)

        classes = [node for node in module.body if isinstance(node, ast.ClassDef)]
        if classes:
            class_node = classes[0]
            methods = [
                self._build_method_manifest(method_node)
                for method_node in class_node.body
                if isinstance(method_node, ast.FunctionDef)
                and not method_node.name.startswith("_")
            ]
            capability = {
                "name": class_node.name.lower(),
                "enabled": False,
                "type": "script_class",
                "description": ast.get_docstring(class_node)
                or "Generated capability manifest entry from Python class.",
                "how_to_use": "Review and refine this generated entry before enabling it.",
                "entry": {
                    "script_path": relative_path,
                    "class_name": class_node.name,
                },
                "methods": methods,
            }
            return self._merge_manifest_metadata(capability, metadata)

        functions = [
            node for node in module.body if isinstance(node, ast.FunctionDef) and not node.name.startswith("_")
        ]
        capability = {
            "name": resolved_path.stem,
            "enabled": False,
            "type": "script_module",
            "description": ast.get_docstring(module)
            or "Generated capability manifest entry from Python module.",
            "how_to_use": "Review and refine this generated entry before enabling it.",
            "entry": {
                "script_path": relative_path,
            },
            "methods": [self._build_method_manifest(function_node) for function_node in functions],
        }
        return self._merge_manifest_metadata(capability, metadata)

    def _read_text(self, path: Path) -> str:
        with path.open("r", encoding="utf-8") as text_file:
            return text_file.read()

    def _write_text(self, path: Path, content: str) -> None:
        with path.open("w", encoding="utf-8") as text_file:
            text_file.write(content)

    def _read_json(self, path: Path) -> dict[str, Any]:
        with path.open("r", encoding="utf-8") as json_file:
            return json.load(json_file)

    def _read_jsonl(self, path: Path) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        with path.open("r", encoding="utf-8") as jsonl_file:
            for line in jsonl_file:
                if not line.strip():
                    continue
                records.append(json.loads(line))
        return records

    def _write_jsonl(self, path: Path, records: list[dict[str, Any]]) -> None:
        with path.open("w", encoding="utf-8") as jsonl_file:
            for record in records:
                jsonl_file.write(json.dumps(record) + "\n")

    def _resolve_path(self, path_str: str) -> Path:
        normalized = path_str[2:] if path_str.startswith("./") else path_str
        return self.root_path / normalized

    def _current_tasks_path(self) -> Path:
        config = self.load_config()
        identity_config = config["identity"]
        identity_dir = self._resolve_path(identity_config["who_are_you"]).parent
        return identity_dir / "current-tasks.md"

    def _controller_files_root(self) -> Path:
        controller_config = self._read_json(
            self._resolve_path(self.load_config()["controller"]["config"])
        )
        return self._resolve_path(controller_config["rag"]["files_root"])

    def _get_enabled_capability(self, capability_name: str) -> dict[str, Any] | None:
        config = self.load_config()
        manifest_path = self._resolve_path(config["controller"]["capabilities_manifest"])
        manifest = self._read_json(manifest_path)
        return next(
            (
                capability
                for capability in manifest.get("capabilities", [])
                if capability.get("name") == capability_name and capability.get("enabled") is True
            ),
            None,
        )

    def _execute_builtin_capability(
        self,
        capability: dict[str, Any],
        method_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        controller_methods = capability.get("entry", {}).get("controller_methods", {})
        target_method_name = controller_methods.get(method_name)
        if not target_method_name:
            return {
                "ok": False,
                "error": (
                    f"Method `{method_name}` is not mapped for controller builtin "
                    f"`{capability.get('name')}`."
                ),
            }

        target_method = getattr(self, target_method_name, None)
        if target_method is None:
            return {
                "ok": False,
                "error": f"Controller method `{target_method_name}` is not implemented.",
            }

        try:
            return target_method(**arguments)
        except TypeError as exc:
            return {
                "ok": False,
                "error": f"Invalid arguments for `{capability.get('name')}.{method_name}`: {exc}",
            }
        except Exception as exc:
            return {
                "ok": False,
                "error": f"Controller method `{target_method_name}` failed: {exc}",
            }

    def _execute_script_class_capability(
        self,
        capability: dict[str, Any],
        method_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        entry = capability.get("entry", {})
        script_path = entry.get("script_path")
        class_name = entry.get("class_name")
        if not script_path or not class_name:
            return {
                "ok": False,
                "error": f"Capability `{capability.get('name')}` is missing script_path or class_name.",
            }

        resolved_script_path = self._resolve_path(script_path)
        spec = importlib.util.spec_from_file_location(f"cap_{capability.get('name')}", resolved_script_path)
        if spec is None or spec.loader is None:
            return {"ok": False, "error": f"Unable to load script `{script_path}`."}

        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        tool_class = getattr(module, class_name, None)
        if tool_class is None:
            return {"ok": False, "error": f"Class `{class_name}` was not found in `{script_path}`."}

        tool_instance = tool_class()
        target_method = getattr(tool_instance, method_name, None)
        if target_method is None:
            return {
                "ok": False,
                "error": f"Method `{method_name}` was not found on `{class_name}`.",
            }

        try:
            result = target_method(**arguments)
        except TypeError as exc:
            return {
                "ok": False,
                "error": f"Invalid arguments for `{capability.get('name')}.{method_name}`: {exc}",
            }
        except Exception as exc:
            return {
                "ok": False,
                "error": f"Capability `{capability.get('name')}.{method_name}` failed: {exc}",
            }

        if isinstance(result, dict):
            return result
        return {"ok": True, "result": result}

    def _primary_memory_log_path(self) -> Path:
        config = self.load_config()
        return self._resolve_path(config["memory"]["primary_log"])

    def _find_matching_unresolved_standard_record(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        records = self._read_jsonl(self._primary_memory_log_path())
        question = ((payload.get("follow_up") or {}).get("question")) if isinstance(payload.get("follow_up"), dict) else None
        request = payload.get("request")
        normalized_question = self._normalize_match_text(question)
        normalized_request = self._normalize_match_text(request)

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

    def _normalize_match_text(self, value: str | None) -> str:
        if not isinstance(value, str):
            return ""
        normalized = self._sanitize_question_text(value).lower().rstrip("?.!")
        return " ".join(normalized.split()).strip()

    def _sanitize_question_text(self, value: str) -> str:
        cleaned = " ".join(value.replace("¿", "?").replace("¡", "!").split()).strip()
        cleaned = re.sub(r"[?]+", "?", cleaned)
        cleaned = re.sub(r"[!]+", "!", cleaned)
        stem = cleaned.rstrip("?.! ")
        stem = self._repair_question_phrasing(stem)
        if stem[:1].islower():
            stem = stem[:1].upper() + stem[1:]
        if not stem:
            return ""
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

    def _split_current_tasks(self, content: str) -> tuple[list[str], list[str]]:
        non_task_lines: list[str] = []
        tasks: list[str] = []
        for line in content.splitlines():
            stripped = line.strip()
            if stripped.startswith("- [ ] "):
                task = stripped[6:].strip()
                if task:
                    tasks.append(task)
            elif stripped.startswith("- "):
                task = stripped[2:].strip()
                if task:
                    tasks.append(task)
            else:
                non_task_lines.append(line)
        return non_task_lines, tasks

    def _render_current_tasks(self, non_task_lines: list[str], tasks: list[str]) -> str:
        lines = list(non_task_lines)
        if tasks:
            if lines and any(line.strip() for line in lines) and lines[-1].strip():
                lines.append("")
            lines.extend(f"- {task}" for task in tasks)
        if not lines:
            return ""
        return "\n".join(lines).rstrip() + "\n"

    def _normalize_standard_memory_record(
        self,
        payload: dict[str, Any],
        existing_key: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("Memory payload must be an object.")

        key = existing_key or payload.get("key") or uuid4().hex
        record_type = payload.get("record_type", "standard")
        if record_type != "standard":
            raise ValueError("Controller memory writes are limited to live standard records.")

        resolved = payload.get("resolved")
        if not isinstance(resolved, bool):
            raise ValueError("Memory record `resolved` must be a boolean.")

        request_value = payload.get("request")
        outcome_value = payload.get("outcome")
        resolution_reason_value = payload.get("resolution_reason")
        mood_value = payload.get("mood")
        summary_value = payload.get("summary")
        validation_state_value = payload.get("validation_state")
        validation_gap_value = payload.get("validation_gap")

        if not isinstance(request_value, str) or not request_value.strip():
            raise ValueError("Memory record `request` must be a non-empty string.")
        if outcome_value is not None and not isinstance(outcome_value, str):
            raise ValueError("Memory record `outcome` must be a string or null.")
        if resolution_reason_value is not None and not isinstance(resolution_reason_value, str):
            raise ValueError("Memory record `resolution_reason` must be a string or null.")
        if mood_value is not None and not isinstance(mood_value, str):
            raise ValueError("Memory record `mood` must be a string or null.")
        if not isinstance(summary_value, str) or not summary_value.strip():
            raise ValueError("Memory record `summary` must be a non-empty string.")
        if validation_state_value is not None and validation_state_value not in {"supported", "inferred", "unsupported"}:
            raise ValueError("Memory record `validation_state` must be supported, inferred, unsupported, or null.")
        if validation_gap_value is not None and not isinstance(validation_gap_value, str):
            raise ValueError("Memory record `validation_gap` must be a string or null.")

        follow_up_payload = payload.get("follow_up")
        if resolved:
            if follow_up_payload is None:
                follow_up = None
            elif not isinstance(follow_up_payload, dict):
                raise ValueError("Resolved memory record `follow_up` must be an object or null.")
            else:
                follow_up = self._normalize_follow_up(follow_up_payload)
        else:
            if not isinstance(follow_up_payload, dict):
                raise ValueError("Unresolved memory records require a follow_up object.")
            follow_up = self._normalize_follow_up(follow_up_payload)

        return {
            "key": key,
            "record_type": "standard",
            "timestamp": payload.get("timestamp") or self._utc_now_iso(),
            "request": request_value.strip(),
            "outcome": outcome_value.strip() if isinstance(outcome_value, str) else None,
            "resolved": resolved,
            "resolution_reason": (
                resolution_reason_value.strip()
                if isinstance(resolution_reason_value, str) and resolution_reason_value.strip()
                else None
            ),
            "mood": mood_value.strip() if isinstance(mood_value, str) and mood_value.strip() else None,
            "summary": summary_value.strip(),
            "validation_state": validation_state_value,
            "validation_gap": (
                validation_gap_value.strip()
                if isinstance(validation_gap_value, str) and validation_gap_value.strip()
                else None
            ),
            "follow_up": follow_up,
            "reference": None,
            "archived": False,
            "archive": None,
        }

    def _normalize_follow_up(self, payload: dict[str, Any]) -> dict[str, Any]:
        question = payload.get("question")
        if not isinstance(question, str) or not question.strip():
            raise ValueError("follow_up.question must be a non-empty string.")
        if not question.strip().endswith("?"):
            raise ValueError("follow_up.question must be written as a question.")

        attempts_payload = payload.get("attempts", [])
        if not isinstance(attempts_payload, list):
            raise ValueError("follow_up.attempts must be an array.")

        return {
            "question": question.strip(),
            "attempts": [self._normalize_follow_up_attempt(attempt) for attempt in attempts_payload],
        }

    def _normalize_follow_up_attempt(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("follow_up attempt must be an object.")

        action = payload.get("action")
        result = payload.get("result")
        notes = payload.get("notes")

        if not isinstance(action, str) or not action.strip():
            raise ValueError("follow_up attempt `action` must be a non-empty string.")
        if not isinstance(result, str) or not result.strip():
            raise ValueError("follow_up attempt `result` must be a non-empty string.")
        if not isinstance(notes, str) or not notes.strip():
            raise ValueError("follow_up attempt `notes` must be a non-empty string.")

        return {
            "timestamp": payload.get("timestamp") or self._utc_now_iso(),
            "action": action.strip(),
            "result": result.strip(),
            "notes": notes.strip(),
        }

    def _utc_now_iso(self) -> str:
        return datetime.now(tz=UTC).isoformat().replace("+00:00", "Z")

    def _build_file_record(self, path: Path, include_content: bool) -> dict[str, Any]:
        relative_path = f"./{path.relative_to(self.root_path)}"
        updated_at = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC).isoformat()
        summary = self._build_file_summary(path)
        return {
            "path": relative_path,
            "name": path.name,
            "priority": "init" if path.name.startswith("init.") else "normal",
            "updated_at": updated_at,
            "summary": summary,
            "content": self._read_text(path) if include_content else None,
        }

    def _hydrate_capability_init_output(self, capability: dict[str, Any]) -> dict[str, Any]:
        hydrated = json.loads(json.dumps(capability))

        if hydrated.get("name") == "file_rag":
            listed = self.list_files()
            startup_files: list[dict[str, Any]] = []
            for file_record in listed.get("files", []):
                if file_record.get("priority") == "init":
                    startup_files.append(
                        self.get_file_content(file_record["path"]).get("file", file_record)
                    )
                else:
                    startup_files.append(file_record)
            init_method = {
                "name": "files_loaded_into_context",
                "description": "Approved controller files available as working evidence at startup. Init-priority files include full content immediately and may be used before any file_rag action, while normal files remain discoverable metadata with short summaries until requested.",
                "parameters": None,
                "returns": {
                    "info": {
                        "ok": True,
                        "files_count": len(startup_files),
                    },
                    "files": startup_files,
                },
            }
            hydrated["methods"] = [init_method, *hydrated.get("methods", [])]

        return hydrated

    def _to_relative_root(self, path: Path) -> str:
        return f"./{path.relative_to(self.root_path)}"

    def _build_method_manifest(self, function_node: ast.FunctionDef) -> dict[str, Any]:
        parameters: dict[str, Any] = {}
        defaults_offset = len(function_node.args.args) - len(function_node.args.defaults)

        for index, arg in enumerate(function_node.args.args):
            if arg.arg == "self":
                continue

            default_index = index - defaults_offset
            has_default = default_index >= 0 and default_index < len(function_node.args.defaults)
            parameters[arg.arg] = {
                "type": self._annotation_to_type(arg.annotation),
                "required": not has_default,
                "description": f"Parameter `{arg.arg}`.",
            }

        return {
            "name": function_node.name,
            "description": ast.get_docstring(function_node)
            or f"Generated method entry for `{function_node.name}`.",
            "parameters": parameters,
            "returns": {
                "type": self._annotation_to_type(function_node.returns),
                "description": "Review and refine the return shape.",
            },
        }

    def _annotation_to_type(self, annotation: ast.expr | None) -> str:
        if annotation is None:
            return "unknown"

        if isinstance(annotation, ast.Name):
            return annotation.id

        if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
            return annotation.value

        if isinstance(annotation, ast.Subscript):
            if isinstance(annotation.value, ast.Name):
                base = annotation.value.id
                if base in {"list", "List"}:
                    return "array"
                if base in {"dict", "Dict"}:
                    return "object"
                return base

        return "unknown"

    def _build_file_summary(self, path: Path) -> str:
        try:
            content = self._read_text(path)
        except FileNotFoundError:
            return path.stem.replace("-", " ").replace("_", " ")

        for raw_line in content.splitlines():
            stripped = raw_line.strip().lstrip("#").strip()
            if stripped:
                return stripped[:160]
        return path.stem.replace("-", " ").replace("_", " ")

    def _render_mcp_server_index(self, server_sections: list[dict[str, Any]]) -> str:
        lines = [
            "# MCP Server Offerings",
            "",
            "This file is generated by the controller so the agent can see what configured MCP servers are for before it decides whether MCP discovery is worth attempting.",
            "",
            "Each section lists the configured server, transport, short description, and the most recently observed tools when they could be queried.",
            "",
        ]
        for section in server_sections:
            lines.extend(
                [
                    f"## {section['name']}",
                    "",
                    f"- Transport: `{section['transport']}`",
                    f"- Description: {section['description'] or 'No description provided.'}",
                    f"- Status: {section['status']}",
                    f"- Tools observed: {section['tools_count']}",
                ]
            )
            if section.get("error"):
                lines.append(f"- Last error: {section['error']}")
            tools = section.get("tools") or []
            if tools:
                lines.append("- Tool highlights:")
                for tool in tools[:12]:
                    description = tool.get("description") or "No description provided."
                    lines.append(f"  - `{tool['name']}`: {description}")
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"

    def _extract_capability_metadata(self, source: str) -> dict[str, Any] | None:
        match = re.search(r'"""(.*?)"""', source, re.DOTALL)
        if not match:
            return None

        metadata: dict[str, Any] = {}
        params: list[str] = []
        current_key: str | None = None

        for raw_line in match.group(1).splitlines():
            line = raw_line.strip()
            if line.startswith("*"):
                line = line[1:].strip()
            if not line:
                continue

            if line.startswith("- ") and current_key == "params":
                params.append(line[2:].strip())
                continue

            if ":" in line:
                key, value = line.split(":", 1)
                key = key.strip()
                value = value.strip()
                current_key = key
                if key == "params":
                    if value:
                        params.append(value)
                    continue
                metadata[key] = value

        if params:
            metadata["params"] = params

        return metadata or None

    def _merge_manifest_metadata(
        self, capability: dict[str, Any], metadata: dict[str, Any] | None
    ) -> dict[str, Any]:
        if not metadata:
            capability["warning"] = (
                "Structured capability comment block not found. Review this generated entry before shipping."
            )
            return capability

        if metadata.get("name"):
            capability["name"] = metadata["name"]
        if metadata.get("description"):
            capability["description"] = metadata["description"]
        if metadata.get("how_to_use"):
            capability["how_to_use"] = metadata["how_to_use"]
        if metadata.get("author"):
            capability["author"] = metadata["author"]
        if metadata.get("orchestrator"):
            capability["orchestrator"] = metadata["orchestrator"]
        if metadata.get("class") and capability["type"] == "script_class":
            capability["entry"]["class_name"] = metadata["class"]

        if metadata.get("method") and capability["methods"]:
            capability["methods"][0]["name"] = metadata["method"]
        if metadata.get("returns") and capability["methods"]:
            capability["methods"][0]["returns"]["description"] = metadata["returns"]
        if metadata.get("params") and capability["methods"]:
            capability["methods"][0]["parameter_notes"] = metadata["params"]

        capability["warning"] = "Review generated capability details before enabling this entry."
        return capability
