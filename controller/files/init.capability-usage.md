# Capability Usage Order

Use reasoning to form a candidate answer first, but do not deliver that answer until it is validated.

Validation order:

1. Review memory for related resolved and unresolved work.
2. Use startup policy docs and other init controller files for internal controller questions.
3. Use `file_rag` to read approved local controller files when more grounded detail is needed.
4. Use `mcp_client.list_tools` only when local controller evidence is insufficient and the task needs external system knowledge.
5. Use specific external or MCP tools only after discovery shows they are relevant.

Do not treat your own unvalidated knowledge as final evidence.

