"""
Core Engine điều phối Chatbot AI tích hợp Google Gemini API (Contract v1.1).
----------------------------------------------------------------------------
GHI CHÚ DÀNH CHO LẬP TRÌNH VIÊN (DEVELOPER EXPLANATION):
============================================================================
File này đóng vai trò là "Bộ não trung tâm" (Shared AI Engine) dùng chung cho tất cả các Role:
- Customer Chatbot (Khách hàng - 18 canonical tools)
- Operator Chatbot (Nhân viên điều phối bay)
- Technician Chatbot (Kỹ thuật viên bảo trì / pin)
- Admin Chatbot (Quản trị viên hệ thống)

Nâng cấp theo `DroneOptAI_Customer_Chatbot_FE_BE_Sync_Spec` v1.1:
1. Quản lý `conversation_id` server-side kết hợp giới hạn tối đa 10 messages gần nhất.
2. Bảo vệ Quota bằng Rate Limiter theo `user_id` / IP trước khi gọi Gemini, trả về chuẩn HTTP 429:
   `{"code": "CHAT_RATE_LIMITED", "message": "Assistant is temporarily busy.", "retry_after_seconds": 30}`.
3. Tự động bóc tách `_actions` và chuẩn hóa `data.type` (14 loại chuẩn) + `meta.request_id` để FE render
   UI Card và Action Buttons mà không cần dùng Regex.
"""

import os
import re
import time
import uuid
import asyncio
from collections import defaultdict, deque
from typing import List, Dict, Any, Optional, Callable
from sqlalchemy.ext.asyncio import AsyncSession

try:
    from google import genai
    from google.genai import types
    GENAI_AVAILABLE = True
except (ImportError, ModuleNotFoundError):
    genai = None
    types = None
    GENAI_AVAILABLE = False

from app.core.config import settings
from app.modules.chatbot.schemas import (
    ChatHistoryItem,
    ChatMessageResponse,
    ChatActionItem,
    ChatMeta,
)

# ── Quản lý Lịch sử Hội thoại & Rate Limiting trên RAM ────────────────────────
MAX_HISTORY_MESSAGES = 10
RATE_LIMIT_WINDOW_SECONDS = 60
RATE_LIMIT_MAX_REQUESTS = 12  # Tối đa 12 requests / 60s cho mỗi user/IP

_CONVERSATION_STORE: Dict[str, List[ChatHistoryItem]] = {}
_CONVERSATION_STORE_MAX = 500
_RATE_LIMIT_BUCKETS: Dict[str, deque] = defaultdict(deque)
_RATE_LIMIT_BUCKETS_MAX = 1000
_GENAI_CLIENTS: Dict[str, Any] = {}

# ── Luân phiên (Round-Robin) & Cooldown cho các Model Gemini Free Tier ────────
# Nhóm Lite có quota Free Tier cao nhất (500 RPD / 15 RPM mỗi model) -> luân phiên ưu tiên trước
FREE_HIGH_QUOTA_MODELS: List[str] = [
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
]
# Nhóm Flash tiêu chuẩn (20 RPD / 5 RPM mỗi model) -> dự phòng khi nhóm Lite bận/429
FREE_SECONDARY_MODELS: List[str] = [
    "gemini-3.6-flash",
    "gemini-3.8-flash",
]
MODEL_429_COOLDOWN_SECONDS = 60
MODEL_429_DAILY_COOLDOWN_SECONDS = 300

_MODEL_RR_COUNTER = 0
_MODEL_COOLDOWN_UNTIL: Dict[tuple[int, str], float] = {}


def _collect_gemini_api_keys() -> List[str]:
    """Gom danh sách GEMINI_API_KEY + GEMINI_API_KEYS (không trùng, giữ nguyên thứ tự)."""
    raw_items: List[str] = []
    primary = (settings.GEMINI_API_KEY or os.getenv("GEMINI_API_KEY") or "").strip()
    if primary:
        raw_items.append(primary)
    extra = (getattr(settings, "GEMINI_API_KEYS", "") or os.getenv("GEMINI_API_KEYS") or "").strip()
    if extra:
        for part in extra.split(","):
            k = part.strip()
            if k:
                raw_items.append(k)
    keys: List[str] = []
    for k in raw_items:
        if k not in keys:
            keys.append(k)
    return keys


def _build_rotated_model_candidates() -> List[str]:
    """
    Xây dựng danh sách model luân phiên (round-robin) cho mỗi request:
    - Ưu tiên xoay vòng nhóm Free Tier quota cao (gemini-3.5-flash-lite <-> gemini-3.1-flash-lite)
      để chia đều RPM/RPD, tránh dồn vào model 20 RPD (3.8-flash / 3.6-flash).
    - Tự động nối thêm nhóm dự phòng (gemini-3.6-flash, gemini-3.8-flash) và GEMINI_MODEL cấu hình riêng.
    """
    global _MODEL_RR_COUNTER

    custom_list_raw = (
        getattr(settings, "GEMINI_FALLBACK_MODELS", "") or os.getenv("GEMINI_FALLBACK_MODELS") or ""
    ).strip()
    if custom_list_raw:
        primary_pool = [m.strip() for m in custom_list_raw.split(",") if m.strip()]
        secondary_pool: List[str] = []
    else:
        primary_pool = list(FREE_HIGH_QUOTA_MODELS)
        secondary_pool = list(FREE_SECONDARY_MODELS)
        env_model = (settings.GEMINI_MODEL or os.getenv("GEMINI_MODEL") or "").strip()
        if env_model and env_model not in primary_pool and env_model not in secondary_pool:
            primary_pool.insert(0, env_model)

    if primary_pool:
        offset = _MODEL_RR_COUNTER % len(primary_pool)
        _MODEL_RR_COUNTER += 1
        rotated_primary = primary_pool[offset:] + primary_pool[:offset]
    else:
        rotated_primary = []

    if secondary_pool:
        sec_offset = (_MODEL_RR_COUNTER // max(1, len(primary_pool))) % len(secondary_pool)
        rotated_secondary = secondary_pool[sec_offset:] + secondary_pool[:sec_offset]
    else:
        rotated_secondary = []

    ordered: List[str] = []
    for m in rotated_primary + rotated_secondary:
        if m and m not in ordered:
            ordered.append(m)
    return ordered


def _is_daily_quota_error(err_text: str) -> bool:
    low = err_text.lower()
    return any(tok in low for tok in ("perday", "per_day", "rpd", "daily", "requestsperday"))

# ── Tốc độ & hạn mức Gemini ───────────────────────────────────────────────────
LLM_CALL_TIMEOUT_S = 10.0      # timeout cho mỗi lần gọi 1 model
LLM_TOTAL_BUDGET_S = 30.0      # tổng thời gian tối đa cho các lần thử model của 1 lượt gọi
MAX_OUTPUT_TOKENS = 900

# ── Ngôn ngữ trả lời ──────────────────────────────────────────────────────────
_VI_DIACRITICS = re.compile(
    "[àáạảãâầấậẩẫăằắặẳẵèéẹẻẽêềếệểễìíịỉĩòóọỏõôồốộổỗơờớợởỡùúụủũưừứựửữỳýỵỷỹđ]", re.IGNORECASE
)
# Tiếng Việt gõ không dấu (vd: "toi muon doi hub")
_VI_PLAIN_WORDS = re.compile(
    r"\b(toi|minh|khong|duoc|muon|lam sao|the nao|bao nhieu|don hang|giao hang|nhan hang|thanh toan|hoan tien|"
    r"huy don|su co|xin chao|cam on|giup|phi ship|diem giao|diem nhan)\b",
    re.IGNORECASE,
)


def detect_language(message: str, history: Optional[List[ChatHistoryItem]] = None) -> str:
    """Trả về 'vi' nếu người dùng viết tiếng Việt (có dấu hoặc không dấu), ngược lại 'en'."""
    if _VI_DIACRITICS.search(message) or _VI_PLAIN_WORDS.search(message):
        return "vi"
    for item in reversed(history or []):
        if item.role.lower() == "user":
            return "vi" if (_VI_DIACRITICS.search(item.content) or _VI_PLAIN_WORDS.search(item.content)) else "en"
    return "en"


_TEXTS = {
    "busy": {
        "en": "Assistant is temporarily busy. Please try again in a moment.",
        "vi": "Trợ lý đang xử lý nhiều yêu cầu. Vui lòng thử lại sau ít giây.",
    },
    "busy_local": {
        "en": "You are sending messages too quickly. Please wait a moment before asking again.",
        "vi": "Bạn gửi tin nhắn hơi nhanh. Vui lòng chờ một chút rồi hỏi tiếp nhé.",
    },
    "unclear": {
        "en": "Sorry, I did not quite understand your request. Could you please clarify?",
        "vi": "Xin lỗi, mình chưa hiểu rõ yêu cầu của bạn. Bạn có thể nói rõ hơn được không?",
    },
    "retrieved": {
        "en": "I have retrieved the requested information for you.",
        "vi": "Mình đã tra cứu xong thông tin bạn yêu cầu.",
    },
    "error": {
        "en": "Sorry, I could not reach the AI service right now. Please try again in a moment.",
        "vi": "Xin lỗi, hiện mình chưa kết nối được với dịch vụ AI. Vui lòng thử lại sau ít phút.",
    },
    "summarize": {
        "en": "Based on the retrieved data above, please answer the user's question clearly and helpfully in English.",
        "vi": "Dựa trên dữ liệu đã tra cứu ở trên, hãy trả lời câu hỏi của khách hàng rõ ràng, hữu ích và HOÀN TOÀN bằng tiếng Việt.",
    },
}


def _language_directive(lang: str) -> str:
    if lang == "vi":
        return (
            "\n\nLANGUAGE (HIGHEST PRIORITY): The customer is writing in Vietnamese. Reply ENTIRELY in natural, friendly "
            "Vietnamese (translate any English text returned by tools; keep order IDs, hub names and VND amounts unchanged)."
        )
    return "\n\nLANGUAGE: Reply in the same language the customer uses (default English)."


def _get_genai_client(api_key: str) -> Any:
    client = _GENAI_CLIENTS.get(api_key)
    if client is None:
        client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                timeout=12000,  # 12s (Google API yêu cầu tối thiểu 10s)
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )
        _GENAI_CLIENTS[api_key] = client
    return client


class ChatRateLimitError(Exception):
    """Ngoại lệ khi vượt quá giới hạn tần suất gọi Chatbot (HTTP 429)."""

    def __init__(self, retry_after_seconds: int = 30, message: str = "Assistant is temporarily busy."):
        self.retry_after_seconds = retry_after_seconds
        self.message = message
        super().__init__(message)


def check_rate_limit(rate_key: str, lang: str = "en") -> None:
    """Kiểm tra tần suất gửi tin nhắn theo user_id hoặc IP."""
    now = time.time()
    if len(_RATE_LIMIT_BUCKETS) > _RATE_LIMIT_BUCKETS_MAX:
        stale_keys = [k for k, b in _RATE_LIMIT_BUCKETS.items() if not b or (now - b[-1]) > RATE_LIMIT_WINDOW_SECONDS]
        for k in stale_keys:
            _RATE_LIMIT_BUCKETS.pop(k, None)
    bucket = _RATE_LIMIT_BUCKETS[rate_key]
    while bucket and (now - bucket[0]) > RATE_LIMIT_WINDOW_SECONDS:
        bucket.popleft()

    if len(bucket) >= RATE_LIMIT_MAX_REQUESTS:
        oldest = bucket[0]
        retry_after = max(int(RATE_LIMIT_WINDOW_SECONDS - (now - oldest)) + 1, 5)
        raise ChatRateLimitError(
            retry_after_seconds=retry_after,
            message=_TEXTS["busy_local"][lang],
        )
    bucket.append(now)


async def execute_agent_chat(
    db: Optional[AsyncSession],
    message: str,
    history: List[ChatHistoryItem],
    system_instruction: str,
    gemini_tools: Optional[List[Any]] = None,
    tools_map: Optional[Dict[str, Callable]] = None,
    current_user_id: Optional[str] = None,
    conversation_id: Optional[str] = None,
    rate_limit_key: Optional[str] = None,
) -> ChatMessageResponse:
    """
    Hàm thực thi chat chung cho mọi role theo chuẩn Contract v1.1.
    """
    if tools_map is None:
        tools_map = {}

    conv_id = (conversation_id or "").strip() or f"chat_{uuid.uuid4().hex[:12]}"
    req_id = f"req_{uuid.uuid4().hex[:10]}"
    meta = ChatMeta(request_id=req_id)

    lang = detect_language(message, history)
    system_instruction = system_instruction + _language_directive(lang)

    # Kiểm tra Rate Limit theo user/IP trước khi gọi Gemini
    effective_rate_key = rate_limit_key or (f"user:{current_user_id}" if current_user_id else f"conv:{conv_id}")
    check_rate_limit(effective_rate_key, lang)

    # 0. Kiểm tra xem thư viện google-genai đã được cài đặt chưa
    if not GENAI_AVAILABLE:
        return ChatMessageResponse(
            conversation_id=conv_id,
            reply=(
                "**AI library (`google-genai`) is not installed on the backend server.**\n\n"
                "Developers: please stop the backend server (Ctrl+C) and run:\n"
                "```bash\n"
                "pip install google-genai==2.29.0\n"
                "```"
            ),
            tools_called=[],
            data={"type": "generic_answer", "code": "AI_UNAVAILABLE"},
            actions=[],
            meta=meta,
        )

    # 1. Kiểm tra API Key (hỗ trợ 1 hoặc nhiều key qua GEMINI_API_KEY / GEMINI_API_KEYS)
    api_keys = _collect_gemini_api_keys()
    if not api_keys:
        return ChatMessageResponse(
            conversation_id=conv_id,
            reply=(
                "**Missing API Key:** `GEMINI_API_KEY` is not configured in the `.env` file."
            ),
            tools_called=[],
            data={"type": "generic_answer", "code": "AI_UNAVAILABLE"},
            actions=[],
            meta=meta,
        )

    fallback_models = _build_rotated_model_candidates()

    # 2. Chuẩn bị lịch sử hội thoại (giới hạn 10 tin nhắn gần nhất)
    store_key = f"{current_user_id or 'anon'}:{conv_id}"
    effective_history = list(history) if history else list(_CONVERSATION_STORE.get(store_key, []))
    effective_history = effective_history[-MAX_HISTORY_MESSAGES:]

    contents: List[Any] = []
    for item in effective_history:
        role = "user" if item.role.lower() == "user" else "model"
        contents.append(
            types.Content(
                role=role,
                parts=[types.Part.from_text(text=item.content[:2000])],
            )
        )

    contents.append(
        types.Content(
            role="user",
            parts=[types.Part.from_text(text=message[:2000])],
        )
    )

    config = types.GenerateContentConfig(
        system_instruction=system_instruction,
        tools=gemini_tools if gemini_tools else None,
        temperature=0.2,
        max_output_tokens=MAX_OUTPUT_TOKENS,
    )

    tools_called: List[str] = []
    merged_data: Optional[Dict[str, Any]] = None
    collected_actions: List[ChatActionItem] = []

    deadline = time.monotonic() + LLM_TOTAL_BUDGET_S

    async def call_gemini(cnts, override_config: Optional[Any] = None):
        cfg = override_config or config
        now_ts = time.time()

        # Tạo danh sách ứng viên (key_idx, api_key, model) theo thứ tự model luân phiên
        all_candidates = [
            (k_idx, k_val, m_name)
            for m_name in fallback_models
            for k_idx, k_val in enumerate(api_keys)
        ]

        ready_candidates = [
            cand for cand in all_candidates
            if _MODEL_COOLDOWN_UNTIL.get((cand[0], cand[2]), 0.0) <= now_ts
        ]

        if not ready_candidates:
            # Tất cả cặp (key, model) đều đang trong cooldown 429
            remaining_secs = [
                max(1.0, _MODEL_COOLDOWN_UNTIL.get((cand[0], cand[2]), now_ts) - now_ts)
                for cand in all_candidates
            ]
            retry_after = max(5, min(20, int(min(remaining_secs)) + 1))
            print(
                f"[CHATBOT] All {len(all_candidates)} Gemini (key, model) pairs are in 429 cooldown. "
                f"retry_after={retry_after}s",
                flush=True,
            )
            raise ChatRateLimitError(
                retry_after_seconds=retry_after,
                message=_TEXTS["busy"][lang],
            )

        last_err = None
        saw_rate_limit = False

        for k_idx, k_val, candidate_model in ready_candidates:
            remaining = deadline - time.monotonic()
            if remaining <= 1.0:
                break  # hết ngân sách thời gian: không thử thêm model
            client = _get_genai_client(k_val)
            try:
                return await asyncio.wait_for(
                    client.aio.models.generate_content(
                        model=candidate_model,
                        contents=cnts,
                        config=cfg,
                    ),
                    timeout=min(LLM_CALL_TIMEOUT_S, remaining),
                )
            except asyncio.TimeoutError as e:
                last_err = e
                print(
                    f"[CHATBOT] Timeout on key#{k_idx + 1} model={candidate_model}, switching to next model...",
                    flush=True,
                )
                continue
            except Exception as e:
                last_err = e
                err_text = str(e)
                if "429" in err_text or "RESOURCE_EXHAUSTED" in err_text:
                    saw_rate_limit = True
                    cd_sec = (
                        MODEL_429_DAILY_COOLDOWN_SECONDS
                        if _is_daily_quota_error(err_text)
                        else MODEL_429_COOLDOWN_SECONDS
                    )
                    _MODEL_COOLDOWN_UNTIL[(k_idx, candidate_model)] = time.time() + cd_sec
                    print(
                        f"[CHATBOT] 429 RESOURCE_EXHAUSTED on key#{k_idx + 1} model={candidate_model} "
                        f"(cooldown {cd_sec}s), rotating to next model...",
                        flush=True,
                    )
                    continue
                if any(code in err_text for code in ("503", "UNAVAILABLE", "504", "DEADLINE_EXCEEDED", "404", "NOT_FOUND")):
                    print(
                        f"[CHATBOT] Transient error on key#{k_idx + 1} model={candidate_model}: {err_text[:120]}, "
                        f"switching to next model...",
                        flush=True,
                    )
                    continue
                raise e

        if saw_rate_limit:
            raise ChatRateLimitError(
                retry_after_seconds=15,
                message=_TEXTS["busy"][lang],
            )
        raise last_err or RuntimeError("All Gemini fallback models timed out or are unavailable.")

    try:
        # 3. Vòng lặp Agentic Tool Loop (Tối đa 4 vòng để giải quyết các câu hỏi chuỗi như: tìm Hub -> tính phí -> trả lời)
        MAX_TOOL_ROUNDS = 4
        final_reply = ""

        for round_idx in range(MAX_TOOL_ROUNDS):
            response = await call_gemini(contents)

            # Nếu Gemini không yêu cầu gọi tool nữa, lấy câu trả lời văn bản
            if not response.function_calls:
                final_reply = response.text or _TEXTS["unclear"][lang]
                break

            # Nếu Gemini yêu cầu gọi Tools:
            if response.candidates and response.candidates[0].content:
                contents.append(response.candidates[0].content)

            async def run_tool(call):
                call_name = call.name
                call_args = call.args or {}
                func = tools_map.get(call_name)
                if not func:
                    return call_name, {
                        "type": "generic_answer",
                        "code": "TOOL_UNAVAILABLE",
                        "error": f"Tool '{call_name}' does not exist in the system.",
                    }
                try:
                    if db is not None:
                        raw_result = await func(db=db, current_user_id=current_user_id, **call_args)
                    else:
                        from app.database.db import AsyncSessionLocal
                        async with AsyncSessionLocal() as tool_db:
                            raw_result = await func(db=tool_db, current_user_id=current_user_id, **call_args)
                except Exception as tool_err:
                    print(f"[CHATBOT] Tool {call_name} failed: {tool_err}")
                    return call_name, {"type": "generic_answer", "code": "TOOL_ERROR", "error": "Tool failed, please answer with what you know or ask the user to retry."}
                return call_name, raw_result

            # Các tool độc lập nên chạy song song (mỗi tool dùng session DB riêng) để giảm độ trễ
            for call in response.function_calls:
                tools_called.append(call.name)
            results = await asyncio.gather(*(run_tool(c) for c in response.function_calls))

            function_response_parts: List[Any] = []
            for call_name, raw_result in results:
                if isinstance(raw_result, dict):
                    tool_result = dict(raw_result)
                    raw_actions = tool_result.pop("_actions", None) or []
                    for act in raw_actions:
                        if isinstance(act, dict) and act.get("type") and act.get("label"):
                            collected_actions.append(ChatActionItem(**act))
                    if merged_data is None:
                        merged_data = dict(tool_result)
                    else:
                        for k, v in tool_result.items():
                            if k == "type" and merged_data.get("type"):
                                continue
                            merged_data[k] = v
                else:
                    tool_result = {"result": raw_result}

                function_response_parts.append(
                    types.Part.from_function_response(
                        name=call_name,
                        response={"result": tool_result},
                    )
                )

            contents.append(
                types.Content(
                    role="user",
                    parts=function_response_parts,
                )
            )
        else:
            # Nếu sau 4 vòng lặp mà Gemini vẫn chưa ra text, yêu cầu Gemini tổng hợp câu trả lời
            try:
                summary_config = types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    temperature=0.3,
                )
                summary_res = await call_gemini(
                    contents + [
                        types.Content(
                            role="user",
                            parts=[types.Part.from_text(text=_TEXTS["summarize"][lang])],
                        )
                    ],
                    override_config=summary_config,
                )
                final_reply = summary_res.text or _TEXTS["retrieved"][lang]
            except Exception:
                final_reply = _TEXTS["retrieved"][lang]

        # Đảm bảo `data` luôn có trường `type` chuẩn để FE render không cần regex
        if merged_data is None:
            merged_data = {"type": "generic_answer"}
        elif "type" not in merged_data:
            merged_data["type"] = "generic_answer"

        # Deduplicate actions by (type, href)
        unique_actions: List[ChatActionItem] = []
        seen_act = set()
        for a in collected_actions:
            key = (a.type, a.href or "")
            if key not in seen_act:
                seen_act.add(key)
                unique_actions.append(a)

        # Lưu lịch sử hội thoại theo conversation_id (tối đa 10 messages)
        updated_history = effective_history + [
            ChatHistoryItem(role="user", content=message[:2000]),
            ChatHistoryItem(role="model", content=final_reply[:2000]),
        ]
        _CONVERSATION_STORE[store_key] = updated_history[-MAX_HISTORY_MESSAGES:]

        return ChatMessageResponse(
            conversation_id=conv_id,
            reply=final_reply,
            tools_called=tools_called,
            data=merged_data,
            actions=unique_actions,
            meta=meta,
        )

    except ChatRateLimitError:
        raise
    except Exception as e:
        print(f"[CHATBOT] AI service error: {e}")
        return ChatMessageResponse(
            conversation_id=conv_id,
            reply=_TEXTS["error"][lang],
            tools_called=tools_called,
            data={"type": "generic_answer", "code": "AI_UNAVAILABLE"},
            actions=[],
            meta=meta,
        )
