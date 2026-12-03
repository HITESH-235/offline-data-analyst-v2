import json
import urllib.request
import urllib.error
import logging
import http.client
import socket
from contextlib import contextmanager, ExitStack
from app.services.request_control import current_request, current_model_metadata, model_metadata
from app.llm.usage import report_usage
from typing import Dict, Any, Optional, List
from app.core.config import settings

logger = logging.getLogger(__name__)

@contextmanager
def provider_response(request, timeout):
    control = current_request.get()
    if control is None:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            yield response
        return
    with control.model_call(), ExitStack() as resources:
        def connection_type(base):
            class Connection(base):
                def connect(self):
                    super().connect()
                    sock = self.sock
                    def close():
                        try: sock.shutdown(socket.SHUT_RDWR)
                        except OSError: pass
                        sock.close()
                    resources.enter_context(control.resource(close))
            return Connection
        class HTTPHandler(urllib.request.HTTPHandler):
            def http_open(self, req):
                return self.do_open(connection_type(http.client.HTTPConnection), req)
        class HTTPSHandler(urllib.request.HTTPSHandler):
            def https_open(self, req):
                return self.do_open(connection_type(http.client.HTTPSConnection), req,
                                    context=self._context)
        opener = urllib.request.build_opener(HTTPHandler(), HTTPSHandler())
        # The socket timeout is also bounded; the supervisor handles dribbling bodies.
        with opener.open(request, timeout=min(timeout, control.remaining())) as response:
            yield response
        control.check()


class OllamaClient:
    @staticmethod
    def _openrouter_chat(messages, json_format: bool) -> str:
        key = settings.OPENROUTER_API_KEY.get_secret_value()
        if not key:
            raise RuntimeError("OPENROUTER_API_KEY is required for OpenRouter.")
        payload = {"model": settings.OPENROUTER_MODEL, "messages": messages}
        if json_format:
            payload["response_format"] = {"type": "json_object"}
        request = urllib.request.Request(
            "https://openrouter.ai/api/v1/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
            method="POST",
        )
        try:
            with model_metadata(provider='openrouter', model=settings.OPENROUTER_MODEL,
                                purpose=(current_model_metadata.get() or {}).get('purpose', 'generation'),
                                input_characters=sum(len(m.get('content', '')) for m in messages)), provider_response(request, timeout=120) as response:
                result = json.load(response)
                report_usage('openrouter', result)
        except urllib.error.HTTPError as error:
            if error.code == 429:
                raise RuntimeError("OpenRouter request limit reached (HTTP 429). Analysis stopped; wait for the provider limit to reset.") from None
            raise RuntimeError(f"OpenRouter request failed (HTTP {error.code}). Analysis stopped.") from None
        except (urllib.error.URLError, TimeoutError):
            raise ConnectionError("Could not reach OpenRouter or the request timed out.") from None

        choices = result.get("choices") or []
        content = choices[0].get("message", {}).get("content") if choices else None
        if not isinstance(content, str) or not content.strip():
            raise RuntimeError("OpenRouter returned no usable model response.")
        return content

    @staticmethod
    def call_model(prompt: str, system_prompt: Optional[str] = None, json_format: bool = False, *, optional_context: str = '', handle_catalogs=None) -> str:
        """
        Single-shot text generation using /api/generate.
        Used by the Planner and Interpreter (no conversation history needed).
        """
        if settings.LLM_PROVIDER == "openrouter":
            messages = [{"role": "system", "content": system_prompt}] if system_prompt else []
            messages.append({"role": "user", "content": prompt})
            return OllamaClient._openrouter_chat(messages, json_format)

        planner_budget = None
        if (current_model_metadata.get() or {}).get('purpose') in {'planning', 'schema_repair'}:
            from app.llm.planner_budget import check_prompt
            planner_budget = check_prompt(settings.OLLAMA_BASE_URL, settings.OLLAMA_MODEL, system_prompt, prompt,
                                          optional_context=optional_context,
                                          **({'handle_catalogs': handle_catalogs} if handle_catalogs else {}))
            if planner_budget.get('optional_context_omitted'):
                prompt = prompt.replace(optional_context, '', 1)
                sections = (current_model_metadata.get() or {}).get('prompt_sections_characters')
                if sections is not None:
                    sections.update(observed_categories=0, user_prompt_total=len(prompt))

        url = f"{settings.OLLAMA_BASE_URL}/api/generate"
        
        payload = {
            "model": settings.OLLAMA_MODEL,
            "prompt": prompt,
            "stream": False
        }
        
        if system_prompt:
            payload["system"] = system_prompt
            
        if json_format:
            payload["format"] = "json"
            
        data = json.dumps(payload).encode("utf-8")
        
        req = urllib.request.Request(
            url, 
            data=data, 
            headers={"Content-Type": "application/json"},
            method="POST"
        )
        
        try:
            with model_metadata(provider='ollama', model=settings.OLLAMA_MODEL,
                                purpose=(current_model_metadata.get() or {}).get('purpose', 'generation'),
                                input_characters=len(prompt) + len(system_prompt or '')), provider_response(req, timeout=600) as response:
                resp_data = json.loads(response.read().decode("utf-8"))
                report_usage('ollama', resp_data)
                if planner_budget is not None:
                    from app.llm.planner_budget import PromptBudgetError
                    if resp_data.get('prompt_eval_count') != planner_budget['input_tokens']:
                        raise PromptBudgetError('Ollama input token count differs from the verified full planner input; possible truncation/template mismatch. Draft not used.')
                return resp_data.get("response", "")
        except urllib.error.URLError as e:
            logger.error(f"Failed to connect to local Ollama server at {settings.OLLAMA_BASE_URL}: {e}")
            raise ConnectionError(
                f"Cannot contact local Ollama service. Ensure Ollama is running and '{settings.OLLAMA_MODEL}' model is installed. Error: {e}"
            )
        except Exception as e:
            logger.error(f"Ollama generation encountered an unexpected error: {e}")
            raise RuntimeError(f"Ollama service error: {e}")

    @staticmethod
    def call_model_chat(messages: List[Dict[str, str]], json_format: bool = False) -> str:
        """
        Multi-turn chat using /api/chat.
        Used by the Agent loop — accepts a full message history so the
        agent can see its prior actions and observations.

        messages format: [{"role": "system"|"user"|"assistant", "content": "..."}]
        """
        if settings.LLM_PROVIDER == "openrouter":
            with model_metadata(purpose=(current_model_metadata.get() or {}).get('purpose', 'agent_chat')):
                return OllamaClient._openrouter_chat(messages, json_format)

        url = f"{settings.OLLAMA_BASE_URL}/api/chat"

        payload = {
            "model": settings.OLLAMA_MODEL,
            "messages": messages,
            "stream": False
        }

        if json_format:
            payload["format"] = "json"

        data = json.dumps(payload).encode("utf-8")

        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST"
        )

        try:
            with model_metadata(provider='ollama', model=settings.OLLAMA_MODEL,
                                purpose=(current_model_metadata.get() or {}).get('purpose', 'agent_chat'),
                                input_characters=sum(len(m.get('content', '')) for m in messages)), provider_response(req, timeout=600) as response:
                resp_data = json.loads(response.read().decode("utf-8"))
                report_usage('ollama', resp_data)
                # /api/chat returns {"message": {"role": "assistant", "content": "..."}}
                return resp_data.get("message", {}).get("content", "")
        except urllib.error.URLError as e:
            logger.error(f"Failed to connect to local Ollama server at {settings.OLLAMA_BASE_URL}: {e}")
            raise ConnectionError(
                f"Cannot contact local Ollama service. Ensure Ollama is running and '{settings.OLLAMA_MODEL}' model is installed. Error: {e}"
            )
        except Exception as e:
            logger.error(f"Ollama chat encountered an unexpected error: {e}")
            raise RuntimeError(f"Ollama service error: {e}")
