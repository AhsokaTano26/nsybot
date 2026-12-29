from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING

import httpx
from nonebot import get_plugin_config

if TYPE_CHECKING:
    from alibabacloud_tea_openapi.client import Client as OpenApiClient
    from alibabacloud_tea_openapi import models as open_api_models

from .config import Config


def AsyncOpenAI(*args, **kwargs):
    """Load the optional OpenAI SDK only when translating; retain a patchable factory."""
    from openai import AsyncOpenAI as client_type

    return client_type(*args, **kwargs)


def get_config():
    """获取插件配置"""
    return get_plugin_config(Config)


class BaiDu:
    """
    调用百度机器翻译API进行翻译操作
    """
    async def main(self, body=str):
        access_token = await self.get_access_token()
        url = "https://aip.baidubce.com/rpc/2.0/mt/texttrans/v1?access_token=" + access_token

        payload = json.dumps({
            "from": "auto",
            "to": "zh",
            "q": f"{body}"
        }, ensure_ascii=False)
        headers = {
            'Content-Type': 'application/json',
            'Accept': 'application/json'
        }

        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(url, headers=headers, content=payload.encode("utf-8"))

        result = response.json()

        # 多段输入可能逐段返回，任何一段缺失时由调用方回退原文。
        return "\n".join(part["dst"] for part in result["result"]["trans_result"])


    async def get_access_token(self):
        """
        使用 AK，SK 生成鉴权签名（Access Token）
        :return: access_token，或是None(如果错误)
        """
        cfg = get_config()
        url = "https://aip.baidubce.com/oauth/2.0/token"
        params = {"grant_type": "client_credentials", "client_id": cfg.api_key, "client_secret": cfg.secret_key}
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(url, params=params)
        return str(response.json().get("access_token"))



class Ali:
    """
    调用阿里翻译
    """
    def __init__(self):
        pass

    @staticmethod
    def create_client() -> OpenApiClient:
        """
        使用凭据初始化账号Client
        @return: Client
        @throws Exception
        """
        from alibabacloud_tea_openapi.client import Client as OpenApiClient
        from alibabacloud_credentials.client import Client as CredentialClient
        from alibabacloud_tea_openapi import models as open_api_models

        cfg = get_config()
        credential = CredentialClient()
        api_config = open_api_models.Config(
            credential=credential,
            access_key_id=cfg.api_key,
            access_key_secret=cfg.secret_key
        )
        # Endpoint 请参考 https://api.aliyun.com/product/alimt
        api_config.endpoint = f'mt.cn-hangzhou.aliyuncs.com'
        return OpenApiClient(api_config)

    @staticmethod
    def create_api_info() -> open_api_models.Params:
        """
        API 相关
        @param path: string Path parameters
        @return: OpenApi.Params
        """
        from alibabacloud_tea_openapi import models as open_api_models

        params = open_api_models.Params(
            # 接口名称,
            action='TranslateGeneral',
            # 接口版本,
            version='2018-10-12',
            # 接口协议,
            protocol='HTTPS',
            # 接口 HTTP 方法,
            method='POST',
            auth_type='AK',
            style='RPC',
            # 接口 PATH,
            pathname=f'/',
            # 接口请求体内容格式,
            req_body_type='formData',
            # 接口响应体内容格式,
            body_type='json'
        )
        return params

    @staticmethod
    async def main(text: str):
        """
        异步调用
        """
        return await Ali.main_async(text)

    @staticmethod
    async def main_async(text: str):
        """
        异步调用
        """
        from alibabacloud_tea_openapi import models as open_api_models
        from alibabacloud_tea_util import models as util_models

        client = Ali.create_client()
        params = Ali.create_api_info()
        # body params
        body = {}
        body['FormatType'] = 'text'
        body['SourceLanguage'] = 'auto'
        body['TargetLanguage'] = 'zh'
        body['SourceText'] = text
        body['Scene'] = 'general'
        # runtime options
        runtime = util_models.RuntimeOptions()
        request = open_api_models.OpenApiRequest(
            body=body
        )
        # 返回值实际为 Map 类型，可从 Map 中获得三类数据：响应体 body、响应头 headers、HTTP 返回的状态码 statusCode。
        response = await client.call_api_async(params, request, runtime)
        return response['body']['Data']['Translated']


class DeepSeek:
    async def main(self, text):
        cfg = get_config()
        async with AsyncOpenAI(
            api_key=cfg.api_key,
            base_url="https://api.deepseek.com",
            timeout=30,
            max_retries=1,
        ) as client:
            response = await client.chat.completions.create(
                model=cfg.model_name or "deepseek-v4-flash",
                messages=[
                    {
                        "role": "system",
                        "content": "你是一名专业的翻译助手，请将用户输入的内容准确翻译成中文，不要添加任何额外解释。"
                    },
                    {
                        "role": "user",
                        "content": text
                    }
                ],
                stream=False
            )
            choice = response.choices[0]
            if choice.finish_reason != "stop":
                return None
            return choice.message.content



class Ollama:
    """
    调用本地部署ollama进行翻译
    """
    async def remove_think_tags(self,text):
        """
        移除文本中 <think> 和 </think> 标签及其之间的内容
        """
        pattern = r'<think>.*?</think>'
        return re.sub(pattern, '', text, flags=re.DOTALL)

    async def main(self, text, source_lang="日文", target_lang="中文"):
        """
        使用 Ollama 进行翻译

        参数：
        text: 要翻译的文本
        source_lang: 源语言（默认中文）
        target_lang: 目标语言（默认英文）
        model: Ollama 模型名称

        返回：翻译结果字符串
        """
        cfg = get_config()
        model = cfg.model_name
        url = "http://192.168.1.189:11434/api/generate"
        prompt = f"将以下{source_lang}内容翻译成{target_lang}，只返回翻译结果：\n{text}"

        payload = {
            "model": model,
            "prompt": prompt,
            "stream": False,
            "keep_alive": "1s"
        }

        try:
            async with httpx.AsyncClient(timeout=120) as client:
                response = await client.post(url, json=payload)
                response.raise_for_status()
            a = response.json()["response"].strip()
            return await self.remove_think_tags(a)
        except Exception as e:
            print(f"翻译出错: {e}")
            return "翻译失败"
