# Import shared project utilities.
# In this file, shared.py is expected to provide modules/constants used below,
# such as json and re. The star import keeps compatibility with the existing project style.
from .shared import *

# Import the editor text storage class.
# TextStore holds the currently opened/shared files in memory.
from .editor import TextStore


class ViewShareAgent:
    """
    Lightweight AI agent used by the ViewShare client/server code.

    This agent does NOT use an external tool-calling loop. Instead, it builds a
    large prompt that already contains the workspace files and, when needed,
    web-search results. Then it sends that full prompt to either Claude or Ollama.

    Main flow:
      1. Collect workspace files from the live TextStore or from disk.
      2. Optionally run a DuckDuckGo search when the user prompt asks for current
         or online information.
      3. Build a final context block.
      4. Send the request to the selected model backend.
      5. Stream response chunks back to the UI through token_cb.
    """

    # The system prompt defines the permanent behavior rules for the model.
    # It tells the AI what ViewShare is, how to use the injected workspace files,
    # and prevents it from inventing fake files or fake project structure.
    SYSTEM_PROMPT = (
        "You are the built-in AI assistant for ViewShare, a real-time collaborative IDE.\n"
        "You have been given the full content of every file in the user's workspace below.\n"
        "Use that content to answer questions, explain code, suggest fixes, or write new code.\n\n"
        "When web search results are provided, use them to answer questions about current events, "
        "documentation, or anything outside your training knowledge.\n\n"
        "Rules:\n"
        "- Be concise and direct.\n"
        "- Detect the language of the user's actual request and answer ONLY in that language.\n"
        "- Do not mix languages unless the user explicitly asks for translation or multilingual output.\n"
        "- If the workspace-empty message is needed, write it in the user's request language.\n"
        "- When editing files, use exact existing relative paths and avoid inventing new nested folders.\n"
        "- If the user asks to change/write/replace file content, you must return a real edit action, not a promise or explanation.\n"
        "- For file edits, return only: <viewshare-edit file=\"relative/path.ext\">FULL NEW FILE CONTENT</viewshare-edit>.\n"
        "- For folder creation, return only: <viewshare-mkdir path=\"relative/folder/path\"/>.\n"
        "- NEVER invent or guess file names, file contents, or project structure. "
        "Only reference files that were explicitly provided to you.\n"
        "- If the project files section says no workspace is open or no files were found, "
        "say exactly that — do NOT make up file names or pretend to have seen files.\n"
        "- If no workspace files were provided, say so clearly and ask the user to open a folder.\n"
        "- If the user asks about a symbol, file, folder, class, or function that is not present in the provided workspace files, say it was not found in the shared workspace.\n"
        "- Do not answer project-specific questions with a generic definition from your training data when the workspace does not contain evidence for it.\n"
    )

    # Human-readable list of keywords that indicate the user may need online/current information.
    # This tuple is kept for clarity/documentation. The actual fast check is done by _WEB_RE below.
    WEB_SEARCH_KEYWORDS = (
        "search", "google", "look up", "find online", "latest", "current",
        "news", "today", "price", "weather", "documentation", "docs for",
        "how to install", "release", "version of", "what is the",
    )

    def __init__(self, engine: str, claude_api_key: str, ollama_url: str,
                 ollama_model: str, workspace_getter, store_getter,
                 current_file_getter, file_write_callback=None,
                 commit_required_getter=None, commit_request_callback=None):
        """
        Save all configuration and callback functions needed by the agent.

        Parameters:
            engine:
                Selected model backend, for example "Claude API" or "Ollama".
            claude_api_key:
                API key for Anthropic Claude.
            ollama_url:
                Base URL of the local Ollama server.
            ollama_model:
                Name of the Ollama model to call.
            workspace_getter:
                Callback that returns the current workspace folder path.
            store_getter:
                Callback that returns the live TextStore object.
            current_file_getter:
                Callback that returns the currently selected file.
            file_write_callback:
                Optional callback for writing AI-generated edits to files.
            commit_required_getter:
                Optional callback that tells whether edits require host approval.
            commit_request_callback:
                Optional callback for sending edit requests to the host.
        """
        # Store the selected AI backend.
        self.engine = engine

        # Clean the Claude API key so accidental spaces do not break requests.
        self.claude_api_key = claude_api_key.strip()

        # Normalize the Ollama URL: use a default local URL, remove spaces,
        # and remove a trailing slash so endpoint concatenation is predictable.
        self.ollama_url = (ollama_url or "http://127.0.0.1:11434").strip().rstrip("/")

        # Use qwen2.5 as the fallback local model when no model was selected.
        self.ollama_model = (ollama_model or "qwen2.5").strip()

        # Store callbacks instead of fixed values so the agent always reads the
        # newest workspace/store/current-file state at runtime.
        self._workspace = workspace_getter
        self._store = store_getter
        self._current_file = current_file_getter

        # Optional callbacks used by future/editing flows.
        self._file_write_cb = file_write_callback
        self._commit_required_getter = commit_required_getter
        self._commit_request_cb = commit_request_callback

        # Cache for the generated workspace context.
        # The key is a fingerprint of the files; the value is the actual text block
        # injected into the AI prompt. This avoids rebuilding huge prompts when
        # nothing changed.
        self._ctx_cache_key:   str = ""
        self._ctx_cache_value: str = ""

        # Maximum amount of text included per individual file.
        # This prevents one huge file from consuming the entire model context.
        self._ctx_max_file_chars = 120_000

        # Maximum total workspace text included in the prompt.
        # This protects performance and avoids sending extremely large requests.
        self._ctx_max_total_chars = 1_500_000

        # Connect the TextStore change hook to cache invalidation.
        # When any file text changes, the cached context becomes outdated and must
        # be rebuilt before the next AI request.
        store = store_getter()
        if store and hasattr(store, "_on_change"):
            store._on_change = lambda rel, txt: self._invalidate_context_cache(rel, txt)

    def _invalidate_context_cache(self, rel: str = "", txt: str = ""):
        """
        Clear the cached workspace context.

        This is intentionally cheap because it may run often while the user edits
        files. The expensive rebuild only happens later, when the user actually
        sends a message to the AI.
        """
        self._ctx_cache_key = ""
        self._ctx_cache_value = ""

    # ── connectivity check ────────────────────────────────

    def check(self) -> tuple:
        """
        Check whether the currently selected AI engine is ready.

        Returns:
            tuple(bool, str):
                First value indicates success/failure.
                Second value is a user-friendly status message for the UI.
        """
        e = self.engine

        # Claude requires an API key. This check does not call the Claude API;
        # it only verifies that the key field is not empty.
        if e == "Claude API":
            if not self.claude_api_key:
                return False, "Claude API key not set — click ⚙"
            return True, "Claude API ready"

        # Ollama runs locally. The simplest readiness test is calling /api/tags,
        # which returns available local models when the server is alive.
        if "Ollama" in e:
            if not self.ollama_url:
                self.ollama_url = "http://127.0.0.1:11434"
            import urllib.request
            try:
                urllib.request.urlopen(f"{self.ollama_url}/api/tags", timeout=4)
                return True, f"Ollama ready ({self.ollama_model})"
            except Exception as ex:
                return False, f"Ollama not reachable at {self.ollama_url} ({type(ex).__name__})"

        # Any engine name not handled above is considered invalid.
        return False, "Unknown engine"

    # ── context cache ────────────────────────────────────
    # The context cache is per ViewShareAgent instance.
    # It is rebuilt only when the file fingerprint changes.

    # Fast compiled regex for detecting prompts that probably need a web search.
    # It is faster than looping through WEB_SEARCH_KEYWORDS on every request.
    _WEB_RE = re.compile(
        r"\b(search|google|look up|find online|latest|current|news|today|"
        r"price|weather|documentation|docs for|how to install|release|"
        r"version of|what is the)\b",
        re.IGNORECASE,
    )

    # ── context builders ──────────────────────────────────

    def _build_files_context(self, prompt: str = "") -> str:
        """
        Build the "Project Files" block injected into the AI prompt.

        The method prefers the live TextStore because it contains the most recent
        in-memory edits. If the TextStore is empty, it falls back to reading files
        from the workspace folder on disk.

        Returns:
            str:
                Markdown-like blocks of file contents, or an empty string if no
                files are available. Error messages are returned as text so they
                can be shown to the model/user instead of being hidden.
        """
        root  = self._workspace()
        store = self._store()

        # Prefer the in-memory TextStore when it has files.
        # This avoids disk reads and captures unsaved/live editor changes.
        if store and store._texts:
            # Build a lightweight fingerprint from each relative filename and its
            # content length. If this fingerprint is unchanged, reuse the cached
            # context instead of rebuilding it.
            fp = ",".join(f"{k}:{len(v)}" for k, v in sorted(store._texts.items()))
            if fp == self._ctx_cache_key and self._ctx_cache_value:
                return self._ctx_cache_value

            parts = []
            total_chars = 0

            # Convert each file into a fenced code block so the model can clearly
            # distinguish file names and file contents.
            for rel in sorted(store._texts):
                text = store._texts[rel]

                # Truncate very large files to keep the prompt manageable.
                if len(text) > self._ctx_max_file_chars:
                    text = text[:self._ctx_max_file_chars] + "\n... [truncated]"

                # Use the file extension as the code-block language hint.
                ext  = rel.rsplit(".", 1)[-1] if "." in rel else "text"
                block = f"### {rel}\n```{ext}\n{text}\n```"
                total_chars += len(block)

                # Stop once the total context budget has been reached.
                if total_chars > self._ctx_max_total_chars:
                    parts.append("... [workspace context truncated]")
                    break

                parts.append(block)

            # Save the built context in the cache for future requests.
            result = "\n\n".join(parts)
            self._ctx_cache_key   = fp
            self._ctx_cache_value = result
            return result

        # If the store is empty, read from the workspace directory on disk.
        # If no folder is open or the path no longer exists, there are no files to inject.
        if not root or not root.exists():
            return ""

        try:
            # Resolve the workspace path so relative paths are calculated safely.
            root_res = root.resolve()

            # Collect every regular file in the workspace recursively.
            # Each item stores: relative path, full path, and last modified time.
            all_files = sorted(
                (p.relative_to(root_res).as_posix(), p, p.stat().st_mtime)
                for p in root_res.rglob("*")
                if p.is_file()
            )
        except Exception as e:
            # Return the error as context so the UI/model can explain the problem.
            return f"[ERROR scanning workspace: {e}]"

        # Empty workspace folder.
        if not all_files:
            return ""

        # Disk-mode fingerprint uses relative path + modified time.
        # If nothing changed on disk, reuse the cached context.
        fp = ",".join(f"{r}:{m:.1f}" for r, _, m in all_files)
        if fp == self._ctx_cache_key and self._ctx_cache_value:
            return self._ctx_cache_value

        parts = []
        total_chars = 0

        # Read each file and add it to the context block.
        for rel, p, _ in all_files:
            try:
                # errors="replace" prevents one bad character from crashing the scan.
                text = p.read_text(encoding="utf-8", errors="replace")
            except OSError as e:
                # Keep scanning other files even if one file cannot be read.
                text = f"[ERROR reading file: {e}]"

            # Apply the same per-file truncation limit used for TextStore content.
            if len(text) > self._ctx_max_file_chars:
                text = text[:self._ctx_max_file_chars] + "\n... [truncated]"

            ext = rel.rsplit(".", 1)[-1] if "." in rel else "text"
            block = f"### {rel}\n```{ext}\n{text}\n```"
            total_chars += len(block)

            # Apply the total workspace context limit.
            if total_chars > self._ctx_max_total_chars:
                parts.append("... [workspace context truncated]")
                break

            parts.append(block)

        # Cache and return the final disk-based context.
        result = "\n\n".join(parts)
        self._ctx_cache_key   = fp
        self._ctx_cache_value = result
        return result

    def _needs_web_search(self, prompt: str) -> bool:
        """
        Decide whether the user prompt should trigger a web search.

        The method checks for words like "latest", "current", "documentation",
        or "weather". It returns True only when the prompt appears to need
        online/current information.
        """
        return bool(self._WEB_RE.search(prompt))

    def _web_search(self, query: str, token_cb=None) -> str:
        """
        Run a DuckDuckGo search and return short text results.

        Two approaches are attempted:
          1. langchain_community DuckDuckGoSearchRun, if installed.
          2. A direct request to DuckDuckGo's HTML endpoint as a fallback.

        token_cb is used to stream a small "Searching..." message to the UI.
        """
        if token_cb:
            token_cb(f"\n🔍 Searching: {query}\n")

        # Preferred search path through LangChain's DuckDuckGo wrapper.
        try:
            from langchain_community.tools import DuckDuckGoSearchRun
            return DuckDuckGoSearchRun().run(query)
        except Exception:
            # If LangChain or the search dependency is missing, fall back below.
            pass

        # Fallback search path: call DuckDuckGo's HTML page directly and extract snippets.
        try:
            import urllib.request, urllib.parse, html as _html
            import re as _re

            # Build URL query parameters.
            params = urllib.parse.urlencode({"q": query, "kl": "us-en"})
            req = urllib.request.Request(
                f"https://html.duckduckgo.com/html/?{params}",
                headers={"User-Agent": "Mozilla/5.0"},
            )

            # Download the HTML search results page.
            with urllib.request.urlopen(req, timeout=10) as r:
                body = r.read().decode("utf-8", errors="replace")

            # Extract a few result snippets from the page HTML.
            snippets = _re.findall(r'class="result__snippet"[^>]*>(.*?)</a>', body, _re.DOTALL)

            # Remove HTML tags and decode HTML entities.
            clean = [_html.unescape(_re.sub(r'<[^>]+>', '', s)).strip() for s in snippets[:5]]
            return "\n\n".join(clean) if clean else "No results found."
        except Exception as ex:
            # Return the error as text so the AI/user can see why search failed.
            return f"Web search error: {ex}"

    def _build_context(self, prompt: str, token_cb=None) -> str:
        """
        Build the full external context sent to the model.

        The context always contains a Project Files section. It may also contain
        a Web Search Results section when the prompt indicates current/online
        information is needed.
        """
        files_block = self._build_files_context(prompt)

        # If workspace scanning failed, keep the actual error visible.
        if files_block.startswith("[ERROR"):
            parts = [f"## Project Files\n\n{files_block}"]

        # Normal case: workspace files were found and inserted.
        elif files_block:
            parts = ["## Project Files\n\n" + files_block]

        # Empty workspace case: explicitly tell the model not to invent files.
        else:
            parts = [
                "## Project Files\n\n"
                "NO FILES FOUND. The workspace is empty or no folder has been opened. "
                "Do NOT invent or guess file names. Tell the user no files are available."
            ]

        # Add web-search results only when the prompt looks like it needs them.
        if self._needs_web_search(prompt):
            result = self._web_search(prompt, token_cb=token_cb)
            if result:
                parts.append(f"## Web Search Results\n\n{result}")

        # Join all context sections into one prompt-ready string.
        return "\n\n".join(parts)

    def _detect_prompt_language_name(self, prompt: str) -> str:
        """Small local language heuristic used only for prompt steering."""
        prompt = prompt or ""
        scores = {
            "Hebrew": len(re.findall(r"[\u0590-\u05FF]", prompt)),
            "Chinese": len(re.findall(r"[\u4E00-\u9FFF]", prompt)),
            "Arabic": len(re.findall(r"[\u0600-\u06FF]", prompt)),
            "English": len(re.findall(r"[A-Za-z]", prompt)),
        }
        lang = max(scores, key=scores.get)
        return lang if scores[lang] > 0 else "English"

    def run_stream(self, prompt: str, token_cb, history: list = None) -> str:
        """
        Main public method used by the UI to ask the AI something.

        It builds the workspace/search context, preserves chat history, chooses
        the selected backend, and returns the full final answer. When token_cb is
        provided, response chunks are also streamed to the UI in real time.
        """
        context = self._build_context(prompt, token_cb=token_cb)
        hist    = list(history) if history else []
        answer_language = self._detect_prompt_language_name(prompt)
        prompt = (
            f"Answer language: {answer_language}. Answer only in this language unless the user explicitly asks otherwise.\n"
            f"User request:\n{prompt}"
        )

        # Route to Ollama when a local Ollama backend was selected.
        if self.engine in ("Ollama (LangChain)", "Ollama"):
            return self._call_ollama(prompt, token_cb=token_cb, history=hist, context=context)

        # Otherwise route to Claude. For Claude, context is merged into the user
        # message because the system prompt is already occupied by SYSTEM_PROMPT.
        else:  # Claude API or Claude (LangChain)
            enriched = f"{context}\n\n## User Request\n\n{prompt}"
            return self._call_claude(enriched, token_cb=token_cb, history=hist)

    # ── Claude API backend (SSE streaming, no tools) ──────

    def _call_claude(self, prompt: str, token_cb=None, history: list = None) -> str:
        """
        Send a request to Anthropic Claude.

        If token_cb is provided, the request uses streaming mode and forwards each
        text delta to token_cb. If token_cb is None, it waits for the full response.
        """
        import urllib.request, urllib.error

        # Convert internal chat history to the message format expected by Claude.
        messages = [{"role": h["role"], "content": h["content"]} for h in (history or [])]

        # Append the current user message after previous conversation history.
        messages.append({"role": "user", "content": prompt})

        # Build the JSON request body for the Anthropic Messages API.
        body = json.dumps({
            "model":      "claude-sonnet-4-20250514",
            "max_tokens": 8096,
            "system":     self.SYSTEM_PROMPT,
            "messages":   messages,
            "stream":     token_cb is not None,
        }).encode()

        # Prepare the HTTP POST request.
        req = urllib.request.Request(
            "https://api.anthropic.com/v1/messages",
            data=body,
            headers={
                "Content-Type":      "application/json",
                "x-api-key":         self.claude_api_key,
                "anthropic-version": "2023-06-01",
            },
            method="POST",
        )

        # Send the request and convert connection/API errors into readable text.
        try:
            resp = urllib.request.urlopen(req, timeout=120)
        except urllib.error.HTTPError as e:
            return f"Claude API error {e.code}: {e.read().decode(errors='replace')}"
        except Exception as ex:
            return f"Claude API error: {ex}"

        # Streaming mode: Claude sends Server-Sent Events lines.
        if token_cb is not None:
            text = ""
            try:
                for raw_line in resp:
                    line = raw_line.decode("utf-8").rstrip("\n\r")

                    # Ignore non-data SSE lines.
                    if not line.startswith("data: "):
                        continue

                    data_str = line[6:]

                    # End marker used by streaming APIs.
                    if data_str == "[DONE]":
                        break

                    # Parse each SSE JSON event.
                    try:
                        ev = json.loads(data_str)
                    except Exception:
                        continue

                    # Claude text arrives in content_block_delta events.
                    if ev.get("type") == "content_block_delta":
                        delta = ev.get("delta", {})
                        if delta.get("type") == "text_delta":
                            chunk = delta.get("text", "")
                            text += chunk
                            token_cb(chunk)
            finally:
                resp.close()

            # Return the accumulated answer after streaming completes.
            return text or "(No response)"

        # Non-streaming mode: read and parse one complete JSON response.
        else:
            try:
                d = json.loads(resp.read())
                resp.close()
            except Exception as ex:
                return f"Response parse error: {ex}"

            # Claude returns content blocks; collect text blocks only.
            parts = [b["text"] for b in d.get("content", []) if b.get("type") == "text"]
            return "\n".join(parts).strip() or "(No response)"

    # ── Ollama backend (streaming, no tools) ──────────────

    def _call_ollama(self, prompt: str, token_cb=None, history: list = None, context: str = "") -> str:
        """
        Send a request to a local Ollama chat model.

        Ollama receives the system prompt plus workspace context in the system
        role, then receives the chat history and the current user message.
        """
        import urllib.request, urllib.error

        # Ensure a usable Ollama server URL and model name exist.
        if not self.ollama_url:
            self.ollama_url = "http://127.0.0.1:11434"
        if not self.ollama_model:
            self.ollama_model = "qwen2.5"

        # Combine the system prompt with the workspace context in the system role.
        # This keeps the current user message short and helps local models retain
        # the project files in their context window.
        system_content = self.SYSTEM_PROMPT
        if context:
            system_content = self.SYSTEM_PROMPT + "\n\n" + context

        # Ollama chat format starts with a system message, then history, then user.
        messages = [{"role": "system", "content": system_content}]
        for h in (history or []):
            messages.append({"role": h["role"], "content": h["content"]})
        messages.append({"role": "user", "content": prompt})

        # Build the Ollama /api/chat request.
        body = json.dumps({
            "model":    self.ollama_model,
            "messages": messages,
            "stream":   token_cb is not None,
            "options":  {
                "temperature":   0,      # deterministic output for coding tasks
                "num_ctx":       32768,  # larger context window for project files
                "num_predict":   4096,   # cap generation so small models do not run forever
                "num_thread":    0,      # 0 = auto-detect all CPU threads
                "repeat_penalty": 1.0,   # keep default/no extra repeat penalty for speed
            },
        }).encode()

        # Prepare the HTTP request to the local Ollama server.
        req = urllib.request.Request(
            f"{self.ollama_url}/api/chat",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )

        # Send the request and return readable errors if the local server is down.
        try:
            resp = urllib.request.urlopen(req, timeout=120)
        except urllib.error.URLError as e:
            return f"Ollama connection error: {e.reason}"
        except Exception as ex:
            return f"Ollama error: {ex}"

        text = ""
        try:
            # Ollama streams newline-delimited JSON objects.
            # Reading larger chunks is faster than reading one line at a time.
            _buf = b""
            while True:
                raw = resp.read(8192)
                if not raw:
                    break

                # Add new data to the buffer and process full lines only.
                _buf += raw
                while b"\n" in _buf:
                    raw_line, _buf = _buf.split(b"\n", 1)
                    line = raw_line.decode("utf-8").strip()
                    if not line:
                        continue

                    # Ignore malformed JSON chunks instead of crashing the stream.
                    try:
                        chunk = json.loads(line)
                    except Exception:
                        continue

                    # Extract the generated text from the Ollama response chunk.
                    content = (chunk.get("message") or {}).get("content", "") or ""
                    if content:
                        text += content
                        if token_cb:
                            token_cb(content)

                    # Stop when Ollama marks the response as done.
                    if chunk.get("done"):
                        break
                else:
                    # The inner loop ended normally, so continue reading more data.
                    continue

                # The inner loop hit a done marker, so stop the outer loop too.
                break
        finally:
            # Always close the response object, even if streaming/parsing failed.
            try:
                resp.close()
            except Exception:
                pass

        # Return all accumulated text, or a fallback if the model returned nothing.
        return text or "(No response)"
