"""HTTPX Gateway Client for communication with Smart AI Gateway API."""

from __future__ import annotations

import json
import os
import time
import uuid
from typing import Any, Dict, Generator, List, Optional
import httpx

from smart_ai_cli.auth import AuthManager, default_auth_manager
from smart_ai_cli.config import ConfigManager, default_config_manager
from smart_ai_cli.schemas import (
    AuthVerifyResponse,
    BenchmarkRunResponse,
    CostAnalyticsResponse,
    ModelsResponse,
    RoutingDecisionsResponse,
    UsageAnalyticsResponse,
)


class GatewayClientError(Exception):
    """Base exception for gateway client failures."""

    pass


class GatewayConnectionError(GatewayClientError):
    """Raised when unable to establish connection to the gateway."""

    pass


class AuthenticationError(GatewayClientError):
    """Raised on invalid, missing, or expired API credentials (401/403)."""

    pass


class RateLimitError(GatewayClientError):
    """Raised on HTTP 429 Too Many Requests."""

    pass


class GatewayServerError(GatewayClientError):
    """Raised on HTTP 5xx Gateway errors."""

    pass


class GatewayClient:
    """Robust client communicating with Smart AI Gateway endpoints."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        timeout: Optional[float] = None,
        config_manager: Optional[ConfigManager] = None,
        auth_manager: Optional[AuthManager] = None,
    ):
        self.config_mgr = config_manager or default_config_manager
        self.auth_mgr = auth_manager or default_auth_manager

        config = self.config_mgr.load_config()
        env_url = os.environ.get("SMART_AI_GATEWAY_URL") or os.environ.get("GATEWAY_URL")
        self.base_url = (base_url or env_url or config.gateway_url).rstrip("/")
        self.api_key = api_key if api_key is not None else self.auth_mgr.get_api_key()
        self.timeout = timeout if timeout is not None else config.timeout_seconds

    def _headers(self, custom_headers: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "SmartAI-CLI/0.1.0",
            "X-Request-ID": f"cli_{uuid.uuid4().hex[:12]}",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if custom_headers:
            headers.update(custom_headers)
        return headers

    def _handle_response_error(self, response: httpx.Response) -> None:
        if response.is_success:
            return

        # Ensure streaming responses read their body before accessing json() or text
        try:
            response.read()
        except Exception:
            pass

        status = response.status_code
        err_msg = f"HTTP {status}"
        try:
            err_json = response.json()
            if "error" in err_json and isinstance(err_json["error"], dict):
                err_msg = err_json["error"].get("message", err_msg)
            elif "detail" in err_json:
                detail = err_json["detail"]
                if isinstance(detail, dict) and "error" in detail:
                    err_msg = detail["error"].get("message", err_msg)
                else:
                    err_msg = str(detail)
        except Exception:
            try:
                err_msg = response.text or err_msg
            except Exception:
                pass

        if status in (401, 403):
            raise AuthenticationError(f"Authentication failed: {err_msg}")
        elif status == 429:
            raise RateLimitError(f"Rate limit exceeded: {err_msg}")
        elif status >= 500:
            raise GatewayServerError(f"Gateway server error ({status}): {err_msg}")
        else:
            raise GatewayClientError(f"Request failed ({status}): {err_msg}")

    # --- Health & Connectivity ---

    def health_live(self) -> Dict[str, Any]:
        """Checks container liveness."""
        url = f"{self.base_url}/health/live"
        try:
            with httpx.Client(timeout=min(self.timeout, 10.0)) as client:
                resp = client.get(url, headers=self._headers())
                self._handle_response_error(resp)
                return resp.json()
        except httpx.ConnectError as exc:
            raise GatewayConnectionError(f"Cannot connect to Gateway at {self.base_url}: {exc}") from exc
        except httpx.TimeoutException as exc:
            raise GatewayConnectionError(f"Gateway connection timed out after {self.timeout}s") from exc

    def health_ready(self) -> Dict[str, Any]:
        """Checks database readiness."""
        url = f"{self.base_url}/health/ready"
        try:
            with httpx.Client(timeout=min(self.timeout, 10.0)) as client:
                resp = client.get(url, headers=self._headers())
                self._handle_response_error(resp)
                return resp.json()
        except httpx.ConnectError as exc:
            raise GatewayConnectionError(f"Cannot connect to Gateway at {self.base_url}: {exc}") from exc

    def verify_auth(self) -> AuthVerifyResponse:
        """Verifies currently configured credentials."""
        url = f"{self.base_url}/v1/auth/verify"
        try:
            with httpx.Client(timeout=self.timeout) as client:
                resp = client.get(url, headers=self._headers())
                self._handle_response_error(resp)
                return AuthVerifyResponse(**resp.json())
        except httpx.ConnectError as exc:
            raise GatewayConnectionError(f"Cannot connect to Gateway at {self.base_url}: {exc}") from exc

    # --- Models & Registry ---

    def list_models(self) -> ModelsResponse:
        """Retrieves list of registered models with capabilities and rate cards."""
        url = f"{self.base_url}/v1/models"
        try:
            with httpx.Client(timeout=self.timeout) as client:
                resp = client.get(url, headers=self._headers())
                self._handle_response_error(resp)
                return ModelsResponse(**resp.json())
        except httpx.ConnectError as exc:
            raise GatewayConnectionError(f"Cannot connect to Gateway at {self.base_url}: {exc}") from exc

    # --- Usage & Cost Analytics ---

    def get_usage(self, since: Optional[float] = None, limit: int = 50) -> UsageAnalyticsResponse:
        """Fetches aggregated usage metrics."""
        url = f"{self.base_url}/v1/analytics/usage"
        params: Dict[str, Any] = {"limit": limit}
        if since is not None:
            params["since"] = since

        try:
            with httpx.Client(timeout=self.timeout) as client:
                resp = client.get(url, headers=self._headers(), params=params)
                self._handle_response_error(resp)
                return UsageAnalyticsResponse(**resp.json())
        except httpx.ConnectError as exc:
            raise GatewayConnectionError(f"Cannot connect to Gateway at {self.base_url}: {exc}") from exc

    def get_cost(self, since: Optional[float] = None) -> CostAnalyticsResponse:
        """Fetches financial cost analytics."""
        url = f"{self.base_url}/v1/analytics/cost"
        params: Dict[str, Any] = {}
        if since is not None:
            params["since"] = since

        try:
            with httpx.Client(timeout=self.timeout) as client:
                resp = client.get(url, headers=self._headers(), params=params)
                self._handle_response_error(resp)
                return CostAnalyticsResponse(**resp.json())
        except httpx.ConnectError as exc:
            raise GatewayConnectionError(f"Cannot connect to Gateway at {self.base_url}: {exc}") from exc

    # --- Routing Decisions ---

    def get_routing_decisions(self, limit: int = 20, trace_id: Optional[str] = None) -> RoutingDecisionsResponse:
        """Queries recent auto-routing decisions."""
        url = f"{self.base_url}/v1/routing/decisions"
        params: Dict[str, Any] = {"limit": limit}
        if trace_id:
            params["trace_id"] = trace_id

        try:
            with httpx.Client(timeout=self.timeout) as client:
                resp = client.get(url, headers=self._headers(), params=params)
                self._handle_response_error(resp)
                return RoutingDecisionsResponse(**resp.json())
        except httpx.ConnectError as exc:
            raise GatewayConnectionError(f"Cannot connect to Gateway at {self.base_url}: {exc}") from exc

    # --- Benchmarking ---

    def run_benchmark(
        self,
        policies: Optional[List[str]] = None,
        sample_size: Optional[int] = None,
    ) -> BenchmarkRunResponse:
        """Triggers evaluation benchmark execution."""
        url = f"{self.base_url}/v1/benchmark/run"
        payload: Dict[str, Any] = {
            "policies": policies or ["adaptive", "always_cheap", "always_strong"],
        }
        if sample_size:
            payload["sample_size"] = sample_size

        try:
            with httpx.Client(timeout=max(self.timeout, 120.0)) as client:
                resp = client.post(url, headers=self._headers(), json=payload)
                self._handle_response_error(resp)
                return BenchmarkRunResponse(**resp.json())
        except httpx.ConnectError as exc:
            raise GatewayConnectionError(f"Cannot connect to Gateway at {self.base_url}: {exc}") from exc

    # --- Agent Modes ---

    def get_session_mode(self, user_id: Optional[str] = None) -> str:
        """Fetches the current persistent session routing mode."""
        url = f"{self.base_url}/api/agents/mode"
        params = {"user_id": user_id} if user_id else {}
        try:
            with httpx.Client(timeout=self.timeout) as client:
                resp = client.get(url, headers=self._headers(), params=params)
                if resp.status_code == 200:
                    return resp.json().get("mode", "auto")
        except Exception:
            pass
        return "auto"

    def set_session_mode(self, mode: str, user_id: Optional[str] = None) -> str:
        """Sets the persistent session routing mode."""
        url = f"{self.base_url}/api/agents/mode"
        payload = {"mode": mode}
        if user_id:
            payload["user_id"] = user_id
        try:
            with httpx.Client(timeout=self.timeout) as client:
                resp = client.post(url, headers=self._headers(), json=payload)
                if resp.status_code == 200:
                    return resp.json().get("mode", mode)
        except Exception:
            pass
        return mode

    # --- Chat Completions & Streaming ---

    def _sanitize_messages(self, messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Sanitizes messages for schema compliance, filtering out empty text-only messages."""
        sanitized: List[Dict[str, Any]] = []
        for msg in messages:
            content = msg.get("content")
            if content is None:
                content = ""
            elif not isinstance(content, str):
                content = str(content)

            # Omit empty text messages without tool calls to avoid string_too_short validation errors
            if not content.strip() and not msg.get("tool_calls"):
                continue

            sanitized.append({**msg, "content": content})

        if not sanitized and messages:
            fallback = messages[-1]
            raw_content = fallback.get("content") or ""
            sanitized.append({**fallback, "content": raw_content.strip() or " "})

        return sanitized

    def chat(
        self,
        messages: List[Dict[str, Any]],
        policy: str = "adaptive",
        mode: Optional[str] = None,
        temperature: float = 0.2,
        max_output_tokens: int = 1024,
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Executes a standard non-streaming chat completion."""
        url = f"{self.base_url}/v1/chat"
        routing_dict: Dict[str, Any] = {"policy": policy}
        if mode:
            routing_dict["mode"] = mode
        payload: Dict[str, Any] = {
            "messages": self._sanitize_messages(messages),
            "routing": routing_dict,
            "mode": mode,
            "parameters": {
                "temperature": temperature,
                "max_output_tokens": max_output_tokens,
            },
            "stream": False,
        }
        if tools:
            payload["tools"] = tools

        retries = 2
        for attempt in range(retries + 1):
            try:
                with httpx.Client(timeout=self.timeout) as client:
                    resp = client.post(url, headers=self._headers(), json=payload)
                    self._handle_response_error(resp)
                    return resp.json()
            except (httpx.ConnectError, httpx.RemoteProtocolError, httpx.ReadTimeout, httpx.ConnectTimeout) as exc:
                if attempt == retries:
                    raise GatewayConnectionError(f"Cannot connect to Gateway at {self.base_url}: {exc}") from exc
                time.sleep(1.0 * (attempt + 1))

    def stream_chat(
        self,
        messages: List[Dict[str, Any]],
        policy: str = "adaptive",
        mode: Optional[str] = None,
        temperature: float = 0.2,
        max_output_tokens: int = 1024,
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> Generator[Dict[str, Any], None, None]:
        """Streams chat completion tokens and metadata chunks over Server-Sent Events."""
        url = f"{self.base_url}/v1/chat"
        routing_dict: Dict[str, Any] = {"policy": policy}
        if mode:
            routing_dict["mode"] = mode
        payload: Dict[str, Any] = {
            "messages": self._sanitize_messages(messages),
            "routing": routing_dict,
            "mode": mode,
            "parameters": {
                "temperature": temperature,
                "max_output_tokens": max_output_tokens,
            },
            "stream": True,
        }
        if tools:
            payload["tools"] = tools

        try:
            with httpx.Client(timeout=self.timeout) as client:
                with client.stream("POST", url, headers=self._headers(), json=payload) as response:
                    self._handle_response_error(response)
                    content_type = response.headers.get("content-type", "")
                    if "text/event-stream" not in content_type:
                        # Fallback if server returned standard JSON instead of SSE
                        raw_text = "".join(response.iter_text())
                        data = json.loads(raw_text)
                        content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
                        yield {"choices": [{"delta": {"content": content}}]}
                        yield data
                        return

                    for line in response.iter_lines():
                        if not line or not line.strip():
                            continue
                        line_str = line.strip()
                        if line_str.startswith("data: "):
                            raw_data = line_str[6:].strip()
                            if raw_data == "[DONE]":
                                break
                            try:
                                chunk = json.loads(raw_data)
                                yield chunk
                            except json.JSONDecodeError:
                                continue
        except httpx.ConnectError as exc:
            raise GatewayConnectionError(f"Cannot connect to Gateway at {self.base_url}: {exc}") from exc

    # ------------------------------------------------------------------
    # Orchestration Engine Client Methods (/api/v1/orchestration)
    # ------------------------------------------------------------------
    def _orch_request(self, method: str, path: str, json_body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        url = f"{self.base_url}/api/v1/orchestration{path}"
        try:
            with httpx.Client(timeout=max(self.timeout, 180.0)) as client:
                resp = client.request(method, url, headers=self._headers(), json=json_body)
                self._handle_response_error(resp)
                return resp.json()
        except httpx.ConnectError as exc:
            raise GatewayConnectionError(f"Cannot connect to Gateway at {self.base_url}: {exc}") from exc

    def orchestrate_plan(self, objective: str, max_budget_usd: float = 2.0) -> Dict[str, Any]:
        return self._orch_request("POST", "/plan", {"objective": objective, "max_budget_usd": max_budget_usd})

    def orchestrate_execute(
        self,
        objective: str,
        user_preference: str = "balanced",
        max_budget_usd: float = 2.0,
    ) -> Dict[str, Any]:
        return self._orch_request(
            "POST",
            "/execute",
            {
                "objective": objective,
                "user_preference": user_preference,
                "max_budget_usd": max_budget_usd,
            },
        )

    def orchestrate_list_workflows(self, limit: int = 20, offset: int = 0) -> Dict[str, Any]:
        return self._orch_request("GET", f"/workflows?limit={limit}&offset={offset}")

    def orchestrate_inspect(self, workflow_id: str) -> Dict[str, Any]:
        return self._orch_request("GET", f"/workflows/{workflow_id}")

    def orchestrate_trace(self, workflow_id: str) -> Dict[str, Any]:
        return self._orch_request("GET", f"/workflows/{workflow_id}/trace")

    def orchestrate_cancel(self, workflow_id: str) -> Dict[str, Any]:
        return self._orch_request("POST", f"/workflows/{workflow_id}/cancel")

    def orchestrate_resume(self, workflow_id: str) -> Dict[str, Any]:
        return self._orch_request("POST", f"/workflows/{workflow_id}/resume")

    def orchestrate_approve(self, workflow_id: str, note: Optional[str] = None) -> Dict[str, Any]:
        return self._orch_request("POST", f"/workflows/{workflow_id}/approve", {"note": note})

    def orchestrate_reject(self, workflow_id: str, note: Optional[str] = None) -> Dict[str, Any]:
        return self._orch_request("POST", f"/workflows/{workflow_id}/reject", {"note": note})

    def orchestrate_agents(self) -> Dict[str, Any]:
        return self._orch_request("GET", "/agents")

    def _voice_request(self, method: str, path: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        url = f"{self.base_url}/v1/voice{path}"
        try:
            with httpx.Client(timeout=self.timeout) as http:
                resp = http.request(method, url, headers=self._headers(), json=payload)
                self._handle_response_error(resp)
                return resp.json()
        except httpx.RequestError as exc:
            raise GatewayConnectionError(f"Failed to connect to gateway voice API: {exc}") from exc

    def create_voice_session(self, language: str = "en") -> Dict[str, Any]:
        return self._voice_request("POST", "/sessions", {"language": language})

    def get_voice_session(self, session_id: str) -> Dict[str, Any]:
        return self._voice_request("GET", f"/sessions/{session_id}")

    def stop_voice_session(self, session_id: str) -> Dict[str, Any]:
        return self._voice_request("POST", f"/sessions/{session_id}/stop")

    def update_voice_session_language(self, session_id: str, language: str) -> Dict[str, Any]:
        return self._voice_request("POST", f"/sessions/{session_id}/language", {"language": language})
