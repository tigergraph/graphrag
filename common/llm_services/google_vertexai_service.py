import logging
from common.llm_services import LLM_Model
from common.llm_services.capabilities import gemini_ignores_sampling, gemini_temperature
from common.logs.log import req_id_cv
from common.logs.logwriter import LogWriter

logger = logging.getLogger(__name__)


class GoogleVertexAI(LLM_Model):
    def __init__(self, config):
        super().__init__(config)
        from langchain_google_vertexai import VertexAI

        model_name = config["llm_model"]
        model_kwargs = dict(config["model_kwargs"])
        if gemini_ignores_sampling(model_name):
            for name in ("temperature", "top_p", "top_k"):
                model_kwargs.pop(name, None)
        elif "temperature" in model_kwargs:
            model_kwargs["temperature"] = gemini_temperature(model_name, model_kwargs["temperature"])
        self.llm = VertexAI(
            model=model_name, max_output_tokens=1000, **model_kwargs
        )

        self.prompt_path = config["prompt_path"]
        LogWriter.info(
            f"request_id={req_id_cv.get()} instantiated GoogleVertexAI model_name={model_name}"
        )

