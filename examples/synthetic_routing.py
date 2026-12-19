"""No network, credentials, or external provider needed."""
from ai_inference_router.core import ChatRequest, ChatResult, Route, Router
from ai_inference_router.adapters import FunctionAdapter

local = FunctionAdapter(lambda request, model: ChatResult("synthetic result"), local=True)
router = Router((Route("local-demo", "chat", "sample-model", local),))
answer = router.dispatch(ChatRequest("chat", (("user", "synthetic text"),)))
print(answer.result.text)
