import asyncio
import json
import datetime
from typing import Dict, Any, Optional

import uvicorn
from fastapi import FastAPI, HTTPException, Header
from fastapi.responses import HTMLResponse
from fastapi.middleware.cors import CORSMiddleware
import chinese_calendar
from pydantic import BaseModel, Field

from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.star import Context, Star
from astrbot.api import logger, AstrBotConfig
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

# 导入 AI Tool 相关组件
from astrbot.core.agent.tool import FunctionTool, ToolExecResult
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.astr_agent_context import AstrAgentContext
from pydantic.dataclasses import dataclass

# ==========================================
# 数据模型定义
# ==========================================
class ScheduleData:
    """管理日程数据的核心类"""
    def __init__(self, data_file: str, default_template: Dict[str, str]):
        self.data_file = data_file
        self.default_template = default_template
        self.overrides: Dict[str, Dict[str, str]] = {}
        self.custom_templates: Dict[str, Dict[str, str]] = {}
        self.load_data()

    def load_data(self):
        try:
            with open(self.data_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
                self.overrides = data.get("overrides", {})
                self.custom_templates = data.get("custom_templates", {})
                if "default_template" in data:
                    self.default_template = data["default_template"]
        except FileNotFoundError:
            self.save_data()
        except Exception as e:
            logger.error(f"加载日程数据失败: {e}")

    def save_data(self):
        try:
            with open(self.data_file, 'w', encoding='utf-8') as f:
                json.dump({
                    "overrides": self.overrides, 
                    "custom_templates": self.custom_templates,
                    "default_template": self.default_template
                }, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.error(f"保存日程数据失败: {e}")

    def get_schedule(self, date_str: str, use_holiday_logic: bool = True) -> Dict[str, str]:
        """获取某天的日程。优先取 override，否则若是工作日取 template"""
        if date_str in self.overrides:
            return self.overrides[date_str]
        
        if use_holiday_logic:
            try:
                date_obj = datetime.datetime.strptime(date_str, "%Y-%m-%d").date()
                if chinese_calendar.is_workday(date_obj):
                    return self.default_template.copy()
            except NotImplementedError:
                # chinesecalendar 库可能尚未更新最新年份的数据，回退到普通周一至周五判断
                if date_obj.weekday() < 5:
                    return self.default_template.copy()
            except Exception as e:
                logger.error(f"日期解析错误: {e}")
                
        return {}

    def update_schedule(self, date_str: str, schedule: Dict[str, str]):
        """更新某天的日程"""
        self.overrides[date_str] = schedule
        self.save_data()

    def clear_schedule(self, date_str: str):
        """清空某天日程（记录为空字典以覆盖模板）"""
        self.overrides[date_str] = {}
        self.save_data()


# ==========================================
# FastAPI 请求模型
# ==========================================
class UpdateScheduleReq(BaseModel):
    date: str
    schedule: Dict[str, str]

# ==========================================
# 插件主类
# ==========================================
from astrbot.api.all import register, llm_tool

@register("astrbot_plugin_cute_scheduler", "Author", "1.0.0", "Cute Scheduler")
class CuteSchedulerPlugin(Star):
    def __init__(self, context: Context, config: dict):
        super().__init__(context)
        self.config = config
        import asyncio
        self.modify_lock = asyncio.Lock()
        
        # 读取配置
        self.host = self.config.get("host", "0.0.0.0")
        self.port = self.config.get("port", 11451)
        self.external_url = self.config.get("external_url", "")
        self.web_auth_token = self.config.get("web_auth_token", "")
        self.cute_mode = self.config.get("cute_mode", True)
        self.default_bg_url = self.config.get("default_bg_url", "")
        self.ai_settings = self.config.get("ai_scheduling_settings", {})
        self.holiday_region = self.config.get("holiday_region", "CN")
        
        # 解析默认模板
        raw_template = self.config.get("workday_template_raw", "{}")
        try:
            self.workday_template = json.loads(raw_template)
        except json.JSONDecodeError:
            logger.error("workday_template_raw 解析失败，使用空模板")
            self.workday_template = {}

        # 配置文件路径 (严格限制在 plugin_data 目录下)
        import os
        self.data_dir = os.path.join(get_astrbot_data_path(), "plugin_data", "cute_scheduler")
        os.makedirs(self.data_dir, exist_ok=True)
        self.data_file = os.path.join(self.data_dir, "schedule_data.json")
        
        # 初始化数据管理器
        self.db = ScheduleData(str(self.data_file), self.workday_template)
        
        # 初始化并启动 FastAPI
        self.app = FastAPI(title="Cute Scheduler API")
        self.app.add_middleware(
            CORSMiddleware,
            allow_origins=["*"],
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )
        self.setup_routes()
        
        self.server = None
        self.server_task = asyncio.create_task(self.start_server())

    @llm_tool(name="get_schedule")
    async def get_schedule(self, event: AstrMessageEvent, date: str):
        '''
        查询指定日期的日程安排
        Args:
            date (str): 日期，格式为 YYYY-MM-DD
        '''
        use_holiday = self.holiday_region == "CN"
        schedule = self.db.get_schedule(date, use_holiday)
        if not schedule:
            return f"{date} 没有安排日程。"
        
        res = f"{date} 的日程安排如下：\
"
        for time_key in sorted(schedule.keys()):
            if schedule[time_key].strip():
                res += f"- {time_key}: {schedule[time_key]}\
"
        return res

    @llm_tool(name="modify_schedule")
    async def modify_schedule(self, event: AstrMessageEvent, date: str, time: str, task: str):
        '''
        修改指定日期和时间的日程安排。若要清空某时间段，将task设为 'CLEAR'。若要合并或拆分且保留原内容，将task设为空字符串或 'KEEP'，系统会自动拼接原内容。
        Args:
            date (str): 日期，格式为 YYYY-MM-DD
            time (str): 时间，格式为 HH:00 或 HH:00-HH:00 (如 09:00 或 09:00-11:00)
            task (str): 任务内容
        '''
        if not self.ai_settings.get("enable_ai_modify", True):
            return "系统已禁用 AI 修改日程功能。"
        
        if self.ai_settings.get("require_admin_for_ai", True):
            admins = self.context.get_config().get("admins_id", [])
            if event.get_sender_id() not in admins:
                return "权限不足：仅管理员可通过 AI 修改日程。"

        limit_days = self.ai_settings.get("ai_modify_limit_days", 30)
        import datetime
        try:
            target_date = datetime.datetime.strptime(date, "%Y-%m-%d").date()
            today = datetime.date.today()
            if (target_date - today).days > limit_days or (target_date - today).days < -limit_days:
                return f"超出允许修改的日期范围（前后 {limit_days} 天内）。"
        except ValueError:
            return "日期格式错误，请使用 YYYY-MM-DD。"

        import asyncio
        async with self.modify_lock:
            use_holiday = self.holiday_region == "CN"
            current_schedule = self.db.get_schedule(date, use_holiday).copy()
            
            def parse_time(t_str):
                if '-' in t_str:
                    s, e = t_str.split('-')
                    return int(s.split(':')[0]), int(e.split(':')[0])
                else:
                    s = int(t_str.split(':')[0])
                    return s, s+1
                    
            try:
                new_s, new_e = parse_time(time)
            except Exception:
                return "时间格式错误，请使用 HH:00-HH:00 格式。"
                
            keys_to_delete = []
            slots_to_add = {}
            old_tasks = []
            for k, v in current_schedule.items():
                try:
                    o_s, o_e = parse_time(k)
                except:
                    continue
                if max(new_s, o_s) < min(new_e, o_e):
                    keys_to_delete.append(k)
                    if v.strip() and v.strip() not in old_tasks:
                        old_tasks.append(v.strip())
                    if o_s < new_s:
                        slots_to_add[f"{o_s:02d}:00-{new_s:02d}:00"] = v
                    if o_e > new_e:
                        slots_to_add[f"{new_e:02d}:00-{o_e:02d}:00"] = v
                        
            for k in keys_to_delete:
                current_schedule.pop(k, None)
            for k, v in slots_to_add.items():
                current_schedule[k] = v
                
            final_task = task.strip()
            if final_task.upper() == "CLEAR":
                final_task = ""
            elif final_task == "" or final_task.upper() == "KEEP":
                final_task = " / ".join(old_tasks)
                
            if final_task:
                current_schedule[f"{new_s:02d}:00-{new_e:02d}:00"] = final_task
            else:
                current_schedule.pop(f"{new_s:02d}:00-{new_e:02d}:00", None)
                
            self.db.update_schedule(date, current_schedule)
            return f"已成功将 {date} {time} 的日程更新为：{final_task if final_task else '空'}"  


    @filter.on_llm_request()
    async def inject_schedule(self, event: AstrMessageEvent, req: ProviderRequest):
        import datetime
        from astrbot.api import logger
        today_str = datetime.date.today().strftime("%Y-%m-%d")
        use_holiday = self.holiday_region == "CN"
        schedule = self.db.get_schedule(today_str, use_holiday)
        if schedule:
            sched_text = "\n".join([f"- {k}: {v}" for k, v in sorted(schedule.items()) if v.strip()])
            if sched_text:
                prompt_template = self.config.get("schedule_prompt", "以下是今天的日程安排：\n{schedule}")
                final_prompt = prompt_template.replace("{schedule}", sched_text)
                req.system_prompt += f"\n\n{final_prompt}"
                logger.info(f"CuteScheduler: 成功向大模型请求中注入 {today_str} 的日程表提示词。")
            else:
                logger.info(f"CuteScheduler: {today_str} 的日程表内容为空，跳过注入。")
        else:
            logger.info(f"CuteScheduler: 未获取到 {today_str} 的日程数据，跳过注入。")

    def setup_routes(self):
        """配置 FastAPI 路由"""
        
        def verify_token(token: Optional[str] = Header(None)):
            if self.web_auth_token and token != self.web_auth_token:
                raise HTTPException(status_code=401, detail="Unauthorized")

        @self.app.get("/", response_class=HTMLResponse)
        async def get_ui():
            # 简单的内置 HTML 模板，包含基本的可视化操作
            # 为了保证代码在一个文件内，此处使用字符串形式返回
            current_bg_url = self.config.get("default_bg_url", "")
            current_cute_mode = self.config.get("cute_mode", True)
            bg_style = f"background-image: url('{current_bg_url}'); background-size: cover;" if current_bg_url else "background-color: #fff0f5;"
            theme_class = "cute-theme" if current_cute_mode else "modern-theme"
            
            html_content = """
            <!DOCTYPE html>
            <html lang="zh-CN">
            <head>
                <meta charset="UTF-8">
                <meta name="viewport" content="width=device-width, initial-scale=1.0">
                <title>Cute Scheduler</title>
                <style>
                    body { font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; background-color: #fff0f5; margin: 0; padding: 20px; display: flex; justify-content: center; }
                    .container { background: rgba(255, 255, 255, 0.9); border-radius: 20px; padding: 30px; width: 100%; max-width: 900px; box-shadow: 0 8px 32px rgba(0,0,0,0.1); backdrop-filter: blur(10px); }
                    h1 { color: #ff8da1; text-align: center; }
                    .controls { display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 20px; align-items: center; justify-content: center; }
                    input[type="date"], select { padding: 10px; border-radius: 10px; border: 1px solid #ffb6c1; outline: none; }
                    .btn { background: #ff8da1; color: white; border: none; padding: 10px 15px; border-radius: 10px; cursor: pointer; font-weight: bold; transition: 0.3s; font-size: 14px; }
                    .btn:hover { background: #ff6b8b; }
                    .btn-danger { background: #ffb6c1; }
                    .btn-danger:hover { background: #ff8da1; }
                    .grid { display: flex; flex-direction: column; gap: 10px; }
                    .time-slot { display: flex; align-items: center; background: #fff; border-radius: 10px; padding: 10px; box-shadow: 0 2px 5px rgba(0,0,0,0.05); transition: transform 0.2s; }
                    .time-slot:hover { transform: translateX(5px); }
                    .time-label { font-weight: bold; width: 140px; color: #ff8da1; display: flex; flex-direction: column; gap: 5px; flex-shrink: 0; }
                    .time-text { font-size: 14px; }
                    .task-input { flex-grow: 1; border: none; border-bottom: 2px dashed #ffb6c1; padding: 5px; outline: none; background: transparent; margin-left: 10px; }
                    .action-btns { display: flex; gap: 5px; }
                    .small-btn { padding: 2px 5px; font-size: 12px; border-radius: 5px; cursor: pointer; border: 1px solid #ff8da1; background: white; color: #ff8da1; }
                    .small-btn:hover { background: #ff8da1; color: white; }
                    
                    .modal { display: none; position: fixed; top: 0; left: 0; width: 100%; height: 100%; background: rgba(0,0,0,0.5); justify-content: center; align-items: center; z-index: 1000; }
                    .modal-content { background: white; padding: 20px; border-radius: 15px; width: 90%; max-width: 800px; max-height: 90vh; overflow-y: auto; }
                    .modal-header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 15px; }
                    .close { cursor: pointer; font-size: 20px; color: #ff8da1; }
                    .template-list { margin-bottom: 10px; display: flex; gap: 10px; align-items: center; }
                </style>
            </head>
            <body style="BG_STYLE_PLACEHOLDER">
                <div class="container THEME_CLASS_PLACEHOLDER">
                    <h1>🌸 日程管理 🌸</h1>
                    <div class="controls">
                        <input type="date" id="datePicker">
                        <button class="btn" onclick="saveData()">保存当天</button>
                        <button class="btn" onclick="saveAsTemplate()">另存为模板</button>
                        <button class="btn btn-danger" onclick="clearDay()">一键清空</button>
                        
                        <select id="applyTemplateSelect">
                            <option value="workday">工作日模板</option>
                        </select>
                        <button class="btn" onclick="syncTemplateToDay()">应用模板</button>
                        
                        <button class="btn" onclick="openTemplateModal()">模板设置</button>
                        <button class="btn" onclick="syncAnnual()">同步全年法定工作日</button>
                    </div>
                    <div class="grid" id="scheduleGrid"></div>
                </div>

                <div id="templateModal" class="modal">
                    <div class="modal-content">
                        <div class="modal-header">
                            <h3 style="margin:0; color:#ff8da1;">模板管理</h3>
                            <span class="close" onclick="closeTemplateModal()">&times;</span>
                        </div>
                        <div class="template-list">
                            <select id="editTemplateSelect" onchange="loadSelectedTemplate()">
                                <option value="workday">工作日模板</option>
                            </select>
                            <button class="btn small-btn" onclick="createNewTemplate()">新建模板</button>
                            <button class="btn small-btn btn-danger" onclick="deleteTemplate()">删除模板</button>
                            <button class="btn" onclick="saveTemplate()">保存选中模板</button>
                        </div>
                        <div class="grid" id="templateGrid"></div>
                    </div>
                </div>

                <script>
                    const token = "TOKEN_PLACEHOLDER";
                    const headers = token ? { "token": token, "Content-Type": "application/json" } : { "Content-Type": "application/json" };
                    
                    let currentData = {};
                    let timeSlots = [];
                    let templates = { "workday": {} };
                    
                    let tplCurrentData = {};
                    let tplTimeSlots = [];

                    const today = new Date();
                    const offset = today.getTimezoneOffset() * 60000;
                    document.getElementById('datePicker').value = (new Date(today - offset)).toISOString().split('T')[0];
                    document.getElementById('datePicker').addEventListener('change', loadData);

                    async function fetchTemplates() {
                        const res = await fetch('/api/templates', { headers });
                        if(res.ok) {
                            templates = await res.json();
                            updateTemplateSelects();
                        }
                    }

                    function updateTemplateSelects() {
                        const applySel = document.getElementById('applyTemplateSelect');
                        const editSel = document.getElementById('editTemplateSelect');
                        const curApply = applySel.value;
                        const curEdit = editSel.value;
                        
                        applySel.innerHTML = '<option value="workday">工作日模板</option>';
                        editSel.innerHTML = '<option value="workday">工作日模板</option>';
                        
                        for(let key in templates) {
                            if(key !== 'workday') {
                                applySel.innerHTML += `<option value="${key}">${key}</option>`;
                                editSel.innerHTML += `<option value="${key}">${key}</option>`;
                            }
                        }
                        if(templates[curApply]) applySel.value = curApply;
                        if(templates[curEdit]) editSel.value = curEdit;
                    }

                    function parseSlots(dataObj) {
                        let slots = [];
                        let i = 0;
                        while(i < 24) {
                            let start = i;
                            let end = i + 1;
                            let foundMerged = false;
                            for(let j = 24; j > start + 1; j--) {
                                let mergedKey = `${start.toString().padStart(2, '0')}:00-${j.toString().padStart(2, '0')}:00`;
                                if(dataObj[mergedKey] !== undefined) {
                                    end = j;
                                    foundMerged = true;
                                    break;
                                }
                            }
                            slots.push({start, end});
                            i = end;
                        }
                        return slots;
                    }

                    let lastDate = document.getElementById('datePicker').value;
                    async function loadData() {
                        if (lastDate && lastDate !== document.getElementById('datePicker').value) {
                            // Automatically save the previous date's data
                            const oldDate = lastDate;
                            const schedule = collectData(timeSlots, false);
                            fetch('/api/schedule', { method: 'POST', headers: headers, body: JSON.stringify({ date: oldDate, schedule }) });
                        }
                        lastDate = document.getElementById('datePicker').value;
                        const date = document.getElementById('datePicker').value;
                        const res = await fetch(`/api/schedule?date=${date}`, { headers });
                        if(res.status === 401) { alert("授权验证失败"); return; }
                        currentData = await res.json();
                        timeSlots = parseSlots(currentData);
                        renderGrid('scheduleGrid', timeSlots, currentData, false);
                    }

                    function renderGrid(containerId, slots, dataObj, isTemplate) {
                        const grid = document.getElementById(containerId);
                        grid.innerHTML = '';
                        
                        slots.forEach((slot, index) => {
                            let key = `${slot.start.toString().padStart(2, '0')}:00-${slot.end.toString().padStart(2, '0')}:00`;
                            let oldKey = `${slot.start.toString().padStart(2, '0')}:00`;
                            const task = dataObj[key] || dataObj[oldKey] || '';
                            
                            let mergeBtn = index < slots.length - 1 ? `<button class="small-btn" onclick="mergeSlot(${index}, ${isTemplate})" title="向下合并">↓合并</button>` : '';
                            let splitBtn = slot.end - slot.start > 1 ? `<button class="small-btn" onclick="splitSlot(${index}, ${isTemplate})" title="拆分">✂拆分</button>` : '';

                            grid.innerHTML += `
                                <div class="time-slot">
                                    <div class="time-label">
                                        <span class="time-text">${key}</span>
                                        <div class="action-btns">${mergeBtn}${splitBtn}</div>
                                    </div>
                                    <input type="text" class="task-input" id="task-${isTemplate?'tpl':'day'}-${key}" value="${task}" placeholder="点击输入计划..." onchange="handleInputChange(${isTemplate})">
                                </div>
                            `;
                        });
                    }

                    function mergeSlot(index, isTemplate) {
                        if (isTemplate) {
                            tplCurrentData = collectData(tplTimeSlots, true);
                        } else {
                            currentData = collectData(timeSlots, false);
                        }
                        let slots = isTemplate ? tplTimeSlots : timeSlots;
                        let dataObj = isTemplate ? tplCurrentData : currentData;
                        
                        if(index >= slots.length - 1) return;
                        const curr = slots[index];
                        const next = slots[index+1];
                        
                        let currKey = `${curr.start.toString().padStart(2, '0')}:00-${curr.end.toString().padStart(2, '0')}:00`;
                        let val = dataObj[currKey] || "";
                        
                        let newKey = `${curr.start.toString().padStart(2, '0')}:00-${next.end.toString().padStart(2, '0')}:00`;
                        dataObj[newKey] = val;
                        delete dataObj[currKey];
                        
                        slots.splice(index, 2, {start: curr.start, end: next.end});
                        renderGrid(isTemplate ? 'templateGrid' : 'scheduleGrid', slots, dataObj, isTemplate);
                        if(isTemplate) saveTemplate(true); else saveData(true);
                    }

                    function splitSlot(index, isTemplate) {
                        if (isTemplate) {
                            tplCurrentData = collectData(tplTimeSlots, true);
                        } else {
                            currentData = collectData(timeSlots, false);
                        }
                        let slots = isTemplate ? tplTimeSlots : timeSlots;
                        let dataObj = isTemplate ? tplCurrentData : currentData;
                        
                        const curr = slots[index];
                        if(curr.end - curr.start <= 1) return;
                        
                        let currKey = `${curr.start.toString().padStart(2, '0')}:00-${curr.end.toString().padStart(2, '0')}:00`;
                        let val = dataObj[currKey] || "";
                        delete dataObj[currKey];
                        
                        let mid = curr.start + 1;
                        let key1 = `${curr.start.toString().padStart(2, '0')}:00-${mid.toString().padStart(2, '0')}:00`;
                        let key2 = `${mid.toString().padStart(2, '0')}:00-${curr.end.toString().padStart(2, '0')}:00`;
                        
                        dataObj[key1] = val;
                        dataObj[key2] = "";
                        
                        slots.splice(index, 1, {start: curr.start, end: mid}, {start: mid, end: curr.end});
                        renderGrid(isTemplate ? 'templateGrid' : 'scheduleGrid', slots, dataObj, isTemplate);
                        if(isTemplate) saveTemplate(true); else saveData(true);
                    }

                    function handleInputChange(isTemplate) {
                        if (isTemplate) saveTemplate(true); else saveData(true);
                    }

                    function collectData(slots, isTemplate) {
                        const schedule = {};
                        slots.forEach(slot => {
                            let key = `${slot.start.toString().padStart(2, '0')}:00-${slot.end.toString().padStart(2, '0')}:00`;
                            const val = document.getElementById(`task-${isTemplate?'tpl':'day'}-${key}`).value.trim();
                            if(val) schedule[key] = val;
                        });
                        return schedule;
                    }

                    async function saveData(silent=false) {
                        const date = document.getElementById('datePicker').value;
                        const schedule = collectData(timeSlots, false);
                        
                        const res = await fetch('/api/schedule', { method: 'POST', headers: headers, body: JSON.stringify({ date, schedule }) });
                        if(!silent) {
                            if(res.ok) alert('保存成功！✨');
                            else alert('保存失败');
                        }
                    }

                    async function saveAsTemplate() {
                        await saveData(true);
                        const name = prompt("请输入新模板名称：");
                        if(!name) return;
                        const schedule = collectData(timeSlots, false);
                        templates[name] = schedule;
                        await saveTemplatesToServer();
                        alert(`已另存为模板【${name}】！`);
                    }

                    async function clearDay() {
                        await saveData(true);
                        if(!confirm('确定要清空当天的所有日程吗？')) return;
                        timeSlots = [];
                        for(let i=0; i<24; i++) timeSlots.push({start: i, end: i+1});
                        currentData = {};
                        renderGrid('scheduleGrid', timeSlots, currentData, false);
                        saveData();
                    }

                    async function syncTemplateToDay() {
                        await saveData(true);
                        const tName = document.getElementById('applyTemplateSelect').value;
                        if(!confirm(`确定要用【${tName}】覆盖当天的日程吗？`)) return;
                        
                        const template = templates[tName] || {};
                        currentData = JSON.parse(JSON.stringify(template));
                        timeSlots = parseSlots(currentData);
                        renderGrid('scheduleGrid', timeSlots, currentData, false);
                        saveData();
                    }

                    async function openTemplateModal() {
                        await saveData(true);
                        fetchTemplates().then(() => {
                            loadSelectedTemplate();
                            document.getElementById('templateModal').style.display = 'flex';
                        });
                    }

                    function closeTemplateModal() {
                        document.getElementById('templateModal').style.display = 'none';
                    }

                    let lastTemplate = 'workday';
                    function loadSelectedTemplate() {
                        const tName = document.getElementById('editTemplateSelect').value;
                        if (lastTemplate && lastTemplate !== tName && document.getElementById('templateModal').style.display === 'flex') {
                            templates[lastTemplate] = collectData(tplTimeSlots, true);
                            saveTemplatesToServer();
                        }
                        lastTemplate = tName;
                        tplCurrentData = JSON.parse(JSON.stringify(templates[tName] || {}));
                        tplTimeSlots = parseSlots(tplCurrentData);
                        renderGrid('templateGrid', tplTimeSlots, tplCurrentData, true);
                    }

                    function createNewTemplate() {
                        const name = prompt("请输入新模板名称：");
                        if(name && name !== 'workday') {
                            templates[name] = {};
                            updateTemplateSelects();
                            document.getElementById('editTemplateSelect').value = name;
                            loadSelectedTemplate();
                        }
                    }

                    async function deleteTemplate() {
                        const tName = document.getElementById('editTemplateSelect').value;
                        if(tName === 'workday') { alert("不能删除工作日模板！"); return; }
                        if(confirm(`确定删除模板【${tName}】吗？`)) {
                            delete templates[tName];
                            lastTemplate = 'workday';
                            await saveTemplatesToServer();
                            loadSelectedTemplate();
                        }
                    }

                    async function saveTemplate(silent=false) {
                        const tName = document.getElementById('editTemplateSelect').value;
                        templates[tName] = collectData(tplTimeSlots, true);
                        await saveTemplatesToServer();
                        if(!silent) alert('模板保存成功！');
                    }

                    async function saveTemplatesToServer() {
                        const res = await fetch('/api/templates', {
                            method: 'POST',
                            headers: headers,
                            body: JSON.stringify(templates)
                        });
                        if(res.ok) {
                            updateTemplateSelects();
                        } else {
                            alert('服务器保存失败');
                        }
                    }

                    async function syncAnnual() {
                        await saveData(true);
                        if(!confirm('确定要一键将【工作日模板】同步到全年的法定工作日吗？')) return;
                        const year = new Date().getFullYear();
                        const res = await fetch(`/api/sync_annual?year=${year}`, { method: 'POST', headers: headers });
                        if(res.ok) {
                            const result = await res.json();
                            alert(`同步完成！共更新了 ${result.count} 天。`);
                            loadData();
                        } else {
                            alert('同步失败');
                        }
                    }

                    fetchTemplates().then(loadData);
                </script>
            </body>
            </html>
""".replace("TOKEN_PLACEHOLDER", str(self.web_auth_token or "")).replace("BG_STYLE_PLACEHOLDER", bg_style).replace("THEME_CLASS_PLACEHOLDER", theme_class)
            return HTMLResponse(content=html_content, headers={"Cache-Control": "no-cache, no-store, must-revalidate", "Pragma": "no-cache", "Expires": "0"})

        @self.app.get("/api/schedule")
        async def api_get_schedule(date: str, token: Optional[str] = Header(None)):
            verify_token(token)
            use_holiday = self.holiday_region == "CN"
            return self.db.get_schedule(date, use_holiday)

        @self.app.post("/api/schedule")
        async def api_post_schedule(req: UpdateScheduleReq, token: Optional[str] = Header(None)):
            verify_token(token)
            self.db.update_schedule(req.date, req.schedule)
            return {"status": "ok"}


        
        @self.app.get("/api/templates")
        async def api_get_templates(token: Optional[str] = Header(None)):
            verify_token(token)
            res = {"workday": self.db.default_template}
            res.update(self.db.custom_templates)
            return res

        @self.app.post("/api/templates")
        async def api_post_templates(templates: dict, token: Optional[str] = Header(None)):
            verify_token(token)
            if "workday" in templates:
                self.db.default_template = templates["workday"]
                self.config["workday_template_raw"] = json.dumps(self.db.default_template)
                self.context.get_config().save_config()
            
            custom = templates.copy()
            custom.pop("workday", None)
            self.db.custom_templates = custom
            self.db.save_data()
            return {"status": "ok"}

        @self.app.post("/api/sync_annual")
        async def api_sync_annual(year: int, token: Optional[str] = Header(None)):
            verify_token(token)
            import datetime
            try:
                import chinese_calendar
                use_holiday = True
            except ImportError:
                use_holiday = False
            
            count = 0
            start_date = datetime.date(year, 1, 1)
            end_date = datetime.date(year, 12, 31)
            delta = datetime.timedelta(days=1)
            
            curr = start_date
            while curr <= end_date:
                is_work = False
                if use_holiday:
                    try:
                        is_work = chinese_calendar.is_workday(curr)
                    except NotImplementedError:
                        is_work = curr.weekday() < 5
                else:
                    is_work = curr.weekday() < 5
                
                if is_work:
                    date_str = curr.strftime("%Y-%m-%d")
                    self.db.update_schedule(date_str, self.db.default_template.copy())
                    count += 1
                curr += delta
                
            return {"status": "ok", "count": count}


    async def start_server(self):
        """在后台异步任务中启动 Uvicorn 服务器"""
        import socket
        import asyncio
        
        # 强制释放端口
        try:
            import psutil
            for proc in psutil.process_iter(['pid', 'name']):
                try:
                    for conn in proc.connections(kind='inet'):
                        if conn.laddr.port == self.port:
                            proc.kill()
                except Exception:
                    pass
        except Exception as e:
            from astrbot.api import logger
            logger.warning(f"尝试强制关闭端口时出错: {e}")
            
        await asyncio.sleep(1)  # 等待端口彻底释放
        
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            # 允许端口复用
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((self.host, self.port))
            sock.close()
        except OSError:
            logger.warning(f"Port {self.port} is already in use. WebUI might already be running.")
            return

        config = uvicorn.Config(app=self.app, host=self.host, port=self.port, log_level="warning")
        self.server = uvicorn.Server(config)
        self.server.install_signal_handlers = lambda: None
        try:
            await self.server.serve()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Cute Scheduler Web 服务启动失败: {e}")

    async def terminate(self):
        """插件卸载/停用时清理资源"""
        import asyncio
        if self.server:
            self.server.should_exit = True
            self.server.force_exit = True
        if self.server_task:
            self.server_task.cancel()
            try:
                await asyncio.wait_for(self.server_task, timeout=2.0)
            except Exception:
                pass
        logger.info("Cute Scheduler 插件已安全停用并强制释放端口。")

    # ==========================================
    # 机器人指令处理
    # ==========================================
    
    @filter.command("schedule")
    async def cmd_schedule(self, event: AstrMessageEvent):
        '''获取日程表Web管理界面的访问链接'''
        if self.external_url:
            url = self.external_url
        else:
            url = f"http://127.0.0.1:{self.port}"
        
        msg = f"🌸 你的日程管理面板已就绪：\n{url}"
        if self.web_auth_token:
            msg += "\n⚠️ 注意：访问需要校验配置中的授权码。"
            
        yield event.plain_result(msg)

    @filter.command("today")
    async def cmd_today(self, event: AstrMessageEvent):
        '''查询并展示今日的日程安排'''
        today_str = datetime.date.today().strftime("%Y-%m-%d")
        use_holiday = self.holiday_region == "CN"
        schedule = self.db.get_schedule(today_str, use_holiday)
        
        if not schedule:
            yield event.plain_result("✨ 今天没有任何日程安排，好好休息吧！")
            return
            
        res = f"📅 【{today_str}】 日程安排：\n"
        for time_key in sorted(schedule.keys()):
            if schedule[time_key].strip():
                res += f"⏰ {time_key} - {schedule[time_key]}\n"
                
        yield event.plain_result(res)

    @filter.command("sync_workday")
    async def cmd_sync_workday(self, event: AstrMessageEvent):
        '''手动触发全年的法定工作日日程同步'''
        if self.holiday_region != "CN":
            yield event.plain_result("当前未开启中国法定节假日识别 (holiday_region 不为 CN)，无需同步。")
            return
            
        # 实际上 chinesecalendar 是动态判断的，这里主要作为确认功能，并检查数据合法性
        try:
            today = datetime.date.today()
            chinese_calendar.is_workday(today)
            yield event.plain_result("✅ 法定节假日数据状态正常。系统会在每天自动根据 chinesecalendar 判断是否应用工作日模板。")
        except NotImplementedError:
            yield event.plain_result("⚠️ chinesecalendar 库尚未更新今年的节假日数据，目前将降级按普通周末（周一至周五）进行判断。请等待库更新或手动更新环境。")
        except Exception as e:
            yield event.plain_result(f"❌ 检查节假日数据时出错: {e}")