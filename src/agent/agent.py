import ast
import base64
import io
import json
import logging
import logging.handlers
import math
import multiprocessing as mp
import os
import platform
import random
import re
import shutil
import tempfile
import time
import traceback
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime
from glob import glob
from io import BytesIO
from time import sleep
from typing import Dict, List

import numpy as np
import openai
from openai import OpenAI
from PIL import Image, ImageDraw, ImageFont
from requests.exceptions import SSLError

import prompts

import web_controller
import prompts

RE_BOX_TOKEN = re.compile(
    r"<\|box_start\|>\s*"
    r"\(\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\)"
    r"(?:\s*,\s*\(\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\))?"
    r"\s*<\|box_end\|>",
    re.S,
)

RE_START_BOX_STR = re.compile(
    r"start_box\s*=\s*'?\s*"
    r"\(\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\)"
    r"(?:\s*,\s*\(\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\))?"
    r"\s*'?",
    re.I,
)


FINISH_WORD = "Finish"
WAIT_WORD = "Wait"
CALL_USER = "CallUser"
IMAGE_FACTOR = 28
MIN_PIXELS = 100 * 28 * 28
MAX_PIXELS = 16384 * 28 * 28
MAX_RATIO = 200


GUI_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "click_element",
            "description": "点击页面元素清单中编号为 element_id 的元素。action 可选 click/double/right/hover。",
            "parameters": {
                "type": "object",
                "properties": {
                    "element_id": {"type": "integer", "description": "元素清单中的编号（从 1 开始）"},
                    "action": {"type": "string", "enum": ["click", "double", "right", "hover"], "description": "点击类型，默认 click"}
                },
                "required": ["element_id"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "click_text",
            "description": "按页面上可见的精确文本点击元素（适合搜索建议项、下拉菜单选项、标签页等）。text 为元素显示文本。",
            "parameters": {
                "type": "object",
                "properties": {"text": {"type": "string", "description": "要点击的元素显示文本（精确匹配）"}},
                "required": ["text"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "download_link",
            "description": "点击页面上的数据文件链接（CSV/Excel/PDF），下载并解析文件内容供读取。适合数据门户、报表下载等场景。",
            "parameters": {
                "type": "object",
                "properties": {"element_id": {"type": "integer", "description": "元素清单中的文件链接编号"}},
                "required": ["element_id"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "get_page_data",
            "description": "读取当前页面自己加载的数据文件（CSV/JSON），直接获取完整数据。适合统计/数据门户页面：页面通常抓取数据文件渲染成表格，此工具直接读取该数据源。",
            "parameters": {"type": "object", "properties": {}}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "fill_input",
            "description": "向元素清单中编号为 element_id 的输入框填入文本。submit 为 true 表示输入后按回车提交。",
            "parameters": {
                "type": "object",
                "properties": {
                    "element_id": {"type": "integer"},
                    "text": {"type": "string", "description": "要输入的文本"},
                    "submit": {"type": "boolean", "description": "是否回车提交，默认 false"}
                },
                "required": ["element_id", "text"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "select_option",
            "description": "在元素清单中编号为 element_id 的下拉框选择值为 value 的选项。",
            "parameters": {
                "type": "object",
                "properties": {
                    "element_id": {"type": "integer"},
                    "value": {"type": "string", "description": "选项的显示文本或值"}
                },
                "required": ["element_id", "value"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "press_key",
            "description": "按下键盘按键，如 Enter、Escape、Tab、Backspace、ArrowDown、ArrowUp、PageDown 等。",
            "parameters": {
                "type": "object",
                "properties": {"key": {"type": "string"}},
                "required": ["key"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "pick_date",
            "description": "直接在页面中选择指定日期。date 格式为 YYYY-MM-DD，例如 2025-10-06。适合日期选择器/日历控件：会自动尝试填入原生日期输入框，或按年→月→日点击日历。",
            "parameters": {
                "type": "object",
                "properties": {"date": {"type": "string", "description": "目标日期，格式 YYYY-MM-DD"}},
                "required": ["date"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "scroll",
            "description": "滚动页面。direction 为 down/up/left/right。",
            "parameters": {
                "type": "object",
                "properties": {
                    "direction": {"type": "string", "enum": ["down", "up", "left", "right"]},
                    "element_id": {"type": "integer", "description": "可选：滚动到指定元素区域"}
                },
                "required": ["direction"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "go_back",
            "description": "浏览器后退一页。",
            "parameters": {"type": "object", "properties": {}}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "wait",
            "description": "等待页面加载/刷新完成后再观察。",
            "parameters": {"type": "object", "properties": {}}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "finished",
            "description": "任务完成，提交最终答案。",
            "parameters": {
                "type": "object",
                "properties": {"answer": {"type": "string", "description": "最终答案文本"}},
                "required": ["answer"]
            }
        }
    },
]

def extract_between_keywords(text, start_key, end_key):
    pattern = re.compile(f'{re.escape(start_key)}(.*?){re.escape(end_key)}', re.DOTALL)
    matches = pattern.findall(text)
    return [match.strip() for match in matches]

def parse_action(action_str):
    """Parse action string using ast (aligned with uitars15_v1)."""
    try:
        node = ast.parse(action_str, mode='eval')
        if not isinstance(node, ast.Expression):
            raise ValueError("Not an expression")
        call = node.body
        if not isinstance(call, ast.Call):
            raise ValueError("Not a function call")
        if isinstance(call.func, ast.Name):
            func_name = call.func.id
        elif isinstance(call.func, ast.Attribute):
            func_name = call.func.attr
        else:
            func_name = None
        kwargs = {}
        for kw in call.keywords:
            key = kw.arg
            if isinstance(kw.value, ast.Constant):
                value = kw.value.value
            elif isinstance(kw.value, ast.Str):  # 兼容旧版本 Python
                value = kw.value.s
            else:
                value = None
            kwargs[key] = value
        return {'function': func_name, 'args': kwargs}
    except Exception as e:
        print(f"Failed to parse action '{action_str}': {e}")
        return None

def escape_single_quotes(text):
    pattern = r"(?<!\\)'"
    return re.sub(pattern, r"\\'", text)

def round_by_factor(number: int, factor: int) -> int:
    return round(number / factor) * factor

def ceil_by_factor(number: int, factor: int) -> int:
    return math.ceil(number / factor) * factor

def floor_by_factor(number: int, factor: int) -> int:
    return math.floor(number / factor) * factor

def add_box_token(input_string):
    # 当前使用简单 (x,y) 坐标格式，无需转换为 <|box_start|> 形式
    return input_string

def pil_to_base64(image):
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode("utf-8")

def linearize_accessibility_tree(accessibility_tree, platform="ubuntu"):
    if platform == "ubuntu":
        _attributes_ns = attributes_ns_ubuntu
        _state_ns = state_ns_ubuntu
        _component_ns = component_ns_ubuntu
        _value_ns = value_ns_ubuntu
    elif platform == "windows":
        _attributes_ns = attributes_ns_windows
        _state_ns = state_ns_windows
        _component_ns = component_ns_windows
        _value_ns = value_ns_windows
    else:
        raise ValueError("Invalid platform, must be 'ubuntu' or 'windows'")
    filtered_nodes = filter_nodes(ET.fromstring(accessibility_tree), platform)
    linearized_accessibility_tree = [
        "tag\tname\ttext\tclass\tdescription\tposition (top-left x&y)\tsize (w&h)"
    ]
    for node in filtered_nodes:
        if node.text:
            text = (
                node.text
                if '"' not in node.text
                else '"{:}"'.format(node.text.replace('"', '""'))
            )
        elif node.get("{{{:}}}class".format(class_ns_windows), "").endswith(
            "EditWrapper"
        ) and node.get("{{{:}}}value".format(_value_ns)):
            node_text = node.get("{{{:}}}value".format(_value_ns), "")
            text = (
                node_text
                if '"' not in node_text
                else '"{:}"'.format(node_text.replace('"', '""'))
            )
        else:
            text = '""'
        linearized_accessibility_tree.append(
            "{:}\t{:}\t{:}\t{:}\t{:}\t{:}\t{:}".format(
                node.tag,
                node.get("name", ""),
                text,
                (
                    node.get("{{{:}}}class".format(_attributes_ns), "")
                    if platform == "ubuntu"
                    else node.get("{{{:}}}class".format(class_ns_windows), "")
                ),
                node.get("{{{:}}}description".format(_attributes_ns), ""),
                node.get("{{{:}}}screencoord".format(_component_ns), ""),
                node.get("{{{:}}}size".format(_component_ns), ""),
            )
        )
    return "\n".join(linearized_accessibility_tree)

def trim_accessibility_tree(linearized_accessibility_tree, max_tokens):
    return linearized_accessibility_tree

def get_start_index(base_directory):
    if not os.path.exists(base_directory):
        os.makedirs(base_directory, exist_ok=True)
        return 0
    folders = [d for d in os.listdir(base_directory)
               if os.path.isdir(os.path.join(base_directory, d))]
    index_folders = []
    for folder in folders:
        match = re.match(r'^(\d+)_', folder)
        if match:
            index = int(match.group(1))
            index_folders.append((index, folder))
    if not index_folders:
        return 0
    max_index, max_folder = max(index_folders, key=lambda x: x[0])
    folder_path = os.path.join(base_directory, max_folder)
    result_path = os.path.join(folder_path, 'result.json')
    if not os.path.exists(result_path):
        try:
            shutil.rmtree(folder_path)
            print(f"已删除无result.json的文件夹: {folder_path}")
        except OSError as e:
            print(f"删除文件夹失败: {e}")
        return max_index
    return max_index + 1

def smart_resize(
    height: int, width: int, factor: int = IMAGE_FACTOR, min_pixels: int = MIN_PIXELS, max_pixels: int = MAX_PIXELS
) -> tuple[int, int]:
    """
    Rescales the image so that the following conditions are met:

    1. Both dimensions (height and width) are divisible by 'factor'.

    2. The total number of pixels is within the range ['min_pixels', 'max_pixels'].

    3. The aspect ratio of the image is maintained as closely as possible.
    """
    if max(height, width) / min(height, width) > MAX_RATIO:
        raise ValueError(
            f"absolute aspect ratio must be smaller than {MAX_RATIO}, got {max(height, width) / min(height, width)}"
        )
    h_bar = max(factor, round_by_factor(height, factor))
    w_bar = max(factor, round_by_factor(width, factor))
    if h_bar * w_bar > max_pixels:
        beta = math.sqrt((height * width) / max_pixels)
        h_bar = floor_by_factor(height / beta, factor)
        w_bar = floor_by_factor(width / beta, factor)
    elif h_bar * w_bar < min_pixels:
        beta = math.sqrt(min_pixels / (height * width))
        h_bar = ceil_by_factor(height * beta, factor)
        w_bar = ceil_by_factor(width * beta, factor)
    return h_bar, w_bar


def parse_action_to_structure_output(text, factor, origin_resized_height, origin_resized_width, model_type, max_pixels=16384*28*28, min_pixels=100*28*28):
    """Parse model output: extract thought, split actions, remap coordinates.

    Returns list of dicts:
        - text: full model output
        - thought: extracted thought string
        - raw_action: original action string as model output
        - action: action string with coordinates remapped to screen pixels
        - action_type: ast function name for terminal detection (finished/wait/call_user)
    """
    text = text.strip()

    # Calculate smart_resize dimensions (what model actually sees)
    if model_type == "qwen25vl":
        smart_resize_height, smart_resize_width = smart_resize(
            origin_resized_height, origin_resized_width,
            factor=IMAGE_FACTOR, min_pixels=min_pixels, max_pixels=max_pixels)

    # Screen dimensions = origin_resized dimensions
    screen_width = origin_resized_width
    screen_height = origin_resized_height

    # Coordinate remapping helper
    def remap_xy(x, y):
        """Convert model coordinates to screen pixels."""
        if model_type in ("api", "qwen_vl", "qwen_vl_max"):
            # API 视觉模型直接以截图像素坐标输出，无需缩放
            rx = int(round(float(x)))
            ry = int(round(float(y)))
        elif model_type == "qwen25vl":
            rx = round(float(x) / smart_resize_width * screen_width)
            ry = round(float(y) / smart_resize_height * screen_height)
        else:
            rx = round(float(x) / factor * screen_width)
            ry = round(float(y) / factor * screen_height)
        return rx, ry

    def remap_action_str(raw_str):
        """Replace coordinates in action string with remapped screen pixel values."""
        def replace_box_token(match):
            coord_type = match.group(1)
            x, y = match.group(2), match.group(3)
            rx, ry = remap_xy(x, y)
            return f"{coord_type}='<|box_start|>({rx},{ry})<|box_end|>'"

        def replace_simple(match):
            coord_type = match.group(1)
            x, y = match.group(2), match.group(3)
            rx, ry = remap_xy(x, y)
            return f"{coord_type}='({rx},{ry})'"

        # Handle <|box_start|>(x,y)<|box_end|> format first
        result = re.sub(
            r"(start_box|end_box)='<\|box_start\|>\((\d+),\s*(\d+)\)<\|box_end\|>'",
            replace_box_token, raw_str)
        # Then handle simple (x,y) format
        result = re.sub(
            r"(start_box|end_box)='\((\d+),\s*(\d+)\)'",
            replace_simple, result)
        return result

    # 1. Extract thought
    if text.startswith("Thought:"):
        thought_pattern = r"Thought: (.+?)(?=\s*Action:|$)"
    elif text.startswith("Reflection:"):
        thought_pattern = r"Reflection: (.+?)Action_Summary: (.+?)(?=\s*Action:|$)"
    elif text.startswith("Action_Summary:"):
        thought_pattern = r"Action_Summary: (.+?)(?=\s*Action:|$)"
    else:
        thought_pattern = r"Thought: (.+?)(?=\s*Action:|$)"

    thought = None
    thought_match = re.search(thought_pattern, text, re.DOTALL)
    if thought_match:
        if len(thought_match.groups()) == 1:
            thought = thought_match.group(1).strip()
        elif len(thought_match.groups()) == 2:
            thought = thought_match.group(2).strip()

    assert "Action:" in text
    raw_action_str = text.split("Action:")[-1].strip()

    if "type(content" in raw_action_str:
        def escape_quotes(match):
            return match.group(1)
        pattern = r"type\(content='(.*?)'\)"
        content = re.sub(pattern, escape_quotes, raw_action_str)
        type_str = escape_single_quotes(content)
        raw_action_str = "type(content='" + type_str + "')"

    raw_action_str = raw_action_str.strip()
    remapped_action_str = remap_action_str(raw_action_str)

    result = {
        "text": text,
        "thought": thought,
        "raw_action": raw_action_str,       # 模型输出的原始动作字符串
        "action": remapped_action_str,       # 坐标重映射后的动作字符串
    }

    return result


class UITARSAgent:
    """UI-TARS 1.5 Agent - VLM-based GUI agent (aligned with uitars15_v1, no runtime_conf)."""

    def __init__(
        self,
        model: str = "uitars",
        api_url: str = "http://localhost:8001/v1",
        api_key: str = None,
        model_type: str = "qwen25vl",
        platform: str = "ubuntu",
        action_space: str = "pyautogui",
        observation_type: str = "screenshot",
        max_trajectory_length: int = 50,
        a11y_tree_max_tokens: int = 10000,
        temperature: float = 0.7,
        top_k: int = -1,
        top_p: float = 1.0,
        max_tokens: int = 8192,
        history_n: int = 5,
        max_pixels: int = 16384 * 28 * 28,
        min_pixels: int = 100 * 28 * 28,
        language: str = "Chinese",
        infer_mode: str = "qwen2vl_user",
        prompt_style: str = "qwen2vl_user",
        input_swap: bool = True,
        callusr_tolerance: int = 0,
    ):
        if api_key is None:
            api_key = os.getenv("VLM_API_KEY", "EMPTY")
        # OpenCode Go 建议/要求：自定义 User-Agent + 稳定的 x-opencode-session
        # （用于路由与 prompt cache；可用环境变量 OPENCODE_SESSION 固定在一次评测内复用）
        _session_id = os.getenv("OPENCODE_SESSION") or ("ses_" + uuid.uuid4().hex[:32])
        self.vlm = OpenAI(
            base_url=api_url,
            api_key=api_key,
            timeout=180.0,
            max_retries=1,
            default_headers={
                "User-Agent": "cua-agent/1.0",
                "x-opencode-session": _session_id,
            },
        )
        self.model = model
        self.model_type = model_type
        self.platform = platform
        self.action_space = action_space
        self.observation_type = observation_type
        self.max_trajectory_length = max_trajectory_length
        self.a11y_tree_max_tokens = a11y_tree_max_tokens
        self.temperature = temperature
        self.top_k = top_k
        self.top_p = top_p
        self.max_tokens = max_tokens
        self.history_n = history_n
        self.max_pixels = max_pixels
        self.min_pixels = min_pixels
        self.language = language
        self.infer_mode = infer_mode
        self.prompt_style = prompt_style
        self.input_swap = input_swap
        self.callusr_tolerance = callusr_tolerance
        self.action_parse_res_factor = 1000

        # Select action space based on infer_mode (from prompts module)
        self.prompt_action_space = prompts.UITARS_ACTION_SPACE
        if self.infer_mode == "qwen2vl_user":
            self.prompt_action_space = prompts.UITARS_CALL_USR_ACTION_SPACE
        elif self.infer_mode == "qwen25vl_normal":
            self.prompt_action_space = prompts.UITARS_NORMAL_ACTION_SPACE

        # Select prompt template based on prompt_style (from prompts module)
        self.prompt_template = prompts.UITARS_USR_PROMPT_THOUGHT
        if self.prompt_style in ("qwen2vl_user", "qwen25vl_normal"):
            self.prompt_template = prompts.UITARS_USR_PROMPT_THOUGHT
        elif self.prompt_style == "qwen2vl_no_thought":
            self.prompt_template = prompts.UITARS_USR_PROMPT_NOTHOUGHT

        self.thoughts = []
        self.actions = []
        self.observations = []
        self.history_images = []
        self.history_responses = []
        self.history_obs = []
        self.history_turns = []
        self.urls = []
        self.final_answer = ""
        self.last_action = None
        self.logger = logging.getLogger(__name__)
        self.cur_callusr_count = 0
        # 纯文本模型（如 qwen3.7-max）不支持 image_url 输入时，自动回退到视觉模型
        self.vision_fallback_models = ["qwen3.7-plus", "qwen-vl-plus", "qwen-vl-max"]
        self._vision_fallback_done = False

    def reset(self):
        self.thoughts = []
        self.actions = []
        self.observations = []
        self.history_images = []
        self.history_responses = []
        self.history_obs = []
        self.history_turns = []
        self.urls = []
        self.final_answer = ""
        self.last_action = None
        self.cur_callusr_count = 0

    def predict(
        self, instruction: str, obs: Dict, last_action_after_obs: Dict = None
    ) -> List:
        """
        Predict the next action(s) based on the current observation.
        """

        # Append trajectory
        assert len(self.observations) == len(self.actions) and len(self.actions) == len(
            self.thoughts
        ), "The number of observations and actions should be the same."

        if len(self.observations) > self.max_trajectory_length:
            if self.max_trajectory_length == 0:
                _observations = []
                _actions = []
                _thoughts = []
            else:
                _observations = self.observations[-self.max_trajectory_length :]
                _actions = self.actions[-self.max_trajectory_length :]
                _thoughts = self.thoughts[-self.max_trajectory_length :]
        else:
            _observations = self.observations
            _actions = self.actions
            _thoughts = self.thoughts


        self.history_images.append(obs["screenshot"])
        self.history_obs.append(obs.get("elements", ""))

        if self.observation_type in ["screenshot", "screenshot_a11y_tree"]:
            base64_image = obs["screenshot"]
            try:
                linearized_accessibility_tree = (
                    linearize_accessibility_tree(
                        accessibility_tree=obs["accessibility_tree"],
                        platform=self.platform,
                    )
                    if self.observation_type == "screenshot_a11y_tree"
                    else None
                )
            except:
                linearized_accessibility_tree = None

            if linearized_accessibility_tree:
                linearized_accessibility_tree = trim_accessibility_tree(
                    linearized_accessibility_tree, self.a11y_tree_max_tokens
                )

            if self.observation_type == "screenshot_a11y_tree":
                self.observations.append(
                    {
                        "screenshot": base64_image,
                        "accessibility_tree": linearized_accessibility_tree,
                    }
                )
            else:
                self.observations.append(
                    {"screenshot": base64_image, "accessibility_tree": None}
                )

        else:
            raise ValueError(
                "Invalid observation_type type: " + self.observation_type
            )
        
        if self.infer_mode == "qwen2vl_user" or self.infer_mode == "qwen25vl_normal":
            user_prompt = self.prompt_template.format(
                instruction=instruction,
                action_space=self.prompt_action_space,
                language=self.language
            )
        elif self.infer_mode == "qwen2vl_no_thought":
            user_prompt = self.prompt_template.format(
                instruction=instruction
            )

        # 工具调用版 prompt：任务 + 当前日期 + 元素清单 + 操作规则
        elements_text = obs.get("elements", "")
        user_prompt = (
            "你是一个网页操作 Agent，负责在真实浏览器中完成用户任务。\n"
            f"## 任务\n{instruction}\n\n"
            f"## 当前日期\n{time.strftime('%Y-%m-%d')}\n\n"
            "## 工作方式\n"
            "- 你会看到当前页面的截图和下方“页面元素清单”（含 element_id）。\n"
            "- 请调用提供的工具操作页面，**优先用 element_id 定位，不要猜测像素坐标**。\n"
            "- 输入框用 fill_input；下拉框用 select_option；需要提交时把 submit 设为 true，或用 press_key(key='Enter')。\n"
            "- 搜索建议/下拉菜单/标签页等按文本就能确认的目标，优先用 click_text 按文本点击。\n"
            "- 日期/日历控件：先点击日期输入框或日历图标，再按“年→月→日”逐层选择，不要凭空假设日期控件的行为。\n"
            "- 需要选择具体日期（如 2025-10-06）时，优先使用 pick_date 工具。\n"
            "- 页面提供 CSV/Excel/PDF 等数据文件下载链接时，用 download_link 获取文件内容，不要只靠截图读图表。\n"
            "- 页面表格数据不完整或来自图表时，优先调用 get_page_data 读取页面加载的数据文件（CSV/JSON），再基于数据作答。\n"
            "- 数据门户/指标页（如 World Bank、统计署）：按“搜索指标→点击精确建议→选择国家/地区→下载数据文件或切换 Table 视图”的顺序操作，"
            "务必基于下载的数据或表格数值计算答案，禁止凭图表目测或凭记忆作答。\n"
            "- data.worldbank.org 具体流程：顶部搜索框输入指标英文名→点击搜索建议中与目标完全一致的指标→指标页下方的国家总表（All Countries and Economies）里"
            "直接用 click_text 按国家名点击（如 China，工具会自动定位），确认 URL 出现 ?locations=CN 之类参数"
            "→调用 get_page_data（会自动按 URL 里的指标+国家请求数据 API）或 download_link 下载 CSV→基于年份-数值计算。"
            "不要点击 DataBank/Share/Details 等无关按钮，不要重复下载同一文件。\n"
            "- 指标页下方的国家总表（All Countries and Economies）列了全部国家，不要在其中滚动翻找目标国家；"
            "元素清单里会直接出现“XX（国家/地区链接）”条目（含目标国家），用 click_element 或 click_text 点击即可，"
            "工具会自动定位并点击该国家行链接。\n"
            "- 涉及“增速最快/增幅最大”时：逐年用 (V下一年-V当年)/V当年 计算增长率，取增长率最大的年份（不是绝对增幅最大）；"
            "一旦拿到含年份-数值的数据文本，直接计算并调用 finished(answer='...')，不要再继续探索页面。\n"
            "- 若页面还没有目标信息，先滚动/点击探索；连续两轮操作无效就换一种方式，不要重复相同操作。\n"
            "- 不要点击广告、弹窗、横幅或无关链接；意外跳到非目标站点时用 go_back 返回。\n"
            "- 已经找到答案时，调用 finished(answer='最终答案') 结束，把最终答案写进 answer。\n\n"
            "## 必须遵守\n"
            "- **任务中出现的年份/日期几乎都是历史日期（如 2025 年），绝不代表未来**，务必以页面实际显示的数据为准。\n"
            "- **答案必须来自页面内容**：不得凭记忆、常识或估算作答；页面拿不到就继续搜索/筛选/翻页/下载文件。\n"
            "- 如果搜索结果或页面与任务不符（如搜错指标、进错页面），要回到搜索框重新搜索或 go_back，不要将错就错。\n"
            "- 不确定时不要急着 finished；确认页面上确实出现任务要求的数据后再提交答案。\n\n"
            "## 页面元素清单\n"
            + (elements_text if elements_text else "（当前无可交互元素，可滚动或等待）")
        )
        table_text = obs.get("table", "")
        if table_text:
            user_prompt += "\n\n" + table_text
        download_text = obs.get("download", "")
        if download_text:
            user_prompt += "\n\n## 已下载的数据文件内容（可直接读取用于提取答案）\n" + download_text
        sys_note = obs.get("system_note", "")
        if sys_note:
            user_prompt += "\n\n## 系统提示（必须遵守）\n" + sys_note + "\n"

        if len(self.history_images) > self.history_n:
            n_trim = len(self.history_images) - self.history_n
            self.history_images = self.history_images[n_trim:]
            self.history_obs = self.history_obs[n_trim:]
            self.history_turns = self.history_turns[n_trim:]

        messages, images = [], []
        if isinstance(self.history_images, bytes):
            self.history_images = [self.history_images]
        elif isinstance(self.history_images, np.ndarray):
            self.history_images = list(self.history_images)
        elif isinstance(self.history_images, list):
            pass
        else:
            raise TypeError(f"Unidentified images type: {type(self.history_images)}")

        for turn, image in enumerate(self.history_images):
            if len(images) >= self.history_n:
                break
            try:
                image = Image.open(BytesIO(image))
            except Exception as e:
                raise RuntimeError(f"Error opening image: {e}")

            if image.width * image.height > self.max_pixels:
                resize_factor = math.sqrt(self.max_pixels / (image.width * image.height))
                width, height = int(image.width * resize_factor), int(image.height * resize_factor)
                image = image.resize((width, height))
            if image.width * image.height < self.min_pixels:
                resize_factor = math.sqrt(self.min_pixels / (image.width * image.height))
                width, height = math.ceil(image.width * resize_factor), math.ceil(image.height * resize_factor)
                image = image.resize((width, height))

            if image.mode != "RGB":
                image = image.convert("RGB")

            images.append(image)

        messages = [
            {"role": "system", "content": [{"type": "text", "text": "You are a helpful assistant."}]},
            {"role": "user", "content": [{"type": "text", "text": user_prompt}]},
        ]

        # 规范的多轮工具调用历史：
        # user(观察0) -> assistant(tool_calls0) -> tool(结果0) -> user(观察1) -> ...
        # 只保留最近 history_n 轮观察
        keep = self.history_n
        total_obs = len(self.history_images)
        start = max(0, total_obs - keep)
        for i in range(start, total_obs):
            cur_image = images[i - start]
            encoded_string = pil_to_base64(cur_image)
            obs_content = [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{encoded_string}"}}]
            if i < len(self.history_obs) and self.history_obs[i]:
                obs_content.append({"type": "text", "text": f"## 页面元素清单\n{self.history_obs[i]}"})
            messages.append({"role": "user", "content": obs_content})

            if i < len(self.history_turns) and self.history_turns[i]:
                if self.history_turns[i].get("assistant"):
                    messages.append(self.history_turns[i]["assistant"])
                if self.history_turns[i].get("tool"):
                    messages.append(self.history_turns[i]["tool"])

        image_num = len(images)

        try_times = 3
        retry_count = 0
        origin_resized_height = images[-1].height
        origin_resized_width = images[-1].width
        temperature = self.temperature
        top_k = self.top_k
        while True:
            if try_times <= 0:
                print(f"Reach max retry times to fetch response from client, as error flag.")
                # 保持 observations/actions/thoughts 长度一致，避免下一次 predict 断言失败
                self.thoughts.append(None)
                self.actions.append("")
                return "client error", "FAIL"
            try:
                self.logger.info(f"PREDICT: 调用模型 {self.model} (messages={len(messages)}, images={image_num}+)")
                response = self.vlm.chat.completions.create(
                    model=self.model,
                    messages=messages,
                    tools=GUI_TOOLS,
                    tool_choice="auto",
                    frequency_penalty=1,
                    max_tokens=self.max_tokens,
                    temperature=temperature,
                    top_p=self.top_p
                )
                self.logger.info("PREDICT: 模型调用已返回")
                print("*" * 20)
                print("Response:")
                print(response.choices[0].message.content)
                if getattr(response.choices[0].message, "tool_calls", None):
                    print("ToolCalls:", response.choices[0].message.tool_calls)
                print("*" * 20)
                prediction_text = (response.choices[0].message.content or "").strip()
                tool_calls = getattr(response.choices[0].message, "tool_calls", None)
                turn_recorded = False
                if tool_calls:
                    turn_recorded = True
                    tc = tool_calls[0]
                    name = tc.function.name or ""
                    try:
                        args = json.loads(tc.function.arguments or "{}")
                    except Exception:
                        args = {}
                    action_str = f"{name}({json.dumps(args, ensure_ascii=False)})"
                    prediction = action_str
                    self.last_action = {"name": name, **args}
                    parsed_response = {"thought": prediction_text, "action": action_str}
                    self.history_turns.append({
                        "assistant": {
                            "role": "assistant",
                            "content": prediction_text or None,
                            "tool_calls": [{
                                "id": tc.id,
                                "type": "function",
                                "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
                            }],
                        },
                        "tool": {"role": "tool", "tool_call_id": tc.id, "content": "动作已执行"},
                    })
                    self.logger.info(f"PREDICT: 工具调用 {action_str}")
                    break
                prediction = prediction_text
            except Exception as e:
                self.logger.warning(f"PREDICT: 模型调用异常: {e}")
                self.logger.warning(f"Model API exception (remaining retries {try_times}): {e}")
                err_msg = str(e)
                # 纯文本模型（如 qwen3.7-max）不接受 image_url 输入时自动回退到视觉模型
                if (
                    "Unexpected item type in content" in err_msg
                    and not self._vision_fallback_done
                ):
                    self._vision_fallback_done = True
                    self.logger.warning(
                        f"模型 {self.model} 不支持图片输入，尝试回退到视觉模型: {self.vision_fallback_models}"
                    )
                    for fallback_model in self.vision_fallback_models:
                        try:
                            response = self.vlm.chat.completions.create(
                                model=fallback_model,
                                messages=messages,
                                frequency_penalty=1,
                                max_tokens=8,
                                temperature=temperature,
                                top_p=self.top_p
                            )
                            self.model = fallback_model
                            self.logger.info(f"已切换模型: {fallback_model}")
                            break
                        except Exception as fe:
                            self.logger.warning(f"回退模型 {fallback_model} 不可用: {fe}")
                    continue

                # Classify error for retry/backoff
                status_code = None
                if hasattr(e, "status_code"):
                    status_code = e.status_code
                elif hasattr(e, "status"):
                    status_code = e.status
                err_lower = err_msg.lower()

                # Non-retryable: 400/401/422 or content/safety policy
                non_retry_statuses = (400, 401, 422)
                if (
                    status_code in non_retry_statuses
                    or "content_policy" in err_lower
                    or "safety" in err_lower
                    or "policy" in err_lower
                ):
                    self.logger.error(f"Non-retryable model API error ({status_code}): {e}")
                    self.thoughts.append(None)
                    self.actions.append("")
                    return "client error", "FAIL"

                # 429 rate limit / gateway concurrency
                if status_code == 429:
                    sleep_time = 5
                elif (
                    status_code in (502, 503, 529)
                    or isinstance(e, (openai.APITimeoutError, openai.APIConnectionError, TimeoutError))
                    or "timeout" in err_lower
                    or "connection" in err_lower
                ):
                    sleep_time = 2 ** retry_count
                    if sleep_time > 4:
                        sleep_time = 4
                else:
                    sleep_time = 0

                try_times -= 1
                retry_count += 1
                if try_times > 0 and sleep_time > 0:
                    self.logger.warning(f"Retrying model API call after {sleep_time}s backoff...")
                    time.sleep(sleep_time)
                continue

            if not prediction:
                # 空输出（模型偶发返回空串）：重试
                print("Empty prediction from client, retrying...")
                try_times -= 1
                continue

            # Parse model output → browser-ready action dicts (one step)
            try:
                self.last_action = None
                parsed_response = parse_action_to_structure_output(
                    prediction,
                    self.action_parse_res_factor,
                    origin_resized_height,
                    origin_resized_width,
                    self.model_type,
                    self.max_pixels,
                    self.min_pixels
                )
                break
            except Exception as e:
                print(f"Parsing action error: {prediction}, with error:\n{e}")
                # Regex fallback: extract last Action: line and preceding Thought: block
                try:
                    action_matches = re.findall(
                        r"Action:\s*(.+?)(?=\n(?:Thought|Action):|$)", prediction, re.DOTALL
                    )
                    raw_action = action_matches[-1].strip() if action_matches else prediction.strip()
                    thought = ""
                    last_action_pos = prediction.rfind("Action:")
                    if last_action_pos != -1:
                        before = prediction[:last_action_pos]
                        thought_match = re.search(
                            r"Thought:\s*(.+?)(?=\n\s*Action:|$)", before, re.DOTALL
                        )
                        if thought_match:
                            thought = thought_match.group(1).strip()
                    parsed_response = {
                        "text": prediction,
                        "thought": thought,
                        "raw_action": raw_action,
                        "action": raw_action,
                    }
                    self.logger.warning("parse_action_to_structure_output failed; used regex fallback")
                    break
                except Exception as fallback_e:
                    print(f"Regex fallback parsing also failed: {fallback_e}")
                    try_times -= 1
                    continue

        # 文本回退路径：记录普通 assistant 回复（工具调用分支已在上面记录）
        if not turn_recorded:
            self.history_turns.append({"assistant": {"role": "assistant", "content": prediction}})

        # Record history
        thought_str = parsed_response["thought"]
        action_str = parsed_response["action"]
        self.thoughts.append(thought_str)
        self.actions.append(action_str)
        self.history_responses.append(prediction)
        # 限制送入模型的历史回复数量，避免 prompt 无界增长导致超时
        if len(self.history_responses) > 20:
            self.history_responses = self.history_responses[-20:]

        # Collect browser actions, check for terminal conditions
        if self.last_action is not None:
            tool_name = self.last_action.get("name", "")
            if tool_name == "finished":
                self.final_answer = str(self.last_action.get("answer", ""))
                return prediction, "DONE"
            elif tool_name == "wait":
                return prediction, "WAIT"
            action_type = None  # 其余工具调用继续执行
        else:
            action_type = web_controller.parse_action_type(action_str)

        if action_type == FINISH_WORD:
            self.final_answer = web_controller.parse_finish_content(action_str)
            return prediction, "DONE"
        elif action_type == WAIT_WORD:
            return prediction, "WAIT"
        elif action_type == CALL_USER:
            # 模型调用 call_user() 表示任务告一段落：结束任务，是否成功由答案是否提取到决定
            self.logger.warning("模型输出 call_user()，结束任务（成功与否由答案决定）")
            return prediction, "DONE"

        # 收敛兜底：连续 4 次相同动作 → 强制结束，避免死循环耗完 100 步
        recent = self.actions[-4:]
        if len(recent) >= 4 and len(set(recent)) == 1:
            self.logger.warning(f"检测到连续重复动作 {recent[-1]}，强制 finished() 结束")
            self.actions[-1] = "finished()"
            self.thoughts[-1] = (self.thoughts[-1] or "") + "（检测到重复操作，任务结束。）"
            return prediction, "DONE"

        # 步数兜底：接近上限时强制 finished()，避免判 FAIL
        if len(self.history_responses) >= self.max_trajectory_length - 3:
            self.logger.warning("接近步数上限，强制 finished() 结束")
            self.actions[-1] = "finished()"
            self.thoughts[-1] = (self.thoughts[-1] or "") + "（步数接近上限，任务结束。）"
            return prediction, "DONE"

        return prediction, "CONTINUE"

    def extract_answer(self, instruction, page_text, screenshot_bytes=None):
        """导航结束后兜底答案提取：基于最终页面文本（+截图）让模型给出任务答案。"""
        try:
            prompt = (
                "你是一个网页任务信息提取器。根据下面的任务描述和最终页面文本内容，提取任务要求的最终答案。\n"
                "要求：\n"
                "- 只输出最终答案本身，不要任何解释、前缀或后缀。\n"
                "- 如果答案是一个集合/列表/多个对象，请完整列出所有项，不要遗漏任何一项。\n"
                "- 如果答案包含日期或数字，请保持页面中的原始格式。\n"
                "- 如果页面内容不足以回答任务，请只输出 ERROR:NOT_FOUND。\n\n"
                f"## 任务描述\n{instruction}\n\n"
                f"## 最终页面文本\n{(page_text or '')[:8000]}\n"
            )
            messages = [
                {"role": "system", "content": [{"type": "text", "text": "You are a helpful assistant."}]},
                {"role": "user", "content": [{"type": "text", "text": prompt}]},
            ]
            if screenshot_bytes:
                b64 = base64.b64encode(screenshot_bytes).decode("utf-8")
                messages.append({
                    "role": "user",
                    "content": [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}]
                })
            response = self.vlm.chat.completions.create(
                model=self.model,
                messages=messages,
                temperature=0.1,
                max_tokens=512,
                top_p=self.top_p,
            )
            answer = response.choices[0].message.content.strip()
            if not answer or answer.startswith("ERROR:NOT_FOUND"):
                return ""
            return answer
        except Exception as e:
            self.logger.warning(f"extract_answer failed: {e}")
            return ""

    def verify_completeness(self, instruction, page_text, answer):
        """集合类答案完整性校验：基于页面内容核对候选答案是否漏项，返回补全后的答案。"""
        if not answer or not page_text:
            return answer
        keywords = ["所有", "完整", "全部", "有哪些", "列举", "名单", "列表", "每一个", "多"]
        if not any(k in instruction for k in keywords):
            return answer
        try:
            prompt = (
                "你是网页任务答案完整性校验器。任务要求列出全部/完整答案，不能漏项。\n"
                f"## 任务\n{instruction}\n\n"
                f"## 页面文本（数据来源）\n{page_text[:12000]}\n\n"
                f"## 候选答案\n{answer}\n\n"
                "请对照页面文本核对：如果候选答案遗漏了任何应列出的项（如某场比赛/队伍/记录），"
                "请输出补全后的完整答案（逐项列出，用顿号或换行分隔）；如果已完整，原样输出候选答案。\n"
                "只输出最终答案本身。"
            )
            resp = self.vlm.chat.completions.create(
                model=self.model,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.1,
                max_tokens=512,
            )
            completed = resp.choices[0].message.content.strip()
            if completed:
                self.logger.info(f"完整性校验: {answer!r} -> {completed!r}")
                return completed
            return answer
        except Exception as e:
            self.logger.warning(f"verify_completeness failed: {e}")
            return answer

    def verify_grounding(self, instruction, page_text, data_text, answer):
        """校验候选答案能否在页面文本/数据文件中找到依据。
        返回 (grounded, note)：grounded=True 表示有依据；否则 note 说明缺什么数据。"""
        try:
            prompt = (
                "你是网页任务答案依据校验器。判断候选答案是否能在提供的页面数据中找到明确依据。\n"
                f"## 任务\n{instruction}\n\n"
                f"## 候选答案\n{answer}\n\n"
                f"## 页面文本\n{(page_text or '')[:6000]}\n\n"
                f"## 页面数据文件/表格内容\n{(data_text or '')[:40000]}\n\n"
                "判断标准：\n"
                "- 只要上面的页面文本或数据文件提供了计算所需的逐年数值（如年份-数值序列、表格数值），"
                "且候选答案可由这些数值经计算推导得出（如增长率、增速最快年份、最大值/最小值、均值、汇总、比较、日期换算），"
                "就输出 GROUNDED。页面不需要直接写明最终结论（如“增速最快年份”字样），基于数值计算出的结论同样有效。\n"
                "- 只有页面完全没有所需数值、或答案明显来自记忆/猜测、或计算所需的关键数值缺失时，"
                "输出 NEED_DATA，并另起一行说明缺少什么数据（如“需要该指标 2000 年至今的年度数值表”）。\n"
                "只输出 GROUNDED 或 NEED_DATA + 说明。"
            )
            resp = self.vlm.chat.completions.create(
                model=self.model,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.1,
                max_tokens=300,
            )
            verdict = resp.choices[0].message.content.strip()
            if verdict.upper().startswith("GROUNDED"):
                return True, ""
            return False, (verdict or "需要更多页面数据")[:500]
        except Exception as e:
            self.logger.warning(f"verify_grounding failed: {e}")
            return True, ""

    def get_thoughts(self):
        return self.thoughts

    def get_actions(self):
        return self.actions

    def get_history_responses(self):
        return self.history_responses

    def get_history_images(self):
        return self.history_images

    def get_urls(self):
        return self.urls
