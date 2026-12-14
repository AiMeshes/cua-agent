"""Prompt templates for CUA agent.
Replace placeholders with your own prompts.
"""

UITARS_ACTION_SPACE = """
click(start_box='(x1,y1)')
left_double(start_box='(x1,y1)')
right_single(start_box='(x1,y1)')
drag(start_box='(x1,y1)', end_box='(x3,y3)')
hotkey(key='')
type(content='') #If you want to submit your input, use "\\n" at the end of `content`.
scroll(start_box='(x1,y1)', direction='down or up or right or left')
wait() #Sleep for 5s and take a screenshot to check for any changes.
finished()
"""

UITARS_CALL_USR_ACTION_SPACE = """
click(start_box='(x1,y1)')
left_double(start_box='(x1,y1)')
right_single(start_box='(x1,y1)')
drag(start_box='(x1,y1)', end_box='(x3,y3)')
hotkey(key='')
type(content='') #If you want to submit your input, use "\\n" at the end of `content`.
scroll(start_box='(x1,y1)', direction='down or up or right or left')
wait() #Sleep for 5s and take a screenshot to check for any changes.
finished(content='最终答案') # 完成任务时请把最终答案填在 content 中
call_user() # Submit the task and call the user when the task is unsolvable, or when you need the user's help.
"""

UITARS_NORMAL_ACTION_SPACE = """
click(start_box='(x1,y1)')
left_double(start_box='(x1,y1)')
right_single(start_box='(x1,y1)')
drag(start_box='(x1,y1)', end_box='(x3,y3)')
hotkey(key='')
type(content='') #If you want to submit your input, use "\\n" at the end of `content`.
scroll(start_box='(x1,y1)', direction='down or up or right or left')
wait() #Sleep for 5s and take a screenshot to check for any changes.
finished(content='xxx') # Use escape characters \\', \\", and \\n in content part to ensure we can parse the content in normal python string format.
"""

UITARS_USR_PROMPT_NOTHOUGHT = """You are a GUI agent. You are given a task and your action history, with screenshots. You need to perform the next action to complete the task. 
## Output Format
```
Action: ...
```
## Action Space
click(start_box='(x1,y1)')
left_double(start_box='(x1,y1)')
right_single(start_box='(x1,y1)')
drag(start_box='(x1,y1)', end_box='(x3,y3)')
hotkey(key='')
type(content='') #If you want to submit your input, use "\\n" at the end of `content`.
scroll(start_box='(x1,y1)', direction='down or up or right or left')
wait() #Sleep for 5s and take a screenshot to check for any changes.
finished()
call_user() # Submit the task and call the user when the task is unsolvable, or when you need the user's help.
## User Instruction
{instruction}
"""

UITARS_USR_PROMPT_THOUGHT = """You are a GUI agent. You are given a task and your action history, with screenshots. You need to perform the next action to complete the task. 

## Output Format
```
Thought: ...
Action: ...
```

## Action Space
{action_space}

## Note
- Use {language} in `Thought` part.
- Write a small plan and finally summarize your next action (with its target element) in one sentence in `Thought` part.
- If the task asks for data on a specific historical date, you must first locate and use the date picker/calendar/history filter to navigate to that exact date. Do not assume the currently displayed real-time data matches the requested date.
- For traditional Chinese festivals (e.g., 春节, 元宵节, 端午节, 中秋节), do NOT rely on memory for the Gregorian date. You must open the calendar, navigate to the correct year/month, find the cell marked with the festival name (e.g., '中秋节'), and click that marked date.
- Before calling `finished()`, verify the page actually shows the requested date (or date range) and the corresponding ranking.
- 数据门户流程（data.worldbank.org 等）：① 顶部搜索框输入指标英文名；② 点击搜索建议中与目标完全一致的指标项（不要点提示里的其他项）；③ 指标页下方的国家总表直接用 click_text 按国家名点击（如 China，工具会自动定位），确认 URL 出现 ?locations=CN 之类的参数；④ 调用 get_page_data（自动按 URL 里的指标+国家请求数据 API）或 download_link 下载 CSV；⑤ 基于拿到的年份-数值数据计算答案。不要点击 DataBank/Share/Details 等无关按钮，不要重复下载同一文件，不要在国家总表里滚动翻找国家。
- 涉及“增速最快/增幅最大/变化最大”时：逐年用 (V下一年-V当年)/V当年 计算增长率，取增长率最大（不是绝对增幅最大）的年份；一旦拿到含年份-数值的数据文本，直接计算并调用 finished()，不要再探索页面。

## User Instruction
{instruction}
"""
