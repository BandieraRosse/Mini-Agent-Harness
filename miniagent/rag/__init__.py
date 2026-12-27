"""Optional, default-disabled RAG and workspace document-library subsystem."""

import os

# Recognise archived calls without importing schemas or retrieval handlers.
CORPUS_TOOLS = frozenset({"list_corpora", "list_documents", "read_document", "search_corpus"})

DISABLED_MESSAGE = "RAG / 文档库功能默认禁用；如需使用请以 --enable-rag 启动或设置 MINIAGENT_ENABLE_RAG=1。"


def is_enabled(flag=False) -> bool:
    """Enable optional RAG/corpus features only when explicitly requested."""
    if flag:
        return True
    return os.environ.get("MINIAGENT_ENABLE_RAG", "").strip().lower() in {"1", "true", "yes", "on"}
