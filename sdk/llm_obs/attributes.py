"""OTel span attribute name constants.

GenAI semantic conventions (spec: opentelemetry.io/docs/specs/semconv/gen-ai/)
plus custom llm_obs.* attributes for cost and retrieved context.
"""

# --- GenAI semantic conventions ---
GEN_AI_OPERATION_NAME = "gen_ai.operation.name"
GEN_AI_SYSTEM = "gen_ai.system"
GEN_AI_REQUEST_MODEL = "gen_ai.request.model"
GEN_AI_REQUEST_MAX_TOKENS = "gen_ai.request.max_tokens"
GEN_AI_REQUEST_TEMPERATURE = "gen_ai.request.temperature"
GEN_AI_RESPONSE_MODEL = "gen_ai.response.model"
GEN_AI_USAGE_INPUT_TOKENS = "gen_ai.usage.input_tokens"
GEN_AI_USAGE_OUTPUT_TOKENS = "gen_ai.usage.output_tokens"

# --- Retrieval & MCP attributes ---
PROMPT_VERSION = "prompt.version"
RETRIEVAL_DOC_COUNT = "retrieval.doc_count"
RETRIEVAL_QUALITY_SCORE = "retrieval.quality_score"
RETRIEVAL_AVG_SCORE = "retrieval.avg_score"
RETRIEVAL_IS_POOR = "retrieval.is_poor"
MCP_TOOL_NAME = "mcp.tool.name"
MCP_ATTEMPT = "mcp.attempt"
MCP_RETRY_COUNT = "mcp.retry_count"

# --- Custom llm_obs attributes ---
LLM_OBS_COST_USD = "llm_obs.cost_usd"
LLM_OBS_COST_INR = "llm_obs.cost_inr"
LLM_OBS_COST_MICRO_USD = "llm_obs.cost_micro_usd"
LLM_OBS_HIGH_COST = "llm_obs.high_cost"
LLM_OBS_ROUTE = "llm_obs.route"
LLM_OBS_PROMPT = "llm_obs.prompt"
LLM_OBS_COMPLETION = "llm_obs.completion"
LLM_OBS_RETRIEVED_CONTEXT = "llm_obs.retrieved_context"
LLM_OBS_LATENCY_MS = "llm_obs.latency_ms"
LLM_OBS_TTFT_MS = "llm_obs.ttft_ms"
LLM_OBS_ANSWER_EMPTY = "llm_obs.answer_empty"
LLM_OBS_SILENT_FAILURE = "llm_obs.silent_failure"
RETRIEVAL_QUALITY_SCORE_PCT = "retrieval.quality_score_pct"
