import argparse
import platform
import re
import gc
import json
import faulthandler
import logging
import logging.handlers
import math
import multiprocessing as mp
import os
import shutil
import tempfile
import time
import traceback
import fcntl
from datetime import datetime
from glob import glob
from typing import List
from urllib.parse import urlparse

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

import web_controller
from agent import UITARSAgent

# 崩溃时输出 Python 栈（SIGSEGV/SIGABRT 等）
faulthandler.enable()

# macOS 默认 spawn 无法序列化嵌套的 run_worker，统一使用 fork（与 Linux 行为一致）
try:
    mp.set_start_method("fork", force=True)
except Exception:
    pass


def _get_registered_domain(netloc: str) -> str:
    """Return the registered domain (last two labels) of a netloc."""
    parts = netloc.split(':')[0].split('.')
    if len(parts) >= 2:
        return '.'.join(parts[-2:])
    return netloc


def _is_same_site(target_netloc: str, current_netloc: str) -> bool:
    """Allow navigation within the same registered domain (e.g. data.worldbank.org -> databank.worldbank.org)."""
    if not target_netloc or not current_netloc:
        return False
    target_reg = _get_registered_domain(target_netloc)
    current_reg = _get_registered_domain(current_netloc)
    return target_reg == current_reg


def _reconnect_browser(cdp_url):
    """Retry browser reconnection a few times; returns (p, browser, context) or (None, None, None)."""
    for attempt in range(3):
        p, browser, context = web_controller.init_playwright_context(cdp_url)
        if browser is not None:
            return p, browser, context
        try:
            if p is not None:
                p.stop()
        except Exception:
            pass
        time.sleep(5)
    return None, None, None


def save_debug_image(image_path, bbox, point, markdown, action, save_dir):
    # 防御: action/markdown 可能是 list
    if isinstance(action, list): action = str(action)
    if isinstance(markdown, list): markdown = str(markdown)
    show_image = cv2.imread(image_path)
    if show_image is None:
        print(f"[save_debug_image] 读取图片失败: {image_path}")
        return

    if bbox is not None:
        try:
            left, top, right, bottom = bbox
            print(bbox)
            left, top, right, bottom = map(int, [left, top, right, bottom])
            # 注意：这里去掉最后那个 0，只保留前 5 个参数
            cv2.rectangle(show_image, (left, top), (right, bottom), (0, 0, 255), 4)
        except Exception as e:
            print(f"[save_debug_image] 无法绘制 bbox={bbox}, err={e}")

    if point is not None:
        try:
            cx, cy = point
            cx, cy = int(cx), int(cy)
            cv2.circle(show_image, (cx, cy), 4, (0, 0, 255), -1)
        except Exception as e:
            print(f"[save_debug_image] 无法绘制 point={point}, err={e}")
    pil_img = Image.fromarray(cv2.cvtColor(show_image, cv2.COLOR_BGR2RGB))
    draw = ImageDraw.Draw(pil_img)
    microhei_path = "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc"
    zenhei_path = "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"
    font_size = 24
    font = None
    system = platform.system()
    try:
        if system == "Windows":
            possible_fonts = [
                "C:/Windows/Fonts/msyh.ttc",
                "C:/Windows/Fonts/simhei.ttf",
                "C:/Windows/Fonts/simsun.ttc",
                "C:/Windows/Fonts/msyhbd.ttc",
            ]
        else:
            possible_fonts = [
                "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
                "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
                "/usr/share/fonts/wqy-microhei/wqy-microhei.ttc",
                "/usr/share/fonts/wqy-zenhei/wqy-zenhei.ttc",
                "/usr/share/fonts/truetype/arphic/uming.ttc"
            ]
        for path in possible_fonts:
            if os.path.exists(path):
                font = ImageFont.truetype(path, font_size)
                break
    except Exception as e:
        pass
    if font is None:
        font = ImageFont.load_default()
    text_x = 10
    text_y = 10
    line_spacing = 35
    markdown_position = (text_x, text_y)
    markdown_bbox = draw.textbbox(markdown_position, markdown, font=font)
    padding = 5
    draw.rectangle(
        [markdown_bbox[0] - padding, markdown_bbox[1] - padding,
         markdown_bbox[2] + padding, markdown_bbox[3] + padding],
        fill=(255, 255, 255, 200)
    )

    draw.text(markdown_position, markdown, font=font, fill=(0, 128, 0))
    action_position = (text_x, text_y + line_spacing)
    action_bbox = draw.textbbox(action_position, action, font=font)
    draw.rectangle(
        [action_bbox[0] - padding, action_bbox[1] - padding,
         action_bbox[2] + padding, action_bbox[3] + padding],
        fill=(255, 255, 255, 200)
    )
    draw.text(action_position, action, font=font, fill=(0, 0, 255))
    result_img = cv2.cvtColor(np.array(pil_img), cv2.COLOR_RGB2BGR)
    imageName = image_path.split("/")[-1]
    if not os.path.exists(save_dir):
        os.makedirs(save_dir)
    sava_path = os.path.join(save_dir, imageName)
    cv2.imwrite(sava_path, result_img)
     
def safe_create_directory(base_dir, result_file="result.json"):
    # .lock 文件统一放到 locks/ 子目录，避免和任务目录混在一起
    parent_dir = os.path.dirname(base_dir)
    lock_dir = os.path.join(parent_dir, "locks")
    os.makedirs(lock_dir, exist_ok=True)
    lock_name = os.path.basename(base_dir) + ".lock"
    lock_file = os.path.join(lock_dir, lock_name)
    try:
        with open(lock_file, 'w') as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            if os.path.exists(os.path.join(base_dir, result_file)):
                return False
            if os.path.exists(base_dir):
                shutil.rmtree(base_dir)
            os.makedirs(base_dir, exist_ok=True)
            os.makedirs(f"{base_dir}/trajectory", exist_ok=True)
            os.makedirs(f"{base_dir}/trajectory_visual", exist_ok=True)
            return True
    except BlockingIOError:
        return False
    finally:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        except:
            pass

def safe_remove_task_dir(task_dir):
    parent_dir = os.path.dirname(task_dir)
    lock_dir = os.path.join(parent_dir, "locks")
    lock_name = os.path.basename(task_dir) + ".lock"
    lock_file = os.path.join(lock_dir, lock_name)
    if os.path.exists(task_dir):
        try:
            shutil.rmtree(task_dir)
        except Exception as e:
            print(f"Error removing task directory {task_dir}: {e}")
    if os.path.exists(lock_file):
        try:
            os.remove(lock_file)
        except Exception as e:
            print(f"Warning: Failed to remove lock file {lock_file}: {e}")

def safe_save_results(base_dir, result_data, max_retries=3):
    for attempt in range(max_retries):
        try:
            temp_result_path = f"{base_dir}/.result.json.tmp"
            with open(temp_result_path, 'w', encoding='utf-8') as f:
                json.dump(result_data, f, indent=4, ensure_ascii=False)
            with open(temp_result_path, 'r', encoding='utf-8') as f:
                json.load(f)
            os.replace(temp_result_path, f"{base_dir}/result.json")
            return True
        except Exception as e:
            if os.path.exists(temp_result_path):
                try:
                    os.remove(temp_result_path)
                except:
                    pass
            if attempt == max_retries - 1:
                print(f"Failed to save results after {max_retries} attempts: {e}")
                return False
            time.sleep(0.1 * (2 ** attempt))
    return False

def safe_write_json(filepath, data, max_retries=3):
    dir_path = os.path.dirname(filepath)
    os.makedirs(dir_path, exist_ok=True)
    
    # 记录临时文件名以便清理
    tmp_name = None
    
    for attempt in range(max_retries):
        try:
            # --- 方案 A: 原子写入 (标准做法) ---
            with tempfile.NamedTemporaryFile(
                mode='w',
                dir=dir_path,
                delete=False,
                suffix='.tmp',
                encoding='utf-8'
            ) as tmp_file:
                json.dump(data, tmp_file, indent=4, ensure_ascii=False)
                tmp_file.flush()
                os.fsync(tmp_file.fileno()) # 强制刷入磁盘
                tmp_name = tmp_file.name
            
            # 修正权限：tempfile 默认为 600，挂载盘可能需要 644/666
            try:
                os.chmod(tmp_name, 0o666) 
            except:
                pass

            os.replace(tmp_name, filepath)
            return True

        except Exception as e:
            # 清理 A 方案留下的临时文件
            if tmp_name and os.path.exists(tmp_name):
                try:
                    os.remove(tmp_name)
                except:
                    pass
            
            # 如果不是最后一次尝试，等待重试
            if attempt < max_retries - 1:
                time.sleep(0.1 * (2 ** attempt))
                continue
            
            # --- 方案 B: 降级为直接写入 (保底方案) ---
            # 如果原子替换一直失败（常见于网络文件系统），则直接写入
            try:
                print(f"Atomic write failed for {filepath}, using direct write. Error: {e}")
                with open(filepath, 'w', encoding='utf-8') as f:
                    json.dump(data, f, indent=4, ensure_ascii=False)
                    f.flush()
                    os.fsync(f.fileno())
                return True
            except Exception as final_e:
                print(f"Failed to write {filepath} finally: {final_e}")
                return False
    return False

def setup_logger(log_dir, worker_id: int):
    current_date = datetime.now().strftime("%Y%m%d")
    log_filename = f"{log_dir}/worker_{worker_id}_{current_date}.log"
    logger_name = f"worker_{worker_id}"
    logger = logging.getLogger(logger_name)
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    formatter = logging.Formatter(
        "%(asctime)s - %(levelname)s - [Worker %(worker_id)s] [PID %(process)d] - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"
    )
    class WorkerFilter(logging.Filter):
        def __init__(self, worker_id):
            self.worker_id = worker_id
        def filter(self, record):
            record.worker_id = self.worker_id
            return True
    file_handler = logging.FileHandler(log_filename, encoding="utf-8")
    file_handler.setFormatter(formatter)
    file_handler.addFilter(WorkerFilter(worker_id))
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    console_handler.addFilter(WorkerFilter(worker_id))
    logger.addHandler(file_handler)
    logger.addHandler(console_handler)
    # 让 web_controller / agent 模块的日志也进入同一个 worker 日志，便于排查下载/取数细节
    for sub in ("web_controller", "agent"):
        sub_logger = logging.getLogger(sub)
        sub_logger.setLevel(logging.INFO)
        sub_logger.handlers.clear()
        sub_logger.addHandler(file_handler)
        sub_logger.addHandler(console_handler)
        sub_logger.propagate = False
    return logger

def get_args():
    parser = argparse.ArgumentParser(description="WebRetriever Competition - Agent Evaluation Runner")

    # 1. 输入输出
    parser.add_argument("--input", type=str, required=True,
                        help="任务 JSON 文件路径")
    parser.add_argument("--output", type=str, required=True,
                        help="结果输出目录（轨迹 + 日志）")

    # 2. 浏览器连接
    parser.add_argument("--cdp_url", type=str, nargs='+', required=True,
                        help="浏览器 CDP URL 列表（数量决定 worker 数）")

    # 3. 模型配置
    parser.add_argument("--model", type=str, default="uitars",
                        help="模型名称（本地 vLLM served-model-name 或闭源模型名）")

    # 4a. 本地模型：通过 vlm_ports 连接本地 vLLM 服务
    parser.add_argument("--vlm_ports", type=int, nargs='+', default=[],
                        help="本地 vLLM 服务端口列表（每个 worker 轮询分配）")

    # 4b. 闭源模型：通过 api_base + api_key 连接远程 API
    parser.add_argument("--api_base", type=str, default=None,
                        help="闭源模型 API base URL（与 --vlm_ports 同时使用时提取 host 拼接端口）")
    parser.add_argument("--api_key", type=str, default=None,
                        help="闭源模型 API key")

    # 5. 推理参数
    parser.add_argument("--temperature", type=float, default=0.7,
                        help="采样温度")
    parser.add_argument("--top_p", type=float, default=1.0,
                        help="Top-p 采样")
    parser.add_argument("--max_tokens", type=int, default=8192,
                        help="最大生成 token 数")

    args = parser.parse_args()

    # === 自动读取 config.json（命令行参数优先） ===
    config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../config.json")
    if os.path.exists(config_path):
        with open(config_path, 'r', encoding='utf-8') as f:
            config = json.load(f)
        if not args.api_base:
            args.api_base = config.get("api_base")
        if not args.api_key:
            args.api_key = config.get("api_key")
        if args.model == "uitars":  # default value, allow config override
            args.model = config.get("api_model", args.model)
        if not args.vlm_ports:
            ports = config.get("api_ports", [])
            if ports:
                args.vlm_ports = ports
        if args.temperature == 0.7:  # default value
            args.temperature = config.get("temperature", args.temperature)
        if args.top_p == 1.0:  # default value
            args.top_p = config.get("top_p", args.top_p)
        if args.max_tokens == 8192:  # default value
            args.max_tokens = config.get("max_tokens", args.max_tokens)

    # 校验：vlm_ports 和 api_base 至少要有一个
    if not args.vlm_ports and not args.api_base:
        parser.error("必须指定 --vlm_ports（本地模型）或 --api_base（闭源模型），可通过命令行参数或 config.json 配置")

    return args

if __name__ == "__main__":

    args = get_args()

    # === 输入输出路径 ===
    BASE_DIR = args.output
    LOG_DIR = os.path.join(args.output, "logs")
    os.makedirs(BASE_DIR, exist_ok=True)
    os.makedirs(LOG_DIR, exist_ok=True)

    # === Worker 数量（由 cdp_url 数量决定）===
    CDP_URLS = args.cdp_url
    WORKERS = len(CDP_URLS)

    # === VLM 端口列表（本地模型）===
    VLM_PORT_LIST = args.vlm_ports  # 闭源模型时为空

    # === 加载任务 ===
    print(f"加载任务: {args.input}")
    with open(args.input, 'r', encoding='utf-8') as f:
        scribe_json_items = json.load(f)
    print(f"共 {len(scribe_json_items)} 条任务")

    # === 构建已成功任务映射（断点续跑）===
    success_task_map = {}
    if os.path.isdir(BASE_DIR):
        for fname in os.listdir(BASE_DIR):
            rp = os.path.join(BASE_DIR, fname, "result.json")
            if os.path.exists(rp):
                try:
                    with open(rp) as rf:
                        rj = json.load(rf)
                    if rj.get("status") == "SUCCESS":
                        tidx = fname.split("_")[0]
                        success_task_map[tidx] = True
                except Exception:
                    pass
        if success_task_map:
            print(f"已成功任务数: {len(success_task_map)}")

    # === 任务过滤（跳过已完成的）===
    N = len(scribe_json_items)
    indices = []
    skip_cnt = 0
    for i in range(N):
        json_item = scribe_json_items[i]
        task_id = json_item.get("task_id", str(json_item.get("task_index", json_item.get("task_idx"))))
        task_idx = json_item.get("task_index", json_item.get("task_idx"))

        if task_idx in success_task_map:
            skip_cnt += 1
            continue
        website = json_item.get("website", "").strip()
        if not website.startswith("http"):
            website = "https://" + website
        idx_task_id = f"{task_idx}_{task_id}"

        task_dir = f"{BASE_DIR}/{idx_task_id}"
        result_json_path = f"{task_dir}/result.json"
        if os.path.exists(result_json_path):
            with open(result_json_path, 'r', encoding='utf-8') as f:
                result_json_item = json.load(f)
            actions = result_json_item["actions"]
            if len(actions) > 0 and result_json_item["status"] in ["SUCCESS"]:
                skip_cnt += 1
                continue
            else:
                safe_remove_task_dir(task_dir)
        else:
            safe_remove_task_dir(task_dir)
        indices.append(i)

    print(f"总任务数: {N}, 跳过: {skip_cnt}, 待处理: {len(indices)}")
    if not indices:
        print("所有任务已完成！")
        exit(0)
    print(f"从任务索引 {indices[0]} 开始测试")

    # === 多进程调度 ===
    shards = np.array_split(indices, WORKERS)
    shards = [shard.tolist() for shard in shards]
    manager = mp.Manager()
    processing_tasks = manager.dict()
    completed_tasks = manager.dict()

    def run_worker(worker_id: int, worker_indices: List[int]):
        logger = setup_logger(LOG_DIR, worker_id)
        logger.info("进程启动，开始初始化浏览器和任务配置")

        # === 浏览器连接 ===
        url = CDP_URLS[worker_id]
        print(f"[W{worker_id}] 连接浏览器: {url[:80]}...")

        # === 构建 Agent ===
        if args.vlm_ports:
            # 多端口模型：从 api_base 提取 host，拼接 vlm_port
            vlm_port = VLM_PORT_LIST[worker_id % len(VLM_PORT_LIST)]
            if args.api_base:
                parsed = urlparse(args.api_base)
                scheme = parsed.scheme or "http"
                host = parsed.hostname or "127.0.0.1"
                path = parsed.path.rstrip("/") or "/v1"
                api_url = f"{scheme}://{host}:{vlm_port}{path}"
            else:
                api_url = f"http://127.0.0.1:{vlm_port}/v1"
            api_key = args.api_key or os.getenv("VLM_API_KEY", "EMPTY")
            logger.info(f"分配 VLM 端口: {vlm_port}, API: {api_url}")
        else:
            # 闭源 API：所有 worker 共用 api_base
            api_url = args.api_base
            api_key = args.api_key or os.getenv("VLM_API_KEY", "EMPTY")

        agent = UITARSAgent(
            model=args.model,
            api_url=api_url,
            api_key=api_key,
            model_type="api" if not args.vlm_ports else "qwen25vl",
            temperature=args.temperature,
            top_p=args.top_p,
            max_tokens=args.max_tokens,
        )
        agent.logger = logger

        request_collector = web_controller.RequestCollector()
        # === 初始化浏览器 ===
        try:
            p, browser, context = web_controller.init_playwright_context(url)
            if browser is None:
                print(f"[W{worker_id}] 浏览器初始化失败，退出。")
                return
        except Exception:
            traceback.print_exc()
            print(f"[W{worker_id}] init_playwright_context 异常，退出。")
            return

        for json_item_i in worker_indices:
            try:
                json_item = scribe_json_items[json_item_i]
                task_id = json_item.get("task_id", str(json_item.get("task_index", json_item.get("task_idx"))))
                task = json_item["task"]
                task_idx = json_item.get("task_index", json_item.get("task_idx"))
                website = str(json_item.get("website", "")).strip()
                if not website.startswith("http"):
                    website = "https://" + website
                target_netloc = urlparse(website).netloc
                if task_id in completed_tasks or task_id in processing_tasks:
                    logger.info(f"跳过任务 {json_item_i}/{task_id}（已被其他进程处理）")
                    continue

                processing_tasks[task_id] = worker_id
                logger.info(f"开始处理任务 {json_item_i}/{task_id}：{task[:50]}...")

                base_dir = f"{BASE_DIR}/{task_idx}_{task_id}"

                save_traj_dir = f"{base_dir}/trajectory"
                save_vis_dir = f"{base_dir}/trajectory_visual"
                if not safe_create_directory(base_dir, result_file="result.json"):
                    logger.info(f"跳过任务 {json_item_i}/{task_id}（已存在结果或被其他进程占用）")
                    processing_tasks.pop(task_id, None)
                    continue
                try:
                    if p is None:
                        logger.warning("浏览器连接已失效，尝试重新初始化...")
                        p, browser, context = _reconnect_browser(url)
                        if p is None:
                            raise Exception("浏览器重新初始化失败")
                    page = web_controller.open_page(p, browser, context, url, website)
                    client = page.context.new_cdp_session(page)
                    web_controller.reset_task_state(page)
                except Exception as e:
                    logger.error(f"任务 {task_id} 页面初始化失败: {e}")
                    processing_tasks.pop(task_id, None)
                    continue

                request_collector.clear()
                page.on("request", request_collector.handle_request)
                logger.info(f"页面打开成功: {page.url}")
                status = ""
                curr_step = 0
                effect_step = 0
                continue_scroll_cnt = 0
                grounding_retries = 0
                reference_length = 100
                total_steps = 100
                step_max_seconds = 240  # 单步最大执行时间（含截图、模型调用、动作执行）
                task_max_seconds = 1200  # 单个任务最大执行时间
                task_start_time = time.time()
                agent.reset()
                agent.max_trajectory_length = total_steps
                while effect_step < total_steps:
                    step_start_time = time.time()
                    obs_start_time = step_start_time
                    if time.time() - task_start_time > task_max_seconds:
                        logger.warning(f"任务执行超过 {task_max_seconds}s 上限，强制结束")
                        status = "FAIL_TASK_TIMEOUT"
                        break

                    # Check page health before screenshot; attempt reconnect if dead
                    if not web_controller.is_page_alive(page):
                        logger.warning(f"页面已失效（步骤 {curr_step}），尝试重新连接浏览器...")
                        try:
                            # 1) 优先用现有连接重建页面（不停止旧驱动，避免 p.stop() 卡死）
                            try:
                                page = web_controller.open_page(p, browser, context, url, website)
                                client = page.context.new_cdp_session(page)
                                page.on("request", request_collector.handle_request)
                                logger.info(f"页面已通过现有连接重建: {page.url}")
                            except Exception as pe:
                                # 2) 现有连接不可用时，才停掉旧驱动并完整重连。
                                #    注意：connect_over_cdp 场景下 p.stop() 只是断开连接，不会杀掉共享 Chrome。
                                logger.warning(f"现有连接重建页面失败，执行完整重连: {pe}")
                                try:
                                    p.stop()
                                except Exception as pse:
                                    logger.warning(f"停止旧 playwright 驱动失败: {pse}")
                                p, browser, context = _reconnect_browser(url)
                                if browser is None:
                                    raise Exception("浏览器重新初始化失败")
                                page = web_controller.open_page(p, browser, context, url, website)
                                client = page.context.new_cdp_session(page)
                                page.on("request", request_collector.handle_request)
                                logger.info(f"页面重新连接成功: {page.url}")
                        except Exception as e:
                            logger.error(f"浏览器重连失败: {e}", exc_info=True)
                            status = "FAIL_BROWSER_RECONNECT"
                            break

                    image_path = f"{save_traj_dir}/{int(curr_step)}.png"
                    agent.urls.append(page.url)
                    screenshot_success = web_controller.save_screenshot(page, savePath=image_path, timeout_ms=50000, client=client)
                    if not screenshot_success:
                        status = "FAIL_SAVE_SCREENSHOT_ERROR"
                        logger.error(f"步骤{curr_step}：截图保存失败")
                        break
                    screenshot = open(image_path, "rb").read()
                    elems = web_controller.get_interactive_elements(page, max_elems=50)
                    elements_text = web_controller.format_elements(elems)
                    table_digest = web_controller.get_table_digest(page)
                    obs_elapsed = time.time() - obs_start_time
                    if obs_elapsed > 240:
                        logger.warning(f"观察构建耗时 {obs_elapsed:.0f}s，超过 240s 上限，强制结束任务")
                        status = "FAIL_STEP_TIMEOUT"
                        break
                    download_text = getattr(page, "_wr_download_text", "") or ""
                    if download_text:
                        page._wr_last_download_text = download_text
                    if hasattr(page, "_wr_download_text"):
                        page._wr_download_text = ""
                    system_note = getattr(page, "_wr_system_note", "") or ""
                    if hasattr(page, "_wr_system_note"):
                        page._wr_system_note = ""
                    logger.info(f"###总任务数/当前任务：{len(scribe_json_items)}/{json_item_i + 1}")
                    logger.info(f"###总步数/当前步数/有效步数：{total_steps}/{curr_step + 1}/{effect_step + 1}")
                    logger.info(f"###任务：{json_item.get('task', '')}")

                    prediction, condition = agent.predict(task, {
                        "screenshot": screenshot,
                        "elements": elements_text,
                        "table": table_digest,
                        "download": download_text,
                        "system_note": system_note,
                    })
                    action_str = agent.get_actions()[-1]
                    tool_action = getattr(agent, "last_action", None)
                    if tool_action is not None:
                        draw_point = None
                    else:
                        action = web_controller.parse_action(action_str)
                        draw_point = action.get("coordinate", None)
                    save_debug_image(image_path, bbox=None, point=draw_point, markdown="", action=action_str, save_dir=save_vis_dir)
                    if condition in ["FAIL"]:
                        status = "FAIL"
                        break
                    elif condition in ["DONE"]:
                        ans = getattr(agent, "final_answer", "") or ""
                        if ans.strip() and grounding_retries < 2:
                            _page_text = ""
                            if web_controller.is_page_alive(page):
                                try:
                                    _page_text = page.inner_text("body") or ""
                                except Exception:
                                    _page_text = ""
                            _data_text = (
                                table_digest + "\n" + getattr(page, "_wr_last_download_text", "")
                            ).strip()
                            grounded, note = agent.verify_grounding(task, _page_text, _data_text, ans)
                            if not grounded:
                                grounding_retries += 1
                                page._wr_system_note = (
                                    f"你的答案缺少页面数据依据，被校验拒绝。{note}\n"
                                    "请先用 get_page_data 读取页面加载的数据文件，或切换 Table 视图/下载数据，"
                                    "拿到精确数据后再作答。"
                                )
                                logger.warning(f"grounding 校验未通过(第{grounding_retries}次): {ans} -> {note}")
                                continue
                        status = "SUCCESS"
                        break
                    if tool_action is not None:
                        new_page, new_client = web_controller.excute_tool_action(page, client, elems, tool_action)
                        # 把工具的真实结果（下载/取数文本、系统提示）写回上一条 tool message，
                        # 让模型在当前回合直接看到数据，而不是等到下一轮观察。
                        try:
                            _dl = getattr(page, "_wr_download_text", "") or ""
                            _note = getattr(page, "_wr_system_note", "") or ""
                            tool_result = "\n".join(x for x in (_dl, _note) if x).strip()
                            if tool_result and agent.history_turns:
                                last_tool = agent.history_turns[-1].get("tool")
                                if last_tool and last_tool.get("content") == "动作已执行":
                                    last_tool["content"] = tool_result[:20000]
                        except Exception as e:
                            logger.warning(f"写回工具结果失败: {e}")
                    else:
                        new_page, new_client = web_controller.excute_action(page, client, action)
                    if new_page != page:
                        logger.info(f"页面已切换: {page.url} -> {new_page.url}")
                        page = new_page
                        client = page.context.new_cdp_session(page)
                        page.on("request", request_collector.handle_request)
                    web_controller.close_extra_pages(page, max_keep=2)

                    step_elapsed = time.time() - step_start_time
                    if step_elapsed > step_max_seconds:
                        logger.warning(f"步骤 {curr_step} 执行耗时 {step_elapsed:.1f}s，超过 {step_max_seconds}s 上限，强制结束任务")
                        status = "FAIL_STEP_TIMEOUT"
                        break

                    # 如果意外跳转到非目标站点，自动返回目标页面
                    current_netloc = urlparse(page.url).netloc
                    if target_netloc and not _is_same_site(target_netloc, current_netloc):
                        logger.warning(f"页面跳转到了非目标站点: {page.url}，正在返回 {website}")
                        if not web_controller.is_page_alive(page):
                            logger.warning("页面已失效，跳过返回目标站点，将在下一轮尝试重连")
                        else:
                            try:
                                page.goto(website, wait_until="domcontentloaded", timeout=60000)
                                page.wait_for_timeout(3000)
                                client = page.context.new_cdp_session(page)
                                logger.info(f"已返回目标页面: {page.url}")
                            except Exception as e:
                                logger.error(f"返回目标页面失败: {e}")
                    if "scroll" not in action_str:
                        continue_scroll_cnt = 0
                        effect_step += 1
                    else:
                        continue_scroll_cnt += 1
                        if continue_scroll_cnt >= 10:
                            logger.info("连续滚动10次，跳出循环")
                            status = "FAIL_SCROLLDOWN"
                            break
                    curr_step += 1

                if status == "FAIL_SAVE_SCREENSHOT_ERROR":
                    logger.info("图片保存失败导致任务结束，跳过该任务！")
                    processing_tasks.pop(task_id, None)
                    web_controller.close_task_page(context)
                    agent.reset()
                    continue

                responses = agent.get_history_responses()
                thoughts = agent.get_thoughts()
                actions = agent.get_actions()
                final_result_response = thoughts[-1] if thoughts else ""
                urls = agent.get_urls()
                agent_answer = getattr(agent, "final_answer", "") or ""
                # 兜底：若模型没有在 finished(content=...) 中给出答案，用最终页面内容提取一次
                if not agent_answer.strip():
                    try:
                        page_text = ""
                        if web_controller.is_page_alive(page):
                            try:
                                page_text = page.inner_text("body") or ""
                            except Exception:
                                page_text = ""
                        last_screenshot = None
                        png_files = [
                            f for f in os.listdir(save_traj_dir)
                            if f.endswith(".png") and f.split(".")[0].isdigit()
                        ]
                        if png_files:
                            last_img = os.path.join(
                                save_traj_dir,
                                str(max(int(f.split(".")[0]) for f in png_files)) + ".png",
                            )
                            with open(last_img, "rb") as _f:
                                last_screenshot = _f.read()
                        agent_answer = agent.extract_answer(task, page_text, last_screenshot)
                    except Exception as e:
                        logger.warning(f"兜底答案提取失败: {e}")
                        agent_answer = ""
                else:
                    # 集合类答案完整性校验：防止“列出全部”类任务漏项
                    try:
                        if web_controller.is_page_alive(page):
                            _pt = page.inner_text("body") or ""
                            agent_answer = agent.verify_completeness(task, _pt, agent_answer)
                    except Exception as e:
                        logger.warning(f"完整性校验失败: {e}")
                result_item = {
                    "task_idx": json_item.get("task_idx", ""),
                    "task_id": task_id,
                    "task": task,
                    "website": website,
                    "status": status,
                    "reference_length": reference_length,
                    "predict_length": len(actions),
                    "agent_answer": agent_answer,
                    "final_result_response": final_result_response,
                    "actions": actions,
                    "thoughts": thoughts,
                    "history_resps": responses,
                    "urls": urls
                }
                if not safe_save_results(base_dir, result_item):
                    logger.error(f"保存结果文件失败: {base_dir}")

                save_result_path = f"{base_dir}/capture.json"
                request_count = request_collector.save_results(save_result_path)
                logger.info(f"保存了 {request_count} 个请求到 {save_result_path}")

                completed_tasks[task_id] = worker_id
                processing_tasks.pop(task_id, None)
                web_controller.close_task_page(context)
                agent.reset()
                logger.info(f"###总任务数/当前任务：{len(scribe_json_items)}/{json_item_i + 1} 已完成!!!")
            except Exception as e:
                logger.error(f"处理任务 {json_item_i} 时发生异常: {str(e)}", exc_info=True)
                if 'task_id' in locals():
                    processing_tasks.pop(task_id, None)
                continue

        try:
            if context:
                context.close()
            if p:
                p.stop()
            logger.info(f"Worker {worker_id} 资源清理完成")
        except Exception as e:
            logger.error(f"Worker {worker_id} 资源清理失败: {str(e)}")

    # === 启动 Workers ===
    print(f"启动 {WORKERS} 个进程")
    for wid in range(WORKERS):
        print(f"  Worker {wid}: {len(shards[wid])} 个任务")
    procs = []
    for wid in range(WORKERS):
        if not shards[wid]:
            continue
        proc = mp.Process(target=run_worker, args=(wid, shards[wid]))
        proc.start()
        procs.append(proc)
        print(f"Worker {wid} 已启动")
        time.sleep(3)

    print("\n开始监控进程状态...")
    try:
        while any(p.is_alive() for p in procs):
            time.sleep(5)
            alive_count = sum(1 for p in procs if p.is_alive())
            print(f"[状态] 活跃: {alive_count}, 完成: {len(completed_tasks)}, 处理中: {len(processing_tasks)}")
    except KeyboardInterrupt:
        print("\n中断，终止所有进程...")
        for proc in procs:
            proc.terminate()
        for proc in procs:
            proc.join(timeout=5)
            if proc.is_alive():
                proc.kill()
    for proc in procs:
        proc.join()

    print(f"\n完成。总计: {len(completed_tasks)}/{len(indices)}")
    summary_file = os.path.join(LOG_DIR, "summary.json")
    summary = {
        "total_tasks": len(indices),
        "completed_tasks": len(completed_tasks),
        "completion_rate": f"{len(completed_tasks)/len(indices)*100:.2f}%",
        "completed_task_ids": list(completed_tasks.keys()),
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S")
    }
    safe_write_json(summary_file, summary)
    print(f"汇总报告: {summary_file}")
