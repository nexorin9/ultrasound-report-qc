"""单一 ModelGateway（Task 6）。

只走 OpenAI-compatible 一种协议：业务层通过本网关调用模型，不直接耦合厂商 SDK。
凭据从环境变量读（MODEL_BASE_URL / MODEL_API_KEY / MODEL_NAME / MODEL_TIMEOUT）。
本层只写调用审计与降级守门记录，不推进业务状态。
"""
